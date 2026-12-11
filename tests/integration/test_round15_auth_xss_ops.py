import os
import sqlite3
import threading
from datetime import timedelta
from unittest.mock import patch

import pytest

from app import create_app, db
from app.models import Contest, ContestParticipant, ContestProblem, Problem, User
from app.services.account_service import AccountService
from app.utils.file_utils import testcase_storage_usage as _testcase_storage_usage
from app.utils.startup_maintenance import run_app_schema_migrations, run_sqlite_migrations
from app.utils.time_utils import utc_now


@pytest.fixture
def r15_app(tmp_path):
    app = create_app("testing", start_judge_engine=False)
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["SANDBOX_ENABLED"] = False
    app.config["JUDGE_REQUIRE_SANDBOX"] = False
    app.config["BASE_DIR"] = str(tmp_path)
    with app.app_context():
        db.drop_all()
        db.create_all()
        alice = User(username="alice_r15", email="alice15@example.com", role="user")
        alice.set_password("AlicePass!2026")
        bob = User(username="bob_r15", email="bob15@example.com", role="user")
        bob.set_password("BobPass!2026")
        disabled = User(username="disabled_r15", email="dis15@example.com", role="user", is_active=False)
        disabled.set_password("DisPass!2026")
        admin = User(username="admin_r15", email="admin15@example.com", role="admin")
        admin.set_password("AdminPass!2026")
        db.session.add_all([alice, bob, disabled, admin])
        db.session.commit()
    return app


def test_session_revoked_after_admin_password_reset_and_change_password(r15_app):
    attacker_client = r15_app.test_client()
    victim_client = r15_app.test_client()

    # Both clients sign in as alice_r15
    for c in (attacker_client, victim_client):
        r = c.post("/login", data={"username": "alice_r15", "password": "AlicePass!2026"})
        assert r.status_code in (302, 303)

    # Admin resets alice_r15 password -> rotates session_token
    with r15_app.app_context():
        alice = User.query.filter_by(username="alice_r15").first()
        old_tok = alice.session_token
        temp_pw = AccountService.reset_password(alice)
        assert alice.session_token != old_tok

    # Attacker's stolen pre-reset cookie is immediately rejected on /change-password & /api/submissions
    resp = attacker_client.post(
        "/change-password",
        data={"password": "EvilPass!2026", "confirm_password": "EvilPass!2026"},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 401)
    assert "/login" in (resp.headers.get("Location") or "")

    # Victim signs in with temporary password and changes password -> stays logged in
    r = victim_client.post("/login", data={"username": "alice_r15", "password": temp_pw})
    assert r.status_code in (302, 303)
    r2 = victim_client.post(
        "/change-password",
        data={"password": "NewSafePass!2026", "confirm_password": "NewSafePass!2026"},
        follow_redirects=False,
    )
    assert r2.status_code in (302, 303)
    # Victim's refreshed session still works
    assert victim_client.get("/submissions").status_code == 200


def test_malformed_session_user_id_does_not_500(r15_app):
    client = r15_app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = "not-an-integer:badtoken"
    resp = client.get("/")
    assert resp.status_code in (200, 302)


def test_disabled_account_oracle_and_lockout_reset(r15_app):
    with r15_app.app_context():
        # Wrong password on disabled user must NOT reveal account_disabled
        assert AccountService.authenticate("disabled_r15", "WrongPass!999") is None
        assert AccountService.last_failure_message_key() == "flash.invalid_credentials"

        # Lockout expiry resets failed_login_count to 0
        alice = User.query.filter_by(username="alice_r15").first()
        alice.failed_login_count = 5
        alice.locked_until = utc_now() - timedelta(seconds=5)
        db.session.commit()
        assert AccountService.authenticate("alice_r15", "WrongPass!1") is None
        db.session.refresh(alice)
        # Reset from 5 -> 0, then +1 for this failed attempt => 1 (not 5!)
        assert alice.failed_login_count == 1
        assert alice.locked_until is None


def test_sensitive_endpoint_rate_limits(r15_app):
    r15_app.config["REGISTER_IP_MAX_ATTEMPTS"] = 2
    r15_app.config["CHANGE_PASSWORD_MAX_ATTEMPTS"] = 2
    client = r15_app.test_client()

    for _ in range(2):
        r = client.post("/register", data={"username": "u", "email": "bad", "password": "a", "confirm_password": "b"})
        assert r.status_code == 200
    r3 = client.post("/register", data={"username": "u", "email": "bad", "password": "a", "confirm_password": "b"})
    assert r3.status_code == 429

    # Login and hit /change-password limit
    client.post("/login", data={"username": "bob_r15", "password": "BobPass!2026"})
    for _ in range(2):
        r = client.post("/change-password", data={"current_password": "wrong", "password": "NewPass!2026", "confirm_password": "NewPass!2026"})
        assert r.status_code == 200
    r_cp = client.post("/change-password", data={"current_password": "wrong", "password": "NewPass!2026", "confirm_password": "NewPass!2026"})
    assert r_cp.status_code == 429


def test_admin_templates_have_no_inline_onclick_xss(r15_app):
    with r15_app.app_context():
        admin = User.query.filter_by(username="admin_r15").first()
        p = Problem(
            title="Alice's ');alert(1);//",
            description="desc",
            difficulty="easy",
            time_limit=1000,
            memory_limit=128,
            is_public=True,
        )
        c = Contest(
            title="Bob's ');alert(2);//",
            description="cdesc",
            start_time=utc_now() - timedelta(hours=1),
            end_time=utc_now() + timedelta(hours=1),
            is_public=True,
            created_by=admin.id,
        )
        db.session.add_all([p, c])
        db.session.commit()

    client = r15_app.test_client()
    client.post("/login", data={"username": "admin_r15", "password": "AdminPass!2026"})
    for path in ("/admin/problems", "/admin/contests", "/admin/users"):
        resp = client.get(path)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "onclick=" not in html, f"Found inline onclick in {path}"
        assert "admin.js" in html


def test_hidden_contest_blocks_submit_and_submissions_and_private_contest_practice_run(r15_app):
    with r15_app.app_context():
        admin = User.query.filter_by(username="admin_r15").first()
        alice = User.query.filter_by(username="alice_r15").first()
        priv_prob = Problem(title="Private Contest Prob", description="d", is_public=False)
        db.session.add(priv_prob)
        db.session.flush()

        hidden_contest = Contest(
            title="Hidden Draft",
            description="d",
            start_time=utc_now() - timedelta(minutes=5),
            end_time=utc_now() + timedelta(hours=1),
            is_public=False,
            created_by=admin.id,
        )
        public_contest = Contest(
            title="Public Live",
            description="d",
            start_time=utc_now() - timedelta(minutes=5),
            end_time=utc_now() + timedelta(hours=1),
            is_public=True,
            created_by=admin.id,
        )
        db.session.add_all([hidden_contest, public_contest])
        db.session.flush()

        db.session.add_all([
            ContestProblem(contest_id=hidden_contest.id, problem_id=priv_prob.id, display_order=0, alias="A"),
            ContestParticipant(contest_id=hidden_contest.id, user_id=alice.id),
            ContestProblem(contest_id=public_contest.id, problem_id=priv_prob.id, display_order=0, alias="A"),
            ContestParticipant(contest_id=public_contest.id, user_id=alice.id),
        ])
        db.session.commit()
        hid_id, prob_id = hidden_contest.id, priv_prob.id

    alice_client = r15_app.test_client()
    alice_client.post("/login", data={"username": "alice_r15", "password": "AlicePass!2026"})

    # Hidden contest submit & submissions must return 403 even for registered participant
    r_sub = alice_client.post(f"/contest/{hid_id}/submit/A", data={"language": "python", "code": "print(1)"})
    assert r_sub.status_code == 403
    r_list = alice_client.get(f"/contest/{hid_id}/submissions")
    assert r_list.status_code == 403

    # Registered participant in public running contest CAN invoke /api/run on its private problem
    r_run = alice_client.post(
        f"/api/run/{prob_id}",
        json={"language": "python", "code": "print(1+2)", "input": ""},
    )
    assert r_run.status_code == 200
    assert r_run.get_json()["code"] == 0

    # Non-participant bob_r15 gets 404 on the private problem
    bob_client = r15_app.test_client()
    bob_client.post("/login", data={"username": "bob_r15", "password": "BobPass!2026"})
    r_bob = bob_client.post(f"/api/run/{prob_id}", json={"language": "python", "code": "print(1)", "input": ""})
    assert r_bob.status_code == 404


def test_orphan_testcase_file_does_not_break_global_storage_usage(r15_app, tmp_path):
    p1_tc = tmp_path / "data" / "problems" / "1" / "testcases"
    p2_tc = tmp_path / "data" / "problems" / "2" / "testcases"
    p1_tc.mkdir(parents=True)
    p2_tc.mkdir(parents=True)
    # Orphan .out without .in in problem 1
    (p1_tc / "1.out").write_text("orphan\n", encoding="utf-8")
    (p2_tc / "1.in").write_text("1 2\n", encoding="utf-8")
    (p2_tc / "1.out").write_text("3\n", encoding="utf-8")

    with r15_app.app_context():
        total = _testcase_storage_usage(base_dir=str(tmp_path), config=r15_app.config)
        assert total == len("orphan\n") + len("1 2\n") + len("3\n")


def test_stale_migration_lock_recovers_and_v3_backfills_session_token(tmp_path):
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, email TEXT, password_hash TEXT, role TEXT, is_active BOOLEAN DEFAULT 1)")
    conn.execute("CREATE TABLE judge_task (id INTEGER PRIMARY KEY, submission_id INTEGER, status TEXT, created_at DATETIME)")
    conn.execute("CREATE TABLE submission (id INTEGER PRIMARY KEY, user_id INTEGER, problem_id INTEGER, contest_id INTEGER, status TEXT, submitted_at DATETIME)")
    conn.execute("CREATE TABLE contest (id INTEGER PRIMARY KEY, start_time DATETIME)")
    conn.execute("CREATE TABLE contest_problem (id INTEGER PRIMARY KEY, contest_id INTEGER, problem_id INTEGER, display_order INTEGER, alias TEXT)")
    conn.execute("CREATE TABLE contest_participant (id INTEGER PRIMARY KEY, contest_id INTEGER, user_id INTEGER)")
    conn.execute("INSERT INTO user (id, username, email, password_hash, role) VALUES (1, 'olduser', 'old@e.com', 'h', 'user')")
    conn.commit()
    conn.close()

    # Pre-create stale .migration.lock from a crashed process
    lock_file = tmp_path / "legacy.db.migration.lock"
    lock_file.write_text("pid=999999\n", encoding="utf-8")

    # Must NOT hang or fail
    run_app_schema_migrations(f"sqlite:///{db_file}", timeout_seconds=5)

    conn = sqlite3.connect(str(db_file))
    row = conn.execute("SELECT session_token FROM user WHERE id = 1").fetchone()
    ver = conn.execute("SELECT version FROM easyoj_schema_meta WHERE name = 'application'").fetchone()
    conn.close()
    assert row is not None and len(row[0]) >= 16
    assert ver is not None and ver[0] >= 3


def test_readyz_detects_dead_dispatcher_thread(r15_app):
    class _FakeWorker:
        def is_alive(self):
            return True

    dead_dispatcher = threading.Thread(target=lambda: None, name="JudgeDispatcher")
    dead_dispatcher.start()
    dead_dispatcher.join()

    class _FakeEngine:
        is_running = True
        workers = [_FakeWorker(), dead_dispatcher]
        worker_processes = [_FakeWorker()]

        def _live_worker_count(self):
            return 1

    r15_app.judge_engine = _FakeEngine()
    client = r15_app.test_client()
    assert client.get("/readyz").status_code == 503
    assert client.get("/healthz").status_code == 503
