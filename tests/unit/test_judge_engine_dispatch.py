from app.utils.time_utils import utc_now
import os
import queue
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import create_app
from app import db
from app.models.judge_task import JudgeTask
from app.models.submission import Submission
from tests.utils import create_problem
from tests.utils import create_user
from tests.utils import login
from tests.utils import make_submission


def _build_isolated_app(tmp_path):
    base_dir = tmp_path / 'base'
    (base_dir / 'data').mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / 'judge_flow.db'

    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'BASE_DIR': str(base_dir),
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}',
            'JUDGE_LOG_DIR': str(base_dir / 'data' / 'judge_logs'),
            'JUDGE_QUEUE_MAXSIZE': 10,
        },
    )

    with app.app_context():
        db.drop_all()
        db.create_all()

    app.judge_engine.is_running = True
    app.judge_engine.workers = [SimpleNamespace(name='JudgeWorker-test', is_alive=lambda: True)]
    return app


def test_submit_and_dispatch_follow_single_enqueue_path(tmp_path):
    app = _build_isolated_app(tmp_path)

    with app.app_context():
        user = create_user('dispatch_user', 'dispatch_user@example.com')
        problem = create_problem('Dispatch Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()
        submission_id = submission.id

        assert app.judge_engine.submit_judge_task(submission_id) is True
        db.session.expire_all()

        task = JudgeTask.query.filter_by(submission_id=submission_id).first()
        assert task is not None
        assert task.status == 'Queued'
        assert db.session.get(Submission, submission_id).status == 'Queued'

        app.judge_engine._dispatch_queued_tasks(limit=5)
        db.session.expire_all()
        dispatched_task = JudgeTask.query.filter_by(submission_id=submission_id).first()
        assert dispatched_task.status == 'Dispatched'

        # Re-running dispatcher should not enqueue the same queued task twice.
        app.judge_engine._dispatch_queued_tasks(limit=5)

    # multiprocessing.Queue publishes through a feeder thread, so an item
    # accepted by put_nowait() may not be immediately visible to get_nowait().
    first_item = app.judge_engine.task_queue.get(timeout=1)
    assert first_item == submission_id
    app.judge_engine.task_queue.task_done()

    with pytest.raises(queue.Empty):
        app.judge_engine.task_queue.get(timeout=0.1)


class _Guard:
    def __init__(self, allowed, reason=''):
        self.allowed = allowed
        self.reason = reason
        self.latest_snapshot = None

    def can_dispatch(self):
        return self.allowed, self.reason


def test_dispatch_pauses_under_host_pressure_and_recovers_once(tmp_path):
    app = _build_isolated_app(tmp_path)

    with app.app_context():
        user = create_user('pressure_user', 'pressure_user@example.com')
        problem = create_problem('Pressure Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()
        submission_id = submission.id

        assert app.judge_engine.submit_judge_task(submission_id) is True
        app.judge_engine.host_guard = _Guard(False, 'host CPU usage is high')
        app.judge_engine._dispatch_queued_tasks(limit=5)

        task = JudgeTask.query.filter_by(submission_id=submission_id).first()
        assert task.status == 'Queued'
        assert app.judge_engine.dispatch_pause_reason == 'host CPU usage is high'

        app.judge_engine.host_guard = _Guard(True)
        app.judge_engine._dispatch_queued_tasks(limit=5)
        db.session.expire_all()
        assert JudgeTask.query.filter_by(submission_id=submission_id).first().status == 'Dispatched'
        assert app.judge_engine.dispatch_pause_reason == ''

    queued_submission_id = app.judge_engine.task_queue.get(timeout=1)
    assert queued_submission_id == submission_id
    app.judge_engine.task_queue.task_done()
    with pytest.raises(queue.Empty):
        app.judge_engine.task_queue.get(timeout=0.1)


def test_submit_queues_a_durable_task_when_the_engine_is_stopped(tmp_path):
    app = _build_isolated_app(tmp_path)
    app.judge_engine.is_running = False

    with app.app_context():
        user = create_user('stopped_engine_user', 'stopped-engine@example.com')
        problem = create_problem('Stopped Engine Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()

        assert app.judge_engine.is_running is False
        assert app.judge_engine.submit_judge_task(submission.id) is True
        db.session.expire_all()
        task = JudgeTask.query.filter_by(submission_id=submission.id).one()
        assert task.status == 'Queued'
        assert db.session.get(Submission, submission.id).status == 'Queued'


def test_submit_queues_while_workers_are_restarting(tmp_path):
    """A transient zero-live window must not permanently fail the submission.

    The dispatcher replaces dead workers on the next tick; a rejected submission
    had no task row and was marked Failed forever.
    """
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.is_running = True
    engine.workers = []

    with app.app_context():
        user = create_user('dead_worker_submitter', 'dead-worker@example.com')
        problem = create_problem('Dead Worker Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()

        assert engine.submit_judge_task(submission.id) is True
        db.session.expire_all()
        task = JudgeTask.query.filter_by(submission_id=submission.id).one()
        assert task.status == 'Queued'
        assert db.session.get(Submission, submission.id).status == 'Queued'


def test_startup_reconciles_interrupted_tasks_and_orphaned_judging_submission(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    with app.app_context():
        user = create_user('recovery_user', 'recovery@example.com')
        problem = create_problem('Recovery Problem')
        running_submission = make_submission(user.id, problem.id, status='Judging')
        orphaned_submission = make_submission(
            user.id, problem.id, status='Judging', code='print(2)'
        )
        db.session.add_all([running_submission, orphaned_submission])
        db.session.flush()
        db.session.add(
            JudgeTask(
                submission_id=running_submission.id,
                status='Running',
                worker_id='JudgeWorker-previous',
                started_at=utc_now(),
                last_heartbeat_at=utc_now(),
            )
        )
        db.session.commit()

        engine._reconcile_persisted_tasks()
        db.session.expire_all()

        recovered_task = JudgeTask.query.filter_by(submission_id=running_submission.id).one()
        assert recovered_task.status == 'Queued'
        assert recovered_task.worker_id is None
        assert db.session.get(Submission, running_submission.id).status == 'Queued'
        assert db.session.get(Submission, orphaned_submission.id).status == 'Failed'


def test_watchdog_fails_stale_queued_task(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.queued_task_timeout_ms = 1

    with app.app_context():
        user = create_user('stale_queue_user', 'stale-queue@example.com')
        problem = create_problem('Stale Queue Problem')
        submission = make_submission(user.id, problem.id, status='Queued')
        db.session.add(submission)
        db.session.flush()
        db.session.add(
            JudgeTask(
                submission_id=submission.id,
                status='Queued',
                created_at=utc_now() - timedelta(seconds=1),
                last_heartbeat_at=utc_now() - timedelta(seconds=1),
            )
        )
        db.session.commit()

        engine._cleanup_stale_tasks()
        db.session.expire_all()
        task = JudgeTask.query.filter_by(submission_id=submission.id).one()
        assert task.status == 'Failed'
        assert db.session.get(Submission, submission.id).status == 'Failed'
        assert 'queue' in (task.last_error or '').lower()


def test_watchdog_requeues_task_owned_by_dead_worker(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.is_running = True
    engine.workers = []

    with app.app_context():
        user = create_user('lost_worker_user', 'lost-worker@example.com')
        problem = create_problem('Lost Worker Problem')
        submission = make_submission(user.id, problem.id, status='Judging')
        db.session.add(submission)
        db.session.flush()
        db.session.add(
            JudgeTask(
                submission_id=submission.id,
                status='Running',
                worker_id='JudgeWorker-dead',
                started_at=utc_now(),
                last_heartbeat_at=utc_now(),
            )
        )
        db.session.commit()

        engine._reconcile_dead_workers()
        db.session.expire_all()
        task = JudgeTask.query.filter_by(submission_id=submission.id).one()
        assert task.status == 'Queued'
        assert task.worker_id is None
        assert db.session.get(Submission, submission.id).status == 'Queued'


def test_retried_task_reclaims_its_reservation_and_is_redispatched(tmp_path):
    """A worker-side retry must not leak the dispatcher's resource token.

    The retried task goes back to Queued while its original reservation is still
    counted. With a budget of one worker's worth, the next can_dispatch() call then
    refuses every task, including unrelated submissions, until the queue timeout.
    """
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    with app.app_context():
        user = create_user('retry_budget_user', 'retry-budget@example.com')
        problem = create_problem('Retry Budget Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()
        submission_id = submission.id

        assert engine.submit_judge_task(submission_id) is True
        # Pin the budget to exactly one worker's worth so a leaked token really
        # does make the next can_dispatch() refuse work on every host size.
        engine.host_guard.reserved_memory_budget_mb = engine.policy.max_memory_limit_mb
        assert engine._dispatch_queued_tasks(limit=1) == 1
        one_unit = engine.policy.max_memory_limit_mb
        assert engine.host_guard.reserved_memory_mb == one_unit

        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        submission = db.session.get(Submission, submission_id)
        engine.execution_service.handle_task_failure(
            task, submission, 'sandbox failure', retryable=True
        )
        db.session.expire_all()
        assert JudgeTask.query.filter_by(submission_id=submission_id).one().status == 'Queued'

        assert engine._dispatch_queued_tasks(limit=1) == 1
        db.session.expire_all()
        assert JudgeTask.query.filter_by(submission_id=submission_id).one().status == 'Dispatched'
        assert engine.host_guard.reserved_memory_mb == one_unit

    while True:
        try:
            engine.task_queue.get_nowait()
            engine.task_queue.task_done()
        except queue.Empty:
            break


def test_startup_reconciles_pending_submission_that_never_reached_the_queue(tmp_path):
    """A crash between commit and enqueue must not strand a submission forever."""
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    with app.app_context():
        user = create_user('pending_user', 'pending@example.com')
        problem = create_problem('Pending Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()
        submission_id = submission.id

        engine._reconcile_persisted_tasks()
        db.session.expire_all()

        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        assert task.status == 'Queued'
        assert db.session.get(Submission, submission_id).status == 'Queued'

        # Reconciliation is idempotent: a second start must not add a second task.
        engine._reconcile_persisted_tasks()
        assert JudgeTask.query.filter_by(submission_id=submission_id).count() == 1


def test_watchdog_does_not_overwrite_a_task_completed_mid_sweep(tmp_path):
    """A sweep that loses the race must not turn a just-earned AC into a failure.

    The sweep loads candidates first, then writes. A worker can commit Completed +
    AC in that window; the guarded transition must see zero rows and leave both
    records untouched.
    """
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.task_timeout_ms = 100
    engine.queued_task_timeout_ms = 100

    with app.app_context():
        user = create_user('sweep_race_user', 'sweep-race@example.com')
        problem = create_problem('Sweep Race Problem')
        stale_at = utc_now() - timedelta(hours=1)
        submission = make_submission(user.id, problem.id, status='Judging', submitted_at=stale_at)
        db.session.add(submission)
        db.session.flush()
        db.session.add(
            JudgeTask(
                submission_id=submission.id,
                status='Running',
                worker_id='JudgeWorker-test',
                started_at=stale_at,
                last_heartbeat_at=stale_at,
            )
        )
        db.session.commit()
        submission_id = submission.id

        original_timeout = engine._dynamic_task_timeout

        def complete_during_sweep(task):
            JudgeTask.query.filter(JudgeTask.id == task.id).update(
                {
                    JudgeTask.status: 'Completed',
                    JudgeTask.completed_at: utc_now(),
                },
                synchronize_session=False,
            )
            Submission.query.filter(Submission.id == task.submission_id).update(
                {
                    Submission.status: 'AC',
                    Submission.judged_at: utc_now(),
                },
                synchronize_session=False,
            )
            db.session.commit()
            return original_timeout(task)

        engine._dynamic_task_timeout = complete_during_sweep
        engine._cleanup_stale_tasks()

        db.session.expire_all()
        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        assert task.status == 'Completed'
        assert db.session.get(Submission, submission_id).status == 'AC'


def test_worker_pool_is_warm_not_eager_and_grows_with_queue_depth(tmp_path):
    """Idle hosts must not pay one judge process per CPU; the pool follows demand."""
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.max_workers = 4
    engine.warm_workers = 1
    engine.is_running = True
    warm_worker = SimpleNamespace(name='JudgeWorker-0', is_alive=lambda: True)
    engine.worker_processes = [warm_worker]
    engine.workers = [warm_worker]
    spawned = []

    def fake_spawn(index):
        spawned.append(index)
        return SimpleNamespace(name=f'JudgeWorker-{index}', is_alive=lambda: True)

    engine._spawn_worker = fake_spawn

    with app.app_context():
        engine._ensure_live_workers()
        assert spawned == []

        user = create_user('warm_pool_user', 'warm-pool@example.com')
        problem = create_problem('Warm Pool Problem')
        submissions = [
            Submission(
                user_id=user.id,
                problem_id=problem.id,
                language='python',
                code='print(1)',
                status='Queued',
                submitted_at=utc_now(),
            )
            for _ in range(3)
        ]
        db.session.add_all(submissions)
        db.session.flush()
        db.session.add_all(
            [JudgeTask(submission_id=submission.id, status='Queued') for submission in submissions]
        )
        db.session.commit()

        engine._ensure_live_workers()
        assert len(spawned) == 2  # both missing workers start in one tick

        engine._last_worker_restart_at = None
        engine._ensure_live_workers()
        assert len(spawned) == 2  # live count now meets the three pending tasks


def test_dispatch_releases_reservation_when_the_claim_commit_fails(tmp_path):
    """A failed commit must not strand a resource token outside _task_reservations."""
    from sqlalchemy.exc import OperationalError

    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    with app.app_context():
        user = create_user('commit_fail_user', 'commit-fail@example.com')
        problem = create_problem('Commit Fail Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()
        assert engine.submit_judge_task(submission.id) is True

        original_commit = db.session.commit
        calls = {'count': 0}

        def failing_commit():
            if calls['count'] == 0:
                calls['count'] += 1
                raise OperationalError('UPDATE judge_task', {}, Exception('database is locked'))
            return original_commit()

        db.session.commit = failing_commit
        try:
            with pytest.raises(OperationalError):
                engine._dispatch_queued_tasks(limit=1)
        finally:
            db.session.commit = original_commit
            db.session.rollback()

        assert engine.host_guard.reserved_memory_mb == 0
        assert engine.host_guard.reserved_processes == 0


def test_retry_count_is_monotone_and_capped(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    with app.app_context():
        user = create_user('retry_cap_user', 'retry-cap@example.com')
        problem = create_problem('Retry Cap Problem')
        submission = make_submission(user.id, problem.id, status='Judging')
        db.session.add(submission)
        db.session.flush()
        task = JudgeTask(
            submission_id=submission.id, status='Running', worker_id='JudgeWorker-test'
        )
        db.session.add(task)
        db.session.commit()
        submission_id = submission.id

        assert (
            engine.execution_service.handle_task_failure(
                task, submission, 'boom', retryable=True, expected_status='Running'
            )
            is True
        )
        db.session.expire_all()
        assert JudgeTask.query.filter_by(submission_id=submission_id).one().retry_count == 1

        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        submission = db.session.get(Submission, submission_id)
        assert (
            engine.execution_service.handle_task_failure(
                task, submission, 'boom', retryable=True, expected_status='Queued'
            )
            is True
        )
        db.session.expire_all()
        assert JudgeTask.query.filter_by(submission_id=submission_id).one().retry_count == 2

        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        submission = db.session.get(Submission, submission_id)
        assert (
            engine.execution_service.handle_task_failure(
                task, submission, 'boom', retryable=True, expected_status='Queued'
            )
            is False
        )
        db.session.expire_all()
        final_task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        assert final_task.status == 'Failed'
        assert final_task.retry_count == engine.max_retries


def test_notify_during_a_dispatch_tick_survives_into_the_wait(tmp_path):
    """A submission signalled mid-tick must not wait for the next poll interval."""
    import threading
    import time as time_module

    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.is_running = True
    engine.stop_event.clear()
    engine._reconcile_dead_workers = lambda: None
    engine._cleanup_stale_tasks = lambda: None
    engine._ensure_live_workers = lambda: None

    def dispatch_once():
        engine.notify_new_task()
        time_module.sleep(0.05)
        engine.stop_event.set()

    engine._dispatch_queued_tasks = lambda limit=5: dispatch_once()
    thread = threading.Thread(target=engine._dispatcher_loop, daemon=True)
    thread.start()
    thread.join(timeout=2)

    assert thread.is_alive() is False
    assert engine._wakeup_event.is_set() is True
    engine.is_running = False
    engine.stop_event.set()


def test_stop_does_not_queue_sentinels_that_poison_the_next_start(tmp_path, monkeypatch):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    class _Worker:
        name = 'JudgeWorker-0'

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return False

    engine.is_running = True
    engine.workers = [_Worker()]
    engine.worker_processes = []
    sentinels = []
    monkeypatch.setattr(engine.task_queue, 'put_nowait', lambda value: sentinels.append(value))

    assert engine.stop() is True
    assert sentinels == []


def test_start_spawns_only_the_warm_pool(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.max_workers = 4
    engine.warm_workers = 2
    engine.is_running = False
    engine.workers = []
    engine.worker_processes = []
    spawned = []

    class _Worker:
        def __init__(self, index):
            self.name = f'JudgeWorker-{index}'

        def is_alive(self):
            return True

        def join(self, timeout=None):
            return None

    def fake_spawn(index):
        spawned.append(index)
        return _Worker(index)

    engine._spawn_worker = fake_spawn
    with app.app_context():
        assert engine.start() is True
        assert spawned == [0, 1]
        engine.stop()


def test_dispatch_releases_reservation_when_the_claim_update_fails(tmp_path):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine

    with app.app_context():
        user = create_user('update_fail_user', 'update-fail@example.com')
        problem = create_problem('Update Fail Problem')
        submission = make_submission(user.id, problem.id, status='Pending')
        db.session.add(submission)
        db.session.commit()
        assert engine.submit_judge_task(submission.id) is True

        def fail_claim(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith('UPDATE JUDGE_TASK'):
                raise OperationalError(statement, {}, Exception('database is locked'))

        event.listen(db.engine, 'before_cursor_execute', fail_claim)
        try:
            with pytest.raises(OperationalError):
                engine._dispatch_queued_tasks(limit=1)
        finally:
            event.remove(db.engine, 'before_cursor_execute', fail_claim)
            db.session.rollback()

        assert engine.host_guard.reserved_memory_mb == 0
        assert engine.host_guard.reserved_processes == 0


def test_zero_live_workers_backs_off_instead_of_forking_every_tick(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.is_running = True
    engine.max_workers = 4
    engine.warm_workers = 1
    engine.worker_processes = []
    engine.workers = []
    engine._last_worker_restart_at = utc_now()
    spawned = []
    engine._spawn_worker = lambda index: (
        spawned.append(index) or SimpleNamespace(name=f'JudgeWorker-{index}', is_alive=lambda: True)
    )

    with app.app_context():
        user = create_user('zero_live_user', 'zero-live@example.com')
        problem = create_problem('Zero Live Problem')
        submission = make_submission(user.id, problem.id, status='Queued')
        db.session.add(submission)
        db.session.flush()
        db.session.add(JudgeTask(submission_id=submission.id, status='Queued'))
        db.session.commit()

        engine._ensure_live_workers()
        assert spawned == []

        engine._last_worker_restart_at = utc_now() - timedelta(seconds=6)
        engine._ensure_live_workers()
        assert spawned == [0]


def test_admin_rejudge_refuses_a_running_task(tmp_path):
    app = _build_isolated_app(tmp_path)
    with app.app_context():
        admin = create_user('rejudge_active_admin', 'rejudge-active@example.com', role='admin')
        user = create_user('rejudge_active_user', 'rejudge-active-user@example.com')
        problem = create_problem('Rejudge Active Problem')
        submission = make_submission(user.id, problem.id, status='Judging')
        db.session.add(submission)
        db.session.flush()
        db.session.add(
            JudgeTask(submission_id=submission.id, status='Running', worker_id='JudgeWorker-test')
        )
        db.session.commit()
        submission_id = submission.id
        admin_name = admin.username

    client = app.test_client()
    login(client, admin_name)
    response = client.post(f'/admin/submission/{submission_id}/rejudge')

    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(Submission, submission_id).status == 'Judging'
        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        assert task.status == 'Running'


def test_admin_rejudge_clears_previous_metrics_and_log(tmp_path):
    app = _build_isolated_app(tmp_path)
    with app.app_context():
        admin = create_user('rejudge_clear_admin', 'rejudge-clear@example.com', role='admin')
        user = create_user('rejudge_clear_user', 'rejudge-clear-user@example.com')
        problem = create_problem('Rejudge Clear Problem')
        submission = make_submission(user.id, problem.id, status='AC')
        submission.time_used = 12
        submission.memory_used = 34
        submission.test_case_passed = 5
        submission.test_case_total = 5
        submission.judged_at = utc_now()
        db.session.add(submission)
        db.session.flush()
        db.session.add(JudgeTask(submission_id=submission.id, status='Completed'))
        db.session.commit()
        submission_id = submission.id
        admin_name = admin.username
        log_path = os.path.join(app.config['JUDGE_LOG_DIR'], f'submission_{submission_id}.json')
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, 'w', encoding='utf-8') as handle:
            handle.write('{}')

    client = app.test_client()
    login(client, admin_name)
    response = client.post(f'/admin/submission/{submission_id}/rejudge')

    assert response.status_code == 302
    with app.app_context():
        refreshed = db.session.get(Submission, submission_id)
        assert refreshed.status == 'Queued'
        assert refreshed.time_used is None
        assert refreshed.memory_used is None
        assert refreshed.test_case_passed == 0
        assert refreshed.test_case_total == 0
        assert refreshed.judged_at is None
        task = JudgeTask.query.filter_by(submission_id=submission_id).one()
        assert task.status in ('Queued', 'Dispatched')
        assert not os.path.exists(log_path)


def test_judge_log_is_attempt_scoped_and_only_linked_by_its_owner(tmp_path):
    app = _build_isolated_app(tmp_path)
    service = app.judge_engine.execution_service

    with app.app_context():
        user = create_user('log_attempt_user', 'log-attempt@example.com')
        problem = create_problem('Log Attempt Problem')
        submission = make_submission(user.id, problem.id, status='Judging')
        db.session.add(submission)
        db.session.flush()
        task = JudgeTask(
            submission_id=submission.id,
            status='Running',
            worker_id='JudgeWorker-a',
            retry_count=0,
        )
        db.session.add(task)
        db.session.commit()
        submission_id, task_id = submission.id, task.id

        first = service.write_judge_log(submission_id, [], 'AC', task=task)
        assert f'submission_{submission_id}_{task_id}_0_' in first
        assert first.endswith('.json')
        db.session.expire_all()
        assert db.session.get(JudgeTask, task_id).debug_log_path == first

        # The task is retried (same row, next attempt); the old worker's stale
        # snapshot must not take over the new attempt's log link.
        row = db.session.get(JudgeTask, task_id)
        row.retry_count = 1
        db.session.commit()
        zombie = SimpleNamespace(id=task_id, worker_id='JudgeWorker-a', retry_count=0)

        service.write_judge_log(submission_id, [], 'WA', task=zombie)

        db.session.expire_all()
        assert db.session.get(JudgeTask, task_id).debug_log_path == first


def test_host_pause_refreshes_queued_age_instead_of_failing_submissions(tmp_path):
    app = _build_isolated_app(tmp_path)
    engine = app.judge_engine
    engine.queued_task_timeout_ms = 1
    engine.dispatch_pause_reason = 'host available memory is low'

    with app.app_context():
        user = create_user('pause_guard_user', 'pause-guard@example.com')
        problem = create_problem('Pause Guard Problem')
        submission = make_submission(user.id, problem.id, status='Queued')
        db.session.add(submission)
        db.session.flush()
        old = utc_now() - timedelta(seconds=300)
        db.session.add(
            JudgeTask(
                submission_id=submission.id,
                status='Queued',
                created_at=old,
                last_heartbeat_at=old,
            )
        )
        db.session.commit()

        engine._cleanup_stale_tasks()

        db.session.expire_all()
        task = JudgeTask.query.filter_by(submission_id=submission.id).one()
        assert task.status == 'Queued'
        assert db.session.get(Submission, submission.id).status == 'Queued'
        assert task.last_heartbeat_at > old
