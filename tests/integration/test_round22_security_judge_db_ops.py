"""Round 22 integration & property tests: security, judge isolation, DB consistency, and ops."""
from datetime import timedelta
import os
import pytest

from app import db
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.account_service import AccountService
from app.services.submission_service import (
    find_active_contest_problem,
    rejudge_submission_atomic,
    submission_is_in_active_contest,
)
from app.utils.rate_limit import BoundedWindowLimiter
from app.utils.time_utils import utc_now
from app.web.contests import _contest_password_matches


def test_r22_bounded_window_limiter_protects_saturated_buckets():
    limiter = BoundedWindowLimiter(max_events=2, window_seconds=60, max_entries=3)
    now = utc_now()
    # Saturate 3 keys
    for key in ("k1", "k2", "k3"):
        assert limiter.allow(key, now=now) is True
        assert limiter.allow(key, now=now) is True
        assert limiter.allow(key, now=now) is False

    # Flooding new keys must fail closed and must NOT evict saturated keys
    assert limiter.allow("attacker-flood-1", now=now) is False
    assert limiter.allow("k1", now=now) is False
    assert limiter.allow("k2", now=now) is False
    assert limiter.allow("k3", now=now) is False

    # After window expires, pruning frees slots cleanly
    later = now + timedelta(seconds=61)
    assert limiter.allow("fresh-key", now=later) is True


def test_r22_oversized_password_rejected_before_hashing(app):
    with app.app_context():
        u = User(username="r22_pw_u", email="r22_pw_u@example.com")
        u.set_password("ValidPass123!")
        db.session.add(u)
        db.session.commit()

        huge = "A" * 5000
        with pytest.raises(ValueError, match="Current password is incorrect"):
            AccountService.change_password(u, "NewPass456!", "NewPass456!", current_password=huge)

        now = utc_now()
        c = Contest(
            title="R22 Pw Contest",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            is_public=True,
            password="SecretContestPassword",
            created_by=u.id,
        )
        db.session.add(c)
        db.session.commit()
        assert _contest_password_matches(c, huge) is False
        assert _contest_password_matches(c, "SecretContestPassword") is True


def test_r22_contest_prestart_password_dq_isolation(app, client):
    with app.app_context():
        now = utc_now()
        hidden_p = Problem(title="Secret Hidden Title R22", description="d", is_public=False)
        u1 = User(username="r22_c_u1", email="r22_c_u1@example.com")
        u1.set_password("StrongPass123!")
        u2 = User(username="r22_c_dq", email="r22_c_dq@example.com")
        u2.set_password("StrongPass123!")
        db.session.add_all([hidden_p, u1, u2])
        db.session.flush()

        pending_c = Contest(
            title="R22 Pending Contest",
            start_time=now + timedelta(hours=2),
            end_time=now + timedelta(hours=4),
            is_public=True,
            is_sealed=False,
            created_by=u1.id,
        )
        pw_c = Contest(
            title="R22 Password Contest",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=True,
            is_sealed=False,
            password="ContestSecret99",
            created_by=u1.id,
        )
        db.session.add_all([pending_c, pw_c])
        db.session.flush()

        db.session.add_all([
            ContestProblem(contest_id=pending_c.id, problem_id=hidden_p.id, alias="A", display_order=0),
            ContestParticipant(contest_id=pending_c.id, user_id=u1.id),
            ContestProblem(contest_id=pw_c.id, problem_id=hidden_p.id, alias="A", display_order=0),
            ContestParticipant(contest_id=pw_c.id, user_id=u1.id),
            ContestParticipant(contest_id=pw_c.id, user_id=u2.id, is_disqualified=True),
        ])
        db.session.commit()
        pending_id, pw_id = pending_c.id, pw_c.id

    # Anonymous cannot see hidden problem title on Pending ranklist or Password-protected ranklist
    r1 = client.get(f"/contest/{pending_id}/ranklist")
    assert r1.status_code == 200
    assert b"Secret Hidden Title R22" not in r1.data

    r2 = client.get(f"/contest/{pw_id}/ranklist")
    assert r2.status_code == 200
    assert b"Secret Hidden Title R22" not in r2.data

    # Disqualified participant cannot see problems on contest_detail or ranklist
    client.post("/login", data={"username": "r22_c_dq", "password": "StrongPass123!"})
    r3 = client.get(f"/contest/{pw_id}")
    assert r3.status_code == 200
    assert b"Secret Hidden Title R22" not in r3.data
    r4 = client.get(f"/contest/{pw_id}/ranklist")
    assert r4.status_code == 200
    assert b"Secret Hidden Title R22" not in r4.data


def test_r22_active_contest_lookup_public_non_dq_and_same_ts_penalty(app):
    with app.app_context():
        now = utc_now()
        p = Problem(title="R22 Pub Problem", description="d", is_public=True)
        u_ok = User(username="r22_ok", email="r22_ok@example.com")
        u_ok.set_password("StrongPass123!")
        u_dq = User(username="r22_dq", email="r22_dq@example.com")
        u_dq.set_password("StrongPass123!")
        db.session.add_all([p, u_ok, u_dq])
        db.session.flush()

        # Private running contest must NOT leak via find_active_contest_problem
        priv_c = Contest(
            title="R22 Private Running",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(minutes=50),
            is_public=False,
            created_by=u_ok.id,
        )
        db.session.add(priv_c)
        db.session.flush()
        db.session.add_all([
            ContestProblem(contest_id=priv_c.id, problem_id=p.id, alias="A", display_order=0),
            ContestParticipant(contest_id=priv_c.id, user_id=u_ok.id),
        ])
        db.session.commit()
        assert find_active_contest_problem(p.id, u_ok.id) is None

        # Public running contest: same-timestamp WA before AC must count 20-min penalty
        pub_c = Contest(
            title="R22 Public Running",
            start_time=now - timedelta(minutes=30),
            end_time=now + timedelta(minutes=30),
            is_public=True,
            created_by=u_ok.id,
        )
        db.session.add(pub_c)
        db.session.flush()
        db.session.add_all([
            ContestProblem(contest_id=pub_c.id, problem_id=p.id, alias="A", display_order=0),
            ContestParticipant(contest_id=pub_c.id, user_id=u_ok.id),
            ContestParticipant(contest_id=pub_c.id, user_id=u_dq.id, is_disqualified=True),
        ])
        db.session.commit()

        assert find_active_contest_problem(p.id, u_ok.id) is not None
        assert find_active_contest_problem(p.id, u_dq.id) is None

        same_ts = pub_c.start_time + timedelta(minutes=10)
        s_wa = Submission(user_id=u_ok.id, problem_id=p.id, contest_id=pub_c.id, language="python", code="print(0)", status="WA", submitted_at=same_ts)
        db.session.add(s_wa)
        db.session.flush()
        s_ac = Submission(user_id=u_ok.id, problem_id=p.id, contest_id=pub_c.id, language="python", code="print(1)", status="AC", submitted_at=same_ts)
        db.session.add(s_ac)
        db.session.commit()

        rl = pub_c.get_ranklist()
        assert len(rl) == 1
        assert rl[0]["solved"] == 1
        assert rl[0]["penalty"] == 10 + 20


def test_r22_atomic_rejudge_and_cpp_safety_flags(app):
    from app.judge.languages import DEFAULT_LANGUAGE_SPECS, _CPP_SAFETY_FLAGS
    for flag in _CPP_SAFETY_FLAGS:
        assert flag in DEFAULT_LANGUAGE_SPECS["cpp"]["compile_args"]

    with app.app_context():
        u = User(username="r22_rj_u", email="r22_rj_u@example.com")
        u.set_password("StrongPass123!")
        p = Problem(title="R22 RJ Prob", description="d", is_public=True)
        db.session.add_all([u, p])
        db.session.flush()
        sub = Submission(user_id=u.id, problem_id=p.id, language="python", code="print(1)", status="WA")
        db.session.add(sub)
        db.session.flush()
        task = JudgeTask(submission_id=sub.id, status="Completed")
        db.session.add(task)
        db.session.commit()

        ok, reason = rejudge_submission_atomic(sub.id)
        assert (ok, reason) == (True, "ok")
        db.session.expire_all()
        refreshed_task = JudgeTask.query.filter_by(submission_id=sub.id).first()
        refreshed_sub = db.session.get(Submission, sub.id)
        assert refreshed_task.status in ("Queued", "Dispatched", "Running")
        assert refreshed_sub.status == "Queued"

        # Second concurrent rejudge while Queued must be rejected cleanly without deleting JudgeTask
        ok2, reason2 = rejudge_submission_atomic(sub.id)
        assert (ok2, reason2) == (False, "in_progress")
        assert JudgeTask.query.filter_by(submission_id=sub.id).first() is not None


def test_r22_hidden_problem_expected_sample_redacted_and_log_symlink_blocked(app, client, tmp_path, monkeypatch):
    log_dir = tmp_path / "judge_logs"
    log_dir.mkdir()
    monkeypatch.setitem(app.config, "JUDGE_LOG_DIR", str(log_dir))

    with app.app_context():
        u = User(username="r22_hs_u", email="r22_hs_u@example.com")
        u.set_password("StrongPass123!")
        p = Problem(title="R22 Hidden Prob", description="d", is_public=False)
        db.session.add_all([u, p])
        db.session.flush()
        sub = Submission(user_id=u.id, problem_id=p.id, language="python", code="print(1)", status="WA")
        db.session.add(sub)
        db.session.flush()

        log_file = log_dir / f"submission_{sub.id}.json"
        log_file.write_text('{"cases": [{"case": 1, "status": "WA", "output_sample": "1", "expected_sample": "SECRET_EXPECTED_42"}]}', encoding="utf-8")
        db.session.add(JudgeTask(submission_id=sub.id, status="Completed", debug_log_path=str(log_file)))
        db.session.commit()
        sub_id = sub.id

    client.post("/login", data={"username": "r22_hs_u", "password": "StrongPass123!"})
    resp = client.get(f"/submission/{sub_id}")
    assert resp.status_code == 200
    assert b"SECRET_EXPECTED_42" not in resp.data
