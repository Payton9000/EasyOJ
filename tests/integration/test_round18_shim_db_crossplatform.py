"""Round 18 regression tests: Linux shim isolation, DB v4 indexes/ranking/admission, and cross-platform judge parity."""

import os
import pathlib
import sqlite3
import sys
import types
from datetime import timedelta

import pytest

from app import create_app, db
from app.judge.admission import _ADMISSION_LOCK as ADMISSION_LOCK_CANONICAL
from app.judge.languages import (
    DEFAULT_LANGUAGE_SPECS,
    _CPP_PORTABILITY_FLAGS,
    _absolute_tool,
    _java_memory_budget,
    _java_runtime_options,
)
from app.judge.sandbox import build_sandbox_environment
from app.judge.sandbox_common import SandboxError, classify_verdict, workspace_usage
from app.models.contest import Contest
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services import submission_service
from app.utils.startup_maintenance import run_app_schema_migrations
from app.utils.time_utils import utc_now


def test_r18_unified_admission_lock_and_no_pending_orphan_on_dir_error(app, monkeypatch):
    assert not hasattr(submission_service, "_ADMISSION_LOCK")
    assert ADMISSION_LOCK_CANONICAL is not None
    with app.app_context():
        u = User(username="r18_orphan", email="r18_orphan@example.com")
        u.set_password("StrongPass123!")
        p = Problem(title="R18 P", description="d", time_limit=1000, memory_limit=256, is_public=True)
        db.session.add_all([u, p])
        db.session.commit()

        def _boom(_path):
            raise OSError("disk full")

        monkeypatch.setattr(submission_service, "ensure_dir", _boom)
        sub, is_dup, enqueued = submission_service.create_and_enqueue_submission(
            u.id, p.id, "python", "print(1)", ensure_dir_flag=True
        )
        assert is_dup is False
        assert enqueued is False
        assert sub.status == "Failed"
        assert "storage" in (sub.error_message or "").lower()


def test_r18_v4_performance_indexes_migration_idempotent(tmp_path):
    db_file = tmp_path / "r18_v4.db"
    cfg = {
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
        "WTF_CSRF_ENABLED": False,
    }
    test_app = create_app("testing", start_judge_engine=False, config_overrides=cfg)
    with test_app.app_context():
        db.create_all()
        db.session.remove()
        db.engine.dispose()

    run_app_schema_migrations(f"sqlite:///{db_file}", timeout_seconds=5)
    # Second run must be a clean no-op
    run_app_schema_migrations(f"sqlite:///{db_file}", timeout_seconds=5)

    conn = sqlite3.connect(str(db_file))
    ver = conn.execute("SELECT version FROM easyoj_schema_meta WHERE name = 'application'").fetchone()
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    conn.close()
    assert ver is not None and ver[0] >= 4
    expected = {
        "idx_user_lower_username",
        "idx_user_lower_email",
        "idx_problem_public_diff_id",
        "idx_contest_public_sealed_end",
        "idx_contest_start_end",
        "idx_contest_participant_cid_disq_uid",
        "idx_submission_uid_status_pid_cid",
        "idx_submission_cid_sub_status_judged",
        "idx_submission_pid_status_uid",
        "idx_judge_task_status_started",
        "idx_judge_task_status_sub",
    }
    assert expected.issubset(indexes)


def test_r18_api_ranking_two_stage_preaggregation_semantics(app, client):
    with app.app_context():
        u1 = User(username="r18_alpha", email="r18_a@example.com")
        u1.set_password("StrongPass123!")
        u2 = User(username="r18_beta", email="r18_b@example.com")
        u2.set_password("StrongPass123!")
        p_pub = Problem(title="Pub", description="d", time_limit=1000, memory_limit=256, is_public=True)
        p_priv = Problem(title="Priv", description="d", time_limit=1000, memory_limit=256, is_public=False)
        db.session.add_all([u1, u2, p_pub, p_priv])
        db.session.flush()
        now = utc_now()
        c_hidden = Contest(
            title="Sealed",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            is_public=True,
            is_sealed=True,
            created_by=u1.id,
        )
        db.session.add(c_hidden)
        db.session.commit()

        # u1: 2 ACs on same public problem -> ac_count=1, submit_count=2; plus hidden contest + private problem ignored
        db.session.add_all([
            Submission(user_id=u1.id, problem_id=p_pub.id, language="python", code="1", status="AC"),
            Submission(user_id=u1.id, problem_id=p_pub.id, language="python", code="2", status="AC"),
            Submission(user_id=u1.id, problem_id=p_priv.id, language="python", code="3", status="AC"),
            Submission(user_id=u1.id, problem_id=p_pub.id, contest_id=c_hidden.id, language="python", code="4", status="AC"),
            Submission(user_id=u2.id, problem_id=p_pub.id, language="python", code="5", status="WA"),
        ])
        db.session.commit()

    resp = client.get("/api/ranking")
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    by_user = {row["username"]: row for row in data}
    assert by_user["r18_alpha"]["ac_count"] == 1
    assert by_user["r18_alpha"]["submit_count"] == 2
    assert by_user["r18_beta"]["ac_count"] == 0
    assert by_user["r18_beta"]["submit_count"] == 1
    assert by_user["r18_alpha"]["rank"] < by_user["r18_beta"]["rank"]


def test_r18_cross_platform_languages_and_verdict_parity(tmp_path):
    for flag in _CPP_PORTABILITY_FLAGS:
        assert flag in DEFAULT_LANGUAGE_SPECS["cpp"]["compile_args"]

    # Bare command resolves via PATH (never polluted with cwd)
    resolved_py = _absolute_tool("python3" if sys.platform != "win32" else "cmd")
    assert not resolved_py.startswith(os.path.join(os.getcwd(), "python3"))
    assert _absolute_tool("definitely_nonexistent_tool_xyz_r18") == "definitely_nonexistent_tool_xyz_r18"

    # Java memory budget scales proportionally
    for limit in (32, 64, 128, 256, 512, 1024):
        heap, meta, code = _java_memory_budget(limit)
        if limit < 40:
            assert heap >= 4
            assert 4 <= meta <= 16
            assert 2 <= code <= 8
            assert heap + meta + code <= limit
        else:
            assert heap >= 8
            assert 16 <= meta <= 64
            assert 8 <= code <= 32
            if limit >= 128:
                assert heap + meta + code <= limit
    opts = _java_runtime_options(128)
    assert "-Xss256k" in opts
    assert "-Dfile.encoding=UTF-8" in opts

    # Uniform verdict priority TLE > MLE > OLE > RE > OK
    assert classify_verdict(timed_out=True, memory_limit_hit=True, output_limit_hit=True, exit_code=1)[0] == "TLE"
    assert classify_verdict(memory_limit_hit=True, output_limit_hit=True, exit_code=1)[0] == "MLE"
    assert classify_verdict(output_limit_hit=True, process_limit_hit=True, exit_code=1)[0] == "OLE"
    assert classify_verdict(workspace_limit_hit=True, process_limit_hit=True)[0] == "OLE"
    assert classify_verdict(process_limit_hit=True, exit_code=0)[0] == "RE"
    assert classify_verdict(exit_code=139)[0] == "RE"
    assert classify_verdict(exit_code=0)[0] == "OK"

    # workspace_usage ignores exact sandbox-owned stdio names at workspace root
    (tmp_path / "__easyoj_stdin__123").write_bytes(b"x" * 100)
    (tmp_path / "__eoj_out_1_ab").write_bytes(b"y" * 100)
    (tmp_path / "__eoj_err_1_cd").write_bytes(b"z" * 100)
    (tmp_path / "user.txt").write_bytes(b"12345")
    size, files, exceeded = workspace_usage(
        str(tmp_path), 1024, 10, ignore_names=("__easyoj_stdin__123", "__eoj_out_1_ab", "__eoj_err_1_cd")
    )
    assert (size, files, exceeded) == (5, 1, False)

    # Windows build_sandbox_environment injects Python UTF-8 vars
    env = build_sandbox_environment(str(tmp_path), {}, "python", base_environment={})
    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_r18_no_deprecated_datetime_utcnow_in_tests():
    tests_root = pathlib.Path(__file__).resolve().parents[1]
    offenders = []
    for p in sorted(tests_root.rglob("*.py")):
        if p.name == "test_round18_shim_db_crossplatform.py":
            continue
        if "datetime.utcnow()" in p.read_text(encoding="utf-8"):
            offenders.append(str(p.relative_to(tests_root)))
    assert offenders == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux batch shim tests")
def test_r18_linux_shim_recursive_wipe_and_frame_guards(tmp_path):
    from app.judge.sandbox_linux import BatchSandboxSession, _MAX_RESP_FRAME_BYTES

    # 1. Unit-level frame-length guard on BatchSandboxSession._read_exact
    fake = object.__new__(BatchSandboxSession)
    killed = []
    fake._kill_and_reap = lambda: killed.append(True)
    with pytest.raises(SandboxError, match="Invalid response frame length"):
        fake._read_exact(_MAX_RESP_FRAME_BYTES + 1)
    assert killed == [True]

    if not BatchSandboxSession.is_available():
        pytest.skip("bwrap / easyoj_shim unavailable in this environment")

    # 2. Live shim test: nested /tmp dir with chmod 0000 + /dev/shm file must NOT leak to case 2
    script = tmp_path / "leak.py"
    script.write_text(
        "import os, sys\n"
        "mode = sys.stdin.read().strip()\n"
        "if mode == 'dirty':\n"
        "    os.makedirs('/tmp/d1/d2', exist_ok=True)\n"
        "    open('/tmp/d1/d2/secret', 'w').write('leak')\n"
        "    os.chmod('/tmp/d1/d2', 0o000)\n"
        "    os.chmod('/tmp/d1', 0o500)\n"
        "    open('/dev/shm/shm_secret', 'w').write('shm_leak')\n"
        "    print('DIRTIED')\n"
        "else:\n"
        "    print('TMP=' + str(os.path.exists('/tmp/d1')) + ';SHM=' + str(os.path.exists('/dev/shm/shm_secret')))\n",
        encoding="utf-8",
    )
    cfg = {"MAX_OUTPUT_SIZE": 65536, "SANDBOX_MAX_WORKSPACE_BYTES": 64 * 1024 * 1024, "SANDBOX_MAX_PROCESSES": 16}
    sess = BatchSandboxSession(
        cfg,
        [sys.executable, str(script)],
        str(tmp_path),
        {"python": sys.executable},
        "python",
        2000,
        256,
    )
    try:
        r1 = sess.run_case(1, "dirty")
        assert r1["status"] == "OK"
        assert "DIRTIED" in r1["output"]
        r2 = sess.run_case(2, "check")
        assert r2["status"] == "OK"
        assert r2["output"].strip() == "TMP=False;SHM=False"
    finally:
        sess.close()
