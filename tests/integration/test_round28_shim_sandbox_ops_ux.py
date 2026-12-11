"""Round 28 regression & security tests covering Workstreams A, B, and C."""
from datetime import timedelta
import os
from pathlib import Path
from types import SimpleNamespace

from app import create_app, db, stop_background_schedulers
from app.models import Contest, ContestParticipant, ContestProblem, Problem, User
from app.utils.time_utils import utc_now


def _make_app():
    return create_app(
        "testing",
        config_overrides={
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        },
        start_judge_engine=False,
    )


def test_shim_blocking_child_stdio_live_monitor_and_chmod_self_heal():
    """P0/P2 (WS-A): easyoj_shim.c keeps child stdout/stderr blocking, monitors /proc RSS/procs, and heals /tmp chmod(0)."""
    root = Path(__file__).resolve().parents[2]
    shim_src = (root / "app/judge/easyoj_shim.c").read_text(encoding="utf-8")
    assert "pipe2(out_p, O_CLOEXEC | O_NONBLOCK)" not in shim_src
    assert "pipe2(err_p, O_CLOEXEC | O_NONBLOCK)" not in shim_src
    assert "fcntl(out_p[0], F_SETFL, O_NONBLOCK)" in shim_src
    assert "fcntl(err_p[0], F_SETFL, O_NONBLOCK)" in shim_src
    assert "sample_proc_tree(" in shim_src
    assert "(void)fchmod(*fd_ptr, 01777);" in shim_src


def test_windows_handle_list_safe_allow_root_and_hardening_lock():
    """P0/P1 (WS-A): sandbox.py uses PROC_THREAD_ATTRIBUTE_HANDLE_LIST and rejects C:\\Users\\<username>."""
    from app.judge.sandbox import _is_safe_win_allow_root

    assert not _is_safe_win_allow_root(r"C:\Users\alice")
    assert not _is_safe_win_allow_root(r"C:\Users\alice\AppData")
    assert _is_safe_win_allow_root(r"C:\Users\alice\AppData\Local\Programs\Python\Python312")
    assert _is_safe_win_allow_root(r"C:\msys64\ucrt64")

    root = Path(__file__).resolve().parents[2]
    src = (root / "app/judge/sandbox.py").read_text(encoding="utf-8")
    assert "PROC_THREAD_ATTRIBUTE_HANDLE_LIST" in src
    assert "_SPAWN_HANDLE_LOCK" in src
    assert "inherit_handles=[stdin_read, stdout_write, stderr_write]" in src


def test_linux_bwrap_excluded_compiler_python_bind_and_engine_chunking():
    """P2 (WS-A): sandbox_linux excludes bwrap wrapper, compiler binds python_exe, engine.stop chunks IN <= 400."""
    root = Path(__file__).resolve().parents[2]
    linux_src = (root / "app/judge/sandbox_linux.py").read_text(encoding="utf-8")
    assert "_is_bwrap_helper_pid(" in linux_src

    comp_src = (root / "app/judge/compiler.py").read_text(encoding="utf-8")
    assert "py_compiler_paths = {**(compiler_paths or {}), 'python': python_exe}" in comp_src

    eng_src = (root / "app/judge/engine.py").read_text(encoding="utf-8")
    assert "for idx in range(0, len(sub_ids), 400):" in eng_src


def test_deploy_core_env_mode_0600_and_start_service_lifecycle(tmp_path):
    """P1 (WS-B): deploy_core.generate_env_file writes 0o600 on POSIX; stop_background_schedulers signals events."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "deploy" / "windows"))
    import deploy_core

    (tmp_path / "run.py").write_text("# stub\n", encoding="utf-8")
    (tmp_path / "app").mkdir()
    env_path = deploy_core.generate_env_file(tmp_path)
    assert env_path.is_file()
    if os.name != "nt":
        mode = env_path.stat().st_mode & 0o777
        assert mode == 0o600

    import threading
    ev = threading.Event()
    fake_app = SimpleNamespace(extensions={"easyoj_scheduler_stops": [ev]})
    stop_background_schedulers(fake_app)
    assert ev.is_set()

    root = Path(__file__).resolve().parents[2]
    ss_src = (root / "scripts/start_service.py").read_text(encoding="utf-8")
    assert "def _easyoj_healthy(port: int) -> bool:" in ss_src
    assert "stop_background_schedulers(app)" in ss_src
    launcher_src = (root / "scripts/launcher.py").read_text(encoding="utf-8")
    assert "DETACHED_PROCESS" not in launcher_src


def test_removed_participant_cannot_bypass_password_contest_and_like_escaped():
    """P2 (WS-B): Removed participant loses password-contest detail/ranklist access even with stale session token."""
    app = _make_app()
    with app.app_context():
        db.create_all()
        u = User(username="r28_u", email="r28u@example.com", role="student")
        u.set_password("UserPass123!")
        p = Problem(title="P28", description="D", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([u, p])
        db.session.commit()
        now = utc_now()
        c = Contest(
            title="Secret 100% Contest",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=2),
            is_public=True,
            password="pw123456",
            created_by=u.id,
        )
        db.session.add(c)
        db.session.commit()
        db.session.add(ContestProblem(contest_id=c.id, problem_id=p.id, alias="A", display_order=0))
        db.session.commit()

        client = app.test_client()
        client.post("/login", data={"username": "r28_u", "password": "UserPass123!"})
        client.post(f"/contest/{c.id}/register", data={"password": "pw123456"})
        assert ContestParticipant.query.filter_by(contest_id=c.id, user_id=u.id).count() == 1

        # Simulate admin removing participant while session still holds contest_pw_<id>
        ContestParticipant.query.filter_by(contest_id=c.id, user_id=u.id).delete()
        db.session.commit()

        resp = client.get(f"/contest/{c.id}")
        assert resp.status_code == 200
        assert b"P28" not in resp.data

        # LIKE wildcard escaping: searching literal '%' should match "Secret 100% Contest" and not unrelated titles
        c2 = Contest(
            title="Plain Contest",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            is_public=True,
            created_by=u.id,
        )
        db.session.add(c2)
        db.session.commit()
        search_resp = client.get("/contests?q=%25")
        assert search_resp.status_code == 200
        assert b"Secret 100% Contest" in search_resp.data
        assert b"Plain Contest" not in search_resp.data


def test_workstream_c_round28_frontend_and_template_contracts():
    """P1/P2 (WS-C): BFCache judge status fixes, draft flush on pagehide, scoped aria-live, pagination, and admin.js prompt reset."""
    root = Path(__file__).resolve().parents[2]
    js_status = (root / "app/static/js/admin_judge_status.js").read_text(encoding="utf-8")
    assert "pendingResumePoll = false;" in js_status
    assert "document.visibilityState !== 'hidden'" in js_status

    ws_js = (root / "app/static/js/code_workspace.js").read_text(encoding="utf-8")
    assert "flushDraftSave();" in ws_js
    assert "aria-activedescendant" not in ws_js

    ws_tpl = (root / "app/templates/problems/_workspace.html").read_text(encoding="utf-8")
    assert 'data-result-status role="status" aria-live="polite"' in ws_tpl

    cs_tpl = (root / "app/templates/admin/contest_submissions.html").read_text(encoding="utf-8")
    assert "admin-pagination" in cs_tpl
    assert "web.submission_detail" in cs_tpl

    admin_js = (root / "app/static/js/admin.js").read_text(encoding="utf-8")
    assert "hidden.value = '';" in admin_js
    assert "btn.disabled = true;" in admin_js
