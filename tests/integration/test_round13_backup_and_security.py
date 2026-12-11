from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import stat
import threading
import warnings

import pytest

from app import create_app, db
from app.models.contest import Contest, ContestParticipant, ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.backup import create_backup, list_backups
from app.utils.file_utils import cleanup_dir
from app.utils.http import is_safe_relative_target
from app.utils.time_utils import utc_now


def _make_wal_app(tmp_path, db_name="round13.db"):
    db_path = tmp_path / db_name
    app = create_app(
        "testing",
        start_judge_engine=False,
        config_overrides={
            "BASE_DIR": str(tmp_path),
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "WTF_CSRF_ENABLED": False,
            "LOGIN_DISABLED": False,
            "BACKUP_DIR": str(tmp_path / "backups"),
            "JUDGE_LOG_DIR": str(tmp_path / "judge_logs"),
        },
    )
    return app, db_path


def test_vacuum_into_backup_and_restore_under_active_wal_writes(tmp_path):
    """VACUUM INTO produces an intact 0o600 SQLite backup under active WAL writes and restores cleanly."""
    app, db_path = _make_wal_app(tmp_path)
    with app.app_context():
        u = User(username="wal_committed", email="wal_committed@example.com", role="user")
        u.set_password("StrongPass123!")
        db.session.add(u)
        db.session.commit()

    # Ensure WAL mode and hold an active uncommitted transaction on a separate connection
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.execute("PRAGMA journal_mode=WAL")
    raw_conn.execute("BEGIN")
    raw_conn.execute(
        "INSERT INTO user (username, email, password_hash, role, is_active, must_change_password, failed_login_count) "
        "VALUES ('uncommitted_u', 'uncommitted@example.com', 'h', 'user', 1, 0, 0)"
    )

    backup_dir = tmp_path / "backups"
    result = create_backup(f"sqlite:///{db_path}?timeout=30", backup_dir, keep=5)
    raw_conn.rollback()
    raw_conn.close()

    assert result.created is True
    assert result.path is not None and result.path.is_file()
    assert not list(backup_dir.glob("*.partial"))
    if os.name == "posix":
        assert stat.S_IMODE(result.path.stat().st_mode) == 0o600

    # Integrity check + restore into fresh app instance
    chk = sqlite3.connect(str(result.path))
    try:
        assert chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        chk.close()

    restored_app = create_app(
        "testing",
        start_judge_engine=False,
        config_overrides={"SQLALCHEMY_DATABASE_URI": f"sqlite:///{result.path}"},
    )
    with restored_app.app_context():
        assert User.query.filter_by(username="wal_committed").first() is not None
        assert User.query.filter_by(username="uncommitted_u").first() is None


def test_concurrent_backup_triggers_serialize_without_partial_debris(tmp_path):
    """Cross-process .backup.lock and thread lock prevent concurrent collisions and partial leftovers."""
    app, db_path = _make_wal_app(tmp_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)

    # Simulate an active cross-process OS advisory backup lock
    from app.utils.backup import _acquire_lock_file, _release_lock_file
    held_lock = _acquire_lock_file(backup_dir)
    assert held_lock is not None
    try:
        blocked = create_backup(f"sqlite:///{db_path}", backup_dir, keep=3)
        assert blocked.created is False
        assert "already running" in blocked.reason
    finally:
        _release_lock_file(held_lock)

    # Two concurrent in-process callers in the exact same timestamp second
    now_fixed = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    results = []
    barrier = threading.Barrier(2)

    def _run():
        barrier.wait()
        results.append(create_backup(f"sqlite:///{db_path}", backup_dir, keep=3, now=now_fixed))

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert sum(1 for r in results if r.created) >= 1
    assert not list(backup_dir.glob("*.partial"))
    reacquired = _acquire_lock_file(backup_dir)
    assert reacquired is not None
    _release_lock_file(reacquired)


def test_backup_retention_edge_cases_and_symlink_resistance(tmp_path):
    """keep <= 0 clamps to 1, newest backup is protected, future mtime does not lock out, symlinks ignored."""
    app, db_path = _make_wal_app(tmp_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)

    # Plant a symlink spoofing a future backup
    victim = tmp_path / "outside_secret.txt"
    victim.write_text("do-not-delete", encoding="utf-8")
    spoof = backup_dir / "easyoj-20990101-000000.db"
    os.symlink(victim, spoof)
    assert list_backups(backup_dir) == []

    # Create 3 real backups with keep=0 -> clamps to 1 and keeps newest, symlink untouched
    t1 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 10, 11, 0, 0, tzinfo=timezone.utc)
    r1 = create_backup(f"sqlite:///{db_path}", backup_dir, keep=0, now=t1)
    r2 = create_backup(f"sqlite:///{db_path}", backup_dir, keep=-3, now=t2)
    assert r1.created and r2.created
    remaining = list_backups(backup_dir)
    assert len(remaining) == 1
    assert remaining[0].name == r2.path.name
    assert victim.exists()

    # Future mtime skew on newest backup must not suppress a new backup
    future_ts = (t2 + timedelta(hours=5)).timestamp()
    os.utime(r2.path, (future_ts, future_ts))
    r3 = create_backup(
        f"sqlite:///{db_path}",
        backup_dir,
        keep=2,
        min_interval_seconds=3600,
        now=t2 + timedelta(seconds=10),
    )
    assert r3.created is True


def test_backup_failure_cleans_up_staging_and_preserves_existing(tmp_path, monkeypatch):
    """Failed VACUUM INTO cleans up .partial staging files and preserves existing backups."""
    app, db_path = _make_wal_app(tmp_path)
    backup_dir = tmp_path / "backups"
    first = create_backup(f"sqlite:///{db_path}", backup_dir, keep=5)
    assert first.created is True

    real_connect = sqlite3.connect

    class _FailingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "VACUUM INTO" in sql:
                # Create staging file then fail mid-flight
                Path(params[0]).write_bytes(b"corrupt")
                raise sqlite3.OperationalError("simulated disk full")
            return self._inner.execute(sql, params)

        def close(self):
            self._inner.close()

    monkeypatch.setattr("app.utils.backup.sqlite3.connect", lambda *a, **kw: _FailingConn(real_connect(*a, **kw)))
    failed = create_backup(
        f"sqlite:///{db_path}",
        backup_dir,
        keep=5,
        now=datetime(2026, 12, 10, 15, 0, 0, tzinfo=timezone.utc),
    )
    assert failed.created is False
    assert not list(backup_dir.glob("*.partial"))
    assert first.path.is_file()


@pytest.mark.parametrize(
    "payload",
    [
        "//evil.example",
        "/\\evil.example",
        "/\t/evil.example",
        "/\r\n/evil.example",
        "https://evil.example/admin",
        "javascript://%0aalert(1)",
    ],
)
def test_open_redirect_bypasses_blocked_on_login_and_admin_referrer(tmp_path, payload):
    """Open redirect bypasses with backslashes, control chars, or external schemes are blocked."""
    assert is_safe_relative_target(payload) is False
    assert is_safe_relative_target("/problems?page=2") is True

    app, _ = _make_wal_app(tmp_path)
    with app.app_context():
        admin = User(username="sec_admin", email="sec_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        prob = Problem(title="Sec P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, prob])
        db.session.commit()
        prob_id = prob.id

    client = app.test_client()
    from urllib.parse import quote
    resp = client.post(
        f"/login?next={quote(payload, safe='')}",
        data={"username": "sec_admin", "password": "StrongPass123!"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    loc = resp.headers.get("Location", "")
    assert "evil.example" not in loc
    assert "javascript:" not in loc.lower()

    if "\r" not in payload and "\n" not in payload:
        resp2 = client.post(
            f"/admin/problem/{prob_id}/toggle_public",
            headers={"Referer": payload},
            follow_redirects=False,
        )
        assert resp2.status_code == 302
        loc2 = resp2.headers.get("Location", "")
        assert "evil.example" not in loc2
        assert "/admin/problems" in loc2


def test_testcase_delete_and_cleanup_reject_symlinks_and_hide_os_paths(tmp_path):
    """delete_testcase and cleanup_dir reject symlinks and never leak absolute server paths."""
    app, _ = _make_wal_app(tmp_path)
    with app.app_context():
        admin = User(username="sym_admin", email="sym_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        prob = Problem(title="Sym P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, prob])
        db.session.commit()
        prob_id = prob.id

    tc_dir = tmp_path / "data" / "problems" / str(prob_id) / "testcases"
    tc_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside_target.txt"
    outside.write_text("keep-me", encoding="utf-8")
    os.symlink(outside, tc_dir / "1.in")

    client = app.test_client()
    client.post("/login", data={"username": "sym_admin", "password": "StrongPass123!"})
    resp = client.post(f"/admin/problem/{prob_id}/delete_testcase/1", follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert outside.exists()
    assert str(tmp_path) not in body

    # cleanup_dir refuses a symlink inside data/temp pointing outside
    temp_dir = tmp_path / "data" / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "safe.txt").write_text("safe", encoding="utf-8")
    sym_dir = temp_dir / "sym_workspace"
    os.symlink(outside_dir, sym_dir)
    with app.app_context():
        cleanup_dir(str(sym_dir))
    assert (outside_dir / "safe.txt").exists()


def test_contest_ranklist_excludes_non_penalty_verdicts_and_invalidates_cache(tmp_path):
    """CE/SystemError/Pending do not add +20m penalty, post-end submissions excluded, rejudge invalidates cache."""
    app, _ = _make_wal_app(tmp_path)
    with app.app_context():
        now = utc_now()
        admin = User(username="rk_admin", email="rk_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        u1 = User(username="rk_u1", email="rk_u1@example.com", role="user")
        u1.set_password("StrongPass123!")
        u2 = User(username="rk_u2", email="rk_u2@example.com", role="user")
        u2.set_password("StrongPass123!")
        p1 = Problem(title="RK P1", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, u1, u2, p1])
        db.session.commit()

        start = now - timedelta(minutes=30)
        end = now + timedelta(minutes=30)
        contest = Contest(title="RK Contest", start_time=start, end_time=end, is_public=True, created_by=admin.id)
        db.session.add(contest)
        db.session.commit()
        db.session.add(ContestProblem(contest_id=contest.id, problem_id=p1.id, display_order=0, alias="A"))
        db.session.add_all([
            ContestParticipant(contest_id=contest.id, user_id=u1.id),
            ContestParticipant(contest_id=contest.id, user_id=u2.id),
        ])
        db.session.commit()

        # u1: CE (0 penalty), SystemError (0 penalty), WA (+20), then AC at +10 min => penalty = 10 + 20 = 30
        s_ce = Submission(user_id=u1.id, problem_id=p1.id, contest_id=contest.id, language="python", code="x", status="CE", submitted_at=start + timedelta(minutes=1), judged_at=start + timedelta(minutes=1))
        s_se = Submission(user_id=u1.id, problem_id=p1.id, contest_id=contest.id, language="python", code="x", status="SystemError", submitted_at=start + timedelta(minutes=2), judged_at=start + timedelta(minutes=2))
        s_wa = Submission(user_id=u1.id, problem_id=p1.id, contest_id=contest.id, language="python", code="x", status="WA", submitted_at=start + timedelta(minutes=3), judged_at=start + timedelta(minutes=3))
        s_ac = Submission(user_id=u1.id, problem_id=p1.id, contest_id=contest.id, language="python", code="x", status="AC", submitted_at=start + timedelta(minutes=10), judged_at=start + timedelta(minutes=10))
        # u2: post-end AC must be ignored
        s_late = Submission(user_id=u2.id, problem_id=p1.id, contest_id=contest.id, language="python", code="x", status="AC", submitted_at=end + timedelta(minutes=5), judged_at=end + timedelta(minutes=5))
        db.session.add_all([s_ce, s_se, s_wa, s_ac, s_late])
        db.session.commit()

        rl = contest.get_ranklist()
        assert rl[0]["user"].id == u1.id
        assert rl[0]["solved"] == 1
        assert rl[0]["penalty"] == 30
        assert rl[1]["user"].id == u2.id
        assert rl[1]["solved"] == 0

        # Rejudge older s_wa from WA -> SystemError (without advancing max judged_at): cache MUST invalidate!
        s_wa.status = "SystemError"
        db.session.commit()
        rl2 = contest.get_ranklist()
        assert rl2[0]["penalty"] == 10


def test_api_ranking_sealed_and_private_problem_isolation_and_determinism(tmp_path):
    """/api/ranking excludes private problems and active sealed/private contests, with deterministic tie-breaks."""
    app, _ = _make_wal_app(tmp_path)
    with app.app_context():
        now = utc_now()
        admin = User(username="api_rk_admin", email="api_rk_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        u1 = User(username="api_rk_u1", email="api_rk_u1@example.com", role="user")
        u1.set_password("StrongPass123!")
        u2 = User(username="api_rk_u2", email="api_rk_u2@example.com", role="user")
        u2.set_password("StrongPass123!")
        pub_p = Problem(title="Pub P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        priv_p = Problem(title="Priv P", description="d", is_public=False, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, u1, u2, pub_p, priv_p])
        db.session.commit()

        sealed = Contest(
            title="Sealed Active",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=1),
            is_public=True,
            is_sealed=True,
            created_by=admin.id,
        )
        db.session.add(sealed)
        db.session.commit()

        # u1 solves private problem + sealed contest problem (both must be excluded from /api/ranking!)
        db.session.add_all([
            Submission(user_id=u1.id, problem_id=priv_p.id, language="python", code="1", status="AC"),
            Submission(user_id=u1.id, problem_id=pub_p.id, contest_id=sealed.id, language="python", code="1", status="AC"),
            # u2 solves public practice problem cleanly
            Submission(user_id=u2.id, problem_id=pub_p.id, language="python", code="1", status="AC"),
        ])
        db.session.commit()

    client = app.test_client()
    data = client.get("/api/ranking").get_json()["data"]
    by_user = {row["username"]: row for row in data}
    assert by_user["api_rk_u1"]["ac_count"] == 0
    assert by_user["api_rk_u2"]["ac_count"] == 1
    assert data[0]["username"] == "api_rk_u2"


def test_no_python312_utcnow_deprecation_warnings_in_core_paths(tmp_path):
    """Core backup, ranklist, and /api/ranking paths emit zero utc_now() deprecation warnings."""
    app, db_path = _make_wal_app(tmp_path)
    with app.app_context():
        now = utc_now()
        admin = User(username="warn_admin", email="warn_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        db.session.add(admin)
        db.session.commit()
        contest = Contest(
            title="Warn Contest",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(minutes=30),
            is_public=True,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.commit()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            create_backup(f"sqlite:///{db_path}", tmp_path / "backups", keep=2)
            _ = contest.status
            _ = contest.is_registration_open
            _ = contest.get_ranklist()
            app.test_client().get("/api/ranking")

        utcnow_warns = [w for w in caught if "utcnow" in str(w.message) or "utcfromtimestamp" in str(w.message)]
        assert utcnow_warns == [], f"Unexpected deprecation warnings: {[str(w.message) for w in utcnow_warns]}"
