import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app import create_app, db
from app.judge.engine import _JudgeExecutionService
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User


def test_concurrent_burst_sqlite_wal_stress(tmp_path):
    """20 concurrent submissions + 5 retryable re-queues across 4 workers under SQLite WAL (<10s, 0 lock errors)."""
    tc_dir = tmp_path / 'tc'
    tmp_dir = tmp_path / 'tmp'
    tc_dir.mkdir()
    tmp_dir.mkdir()

    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "burst_wal.db"}',
            'TESTCASE_DIR': str(tc_dir),
            'JUDGE_TEMP_DIR': str(tmp_dir),
            'SANDBOX_ENABLED': False,
            'JUDGE_REQUIRE_SANDBOX': False,
        },
    )

    t0 = time.monotonic()
    with app.app_context():
        u = User(username='burst_u', email='burst@example.com')
        u.set_password('pw')
        db.session.add(u)
        db.session.flush()
        p = Problem(title='Burst A+B', description='d', time_limit=2000, memory_limit=128)
        db.session.add(p)
        db.session.flush()
        pdir = tc_dir / str(p.id)
        pdir.mkdir()
        (pdir / '1.in').write_text('10 32\n', encoding='utf-8')
        (pdir / '1.out').write_text('42\n', encoding='utf-8')

        task_ids = []
        sub_ids = []
        for idx in range(20):
            code = 'a, b = map(int, input().split())\nprint(a + b)\n' if idx % 2 == 0 else 'a, b = map(int, input().split())\nprint(a + b + 1)\n'
            s = Submission(user_id=u.id, problem_id=p.id, code=code, language='python', status='Queued')
            db.session.add(s)
            db.session.flush()
            t = JudgeTask(submission_id=s.id, status='Queued', retry_count=0)
            db.session.add(t)
            db.session.flush()
            task_ids.append(t.id)
            sub_ids.append(s.id)
        db.session.commit()

        errors = []
        retried_once = set()
        retry_lock = threading.Lock()

        def _worker(tid, wid):
            with app.app_context():
                svc = _JudgeExecutionService(app, max_retries=2, log_dir=None)
                try:
                    # Simulate a transient failure + CAS re-queue on the first 5 tasks
                    if tid in task_ids[:5]:
                        with retry_lock:
                            do_retry = tid not in retried_once
                            retried_once.add(tid)
                        if do_retry:
                            updated = JudgeTask.query.filter(
                                JudgeTask.id == tid, JudgeTask.status == 'Queued'
                            ).update({JudgeTask.status: 'Running', JudgeTask.worker_id: wid}, synchronize_session=False)
                            db.session.commit()
                            if updated:
                                t_obj = db.session.get(JudgeTask, tid)
                                s_obj = db.session.get(Submission, t_obj.submission_id)
                                svc.handle_task_failure(t_obj, s_obj, 'Transient retry', retryable=True, expected_status='Running', expected_worker_id=wid)

                    updated = JudgeTask.query.filter(
                        JudgeTask.id == tid, JudgeTask.status == 'Queued'
                    ).update({JudgeTask.status: 'Running', JudgeTask.worker_id: wid}, synchronize_session=False)
                    db.session.commit()
                    assert updated == 1
                    t_obj = db.session.get(JudgeTask, tid)
                    s_obj = db.session.get(Submission, t_obj.submission_id)
                    res = svc.execute_judge(s_obj, t_obj)
                    finalized = JudgeTask.query.filter(
                        JudgeTask.id == tid, JudgeTask.status == 'Running', JudgeTask.worker_id == wid
                    ).update({JudgeTask.status: 'Completed'}, synchronize_session=False)
                    assert finalized == 1
                    s_obj.status = res['status']
                    db.session.commit()
                except Exception as exc:
                    db.session.rollback()
                    errors.append(exc)
                finally:
                    db.session.remove()

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_worker, tid, f'w{i % 4}') for i, tid in enumerate(task_ids)]
            for f in futs:
                f.result()

        elapsed = time.monotonic() - t0
        assert not errors, f'Concurrent WAL errors: {errors}'
        db.session.expire_all()
        subs = Submission.query.filter(Submission.id.in_(sub_ids)).order_by(Submission.id.asc()).all()
        tasks = JudgeTask.query.filter(JudgeTask.id.in_(task_ids)).order_by(JudgeTask.id.asc()).all()
        assert len(subs) == 20
        for idx, s in enumerate(subs):
            expected = 'AC' if idx % 2 == 0 else 'WA'
            assert s.status == expected, f'sub {s.id} expected {expected}, got {s.status}'
        assert all(t.status == 'Completed' for t in tasks)
        assert all(tasks[i].retry_count == 1 for i in range(5))
        assert elapsed < 10.0, f'Burst took {elapsed:.2f}s (>10s)'
        db.session.remove()
        db.engine.dispose()
