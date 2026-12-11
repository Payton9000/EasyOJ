from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app import create_app, db
from app.judge.engine import JudgeEngine, _worker_process
from app.judge.executor import _kill_process_tree
from app.judge.languages import _absolute_tool
from app.judge.sandbox import _create_job_object, _is_safe_win_allow_root, _resolve_allow_paths
from app.judge.sandbox_linux import BatchSandboxSession, _build_command
from app.models import Contest, ContestProblem, Problem, User
from app.utils.rate_limit import LoginRateLimiter
from app.utils.startup_maintenance import cleanup_expired_directories, cleanup_expired_files
from app.utils.time_utils import utc_now

ROOT = Path(__file__).resolve().parents[2]


def test_r25_win_allow_root_rejects_drive_os_and_base_dir(tmp_path):
    base_dir = str(tmp_path / 'EasyOJ')
    assert not _is_safe_win_allow_root('C:\\')
    assert not _is_safe_win_allow_root('/')
    assert not _is_safe_win_allow_root('C:\\Windows')
    assert not _is_safe_win_allow_root('C:\\Users')
    assert not _is_safe_win_allow_root('C:\\ProgramData')
    assert not _is_safe_win_allow_root(base_dir, base_dir=base_dir)

    work_dir = str(tmp_path / 'work')
    # Compiler sitting directly inside base_dir/bin -> parent is base_dir and must NOT be granted
    compiler_exe = os.path.join(base_dir, 'bin', 'g++')
    allow_paths = _resolve_allow_paths(
        work_dir,
        {'g++': compiler_exe},
        'cpp',
        base_dir=base_dir,
    )
    norm_paths = {os.path.normcase(os.path.abspath(p)) for p in allow_paths}
    assert os.path.normcase(os.path.abspath(work_dir)) in norm_paths
    assert os.path.normcase(os.path.abspath(base_dir)) not in norm_paths


def test_r25_win_job_object_sets_per_job_user_time_limit():
    fake_info = {'BasicLimitInformation': {'LimitFlags': 0}}
    fake_win32job = SimpleNamespace(
        JobObjectExtendedLimitInformation=9,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS=0x8,
        JOB_OBJECT_LIMIT_PROCESS_TIME=0x2,
        JOB_OBJECT_LIMIT_JOB_TIME=0x4,
        JOB_OBJECT_LIMIT_PROCESS_MEMORY=0x100,
        JOB_OBJECT_LIMIT_JOB_MEMORY=0x200,
        JOB_OBJECT_LIMIT_PRIORITY_CLASS=0x20,
        CreateJobObject=MagicMock(return_value='JOB_HANDLE'),
        QueryInformationJobObject=MagicMock(return_value=fake_info),
        SetInformationJobObject=MagicMock(),
    )
    fake_win32process = SimpleNamespace(BELOW_NORMAL_PRIORITY_CLASS=0x4000)
    with patch('app.judge.sandbox.win32job', fake_win32job, create=True), patch('app.judge.sandbox.win32process', fake_win32process, create=True):
        _create_job_object(1500, 128, 4)
    limits = fake_info['BasicLimitInformation']
    assert limits['PerProcessUserTimeLimit'] == 1500 * 10000
    assert limits['PerJobUserTimeLimit'] == 1500 * 10000
    assert limits['LimitFlags'] & fake_win32job.JOB_OBJECT_LIMIT_JOB_TIME


def test_r25_worker_sigterm_does_not_set_shared_stop_event():
    src = (ROOT / 'app' / 'judge' / 'engine.py').read_text(encoding='utf-8')
    m = re.search(r'def _on_sigterm\([^)]*\):.*?(?=\n\s+with suppress)', src, re.S)
    assert m is not None
    assert 'stop_event.set()' not in m.group(0)
    assert 'raise SystemExit(143)' in m.group(0)


def test_r25_worker_config_forwards_runtime_keys_and_timeout_cache_tuple(tmp_path):
    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': f"sqlite:///{tmp_path / 'r25_eng.db'}",
            'JUDGE_TEMP_DIR': str(tmp_path / 'custom_tmp'),
            'JUDGE_TASK_TIMEOUT_MS': 95000,
            'WIN_PARALLEL_CASES': 4,
        },
    )
    engine = JudgeEngine(app, config_name='testing')
    assert engine.worker_config['JUDGE_TEMP_DIR'] == str(tmp_path / 'custom_tmp')
    assert engine.worker_config['JUDGE_TASK_TIMEOUT_MS'] == 95000
    assert engine.worker_config['WIN_PARALLEL_CASES'] == 4

    with patch.object(engine, '_compute_task_timeout', side_effect=[31000, 42000]) as mock_compute:
        t1 = SimpleNamespace(id=7, submission_id=101, retry_count=0)
        t2 = SimpleNamespace(id=7, submission_id=101, retry_count=1)
        assert engine._dynamic_task_timeout(t1) == 31000
        assert engine._dynamic_task_timeout(t1) == 31000
        assert engine._dynamic_task_timeout(t2) == 42000
        assert mock_compute.call_count == 2


def test_r25_linux_batch_write_all_handles_short_writes_and_dev_full_mask():
    chunks = []

    class ShortWriter:
        def write(self, data):
            # Write at most 3 bytes per call to simulate partial pipe write
            n = min(3, len(data))
            chunks.append(bytes(data[:n]))
            return n

        def flush(self):
            pass

    sess = object.__new__(BatchSandboxSession)
    sess.proc = SimpleNamespace(stdin=ShortWriter())
    sess._kill_and_reap = MagicMock()
    sess._write_all(b'0123456789abcdef')
    assert b''.join(chunks) == b'0123456789abcdef'
    assert len(chunks) > 1
    sess._kill_and_reap.assert_not_called()

    with patch('app.judge.sandbox_linux._bwrap_binary', return_value='/usr/bin/bwrap'), \
         patch('app.judge.sandbox_linux._prlimit_binary', return_value=None):
        cmd = _build_command(['/usr/bin/g++', 'main.cpp'], '/tmp/work', {}, 'cpp', 5000, 256, compile_mode=True)
    assert '/dev/full' in cmd


def test_r25_shim_c_has_poll_zero_init_and_eintr_loops():
    src = (ROOT / 'app' / 'judge' / 'easyoj_shim.c').read_text(encoding='utf-8')
    assert 'memset(pfds, 0, sizeof(pfds));' in src
    assert 'if (pr < 0) {' in src
    assert 'while (wait4(pid, &wstatus, 0, &ru) < 0 && errno == EINTR) {}' in src


def test_r25_absolute_tool_lru_cached_and_kill_tree_escalates_root():
    assert hasattr(_absolute_tool, 'cache_info')
    _absolute_tool.cache_clear()
    _absolute_tool(sys.executable)
    _absolute_tool(sys.executable)
    assert _absolute_tool.cache_info().hits >= 1

    root_proc = MagicMock()
    child_proc = MagicMock()
    root_proc.children.return_value = [child_proc]
    with patch('app.judge.executor.PSUTIL_AVAILABLE', True), \
         patch('app.judge.executor.psutil.Process', return_value=root_proc), \
         patch('app.judge.executor.psutil.wait_procs', return_value=([], [root_proc, child_proc])):
        _kill_process_tree(12345)
    root_proc.terminate.assert_called_once()
    child_proc.terminate.assert_called_once()
    root_proc.kill.assert_called_once()
    child_proc.kill.assert_called_once()


def test_r25_cleanup_rejects_symlink_root_before_resolve(tmp_path):
    real_dir = tmp_path / 'real_target'
    real_dir.mkdir()
    victim = real_dir / 'old.log'
    victim.write_text('keep me', encoding='utf-8')
    old_ts = time.time() - 86400 * 30
    os.utime(victim, (old_ts, old_ts))

    sub_dir = real_dir / 'old_dir'
    sub_dir.mkdir()
    os.utime(sub_dir, (old_ts, old_ts))

    link_root = tmp_path / 'symlink_root'
    try:
        os.symlink(real_dir, link_root, target_is_directory=True)
    except OSError:
        pytest.skip('symlinks not permitted in this environment')

    res_files = cleanup_expired_files(link_root, max_age_seconds=1, max_files=10)
    res_dirs = cleanup_expired_directories(link_root, max_age_seconds=1, max_dirs=10)
    assert res_files.removed_files == 0
    assert res_dirs.removed_files == 0
    assert victim.exists()
    assert sub_dir.exists()


def test_r25_login_rate_limiter_fails_closed_when_all_slots_locked():
    limiter = LoginRateLimiter(max_failures=1, window_seconds=300, lockout_seconds=300, max_entries=2)
    now = utc_now()
    limiter.record_failure('user_a', now=now)
    limiter.record_failure('user_b', now=now)
    assert limiter.allow('user_a', now=now) is False
    assert limiter.allow('user_b', now=now) is False
    # Table is completely saturated with active lockouts -> new unknown key must fail closed
    assert limiter.allow('user_c', now=now) is False
    # After lockout expires, eviction succeeds and new key is allowed
    later = now + timedelta(seconds=301)
    assert limiter.allow('user_c', now=later) is True


def test_r25_contest_alias_validation_and_uniqueness(tmp_path):
    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': f"sqlite:///{tmp_path / 'r25_alias.db'}",
            'WTF_CSRF_ENABLED': False,
        },
    )
    with app.app_context():
        admin = User(username='admin_r25', email='admin_r25@example.com', role='admin')
        admin.set_password('AdminPass123!')
        db.session.add(admin)
        db.session.flush()
        p1 = Problem(title='P1', description='d', time_limit=1000, memory_limit=256)
        p2 = Problem(title='P2', description='d', time_limit=1000, memory_limit=256)
        now = utc_now()
        contest = Contest(title='C25', start_time=now, end_time=now + timedelta(hours=2), is_public=True, created_by=admin.id)
        db.session.add_all([p1, p2, contest])
        db.session.commit()
        cid, p1_id, p2_id = contest.id, p1.id, p2.id

    client = app.test_client()
    client.post('/login', data={'username': 'admin_r25', 'password': 'AdminPass123!'}, follow_redirects=True)

    # Invalid alias rejected
    r_bad = client.post(f'/admin/contest/{cid}/problems', data={'problem_id': p1_id, 'alias': 'BAD ALIAS!!'}, follow_redirects=True)
    assert r_bad.status_code == 200
    with app.app_context():
        assert ContestProblem.query.filter_by(contest_id=cid).count() == 0

    # Valid alias A accepted
    client.post(f'/admin/contest/{cid}/problems', data={'problem_id': p1_id, 'alias': 'a'}, follow_redirects=True)
    # Duplicate alias A rejected
    client.post(f'/admin/contest/{cid}/problems', data={'problem_id': p2_id, 'alias': 'A'}, follow_redirects=True)
    with app.app_context():
        rows = ContestProblem.query.filter_by(contest_id=cid).all()
        assert len(rows) == 1
        assert rows[0].alias == 'A'


def test_r25_setup_wizard_sanitizes_newlines_and_launcher_stop_false_on_bound_port(tmp_path):
    sys.path.insert(0, str(ROOT / 'scripts'))
    import setup_wizard
    import launcher

    c = setup_wizard.SetupChoices(port=59999, admin_password='Password123!', site_name='MyOJ\nEASYOJ_SECRET_KEY=evil')
    with patch.object(setup_wizard, 'port_is_free', return_value=True):
        errs = setup_wizard.validate_choices(c)
    assert errs == []
    assert '\n' not in c.site_name and '\r' not in c.site_name

    # launcher.stop_service must return False if port remains bound
    fake_proc = MagicMock()
    fake_proc.name.return_value = 'python'
    with patch.object(launcher, '_port_in_use', return_value=True), \
         patch.object(launcher, '_find_checkout_listener_pids', return_value=[99999]), \
         patch('psutil.Process', return_value=fake_proc):
        assert launcher.stop_service(5000) is False


def test_r25_frontend_bfcache_i18n_a11y_and_css_contracts():
    sub_js = (ROOT / 'app' / 'static' / 'js' / 'submission_detail.js').read_text(encoding='utf-8')
    adm_js = (ROOT / 'app' / 'static' / 'js' / 'admin_judge_status.js').read_text(encoding='utf-8')
    cw_js = (ROOT / 'app' / 'static' / 'js' / 'code_workspace.js').read_text(encoding='utf-8')
    sub_tpl = (ROOT / 'app' / 'templates' / 'submissions' / 'detail.html').read_text(encoding='utf-8')
    cp_tpl = (ROOT / 'app' / 'templates' / 'auth' / 'change_password.html').read_text(encoding='utf-8')
    css = (ROOT / 'app' / 'static' / 'css' / 'site.css').read_text(encoding='utf-8')
    catalogs = json.loads((ROOT / 'app' / 'i18n' / 'catalogs.json').read_text(encoding='utf-8'))

    # bfcache pagehide does not call stopPolling directly, and pageshow resumes
    assert "window.addEventListener('pagehide', stopPolling)" not in sub_js
    assert "window.addEventListener('pageshow'" in sub_js
    assert "contentType.indexOf('application/json') === -1" in sub_js

    assert "window.addEventListener('pagehide', stopPolling)" not in adm_js
    assert "window.addEventListener('pageshow'" in adm_js
    assert "resp.headers && resp.headers.get" in adm_js

    # code_workspace marks redirected/non-JSON as ok: false
    assert "response.redirected || (contentType && contentType.indexOf('application/json') === -1)" in cw_js

    # i18n poll_stopped wired
    assert 'data-poll-stopped-label' in sub_tpl
    assert 'submissions.poll_stopped' in catalogs['en']
    assert 'submissions.poll_stopped' in catalogs['zh-CN']

    # change_password autofocus on current_password first
    assert 'id="current_password" name="current_password" autocomplete="current-password" required autofocus' in cp_tpl
    assert '{% if current_user.must_change_password %} autofocus{% endif %}' in cp_tpl

    # CSS overflow: clip and .skip-link:focus
    assert 'overflow: clip;' in css
    assert '.skip-link:focus,' in css
