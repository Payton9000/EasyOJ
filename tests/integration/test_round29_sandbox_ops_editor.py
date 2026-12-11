from datetime import timedelta
from pathlib import Path
import json
import pytest

from app import db
from app.judge.sandbox_common import SandboxError
from app.judge.sandbox_linux import BatchSandboxPool
from app.models.contest import Contest
from app.models.problem import Problem
from app.models.user import User
from app.services.account_service import AccountService
from app.utils.static_assets import _accepts_gzip
from app.utils.time_utils import utc_now
from app.utils.validation import escape_like


ROOT = Path(__file__).resolve().parents[2]


def test_escape_like_escapes_wildcards_and_caps_length():
    assert escape_like('100%_test\\path') == '100\\%\\_test\\\\path'
    assert len(escape_like('a' * 500, max_len=200)) == 200
    assert escape_like(None) == ''


def test_accepts_gzip_handles_malformed_quality_without_500():
    assert _accepts_gzip('gzip;q=..') is True
    assert _accepts_gzip('gzip;q=0') is False
    assert _accepts_gzip('gzip;q=0.0') is False
    assert _accepts_gzip('gzip;q=0.5') is True
    assert _accepts_gzip('gzip') is True
    assert _accepts_gzip('br, deflate') is False


def test_linux_batch_pool_stage_work_dir_raises_when_wipe_fails(tmp_path, monkeypatch):
    src = tmp_path / 'src'
    slot = tmp_path / 'slot'
    src.mkdir()
    slot.mkdir()
    (src / 'main').write_text('bin', encoding='utf-8')
    monkeypatch.setattr(BatchSandboxPool, '_wipe_dir', staticmethod(lambda _p: False))
    with pytest.raises(SandboxError, match='failed to wipe'):
        BatchSandboxPool._stage_work_dir(str(src), str(slot))


def test_login_failure_window_decays_stale_db_counter(app):
    with app.app_context():
        app.config['LOGIN_MAX_FAILURES'] = 3
        app.config['LOGIN_FAILURE_WINDOW_SECONDS'] = 60
        user = User(username='r29_decay', email='r29_decay@example.com', role='user', is_active=True)
        user.set_password('CorrectPass123!')
        user.failed_login_count = 2
        user.last_failed_login_at = utc_now() - timedelta(seconds=120)
        db.session.add(user)
        db.session.commit()

        assert AccountService.authenticate('r29_decay', 'WrongPass!') is None
        db.session.refresh(user)
        assert user.failed_login_count == 1
        assert user.locked_until is None
        assert user.last_failed_login_at is not None


def test_search_routes_escape_like_wildcards(app, client):
    with app.app_context():
        admin = User(username='r29_admin', email='r29_admin@example.com', role='admin', is_active=True)
        admin.set_password('AdminPass123!')
        u_pct = User(username='r29_pct_user', email='pct%1@example.com', role='user', is_active=True)
        u_pct.set_password('UserPass123!')
        u_plain = User(username='r29_plain_user', email='plain1@example.com', role='user', is_active=True)
        u_plain.set_password('UserPass123!')
        p_pct = Problem(title='100% Speedup', description='desc', is_public=True, difficulty='easy', time_limit=1000, memory_limit=256)
        p_plain = Problem(title='1000 Speedup', description='desc', is_public=True, difficulty='easy', time_limit=1000, memory_limit=256)
        db.session.add_all([admin, u_pct, u_plain, p_pct, p_plain])
        db.session.flush()
        now = utc_now()
        c_pct = Contest(title='Contest 50% Cup', description='d', is_public=True, start_time=now, end_time=now + timedelta(hours=2), created_by=admin.id)
        c_plain = Contest(title='Contest 500 Cup', description='d', is_public=True, start_time=now, end_time=now + timedelta(hours=2), created_by=admin.id)
        db.session.add_all([c_pct, c_plain])
        db.session.commit()

    resp = client.get('/api/problems?q=100%25')
    assert resp.status_code == 200
    titles = [p['title'] for p in resp.get_json()['data']['problems']]
    assert '100% Speedup' in titles
    assert '1000 Speedup' not in titles

    resp_web = client.get('/problems?q=100%25')
    assert resp_web.status_code == 200
    html = resp_web.get_data(as_text=True)
    assert '100% Speedup' in html
    assert '1000 Speedup' not in html

    resp_contest = client.get('/contests?q=50%25')
    assert resp_contest.status_code == 200
    c_html = resp_contest.get_data(as_text=True)
    assert 'Contest 50% Cup' in c_html
    assert 'Contest 500 Cup' not in c_html


def test_judge_shim_sandbox_and_engine_round29_contracts():
    shim_src = (ROOT / 'app' / 'judge' / 'easyoj_shim.c').read_text(encoding='utf-8')
    assert 'sysconf(_SC_PAGESIZE)' in shim_src
    assert 'g_page_kb' in shim_src
    assert '* 4ULL' not in shim_src
    assert 'g_in_pid_ns = (getpid() <= 2)' in shim_src
    assert 'if (g_in_pid_ns) kill(-1, SIGKILL);' in shim_src
    assert 'while (nread < 0 && errno == EINTR);' in shim_src
    assert 'while (sr < 0 && errno == EINTR);' in shim_src

    win_sb = (ROOT / 'app' / 'judge' / 'sandbox.py').read_text(encoding='utf-8')
    assert 'JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION' in win_sb
    assert "WINDOWS_SANDBOX_TEMP_STDIO" in win_sb
    assert '0xC0000017' in win_sb

    engine_src = (ROOT / 'app' / 'judge' / 'engine.py').read_text(encoding='utf-8')
    assert '_case_slot_' in engine_src
    assert '_stage_case_slot' in engine_src


def test_deploy_and_frontend_round29_contracts():
    linux_sh = (ROOT / 'scripts' / 'deploy' / 'linux' / 'setup_toolchain.sh').read_text(encoding='utf-8')
    mac_sh = (ROOT / 'scripts' / 'deploy' / 'macos' / 'setup_toolchain.sh').read_text(encoding='utf-8')
    assert 'a3af83983fb94dd7d11b13ba2dba0fb6819dc2caaf87e6937afd22ad4680ae9a' in linux_sh
    assert '62efc3e83fc9bcd08db7c4f02977328cb3559a54519078d8337314cf025d19b7' in linux_sh
    assert 'verify_sha256' in linux_sh
    assert 'bc2e9225d156d27149fc7a91817e6b64f76132b2b81d1f44cb8c90d7497b6ea7' in mac_sh
    assert '95bcc8052340394b87644d71a60fb26f31857f4090a7dfee57113e9e0f2dfacb' in mac_sh
    assert 'verify_sha256' in mac_sh

    ps1 = (ROOT / 'scripts' / 'deploy' / 'windows' / 'setup_toolchain.ps1').read_text(encoding='utf-8')
    rm_idx = ps1.index('Remove-Item -Recurse -Force -LiteralPath $mingwOut')
    branch_idx = ps1.index('$child = Get-SingleChildDir -Path $unpackDir')
    assert rm_idx < branch_idx

    gui_py = (ROOT / 'scripts' / 'deploy' / 'windows' / 'deploy_gui.py').read_text(encoding='utf-8')
    assert 'DETACHED_PROCESS' not in gui_py
    assert 'stdout=log_handle' in gui_py

    editor_src = (ROOT / 'frontend' / 'src' / 'editor.mjs').read_text(encoding='utf-8')
    assert 'escapeTabMode' in editor_src
    assert 'externalUpdate' in editor_src
    admin_js = (ROOT / 'app' / 'static' / 'js' / 'admin.js').read_text(encoding='utf-8')
    site_js = (ROOT / 'app' / 'static' / 'js' / 'site.js').read_text(encoding='utf-8')
    assert 'data-disabled-by-submit' in admin_js
    assert 'data-disabled-by-submit' in site_js

    catalogs = json.loads((ROOT / 'app' / 'i18n' / 'catalogs.json').read_text(encoding='utf-8'))
    assert catalogs['en']['admin.reset_password'] == 'Reset password'
    assert catalogs['zh-CN']['admin.reset_password'] == '重置密码'
    assert 'Esc' in catalogs['en']['workspace.editor_help']
    assert 'Esc' in catalogs['zh-CN']['workspace.editor_help']

    pw_html = (ROOT / 'app' / 'templates' / 'admin' / 'password_reset.html').read_text(encoding='utf-8')
    assert 'class="temporary-password"' in pw_html
    prob_html = (ROOT / 'app' / 'templates' / 'admin' / 'problems.html').read_text(encoding='utf-8')
    assert 'name="sort"' in prob_html
    assert 'class="action-cell"' in prob_html
