from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import create_app, db
from app.judge.compiler import Compiler, _compile_cache_key
from app.models.contest import Contest, ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.account_service import AccountService
from app.utils.backup import create_backup
from app.utils.startup_maintenance import cleanup_expired_directories
from app.web.auth import _account_error


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_r36_windows_sandbox_dacl_temp_stdio_and_reader_join_contract():
    src = (PROJECT_ROOT / 'app' / 'judge' / 'sandbox.py').read_text(encoding='utf-8')
    assert 'ntsecuritycon.FILE_ALL_ACCESS & ~(win32con.WRITE_DAC | win32con.WRITE_OWNER)' in src
    assert "raise SandboxError(f'Failed to read sandbox output handle: {exc}') from exc" in src
    assert 'for reader_thread in (stdout_thread, stderr_thread):' in src
    assert 'CancelSynchronousIo' in src


def test_r36_shim_cputree_aggregation_and_deep_dir_flattening_contract():
    c_src = (PROJECT_ROOT / 'app' / 'judge' / 'easyoj_shim.c').read_text(encoding='utf-8')
    assert 'rusage_cpu_ms' in c_src
    assert 'wait4(-1, NULL,' in c_src
    assert 'tree_cpu_ms > (uint64_t)wall_ms' in c_src
    assert 'renameat(dir_fd, name, root_fd, flat_name)' in c_src
    assert 'depth >= 64' in c_src


def test_r36_compile_cache_key_isolation_and_symlink_rejection(tmp_path):
    src_file = tmp_path / 'main.cpp'
    src_file.write_text('int main(){return 0;}\n', encoding='utf-8')
    cmd = ['/usr/bin/g++', str(src_file), '-o', str(tmp_path / 'main.exe')]
    k1 = _compile_cache_key('cpp', str(src_file), cmd, cfg={'JUDGE_COMPILE_TIMEOUT_MS': 30000, 'JUDGE_COMPILE_MEMORY_MB': 512, 'SANDBOX_ENABLED': True})
    k2 = _compile_cache_key('cpp', str(src_file), cmd, cfg={'JUDGE_COMPILE_TIMEOUT_MS': 10000, 'JUDGE_COMPILE_MEMORY_MB': 512, 'SANDBOX_ENABLED': True})
    k3 = _compile_cache_key('cpp', str(src_file), cmd, cfg={'JUDGE_COMPILE_TIMEOUT_MS': 30000, 'JUDGE_COMPILE_MEMORY_MB': 256, 'SANDBOX_ENABLED': True})
    assert k1 is not None and k2 is not None and k3 is not None
    assert len({k1, k2, k3}) == 3

    compiler_src = (PROJECT_ROOT / 'app' / 'judge' / 'compiler.py').read_text(encoding='utf-8')
    assert 'NamedTemporaryFile' in compiler_src
    assert 'stat.S_ISREG(exe_st.st_mode)' in compiler_src


def test_r36_auth_atomic_lockout_and_localized_password_errors(tmp_path):
    app = create_app('testing', config_overrides={
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "auth.db"}',
        'LOGIN_MAX_FAILURES': 3,
        'LOGIN_LOCKOUT_SECONDS': 120,
    })
    with app.app_context():
        user = User(username='locktest', email='locktest@example.com', role='user')
        user.set_password('ValidPass123!')
        db.session.add(user)
        db.session.commit()

        for _ in range(3):
            assert AccountService.authenticate('locktest', 'WrongPass999!') is None
        db.session.expire_all()
        reloaded = db.session.get(User, user.id)
        assert reloaded.failed_login_count == 3
        assert reloaded.locked_until is not None

        with app.test_request_context('/'):
            from flask import session
            session['locale'] = 'zh-CN'
            assert _account_error(ValueError('Password must be at least 8 characters.')) == '密码长度至少需要 8 个字符。'
            assert _account_error(ValueError('Password must be at most 128 characters.')) == '密码长度不能超过 128 个字符。'
            assert _account_error(ValueError('New password must differ from temporary password.')) == '新密码不能与临时密码相同。'

    catalogs = json.loads((PROJECT_ROOT / 'app' / 'i18n' / 'catalogs.json').read_text(encoding='utf-8'))
    assert set(catalogs['en'].keys()) == set(catalogs['zh-CN'].keys())
    for key in ('flash.password_too_short', 'flash.password_too_long', 'flash.password_same_as_temp'):
        assert key in catalogs['en'] and key in catalogs['zh-CN']


def test_r36_maintenance_000_subdir_and_backup_symlink_reject(tmp_path):
    temp_root = tmp_path / 'judge_temp'
    temp_root.mkdir()
    expired = temp_root / 'old_job'
    nested = expired / 'locked_sub'
    nested.mkdir(parents=True)
    (nested / 'file.txt').write_text('data', encoding='utf-8')
    if os.name == 'posix':
        os.chmod(nested, 0o000)
    try:
        res = cleanup_expired_directories(temp_root, max_age_seconds=0, max_dirs=10)
        assert res.removed_directories == 1
        assert not expired.exists()
    finally:
        if os.name == 'posix' and nested.exists():
            os.chmod(nested, 0o700)

    real_db = tmp_path / 'real.db'
    conn = sqlite3.connect(str(real_db))
    conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY)')
    conn.commit()
    conn.close()
    if os.name == 'posix':
        link_db = tmp_path / 'link.db'
        link_db.symlink_to(real_db)
        backup_res = create_backup(f'sqlite:///{link_db}', tmp_path / 'backups')
        assert not backup_res.created
        assert 'symlink' in backup_res.reason


def test_r36_setup_server_headers_single_submit_and_toolchain_hardening():
    import sys
    scripts_dir = str(PROJECT_ROOT / 'scripts')
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from setup_server import SetupChoices, create_setup_app

    calls = []
    done = {'flag': False}

    def on_success(choices):
        calls.append(choices)
        done['flag'] = True

    app = create_setup_app(
        on_success=on_success,
        defaults=SetupChoices(port=5000),
        is_finished=lambda: done['flag'],
    )
    app.config['WTF_CSRF_ENABLED'] = False
    client = app.test_client()

    resp = client.get('/setup')
    assert resp.status_code == 200
    assert resp.headers.get('X-Frame-Options') == 'DENY'
    assert resp.headers.get('Cache-Control') == 'no-store'

    post_data = {
        'username': 'admin',
        'email': 'admin@example.com',
        'password': 'StrongPassword123!',
        'confirm_password': 'StrongPassword123!',
        'site_name': 'EasyOJ',
        'port': '5000',
    }
    r1 = client.post('/setup', data=post_data)
    assert r1.status_code == 302 and r1.headers['Location'].endswith('/setup/done')
    assert len(calls) == 1

    r2 = client.post('/setup', data={**post_data, 'username': 'otheradmin'})
    assert r2.status_code == 302 and r2.headers['Location'].endswith('/setup/done')
    assert len(calls) == 1

    for rel in ('scripts/deploy/linux/setup_toolchain.sh', 'scripts/deploy/macos/setup_toolchain.sh'):
        sh_src = (PROJECT_ROOT / rel).read_text(encoding='utf-8')
        assert "--proto '=https' --tlsv1.2" in sh_src
        assert 'cleanup_toolchain' in sh_src


def test_r36_admin_private_contest_preview_and_contest_submission_links(tmp_path):
    app = create_app('testing', config_overrides={
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "contest.db"}',
    })
    with app.app_context():
        admin = User(username='admin36', email='admin36@example.com', role='admin')
        admin.set_password('AdminPass123!')
        student = User(username='student36', email='student36@example.com', role='user')
        student.set_password('StudentPass123!')
        problem = Problem(title='Private Contest Prob', description='desc', is_public=False)
        db.session.add_all([admin, student, problem])
        db.session.flush()

        now = datetime.now(timezone.utc)
        contest = Contest(
            title='Private Contest 36',
            description='desc',
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=False,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.flush()
        cp = ContestProblem(contest_id=contest.id, problem_id=problem.id, alias='A', display_order=0)
        db.session.add(cp)
        sub = Submission(
            user_id=student.id,
            problem_id=problem.id,
            contest_id=contest.id,
            language='cpp',
            code='int main(){return 0;}',
            status='WA',
        )
        db.session.add(sub)
        db.session.commit()
        cid, pid, sid = contest.id, problem.id, sub.id

    client = app.test_client()
    # Non-admin gets 403 on private contest
    client.post('/login', data={'username': 'student36', 'password': 'StudentPass123!'})
    assert client.get(f'/contest/{cid}').status_code == 403
    assert client.get(f'/contest/{cid}/ranklist').status_code == 403

    # Student submission detail links to contest problem detail instead of dead practice link
    sub_resp = client.get(f'/submission/{sid}')
    assert sub_resp.status_code == 200
    html = sub_resp.get_data(as_text=True)
    assert f'/contest/{cid}/problem/A' in html
    client.post('/logout')

    # Admin can preview private contest detail and ranklist
    client.post('/login', data={'username': 'admin36', 'password': 'AdminPass123!'})
    assert client.get(f'/contest/{cid}').status_code == 200
    assert client.get(f'/contest/{cid}/ranklist').status_code == 200


def test_r36_code_workspace_error_state_and_initial_code_priority():
    js_src = (PROJECT_ROOT / 'app' / 'static' / 'js' / 'code_workspace.js').read_text(encoding='utf-8')
    assert "var value = (useInitialCode && initialCode) ? initialCode : (draft !== null ? draft : '');" in js_src
    assert "var isError = Boolean(failed || (status && status !== 'OK' && status !== 'AC'));" in js_src
    assert "output + '\\n\\n' + error" in js_src
