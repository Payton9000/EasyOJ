"""Round 19 regression & security/judge/ops invariant tests."""
from datetime import timedelta
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app import db
from app.config import _env_bool
from app.models import User
from app.services.account_service import AccountService
from app.utils.backup import _acquire_lock_file, _release_lock_file
from app.utils.file_utils import _base_dir, cleanup_dir, testcase_dir as get_testcase_dir
from app.utils.rate_limit import BoundedWindowLimiter, LoginRateLimiter
from app.utils.security import check_submission_code, sanitize_code
from app.utils.time_utils import utc_now
from app.utils.validation import MAX_PASSWORD_LENGTH, validate_password


def test_workspace_template_does_not_leak_session_token():
    tpl = Path("app/templates/problems/_workspace.html").read_text(encoding="utf-8")
    assert "current_user.get_id()" not in tpl
    assert "current_user.id" in tpl


def test_site_js_respects_default_prevented_and_defers_disable():
    js = Path("app/static/js/site.js").read_text(encoding="utf-8")
    assert "event.defaultPrevented" in js
    assert "window.setTimeout" in js
    assert 'button:not([type])' in js


def test_password_max_length_validation_and_fast_reject():
    with pytest.raises(ValueError):
        validate_password("A" * (MAX_PASSWORD_LENGTH + 1))
    assert validate_password("A" * MAX_PASSWORD_LENGTH) == "A" * MAX_PASSWORD_LENGTH


def test_utf8_byte_length_enforced_in_security_utils():
    # 20000 4-byte emoji characters = 80000 UTF-8 bytes > 65536 bytes
    big_emoji = "\U0001f600" * 20000
    assert len(big_emoji) < 65536
    assert len(big_emoji.encode("utf-8")) > 65536
    err_code, _ = check_submission_code("python", big_emoji, ["python"])
    assert err_code == "code_limit"
    with pytest.raises(ValueError):
        sanitize_code(big_emoji)


def test_rate_limiter_never_evicts_locked_or_saturated_buckets():
    t0 = utc_now()
    limiter = LoginRateLimiter(max_failures=2, lockout_seconds=60, max_entries=3)
    limiter.record_failure("victim", now=t0)
    limiter.record_failure("victim", now=t0 + timedelta(seconds=1))
    assert not limiter.allow("victim", now=t0 + timedelta(seconds=2))
    # Flood with distinct keys beyond max_entries
    for i in range(10):
        limiter.record_failure(f"flood_{i}", now=t0 + timedelta(seconds=3 + i * 0.1))
    # Victim must remain locked!
    assert not limiter.allow("victim", now=t0 + timedelta(seconds=10))
    # After lockout expires, victim is allowed cleanly again
    assert limiter.allow("victim", now=t0 + timedelta(seconds=100))

    # BoundedWindowLimiter enforces entry cap in O(1) FIFO order
    wl = BoundedWindowLimiter(max_events=1, window_seconds=60, max_entries=2)
    assert wl.allow("hot1", now=t0)
    assert not wl.allow("hot1", now=t0 + timedelta(seconds=1))
    assert wl.allow("hot2", now=t0)
    assert len(wl._states) == 2
    assert wl.allow("hot3", now=t0 + timedelta(seconds=2))
    assert len(wl._states) <= 2


def test_env_bool_strict_parsing():
    with patch.dict(os.environ, {"TEST_FLAG_BOOL": "true"}):
        assert _env_bool("TEST_FLAG_BOOL", False) is True
    with patch.dict(os.environ, {"TEST_FLAG_BOOL": "YES"}):
        assert _env_bool("TEST_FLAG_BOOL", False) is True
    with patch.dict(os.environ, {"TEST_FLAG_BOOL": "false"}):
        assert _env_bool("TEST_FLAG_BOOL", True) is False
    with patch.dict(os.environ, {"TEST_FLAG_BOOL": "0"}):
        assert _env_bool("TEST_FLAG_BOOL", True) is False
    with patch.dict(os.environ, {"TEST_FLAG_BOOL": "invalid_val"}):
        assert _env_bool("TEST_FLAG_BOOL", True) is True
        assert _env_bool("TEST_FLAG_BOOL", False) is False


def test_testcase_dir_rejects_non_positive_ids_and_cleanup_dir_protects_root(app):
    with app.app_context():
        for bad in (0, -1, -999, "abc", True, False):
            with pytest.raises(ValueError):
                get_testcase_dir(bad)

        temp_root = os.path.join(_base_dir(), "data", "temp")
        os.makedirs(temp_root, exist_ok=True)
        # Attempting to delete temp_root itself must be a no-op
        cleanup_dir(temp_root)
        assert os.path.isdir(temp_root)

        # Subdir with read-only (0o500) child should still be cleaned up
        sub = os.path.join(temp_root, "r19_readonly_sub")
        inner = os.path.join(sub, "locked")
        os.makedirs(inner, exist_ok=True)
        fp = os.path.join(inner, "x.txt")
        Path(fp).write_text("hi", encoding="utf-8")
        os.chmod(inner, 0o500)
        try:
            cleanup_dir(sub)
            assert not os.path.exists(sub)
        finally:
            if os.path.exists(inner):
                os.chmod(inner, 0o700)


def test_logout_and_role_demotion_rotate_session_token(app, client):
    with app.app_context():
        u = User(username="r19_logout_u", email="r19_u@example.com", role="user", is_active=True)
        u.set_password("StrongPass123!")
        db.session.add(u)
        db.session.commit()
        old_tok = u.session_token

        admin1 = User(username="r19_adm1", email="r19_a1@example.com", role="admin", is_active=True)
        admin1.set_password("AdminPass123!")
        admin2 = User(username="r19_adm2", email="r19_a2@example.com", role="admin", is_active=True)
        admin2.set_password("AdminPass123!")
        db.session.add_all([admin1, admin2])
        db.session.commit()
        adm2_old_tok = admin2.session_token

        # Demoting admin2 rotates its session_token
        ok = AccountService.toggle_role(admin2, actor=admin1)
        assert ok
        db.session.refresh(admin2)
        assert admin2.role == "user"
        assert admin2.session_token != adm2_old_tok

        # Login + logout rotates session_token
        login_resp = client.post(
            "/login",
            data={"username": "r19_logout_u", "password": "StrongPass123!"},
            follow_redirects=False,
        )
        assert login_resp.status_code in (302, 303)
        resp = client.post("/logout", follow_redirects=False)
        assert resp.status_code in (302, 303)
        db.session.refresh(u)
        assert u.session_token != old_tok


def test_backup_manager_os_lock_mutual_exclusion(tmp_path):
    fh1 = _acquire_lock_file(tmp_path)
    assert fh1 is not None
    try:
        # Second acquisition while held must fail cleanly without deleting lock
        fh2 = _acquire_lock_file(tmp_path)
        assert fh2 is None
    finally:
        _release_lock_file(fh1)
    # After release, re-acquisition succeeds
    fh3 = _acquire_lock_file(tmp_path)
    assert fh3 is not None
    _release_lock_file(fh3)


def test_deploy_core_preserves_custom_env_keys(tmp_path):
    import sys
    sys.path.insert(0, str(Path("scripts/deploy/windows").resolve()))
    import deploy_core

    (tmp_path / "run.py").write_text("# stub\n", encoding="utf-8")
    (tmp_path / "app").mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "EASYOJ_PORT=9999\nCUSTOM_OPERATOR_FLAG=hello_world\n",
        encoding="utf-8",
    )
    deploy_core.generate_env_file(str(tmp_path))
    content = env_file.read_text(encoding="utf-8")
    assert "EASYOJ_PORT=9999" in content
    assert "CUSTOM_OPERATOR_FLAG=hello_world" in content
    assert "SECRET_KEY=" in content


def test_shell_scripts_use_lf_line_endings():
    for rel in (
        "scripts/deploy/linux/setup_toolchain.sh",
        "scripts/deploy/macos/setup_toolchain.sh",
    ):
        raw = Path(rel).read_bytes()
        assert b"\r\n" not in raw, f"{rel} contains CRLF line endings"


def test_shim_c_verdict_precedence_and_fork_guard():
    src = Path("app/judge/easyoj_shim.c").read_text(encoding="utf-8")
    assert "if (pid < 0)" in src
    assert "if (!rp_buf)" in src
    # ST_SYSERR > ST_TLE > ST_MLE > ST_OLE > ST_RE
    idx_se = src.rfind("status = ST_SYSERR;")
    idx_tle = src.rfind("status = ST_TLE;")
    idx_mle = src.rfind("status = ST_MLE;")
    idx_ole = src.rfind("status = ST_OLE;")
    idx_re = src.rfind("status = ST_RE;")
    assert 0 < idx_se < idx_tle < idx_mle < idx_ole < idx_re
