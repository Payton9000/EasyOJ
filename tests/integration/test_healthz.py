from app import create_app


def test_healthz_is_not_ready_without_running_judge_engine(tmp_path):
    db_path = tmp_path / 'health.db'
    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'},
    )
    response = app.test_client().get('/healthz')

    assert response.status_code == 503
    assert response.get_json() == {
        'service': 'easyoj',
        'status': 'not_ready',
        'version': 1,
    }


def test_healthz_returns_stable_ready_marker_when_dependencies_are_ready(app):
    response = app.test_client().get('/healthz')

    assert response.status_code == 200
    assert response.get_json() == {
        'service': 'easyoj',
        'status': 'ok',
        'version': 1,
    }


def test_healthz_is_not_ready_when_only_the_dispatcher_thread_survives(app, monkeypatch):
    import threading

    engine = app.judge_engine
    dispatcher = next(worker for worker in engine.workers if isinstance(worker, threading.Thread))
    monkeypatch.setattr(engine, 'worker_processes', [])
    monkeypatch.setattr(engine, 'workers', [dispatcher])
    monkeypatch.setattr(engine, '_ensure_live_workers', lambda: None)

    response = app.test_client().get('/healthz')

    assert response.status_code == 503


def test_healthz_is_not_ready_when_the_sandbox_backend_is_unavailable(app, monkeypatch):
    monkeypatch.setitem(app.config, 'SANDBOX_ENABLED', True)
    monkeypatch.setattr('app.judge.sandbox_backend.is_supported', lambda: False)

    response = app.test_client().get('/healthz')

    assert response.status_code == 503
