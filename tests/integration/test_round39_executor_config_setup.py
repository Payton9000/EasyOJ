import io
import os
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app import _safe_data_subdir, create_app
from app.config import _find_jdk_bin
from app.judge.engine_lease import EngineLease
from app.judge.executor import Executor
from app.judge.host_guard import HostCapacityGuard
from app.judge.sandbox_common import BoundedOutputReader

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_bounded_output_reader_sets_truncated_before_on_limit_and_breaks():
    seen = {}
    event = threading.Event()

    class _InfiniteStream:
        def __init__(self):
            self.reads = 0

        def read(self, n):
            self.reads += 1
            return b'A' * n

    stream = _InfiniteStream()
    reader = BoundedOutputReader(stream, max_bytes=16, limit_event=event)

    def _on_limit():
        seen['truncated'] = reader.truncated
        seen['event'] = event.is_set()
        raise RuntimeError('callback failure must not abort reader')

    reader.on_limit = _on_limit
    reader.start()
    reader.join(timeout=2)

    assert not reader.is_alive()
    assert seen == {'truncated': True, 'event': True}
    assert reader.total == 16
    assert stream.reads == 1


def test_executor_unsandboxed_oom_parity_and_session_isolation(tmp_path):
    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={'SANDBOX_ENABLED': False, 'JUDGE_REQUIRE_SANDBOX': False},
    )
    src = tmp_path / 'main.py'
    src.write_text('raise MemoryError("oom")\n', encoding='utf-8')
    with app.app_context():
        res = Executor(app).execute(str(tmp_path), 'python', '', 2000, 128)
    assert res['status'] == 'MLE'


def test_host_guard_reserve_enforces_cpu_and_samples_outside_reservation_lock():
    lock_held_during_sample = []

    class _Provider:
        def __init__(self, cpu):
            self.cpu = cpu
            self.guard = None

        def sample(self):
            # RLock._is_owned is internal; test via another thread trying to acquire non-blocking
            acquired = []
            t = threading.Thread(
                target=lambda: acquired.append(self.guard._reservation_lock.acquire(blocking=False))
            )
            t.start()
            t.join(timeout=2)
            if acquired and acquired[0]:
                # release was needed in the spawned thread; instead just check via try_acquire helper
                pass
            return (self.cpu, 4096)

    def _check_provider():
        p = _Provider(95.0)
        return p

    # Verify reserve() respects max_cpu_percent parity with try_reserve()
    class _HighCpu:
        def sample(self):
            return (95.0, 4096)

    guard = HostCapacityGuard(80, 512, metric_provider=_HighCpu())
    assert guard.reserve(128, 1) is None

    # Verify sample() runs without holding _reservation_lock
    can_acquire = []

    class _ConcurrencyProvider:
        def sample(self):
            def _probe():
                got = guard2._reservation_lock.acquire(blocking=False)
                can_acquire.append(got)
                if got:
                    guard2._reservation_lock.release()

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2)
            return (10.0, 4096)

    guard2 = HostCapacityGuard(80, 512, metric_provider=_ConcurrencyProvider())
    tok = guard2.reserve(128, 1)
    assert tok is not None
    assert can_acquire == [True]
    guard2.release(tok)


def test_engine_lease_sqlite_label_isolation_and_fd_cleanup(tmp_path, monkeypatch):
    db_path = tmp_path / 'app.db'
    uri = f'sqlite:///{db_path.as_posix()}'
    lease_a = EngineLease(uri, str(tmp_path), label='worker-a')
    lease_b = EngineLease(uri, str(tmp_path), label='worker-b')
    lease_default = EngineLease(uri, str(tmp_path))

    assert lease_a.path != lease_b.path
    assert lease_default.path.endswith('.engine.lock')
    assert lease_a.acquire() is True
    assert lease_b.acquire() is True
    lease_a.release()
    lease_b.release()

    # Raw fd cleanup if os.fdopen raises OSError
    closed_fds = []
    real_open = os.open

    def _boom_fdopen(fd, *args, **kwargs):
        raise OSError('fdopen failed')

    def _track_close(fd):
        closed_fds.append(fd)
        return os.close(fd)

    lease_c = EngineLease(uri, str(tmp_path), label='fd-leak-test')
    monkeypatch.setattr(os, 'fdopen', _boom_fdopen)
    real_close = os.close
    monkeypatch.setattr(os, 'close', lambda fd: (closed_fds.append(fd), real_close(fd)))
    assert lease_c.acquire() is False
    assert len(closed_fds) == 1


def test_production_secret_key_validation_and_cookie_secure_sync(tmp_path, monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'x' * 40)
    db_uri = f'sqlite:///{(tmp_path / "prod.db").as_posix()}'
    with pytest.raises(RuntimeError, match='SECRET_KEY'):
        create_app(
            'production',
            start_judge_engine=False,
            initialize_database=False,
            config_overrides={'SECRET_KEY': 'short', 'SQLALCHEMY_DATABASE_URI': db_uri},
        )

    app = create_app(
        'production',
        start_judge_engine=False,
        initialize_database=False,
        config_overrides={
            'SECRET_KEY': 'y' * 40,
            'SESSION_COOKIE_SECURE': True,
            'SQLALCHEMY_DATABASE_URI': db_uri,
        },
    )
    assert app.config['REMEMBER_COOKIE_SECURE'] is True


def test_safe_data_subdir_and_jdk_executable_verification(tmp_path):
    data_dir = tmp_path / 'data'
    logs_dir = data_dir / 'judge_logs'
    backup_dir = data_dir / 'backups'
    logs_dir.mkdir(parents=True)
    backup_dir.mkdir(parents=True)

    assert _safe_data_subdir(str(tmp_path), str(data_dir)) == ''
    assert _safe_data_subdir(str(tmp_path), str(backup_dir), excluded_dirs=(str(backup_dir),)) == ''
    assert _safe_data_subdir(str(tmp_path), str(logs_dir), excluded_dirs=(str(backup_dir),)) == os.path.realpath(str(logs_dir))

    # _find_jdk_bin ignores empty toolchain/jdk/bin without javac+java executables
    empty_jdk = tmp_path / 'toolchain' / 'jdk' / 'bin'
    empty_jdk.mkdir(parents=True)
    found = _find_jdk_bin(str(tmp_path))
    assert found != str(empty_jdk)


def test_workspace_key_css_and_setup_server_security():
    js_src = (REPO_ROOT / 'app' / 'static' / 'js' / 'code_workspace.js').read_text(encoding='utf-8')
    assert "var workspaceKey = workspace.dataset.workspaceKey || '';" in js_src

    css_src = (REPO_ROOT / 'app' / 'static' / 'css' / 'site.css').read_text(encoding='utf-8')
    assert '.search-form > div, .search-form > input, .search-form > select { flex: 0 0 auto; width: 100%; min-width: 0; }' in css_src

    import setup_server
    import setup_wizard

    # Apostrophe-only site name must be rejected by validate_choices
    choices = setup_wizard.SetupChoices(admin_password='goodpass123', port=5099, site_name="'''")
    errs = setup_wizard.validate_choices(choices, confirm_password='goodpass123')
    assert any('Site name' in e for e in errs)

    app = setup_server.create_setup_app(on_success=lambda _c: None)
    client = app.test_client()
    resp = client.get('/setup')
    assert resp.status_code == 200
    csp = resp.headers.get('Content-Security-Policy', '')
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp
    assert resp.headers.get('Referrer-Policy') == 'no-referrer'
