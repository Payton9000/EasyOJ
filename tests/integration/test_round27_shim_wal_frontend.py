"""Round 27 regression & security tests covering Workstreams A, B, and C."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app import create_app, db
from app.judge.sandbox_linux import _build_command
from app.models import Contest, ContestProblem, Problem, User
from app.utils.time_utils import utc_now
from datetime import timedelta


def _make_app(overrides=None):
    cfg = {
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "TESTING": True,
    }
    if overrides:
        cfg.update(overrides)
    return create_app("testing", start_judge_engine=False, config_overrides=cfg)


def test_shim_source_enables_subreaper_kill_all_and_memfd_seal():
    """P0 (WS-A): easyoj_shim.c uses PR_SET_CHILD_SUBREAPER, unconditional kill(-1, SIGKILL), and F_ADD_SEALS."""
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/judge/easyoj_shim.c").read_text(encoding="utf-8")
    assert "PR_SET_CHILD_SUBREAPER" in src
    assert "kill(-1, SIGKILL);" in src
    assert "if (getpid() == 1)" not in src
    assert "MFD_ALLOW_SEALING" in src
    assert "F_SEAL_WRITE" in src


def test_windows_traverse_ace_disables_inheritance_and_no_dead_basicinfo():
    """P0/P2 (WS-A): _ensure_traverse_paths sets inherit=False and _job_usage removes dead BasicInfo lookup."""
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/judge/sandbox.py").read_text(encoding="utf-8")
    assert "ntsecuritycon.FILE_TRAVERSE, inherit=False" in src
    assert "extended.get('BasicInfo')" not in src


def test_linux_bwrap_bounds_dev_shm_and_tmp(monkeypatch, tmp_path):
    """P1 (WS-A): /dev/shm is capped at <= 8 MiB and /tmp is capped by max_file_bytes."""
    monkeypatch.setattr("app.judge.sandbox_linux._bwrap_binary", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr("app.judge.sandbox_linux._prlimit_binary", lambda: "/usr/bin/prlimit")
    cmd = _build_command(
        cmd=["./main.exe"],
        work_dir=str(tmp_path),
        compiler_paths={},
        language="cpp",
        time_limit_ms=1000,
        memory_limit_mb=256,
        max_file_bytes=32 * 1024 * 1024,
        max_processes=8,
        compile_mode=False,
    )
    shm_idx = cmd.index("/dev/shm")
    tmp_idx = cmd.index("/tmp")
    shm_size = int(cmd[shm_idx - 2])
    tmp_size = int(cmd[tmp_idx - 2])
    assert shm_size == 8 * 1024 * 1024
    assert tmp_size == 32 * 1024 * 1024


def test_engine_and_executor_hardening_contracts():
    """P1/P2 (WS-A): engine uses try_reserve + rollback in write_judge_log + conditional reset; executor kills survivors."""
    root = Path(__file__).resolve().parents[2]
    eng = (root / "app/judge/engine.py").read_text(encoding="utf-8")
    assert "getattr(self.host_guard, 'try_reserve', None)" in eng
    assert "skip_heartbeat=True" in eng
    assert "JudgeTask.status.notin_(('Queued', 'Running', 'Dispatched'))" in eng
    exe = (root / "app/judge/executor.py").read_text(encoding="utf-8")
    assert "if process.poll() is None:" in exe


def test_contest_problems_display_order_increments_from_zero():
    """P1 (WS-B): Adding multiple problems to a contest yields display_order 0, 1, 2 (no 0-or--1 bug)."""
    app = _make_app()
    with app.app_context():
        db.create_all()
        admin = User(username="r27_adm", email="r27@example.com", role="admin")
        admin.set_password("AdminPass123!")
        p1 = Problem(title="P1", description="D", is_public=True, time_limit=1000, memory_limit=256)
        p2 = Problem(title="P2", description="D", is_public=True, time_limit=1000, memory_limit=256)
        p3 = Problem(title="P3", description="D", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([admin, p1, p2, p3])
        db.session.commit()
        now = utc_now()
        c = Contest(
            title="R27 Order Contest",
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=True,
            created_by=admin.id,
        )
        db.session.add(c)
        db.session.commit()

        client = app.test_client()
        login_resp = client.post(
            "/login",
            data={"username": "r27_adm", "password": "AdminPass123!"},
            follow_redirects=False,
        )
        assert login_resp.status_code in (302, 303)

        for prob, alias in [(p1, "A"), (p2, "B"), (p3, "C")]:
            resp = client.post(
                f"/admin/contest/{c.id}/problems",
                data={"problem_id": str(prob.id), "alias": alias},
                follow_redirects=False,
            )
            assert resp.status_code in (302, 303)
            assert f"/admin/contest/{c.id}/problems" in resp.headers.get("Location", "")

        rows = (
            ContestProblem.query.filter_by(contest_id=c.id)
            .order_by(ContestProblem.display_order.asc())
            .all()
        )
        assert [r.display_order for r in rows] == [0, 1, 2]


def test_dotenv_no_interpolation_and_quoted_site_name(tmp_path, monkeypatch):
    """P1 (WS-B): load_dotenv uses interpolate=False and setup_wizard single-quotes EASYOJ_SITE_NAME."""
    import sys
    root = Path(__file__).resolve().parents[2]
    cfg_src = (root / "app/config.py").read_text(encoding="utf-8")
    assert "interpolate=False" in cfg_src

    from scripts import setup_wizard
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET_KEY=super_secret_val\nEASYOJ_PORT=5000\n", encoding="utf-8")

    monkeypatch.setattr(setup_wizard, "PROJECT_ROOT", tmp_path)
    monkeypatch.setitem(
        sys.modules,
        "deploy_core",
        SimpleNamespace(
            ensure_project_layout=lambda _p: None,
            generate_env_file=lambda _p: env_file,
        ),
    )
    choices = SimpleNamespace(port=5050, site_name="MyOJ #1 ${SECRET_KEY}")
    setup_wizard.apply_choices(choices)
    content = env_file.read_text(encoding="utf-8")
    assert "EASYOJ_SITE_NAME='MyOJ #1 ${SECRET_KEY}'" in content


def test_cross_drive_log_dir_safety_and_launcher_child_cleanup():
    """P1 (WS-B): _start_background_schedulers catches ValueError on commonpath and launcher kills child tree."""
    root = Path(__file__).resolve().parents[2]
    init_src = (root / "app/__init__.py").read_text(encoding="utf-8")
    assert "except ValueError:" in init_src
    launcher_src = (root / "scripts/launcher.py").read_text(encoding="utf-8")
    assert "process.children(recursive=True)" in launcher_src


def test_workstream_c_round27_frontend_and_template_contracts():
    """P1/P2 (WS-C): BFCache pendingResumePoll, busy guard, empty-code reject, and contest_form no sticky start_now."""
    root = Path(__file__).resolve().parents[2]
    sub_js = (root / "app/static/js/submission_detail.js").read_text(encoding="utf-8")
    assert "var pendingResumePoll = false;" in sub_js
    assert "pendingResumePoll = true;" in sub_js

    ws_js = (root / "app/static/js/code_workspace.js").read_text(encoding="utf-8")
    assert "if (!controller || runController === controller)" in ws_js
    assert "typeof form.requestSubmit === 'function'" in ws_js
    assert "!currentCode || !currentCode.trim()" in ws_js

    contest_tpl = (root / "app/templates/admin/contest_form.html").read_text(encoding="utf-8")
    assert '<input type="hidden" name="start_now" value="1">' not in contest_tpl

    user_tpl = (root / "app/templates/admin/user_detail.html").read_text(encoding="utf-8")
    assert "t('contests.start')" in user_tpl

    prob_tpl = (root / "app/templates/admin/problems.html").read_text(encoding="utf-8")
    assert 'class="btn btn-secondary btn-small">{{ t(\'admin.public\')' in prob_tpl
