"""Round 30 regression & property tests: sandbox isolation, cross-platform ops, and A11y/frontend hardening."""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app import create_app, db
from app.judge.comparator import Comparator
from app.judge.sandbox_linux import (
    BatchSandboxPool,
    _is_safe_tool_root,
    _is_bwrap_helper_pid,
    _PooledBatchHandle,
    _tool_binds,
)
from app.models.contest import Contest, ContestParticipant, ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.submission_service import rejudge_submission_atomic
from app.utils.time_utils import utc_now

ROOT = Path(__file__).resolve().parents[2]


def test_r30_linux_tool_binds_blocks_base_dir_and_forbidden_subtrees():
    base_dir = '/opt/EasyOJ'
    assert not _is_safe_tool_root(base_dir, base_dir=base_dir)
    assert not _is_safe_tool_root('/opt/EasyOJ/data', base_dir=base_dir)
    assert not _is_safe_tool_root('/opt/EasyOJ/data/testcases', base_dir=base_dir)
    for bad in ('/etc/ssl', '/var/lib/foo', '/tmp/evil', '/root/.local', '/proc/self', '/sys/fs', '/dev/shm'):
        assert not _is_safe_tool_root(bad, base_dir=base_dir)
    assert _is_safe_tool_root('/opt/custom_py/bin', base_dir=base_dir)

    # Language scoping: python execution should not mount Java toolchain
    with patch('os.path.isdir', return_value=True), patch('os.path.realpath', side_effect=lambda p: p):
        binds_py = _tool_binds(
            {'java': '/opt/custom_jdk/bin/java', 'python': '/opt/custom_py/bin/python3'},
            'python',
            base_dir=base_dir,
        )
    assert '/opt/custom_py/bin' in binds_py or '/opt/custom_py' in binds_py
    assert '/opt/custom_jdk/bin' not in binds_py and '/opt/custom_jdk' not in binds_py


def test_r30_bwrap_helper_pid_checks_exe_not_mutable_name():
    assert _is_bwrap_helper_pid(100, 100, '/usr/bin/bwrap') is True
    # Non-root process whose exe is NOT bwrap must not be skipped even if comm is spoofed
    with patch('os.path.realpath', return_value='/tmp/malicious'):
        assert _is_bwrap_helper_pid(101, 100, '/usr/bin/bwrap') is False


def test_r30_pooled_batch_handle_taints_on_base_exception():
    pool = MagicMock()
    slot = MagicMock()
    slot.run_case.side_effect = SystemExit(143)
    handle = _PooledBatchHandle(pool, ('cpp', 64, 8, ()), slot)
    with pytest.raises(SystemExit):
        handle.run_case(1, '1 2\n')
    assert handle._tainted is True
    handle.close()
    pool.release.assert_called_once_with(('cpp', 64, 8, ()), slot, tainted=True)


def test_r30_comparator_handles_none_and_utf8_bom():
    comp = Comparator()
    assert comp.compare(None, '') is True
    assert comp.compare('', None) is True
    assert comp.compare('\ufeffhello\n', 'hello\r\n') is True
    assert comp.compare('hello\n', '\ufeffhello  \n\n') is True
    assert comp.compare('\ufeffa', 'b') is False


def test_r30_host_guard_cgroup_v2_and_missing_psutil():
    from app.judge import host_guard

    def _fake_open(path, *args, **kwargs):
        if str(path).endswith('/proc/self/cgroup'):
            return MagicMock(__enter__=lambda s: SimpleNamespace(read=lambda: '0::/\n'), __exit__=lambda *a: False)
        if str(path).endswith('memory.max'):
            return MagicMock(__enter__=lambda s: SimpleNamespace(read=lambda: str(256 * 1024 * 1024)), __exit__=lambda *a: False)
        if str(path).endswith('memory.current'):
            return MagicMock(__enter__=lambda s: SimpleNamespace(read=lambda: str(100 * 1024 * 1024)), __exit__=lambda *a: False)
        if str(path).endswith('memory.stat'):
            return MagicMock(__enter__=lambda s: SimpleNamespace(read=lambda: 'inactive_file 0\n'), __exit__=lambda *a: False)
        raise FileNotFoundError(path)

    with patch('builtins.open', side_effect=_fake_open):
        assert host_guard._cgroup_v2_available_memory_mb() == 156


def test_r30_rejudge_rejects_pending_without_task_and_ranking_requires_participant(tmp_path):
    app = create_app(
        'testing',
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path}/r30.db',
            'WTF_CSRF_ENABLED': False,
            'API_RANKING_CACHE_TTL': 0,
        },
    )
    with app.app_context():
        db.create_all()
        user = User(username='r30user', email='r30@example.com')
        user.set_password('StrongPass123!')
        problem = Problem(title='P1', description='desc', is_public=True)
        db.session.add_all([user, problem])
        db.session.flush()

        # Pending submission with no JudgeTask must be rejected as in_progress
        sub = Submission(user_id=user.id, problem_id=problem.id, language='python', code='print(1)', status='Pending')
        db.session.add(sub)
        db.session.commit()
        app.judge_engine = MagicMock()
        ok, reason = rejudge_submission_atomic(sub.id)
        assert (ok, reason) == (False, 'in_progress')

        # Contest submission by a user who is NOT in ContestParticipant must not count in /api/ranking
        now = utc_now()
        contest = Contest(
            title='Public Contest',
            description='desc',
            start_time=now - timedelta(hours=2),
            end_time=now + timedelta(hours=2),
            is_public=True,
            created_by=user.id,
        )
        db.session.add(contest)
        db.session.flush()
        db.session.add(ContestProblem(contest_id=contest.id, problem_id=problem.id, display_order=0, alias='A'))
        c_sub = Submission(
            user_id=user.id,
            problem_id=problem.id,
            contest_id=contest.id,
            language='python',
            code='print(1)',
            status='AC',
        )
        db.session.add(c_sub)
        db.session.commit()

        client = app.test_client()
        resp = client.get('/api/ranking')
        assert resp.status_code == 200
        payload = resp.get_json()
        rows = payload.get('data', payload.get('ranking', [])) if isinstance(payload, dict) else payload
        entry = next(r for r in rows if r['username'] == 'r30user')
        assert entry['ac_count'] == 0

        # Once registered as active non-DQ participant, contest AC counts
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=user.id, is_disqualified=False))
        db.session.commit()
        resp2 = client.get('/api/ranking')
        payload2 = resp2.get_json()
        rows2 = payload2.get('data', payload2.get('ranking', [])) if isinstance(payload2, dict) else payload2
        entry2 = next(r for r in rows2 if r['username'] == 'r30user')
        assert entry2['ac_count'] == 1


def test_r30_static_guards_for_sqlite_ops_and_frontend_a11y():
    init_src = (ROOT / 'app' / '__init__.py').read_text(encoding='utf-8')
    assert init_src.index('PRAGMA busy_timeout=') < init_src.index('PRAGMA journal_mode=WAL')

    start_src = (ROOT / 'scripts' / 'start_service.py').read_text(encoding='utf-8')
    assert 'ProxyHandler({})' in start_src
    assert 'HTTPError' in start_src

    gui_src = (ROOT / 'scripts' / 'deploy' / 'windows' / 'deploy_gui.py').read_text(encoding='utf-8')
    assert 'timeout_seconds: float = 30' in gui_src
    assert 'ProxyHandler({})' in gui_src
    assert 'taskkill' in gui_src

    boot_src = (ROOT / 'scripts' / 'deploy' / 'windows' / 'bootstrap.ps1').read_text(encoding='utf-8')
    assert 'import venv, ensurepip' in boot_src

    sh_src = (ROOT / 'scripts' / 'deploy' / 'linux' / 'setup_toolchain.sh').read_text(encoding='utf-8')
    assert 'SUDO=""' in sh_src

    ws_js = (ROOT / 'app' / 'static' / 'js' / 'code_workspace.js').read_text(encoding='utf-8')
    assert "event.key === 'Shift'" in ws_js
    assert 'workspace.dataset.codeRequired' in ws_js
    assert 'delete result.dataset.state;' in ws_js

    css_src = (ROOT / 'app' / 'static' / 'css' / 'site.css').read_text(encoding='utf-8')
    assert '.admin-nav { display: flex; flex-wrap: wrap;' in css_src

    ended_tpl = (ROOT / 'app' / 'templates' / 'contests' / 'problem_detail.html').read_text(encoding='utf-8')
    assert "{% if can_submit_contest %}{% include 'problems/_workspace_head.html' %}{% endif %}" in ended_tpl

    sub_tpl = (ROOT / 'app' / 'templates' / 'submissions' / 'detail.html').read_text(encoding='utf-8')
    assert '<th scope="row">' in sub_tpl
    js_tpl = (ROOT / 'app' / 'templates' / 'admin' / 'judge_status.html').read_text(encoding='utf-8')
    assert '<th scope="row">' in js_tpl
