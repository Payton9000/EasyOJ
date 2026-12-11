"""Round 26 regression & security tests covering Workstreams A, B, and C."""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest

from app import create_app, db
from app.config import Config
from app.judge.comparator import Comparator
from app.judge.engine_lease import EngineLease
from app.judge.host_guard import HostCapacityGuard, HostSnapshot
from app.judge.languages import DEFAULT_LANGUAGE_SPECS, _CPP_SAFETY_FLAGS
from app.judge.sandbox_linux import _build_command
from app.models import Contest, ContestParticipant, JudgeTask, Problem, Submission, User
from app.services.account_service import MAX_PASSWORD_LENGTH, AccountService
from app.services.submission_service import rejudge_submission_atomic
from app.utils.startup_maintenance import run_sqlite_migrations
from app.utils.time_utils import utc_now
from scripts.start_service import _configured_port


def _make_test_app(overrides=None):
    cfg = {
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "TESTING": True,
    }
    if overrides:
        cfg.update(overrides)
    return create_app("testing", start_judge_engine=False, config_overrides=cfg)


def test_config_supported_languages_inherits_safety_flags():
    """P0-1: Config.SUPPORTED_LANGUAGES must be derived from DEFAULT_LANGUAGE_SPECS."""
    for flag in _CPP_SAFETY_FLAGS:
        assert flag in Config.SUPPORTED_LANGUAGES["cpp"]["compile_args"]
    javac_cmd = Config.SUPPORTED_LANGUAGES["java"]["compile_args"]
    assert "-J-Xmx256m" in javac_cmd
    assert "-encoding" in javac_cmd
    assert Config.SUPPORTED_LANGUAGES["cpp"]["file_ext"] == ".cpp"
    assert Config.SUPPORTED_LANGUAGES["java"]["file_ext"] == ".java"
    assert Config.SUPPORTED_LANGUAGES["python"]["file_ext"] == ".py"
    assert Config.SUPPORTED_LANGUAGES is not DEFAULT_LANGUAGE_SPECS


def test_linux_bwrap_compile_mode_omits_nproc(monkeypatch, tmp_path):
    """P0-3: compile_mode=True must omit --nproc to avoid host-UID RLIMIT_NPROC false CE."""
    monkeypatch.setattr("app.judge.sandbox_linux._bwrap_binary", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr("app.judge.sandbox_linux._prlimit_binary", lambda: "/usr/bin/prlimit")
    cmd = _build_command(
        cmd=["g++", "main.cpp", "-o", "main.exe"],
        work_dir=str(tmp_path),
        compiler_paths={},
        language="cpp",
        time_limit_ms=5000,
        memory_limit_mb=512,
        max_processes=32,
        compile_mode=True,
    )
    assert not any(a.startswith("--nproc=") for a in cmd)
    run_cmd = _build_command(
        cmd=["./main.exe"],
        work_dir=str(tmp_path),
        compiler_paths={},
        language="cpp",
        time_limit_ms=1000,
        memory_limit_mb=256,
        max_processes=32,
        compile_mode=False,
    )
    assert any(a.startswith("--nproc=") for a in run_cmd)


def test_engine_lease_rejects_symlink_and_fails_closed(tmp_path, monkeypatch):
    """P0-2: EngineLease rejects symlinks via O_NOFOLLOW and fails closed without lock APIs."""
    target = tmp_path / "target.txt"
    target.write_text("victim", encoding="utf-8")
    db_file = tmp_path / "app.db"
    db_file.write_bytes(b"")
    link = tmp_path / "app.db.engine.lock"
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    lease = EngineLease(f"sqlite:///{db_file.as_posix()}", str(tmp_path))
    assert lease.acquire() is False
    assert target.read_text(encoding="utf-8") == "victim"

    db_file2 = tmp_path / "app2.db"
    db_file2.write_bytes(b"")
    monkeypatch.setattr("app.judge.engine_lease.fcntl", None)
    monkeypatch.setattr("app.judge.engine_lease.msvcrt", None)
    assert EngineLease(f"sqlite:///{db_file2.as_posix()}", str(tmp_path)).acquire() is False


def test_host_capacity_guard_atomic_try_reserve(monkeypatch):
    """P1-3: try_reserve atomically validates CPU, avail_mem, and 2D budgets."""
    guard = HostCapacityGuard(
        max_cpu_percent=80.0,
        min_available_memory_mb=512,
        reserved_memory_budget_mb=1024,
        reserved_process_budget=64,
    )
    monkeypatch.setattr(
        guard,
        "snapshot",
        lambda: HostSnapshot(cpu_percent=10.0, available_memory_mb=2048),
    )
    tok1, reason1 = guard.try_reserve(memory_mb=600, processes=32)
    assert tok1 is not None and reason1 == ""
    # Second request exceeds memory budget (600 + 500 > 1024)
    tok2, reason2 = guard.try_reserve(memory_mb=500, processes=16)
    assert tok2 is None and reason2 != ""
    # High CPU snapshot rejects reservation even when budgets have room
    monkeypatch.setattr(
        guard,
        "snapshot",
        lambda: HostSnapshot(cpu_percent=95.0, available_memory_mb=2048),
    )
    tok3, reason3 = guard.try_reserve(memory_mb=100, processes=4)
    assert tok3 is None and "CPU" in reason3
    guard.release(tok1)


def test_comparator_trailing_whitespace_fast_path():
    """P2-4: Trailing whitespace/newline-only difference passes via fast path."""
    comp = Comparator()
    assert comp.compare("1 2 3   \r\n\n", "1 2 3\n") is True
    assert comp.compare("1 2 3\n4 5  \n", "1 2 3\n4 5") is True
    assert comp.compare("1 2\n3", "1 2\n4") is False


def test_migration_lock_rejects_symlink(tmp_path):
    """P0-1 (WS-B): run_sqlite_migrations refuses to follow a symlinked lock file."""
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-truncate", encoding="utf-8")
    db_file = tmp_path / "app.db"
    db_file.write_bytes(b"")
    lock_link = tmp_path / "app.db.migrate.lock"
    try:
        os.symlink(str(victim), str(lock_link))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    with pytest.raises((RuntimeError, OSError)):
        run_sqlite_migrations(str(db_file), [(1, lambda conn: None)])
    assert victim.read_text(encoding="utf-8") == "do-not-truncate"


def test_rejudge_preserves_logs_on_enqueue_failure(tmp_path, monkeypatch):
    """P0-3 (WS-B): Rejudge stages logs and restores them if enqueue fails."""
    app = _make_test_app()
    app.config["JUDGE_LOG_DIR"] = str(tmp_path)
    with app.app_context():
        db.create_all()
        user = User(username="rj_user", email="rj@example.com")
        user.set_password("StrongPass123!")
        prob = Problem(title="P1", description="D", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([user, prob])
        db.session.commit()
        sub = Submission(
            user_id=user.id,
            problem_id=prob.id,
            language="python",
            code="print(1)",
            status="AC",
        )
        db.session.add(sub)
        db.session.commit()

        log_file = tmp_path / f"sub_{sub.id}_run.log"
        log_file.write_text("historical judge log", encoding="utf-8")

        class _FailingEngine:
            def submit_judge_task(self, _sub_id):
                raise RuntimeError("simulated enqueue failure")

        app.judge_engine = _FailingEngine()
        ok, reason = rejudge_submission_atomic(sub.id)
        assert ok is False and reason == "engine_unavailable"

        assert log_file.exists()
        assert log_file.read_text(encoding="utf-8") == "historical judge log"
        assert not (tmp_path / f"sub_{sub.id}_run.log.rejudge-bak").exists()


def test_api_ranking_excludes_pending_password_and_disqualified():
    """P1-4 (WS-B): api_ranking excludes Pending, password-protected, and DQ contest submissions."""
    app = _make_test_app()
    with app.app_context():
        db.create_all()
        u_ok = User(username="rank_ok", email="ok@example.com")
        u_ok.set_password("StrongPass123!")
        u_dq = User(username="rank_dq", email="dq@example.com")
        u_dq.set_password("StrongPass123!")
        u_pw = User(username="rank_pw", email="pw@example.com")
        u_pw.set_password("StrongPass123!")
        u_pend = User(username="rank_pend", email="pend@example.com")
        u_pend.set_password("StrongPass123!")
        p1 = Problem(title="Prob1", description="D", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([u_ok, u_dq, u_pw, u_pend, p1])
        db.session.commit()

        now = utc_now()
        c_open = Contest(
            title="Open",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            is_public=True,
            created_by=u_ok.id,
        )
        c_pw = Contest(
            title="Locked",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            is_public=True,
            password="secret",
            created_by=u_ok.id,
        )
        c_pend = Contest(
            title="Future",
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=True,
            created_by=u_ok.id,
        )
        db.session.add_all([c_open, c_pw, c_pend])
        db.session.commit()

        db.session.add(ContestParticipant(contest_id=c_open.id, user_id=u_ok.id, is_disqualified=False))
        db.session.add(ContestParticipant(contest_id=c_open.id, user_id=u_dq.id, is_disqualified=True))
        db.session.add_all([
            Submission(user_id=u_ok.id, problem_id=p1.id, contest_id=c_open.id, language="python", code="1", status="AC"),
            Submission(user_id=u_dq.id, problem_id=p1.id, contest_id=c_open.id, language="python", code="1", status="AC"),
            Submission(user_id=u_pw.id, problem_id=p1.id, contest_id=c_pw.id, language="python", code="1", status="AC"),
            Submission(user_id=u_pend.id, problem_id=p1.id, contest_id=c_pend.id, language="python", code="1", status="AC"),
        ])
        db.session.commit()

        client = app.test_client()
        resp = client.get("/api/ranking")
        assert resp.status_code == 200
        payload = resp.get_json()["data"]
        rows = {item["username"]: item["ac_count"] for item in payload}
        assert rows.get("rank_ok") == 1
        assert rows.get("rank_dq", 0) == 0
        assert rows.get("rank_pw", 0) == 0
        assert rows.get("rank_pend", 0) == 0


def test_atomic_lockout_expiry_reset_and_oversized_password():
    """P1-5 (WS-B): Expired lockout resets atomically to 1; oversized password still increments failures."""
    app = _make_test_app()
    with app.app_context():
        db.create_all()
        user = User(username="lock_u", email="lock@example.com")
        user.set_password("StrongPass123!")
        user.failed_login_count = 5
        user.locked_until = utc_now() - timedelta(minutes=1)
        db.session.add(user)
        db.session.commit()

        u1 = AccountService.authenticate("lock_u", "wrong-pass")
        assert u1 is None
        db.session.expire_all()
        refreshed = db.session.get(User, user.id)
        assert refreshed.failed_login_count == 1
        assert refreshed.locked_until is None

        # Oversized password must still increment failed_login_count without hashing
        u2 = AccountService.authenticate("lock_u", "A" * (MAX_PASSWORD_LENGTH + 50))
        assert u2 is None
        db.session.expire_all()
        refreshed = db.session.get(User, user.id)
        assert refreshed.failed_login_count == 2


def test_delete_problem_blocks_when_active_judge_task_exists():
    """P1-7 (WS-B): Admin cannot delete a problem while Queued/Dispatched/Running JudgeTasks exist."""
    app = _make_test_app()
    with app.app_context():
        db.create_all()
        admin = User(username="adm_del", email="adm_del@example.com", role="admin")
        admin.set_password("AdminPass123!")
        prob = Problem(title="ActiveProb", description="D", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([admin, prob])
        db.session.commit()
        sub = Submission(user_id=admin.id, problem_id=prob.id, language="python", code="1", status="Pending")
        db.session.add(sub)
        db.session.commit()
        task = JudgeTask(submission_id=sub.id, status="Running", worker_id="w1")
        db.session.add(task)
        db.session.commit()

        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(admin.id)
            sess["_fresh"] = True
        resp = client.post(f"/admin/problem/{prob.id}/delete", follow_redirects=False)
        assert resp.status_code in (302, 303)
        assert db.session.get(Problem, prob.id) is not None


def test_start_service_configured_port_strips_quotes(monkeypatch):
    """P2-12: _configured_port handles quoted EASYOJ_PORT values."""
    monkeypatch.setenv("EASYOJ_PORT", '"8080"')
    assert _configured_port() == 8080
    monkeypatch.setenv("EASYOJ_PORT", "'9090'")
    assert _configured_port() == 9090


def test_workstream_c_frontend_and_template_contracts():
    """WS-C: Verify BFCache abort isolation, unauth pageshow guard, and config-driven limits."""
    root = Path(__file__).resolve().parents[2]
    sub_js = (root / "app/static/js/submission_detail.js").read_text(encoding="utf-8")
    assert "var timedOut = false;" in sub_js
    assert "activeController !== controller && !timedOut" in sub_js

    admin_js = (root / "app/static/js/admin_judge_status.js").read_text(encoding="utf-8")
    assert "pendingResumePoll" in admin_js
    assert "data-label-poll-stopped" in admin_js

    ws_js = (root / "app/static/js/code_workspace.js").read_text(encoding="utf-8")
    assert "event.defaultPrevented" in ws_js
    assert "firstRemoved" in ws_js
    assert "runController !== controller && !timedOut" in ws_js

    site_js = (root / "app/static/js/site.js").read_text(encoding="utf-8")
    assert '[data-authenticated="false"]' in site_js

    prob_tpl = (root / "app/templates/admin/problem_form.html").read_text(encoding="utf-8")
    assert "config['MAX_TIME_LIMIT_MS']" in prob_tpl
    assert "config['MAX_MEMORY_LIMIT_MB']" in prob_tpl
    assert 'max="30000"' not in prob_tpl
    assert 'max="1024"' not in prob_tpl

    judge_tpl = (root / "app/templates/admin/judge_status.html").read_text(encoding="utf-8")
    assert "data-label-poll-stopped=" in judge_tpl
