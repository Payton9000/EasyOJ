from types import SimpleNamespace

from app.judge.engine import JudgeEngine


def test_start_is_idempotent_when_engine_is_already_running(app, monkeypatch):
    engine = JudgeEngine(app, config_name='testing')
    sentinel_worker = SimpleNamespace(is_alive=lambda: True)
    engine.is_running = True
    engine.workers = [sentinel_worker]

    def fail_if_spawned(*args, **kwargs):
        raise AssertionError('a second worker set must not be spawned')

    monkeypatch.setattr(engine.mp_ctx, 'Process', fail_if_spawned)

    assert engine.start() is False
    assert engine.workers == [sentinel_worker]


def test_stop_clears_workers_that_have_exited(app):
    engine = JudgeEngine(app, config_name='testing')

    class StoppedWorker:
        def __init__(self):
            self.joined = False

        def join(self, timeout=None):
            self.joined = True

        def is_alive(self):
            return False

    worker = StoppedWorker()
    engine.is_running = True
    engine.workers = [worker]

    assert engine.stop() is True
    assert worker.joined is True
    assert engine.workers == []


def test_dispatch_interval_uses_bounded_host_backoff_config(app, monkeypatch):
    monkeypatch.setitem(app.config, 'JUDGE_HOST_BACKOFF_MS', 250)

    engine = JudgeEngine(app, config_name='testing')

    assert engine.dispatch_interval_seconds == 0.25


def test_second_engine_on_the_same_database_refuses_to_start(app):
    from app import create_app

    other = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': app.config['SQLALCHEMY_DATABASE_URI'],
            'BASE_DIR': app.config['BASE_DIR'],
            'JUDGE_LOG_DIR': app.config['JUDGE_LOG_DIR'],
            'BACKUP_ENABLED': False,
        },
    )

    assert other.judge_engine.start() is False
