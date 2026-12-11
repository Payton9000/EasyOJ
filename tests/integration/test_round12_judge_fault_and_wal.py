from app.utils.time_utils import utc_now
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import threading

import pytest

from app import create_app, db
from app.judge.engine import JudgeEngine
from app.models.contest import Contest, ContestParticipant, ContestProblem
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.account_service import AccountService
from app.utils.validation import normalize_username, validate_username


def _make_wal_app(tmp_path):
    db_path = tmp_path / "round12_wal.db"
    app = create_app(
        "testing",
        start_judge_engine=False,
        config_overrides={
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "WTF_CSRF_ENABLED": False,
            "LOGIN_DISABLED": False,
            "JUDGE_TASK_TIMEOUT_MS": 1000,
            "JUDGE_QUEUED_TIMEOUT_MS": 2000,
            "JUDGE_TASK_MAX_RETRIES": 2,
            "JUDGE_LOG_DIR": str(tmp_path / "judge_logs"),
        },
    )
    return app


def test_stale_dispatched_and_running_task_reclamation(tmp_path):
    """Stale Dispatched and Running tasks beyond timeout are reclaimed back to Queued."""
    app = _make_wal_app(tmp_path)
    with app.app_context():
        user = User(username="reclaim_u", email="reclaim@example.com", role="user")
        user.set_password("StrongPass123!")
        prob = Problem(title="Reclaim P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([user, prob])
        db.session.commit()

        sub_disp = Submission(user_id=user.id, problem_id=prob.id, language="python", code="print(1)", status="Queued")
        sub_run = Submission(user_id=user.id, problem_id=prob.id, language="python", code="print(2)", status="Judging")
        db.session.add_all([sub_disp, sub_run])
        db.session.commit()

        stale_ts = utc_now() - timedelta(minutes=10)
        t_disp = JudgeTask(
            submission_id=sub_disp.id,
            status="Dispatched",
            created_at=stale_ts,
            last_heartbeat_at=stale_ts,
            retry_count=0,
        )
        t_run = JudgeTask(
            submission_id=sub_run.id,
            status="Running",
            worker_id="dead-worker-1",
            created_at=stale_ts,
            started_at=stale_ts,
            last_heartbeat_at=stale_ts,
            retry_count=0,
        )
        db.session.add_all([t_disp, t_run])
        db.session.commit()

        engine = JudgeEngine(app, config_name="testing")
        engine._cleanup_stale_tasks()

        db.session.expire_all()
        t_disp_after = db.session.get(JudgeTask, t_disp.id)
        t_run_after = db.session.get(JudgeTask, t_run.id)
        sub_run_after = db.session.get(Submission, sub_run.id)

        assert t_disp_after.status == "Queued"
        assert t_disp_after.retry_count == 1
        assert t_run_after.status == "Queued"
        assert t_run_after.retry_count == 1
        assert t_run_after.worker_id is None
        assert sub_run_after.status == "Queued"


def test_poison_pill_retry_cap_terminates_to_failed(tmp_path):
    """A poison-pill task failing repeatedly stops at max_retries and transitions to Failed."""
    app = _make_wal_app(tmp_path)
    with app.app_context():
        user = User(username="poison_u", email="poison@example.com", role="user")
        user.set_password("StrongPass123!")
        prob = Problem(title="Poison P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([user, prob])
        db.session.commit()

        sub = Submission(user_id=user.id, problem_id=prob.id, language="python", code="print(1)", status="Judging")
        db.session.add(sub)
        db.session.commit()

        task = JudgeTask(
            submission_id=sub.id,
            status="Running",
            worker_id="w-poison",
            retry_count=0,
            last_heartbeat_at=utc_now(),
        )
        db.session.add(task)
        db.session.commit()

        engine = JudgeEngine(app, config_name="testing")
        svc = engine.execution_service

        # Attempt 1 -> retry_count becomes 1, status Queued
        assert svc.handle_task_failure(task, sub, "crash 1", retryable=True, expected_status="Running", expected_worker_id="w-poison") is True
        db.session.expire_all()
        task = db.session.get(JudgeTask, task.id)
        sub = db.session.get(Submission, sub.id)
        assert task.status == "Queued" and task.retry_count == 1

        # Attempt 2 -> retry_count becomes 2 (max_retries), status Queued
        task.status = "Running"
        task.worker_id = "w-poison-2"
        db.session.commit()
        assert svc.handle_task_failure(task, sub, "crash 2", retryable=True, expected_status="Running", expected_worker_id="w-poison-2") is True
        db.session.expire_all()
        task = db.session.get(JudgeTask, task.id)
        sub = db.session.get(Submission, sub.id)
        assert task.status == "Queued" and task.retry_count == 2

        # Attempt 3 -> exceeds max_retries, deterministically quarantines to Failed
        task.status = "Running"
        task.worker_id = "w-poison-3"
        db.session.commit()
        assert svc.handle_task_failure(task, sub, "crash 3", retryable=True, expected_status="Running", expected_worker_id="w-poison-3") is False
        db.session.expire_all()
        task = db.session.get(JudgeTask, task.id)
        sub = db.session.get(Submission, sub.id)
        assert task.status == "Failed"
        assert task.retry_count == 2
        assert task.completed_at is not None
        assert sub.status == "Failed"


def test_40_way_concurrent_wal_submit_ranklist_and_rejudge(tmp_path):
    """40-way concurrent submit + ranklist polling + admin rejudge under on-disk SQLite WAL without database lock errors."""
    app = _make_wal_app(tmp_path)
    with app.app_context():
        now = utc_now()
        admin = User(username="wal_admin", email="wal_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        prob = Problem(title="WAL P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, prob])
        db.session.commit()

        contest = Contest(
            title="WAL Stress Contest",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=2),
            is_public=True,
            is_sealed=False,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.commit()
        db.session.add(ContestProblem(contest_id=contest.id, problem_id=prob.id, display_order=0, alias="A"))

        users = []
        for i in range(10):
            u = User(username=f"wal_u{i}", email=f"wal_u{i}@example.com", role="user")
            u.set_password("StrongPass123!")
            db.session.add(u)
            users.append(u)
        db.session.commit()

        for u in users:
            db.session.add(ContestParticipant(contest_id=contest.id, user_id=u.id))
        db.session.commit()

        user_ids = [u.id for u in users]
        prob_id = prob.id
        contest_id = contest.id

    barrier = threading.Barrier(40)
    errors = []

    def _worker(idx):
        barrier.wait()
        try:
            with app.app_context():
                if idx < 20:
                    uid = user_ids[idx % len(user_ids)]
                    sub = Submission(
                        user_id=uid,
                        problem_id=prob_id,
                        contest_id=contest_id,
                        language="python",
                        code=f"print({idx})",
                        status="AC" if idx % 2 == 0 else "WA",
                    )
                    db.session.add(sub)
                    db.session.commit()
                elif idx < 35:
                    c = db.session.get(Contest, contest_id)
                    rl = c.get_ranklist()
                    assert isinstance(rl, list)
                else:
                    # Concurrent admin rejudge-style status reset on latest submissions
                    subs = Submission.query.filter_by(contest_id=contest_id).limit(3).all()
                    for s in subs:
                        s.status = "Queued"
                    db.session.commit()
        except Exception as exc:
            errors.append(f"worker-{idx}: {type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(max_workers=40) as pool:
        futs = [pool.submit(_worker, i) for i in range(40)]
        for f in futs:
            f.result()

    assert not errors, f"SQLite WAL concurrency errors: {errors[:5]}"
    with app.app_context():
        total_subs = Submission.query.filter_by(contest_id=contest_id).count()
        assert total_subs == 20


def test_username_normalization_nfkc_casefold_parity(tmp_path):
    """Canonical normalize_username is idempotent and unifies NFKC/case-folded signup & login."""
    assert normalize_username("  Ａｌｉｃｅ_01  ") == "alice_01"
    assert normalize_username(normalize_username("  Ａｌｉｃｅ_01  ")) == "alice_01"
    assert normalize_username(None) == ""
    assert normalize_username(12345) == ""
    assert validate_username("  Ｂｏｂ-99 ") == "bob-99"

    app = _make_wal_app(tmp_path)
    with app.app_context():
        user = AccountService.register("  Ａｌｉｃｅ_01 ", "ALICE@EXAMPLE.COM", "StrongPass123!")
        assert user.username == "alice_01"
        assert user.email == "alice@example.com"

        # Login with ASCII mixed-case, fullwidth, and padded variants all succeed
        for variant in ("alice_01", "ALICE_01", "  Ａｌｉｃｅ_01\t"):
            authed = AccountService.authenticate(variant, "StrongPass123!")
            assert authed is not None and authed.id == user.id

        # Duplicate registration with NFKC/case variant is rejected
        with pytest.raises(ValueError):
            AccountService.register("ALICE_01", "other@example.com", "StrongPass123!")


def test_frontend_js_and_template_hardening_invariants():
    """Verify code_workspace.js timeout/truncation/pagehide and submissions/detail.html bounded polling."""
    root = Path(__file__).resolve().parents[2]
    ws_js = (root / "app" / "static" / "js" / "code_workspace.js").read_text(encoding="utf-8")
    assert "AbortController" in ws_js
    assert "RUN_TIMEOUT_MS" in ws_js
    assert "MAX_RENDER_CHARS" in ws_js
    assert "truncateText(" in ws_js
    assert "pagehide" in ws_js

    sub_tpl = (root / "app" / "templates" / "submissions" / "detail.html").read_text(encoding="utf-8")
    assert "submission_detail.js" in sub_tpl
    assert "data-submission-poll-url" in sub_tpl
    assert "<noscript><meta http-equiv=\"refresh\" content=\"3\"></noscript>" in sub_tpl

    sub_js = (root / "app" / "static" / "js" / "submission_detail.js").read_text(encoding="utf-8")
    assert "TERMINAL_STATUSES" in sub_js
    assert "MAX_POLLS" in sub_js
    assert "MAX_CONSECUTIVE_ERRORS" in sub_js
    assert "AbortController" in sub_js
    assert "pagehide" in sub_js

    contest_tpl = (root / "app" / "templates" / "admin" / "contest_form.html").read_text(encoding="utf-8")
    assert 'readonly aria-readonly="true"' in contest_tpl
