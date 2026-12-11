"""Round 37 regression tests: SQLite deadlock/tx hygiene, OOM/quota/pipe hardening, and admin/ops guards."""

from __future__ import annotations

import os
import struct
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app import create_app, db
from app.models.contest import Contest, ContestParticipant, ContestProblem
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.file_utils import begin_sqlite_immediate, cleanup_dir, get_submission_dir, session_in_transaction
from app.utils.rate_limit import LoginRateLimiter
from app.utils.time_utils import utc_now


def _make_app(tmp_path, name="r37.db"):
    return create_app(
        "testing",
        start_judge_engine=False,
        config_overrides={
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / name}",
            "WTF_CSRF_ENABLED": False,
        },
    )


def test_r37_submit_judge_task_reuses_active_app_context_no_sqlite_deadlock(tmp_path):
    """P0: enqueue_submission and rejudge_submission_atomic reuse active tx under BEGIN IMMEDIATE."""
    from app.judge.engine import JudgeEngine
    from app.services.submission_service import enqueue_submission, rejudge_submission_atomic

    app = _make_app(tmp_path, "r37_deadlock.db")
    engine = JudgeEngine(app, config_name="testing")
    app.judge_engine = engine
    with app.app_context():
        u = User(username="r37_u1", email="r37_u1@example.com", role="user")
        u.set_password("StrongPass123!")
        p = Problem(title="R37 P1", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([u, p])
        db.session.commit()

        sub = Submission(user_id=u.id, problem_id=p.id, language="python", code="print(1)", status="Pending")
        db.session.add(sub)
        db.session.commit()

        # Enqueue inside active app_context must not deadlock or leave open transaction
        assert enqueue_submission(sub) is True
        assert not session_in_transaction(db.session)
        task = JudgeTask.query.filter_by(submission_id=sub.id).first()
        assert task is not None and task.status == "Queued"

        # Complete task then rejudge atomically under BEGIN IMMEDIATE
        task.status = "Completed"
        sub.status = "AC"
        db.session.commit()

        ok, reason = rejudge_submission_atomic(sub.id)
        assert (ok, reason) == (True, "ok")
        assert not session_in_transaction(db.session)

        # begin_sqlite_immediate must re-raise OperationalError instead of swallowing it
        class _FakeBind:
            class dialect:
                name = "sqlite"

        class _BoomSession:
            def get_bind(self):
                return _FakeBind()

            def in_transaction(self):
                return False

            def execute(self, _stmt):
                raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))

        with pytest.raises(OperationalError):
            begin_sqlite_immediate(_BoomSession())


def test_r37_cleanup_dir_python312_os_open_and_containment(tmp_path, monkeypatch):
    """cleanup_dir safely handles os.open callback, dangling symlinks, and containment."""
    temp_root = tmp_path / "data_temp"
    temp_root.mkdir()
    monkeypatch.setattr("app.utils.file_utils._judge_temp_dir", lambda: str(temp_root))

    work = temp_root / "ws_r37"
    work.mkdir()
    sub = work / "nested"
    sub.mkdir()
    (sub / "a.txt").write_text("hi", encoding="utf-8")
    # Dangling symlink inside workspace
    dangling = work / "dangling_link"
    os.symlink(str(tmp_path / "nonexistent_target"), str(dangling))

    cleanup_dir(str(work))
    assert not os.path.lexists(str(work))

    # Outside path must never be deleted
    outside = tmp_path / "outside_keep"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    cleanup_dir(str(outside))
    assert (outside / "keep.txt").exists()


def test_r37_idempotency_duplicate_pending_enqueues_and_no_empty_dir_leak(tmp_path, monkeypatch):
    """create_and_enqueue_submission defaults ensure_dir_flag=False and re-enqueues orphan Pending duplicate."""
    from app.judge.engine import JudgeEngine
    from app.services.submission_service import create_and_enqueue_submission

    sub_root = tmp_path / "submissions_iso"
    monkeypatch.setattr("app.services.submission_service.get_submission_dir", lambda sid: str(sub_root / str(sid)))
    app = _make_app(tmp_path, "r37_idem.db")
    app.judge_engine = JudgeEngine(app, config_name="testing")
    with app.app_context():
        u = User(username="r37_u2", email="r37_u2@example.com", role="user")
        u.set_password("StrongPass123!")
        p = Problem(title="R37 P2", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([u, p])
        db.session.commit()

        sub, is_dup, enqueued = create_and_enqueue_submission(
            u.id, p.id, "python", "print(42)", client_token="tok-r37:abc"
        )
        assert is_dup is False and enqueued is True
        # No dead empty submission directory should be created by default
        assert not (sub_root / str(sub.id)).exists()

        # Simulate orphan Pending submission without JudgeTask
        orphan = Submission(
            user_id=u.id,
            problem_id=p.id,
            language="python",
            code="print(99)",
            status="Pending",
            client_token="tok-r37-orphan:xyz",
        )
        db.session.add(orphan)
        db.session.commit()

        dup_sub, dup_flag, dup_enqueued = create_and_enqueue_submission(
            u.id, p.id, "python", "print(99)", client_token="tok-r37-orphan:xyz"
        )
        assert dup_sub.id == orphan.id
        assert dup_flag is True
        assert dup_enqueued is True
        assert JudgeTask.query.filter_by(submission_id=orphan.id).first() is not None


def test_r37_practice_service_singleton_under_concurrency(tmp_path):
    """Concurrent _practice_service() cold-start calls share a single PracticeRunService."""
    from app.api.endpoints import _practice_service

    app = _make_app(tmp_path, "r37_prac.db")
    instances = []
    barrier = threading.Barrier(6)

    def _worker():
        with app.app_context():
            barrier.wait()
            instances.append(_practice_service())

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(instances) == 6
    assert len({id(inst) for inst in instances}) == 1


def test_r37_login_rate_limiter_dual_ordered_dict_o1_eviction():
    """LoginRateLimiter separates _unlocked and _locked and evicts unlocked in O(1)."""
    limiter = LoginRateLimiter(max_failures=2, window_seconds=300, lockout_seconds=300, max_entries=3)
    now = utc_now()
    # Lock u1
    limiter.record_failure("u1", now=now)
    limiter.record_failure("u1", now=now)
    assert "u1" in limiter._locked and "u1" not in limiter._unlocked
    # Add two unlocked failures
    limiter.record_failure("u2", now=now)
    limiter.record_failure("u3", now=now)
    assert len(limiter._unlocked) == 2
    # Adding u4 evicts oldest unlocked (u2) without touching locked u1
    limiter.record_failure("u4", now=now)
    assert "u1" in limiter._locked
    assert "u2" not in limiter._unlocked
    assert "u4" in limiter._unlocked
    assert limiter.allow("u1", now=now) is False


def test_r37_linux_sandbox_as_headroom_and_oom_classification(monkeypatch, tmp_path):
    """_build_command gives RLIMIT_AS headroom; BatchSandboxSession classifies C++/Python OOM as MLE."""
    from app.judge.sandbox_linux import BatchSandboxSession, _build_command

    monkeypatch.setattr("app.judge.sandbox_linux._bwrap_binary", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr("app.judge.sandbox_linux._prlimit_binary", lambda: "/usr/bin/prlimit")

    cmd = _build_command(["./main"], str(tmp_path), {}, "cpp", 1000, 128, max_processes=8)
    expected_as = max(128 * 2, 128 + 256) * 1024 * 1024
    assert f"--as={expected_as}:{expected_as}" in cmd

    # Unpack synthetic shim responses for C++ std::bad_alloc and Python MemoryError
    sess = object.__new__(BatchSandboxSession)
    sess._struct = struct
    sess._kill_and_reap = lambda: None

    for lang, stderr_msg in (
        ("cpp", b"terminate called after throwing an instance of 'std::bad_alloc'\n"),
        ("python", b"Traceback:\nMemoryError\n"),
    ):
        sess.language = lang
        hdr = struct.pack("<IBiIIII", 1, 4, 1, 10, 1024, 0, len(stderr_msg))
        res = sess._unpack_case_resp(hdr + stderr_msg)
        assert res["status"] == "MLE"


def test_r37_workspace_usage_permission_error_fails_closed_and_counts_dirs_symlinks(tmp_path):
    """workspace_usage counts dirs/symlinks toward max_files and fails closed on PermissionError."""
    from app.judge.sandbox_common import workspace_usage

    ws = tmp_path / "ws_quota"
    ws.mkdir()
    for i in range(4):
        (ws / f"dir_{i}").mkdir()
    os.symlink("dir_0", ws / "sym_0")

    _, count, exceeded = workspace_usage(str(ws), max_bytes=1024 * 1024, max_files=3)
    assert exceeded is True
    assert count >= 4

    if os.name != "nt" and os.geteuid() != 0:
        locked = ws / "locked_dir"
        locked.mkdir()
        locked.chmod(0o000)
        try:
            _, _, perm_exceeded = workspace_usage(str(ws), max_bytes=1024 * 1024, max_files=100)
            assert perm_exceeded is True
        finally:
            locked.chmod(0o700)


def test_r37_admin_self_reset_guard_orphan_contest_protection_and_private_preview(tmp_path):
    """Admin cannot self-reset password, cannot orphan contest submissions, can search problems and preview private contest submissions."""
    app = _make_app(tmp_path, "r37_admin.db")
    with app.app_context():
        admin = User(username="r37_admin", email="r37_admin@example.com", role="admin")
        admin.set_password("AdminPass123!")
        student = User(username="r37_stu", email="r37_stu@example.com", role="user")
        student.set_password("StudentPass123!")
        p1 = Problem(title="Alpha Search Target", description="d", is_public=True, time_limit=1000, memory_limit=128)
        p2 = Problem(title="Beta Other Problem", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, student, p1, p2])
        db.session.flush()

        now = utc_now()
        contest = Contest(
            title="Private R37",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=False,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.flush()

        db.session.add(ContestProblem(contest_id=contest.id, problem_id=p1.id, display_order=1, alias="A"))
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=student.id))
        db.session.add(
            Submission(
                user_id=student.id,
                problem_id=p1.id,
                contest_id=contest.id,
                language="python",
                code="print(1)",
                status="AC",
            )
        )
        db.session.commit()
        admin_id, stu_id, cid, p1_id = admin.id, student.id, contest.id, p1.id

    client = app.test_client()
    client.post("/login", data={"username": "r37_admin", "password": "AdminPass123!"}, follow_redirects=True)

    # Self-reset password blocked + button hidden on users/user_detail
    resp = client.post(f"/admin/user/{admin_id}/reset_password", follow_redirects=True)
    assert resp.status_code == 200
    assert f"/admin/user/{admin_id}/reset_password" not in client.get("/admin/users").get_data(as_text=True)
    assert f"/admin/user/{admin_id}/reset_password" not in client.get(f"/admin/user/{admin_id}/detail").get_data(as_text=True)

    # Orphan contest problem & participant removal blocked when submissions exist
    client.post(f"/admin/contest/{cid}/problem/{p1_id}/remove", follow_redirects=True)
    client.post(f"/admin/contest/{cid}/participant/{stu_id}/remove", follow_redirects=True)
    with app.app_context():
        assert ContestProblem.query.filter_by(contest_id=cid, problem_id=p1_id).first() is not None
        assert ContestParticipant.query.filter_by(contest_id=cid, user_id=stu_id).first() is not None

    # Contest problem picker search filters by q
    html = client.get(f"/admin/contest/{cid}/problems?q=Beta").get_data(as_text=True)
    assert "Beta Other Problem" in html

    # Admin can preview private contest /contest/<id>/submissions
    priv_resp = client.get(f"/contest/{cid}/submissions")
    assert priv_resp.status_code == 200


def test_r37_launcher_browser_url_and_deploy_gui_thread_safe_queue(monkeypatch):
    """Launcher derives browser URL from EASYOJ_HOST and deploy_gui routes worker/tray calls through queue."""
    import scripts.launcher as launcher

    monkeypatch.setattr(launcher, "_configured_host", lambda: "192.168.1.50")
    assert launcher._browser_url(5000) == "http://192.168.1.50:5000"
    monkeypatch.setattr(launcher, "_configured_host", lambda: "0.0.0.0")
    assert launcher._browser_url(5000) == "http://localhost:5000"

    gui_src = Path("scripts/deploy/windows/deploy_gui.py").read_text(encoding="utf-8")
    assert "schedule_ui(restore_window)" in gui_src
    assert "schedule_ui(quit_assistant)" in gui_src
    assert "schedule_ui(refresh_autostart_label)" in gui_src
    assert "_is_server_alive()" in gui_src
