import sys

import pytest

from app import create_app
from app import db


@pytest.fixture(scope='session')
def app(tmp_path_factory):
    base_dir = tmp_path_factory.mktemp('base')
    (base_dir / 'data').mkdir(parents=True, exist_ok=True)
    db_path = tmp_path_factory.mktemp('db') / 'test.db'

    app = create_app(
        'testing',
        config_overrides={
            'BASE_DIR': str(base_dir),
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}',
            'JUDGE_LOG_DIR': str(base_dir / 'data' / 'judge_logs'),
            'MAX_JUDGE_WORKERS': 2,
            'JUDGE_QUEUE_MAXSIZE': 200,
            'SANDBOX_APP_CONTAINER': False,
            'COMPILER_PATHS': {
                'python': sys.executable,
                'g++': 'g++',
                'java': 'java',
                'javac': 'javac',
            },
        },
    )

    with app.app_context():
        db.drop_all()
        db.create_all()

    app.judge_engine.start()
    # Integration tests fabricate Running/Queued tasks to exercise guards and
    # views. The live sweeps would requeue those rows mid-test; the isolated
    # engines in unit tests exercise the sweeps themselves.
    app.judge_engine._reconcile_dead_workers = lambda: None

    yield app

    app.judge_engine.stop()


@pytest.fixture()
def client(app):
    return app.test_client()
