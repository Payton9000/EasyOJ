"""Round 38 regression tests: shim RLIMIT_AS parity, Windows handle/OOM parity, AccountService tx/TOCTOU, ranklist ties, paired testcase count, and service/ops hardening."""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest

from app import create_app, db
from app.models.contest import Contest, ContestParticipant, ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.account_service import AccountService
from app.utils.file_utils import session_in_transaction
from app.utils.time_utils import utc_now


def _make_app(tmp_path, name="r38.db"):
    return create_app(
        "testing",
        start_judge_engine=False,
        config_overrides={
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / name}",
            "WTF_CSRF_ENABLED": False,
        },
    )


def test_r38_shim_rlimit_as_headroom_and_windows_handle_oom_parity():
    """P0: easyoj_shim.c uses max(2*M, M+256) MiB RLIMIT_AS; sandbox.py uses _OpenThread(0x0001) + C++/Python OOM."""
    shim_src = Path("app/judge/easyoj_shim.c").read_text(encoding="utf-8")
    assert "256ULL * 1024ULL * 1024ULL" in shim_src
    assert "opt_a > opt_b ? opt_a : opt_b" in shim_src

    win_src = Path("app/judge/sandbox.py").read_text(encoding="utf-8")
    assert "_OpenThread = _bind(_kernel32, 'OpenThread'" in win_src
    assert "_OpenThread(0x0001, False, int(tid))" in win_src
    assert "ctypes.windll.kernel32.OpenThread" not in win_src
    assert "'std::bad_alloc' in error_text" in win_src
    assert "'MemoryError' in error_text" in win_src


def test_r38_practice_compile_key_includes_sandbox_policy(tmp_path):
    """PracticeRunService._compile_key invalidates when SANDBOX_ENABLED or compile limits change."""
    from app.judge.practice import PracticeRunService

    app = _make_app(tmp_path, "r38_prac.db")
    svc = PracticeRunService(app)
    app.config["SANDBOX_ENABLED"] = True
    app.config["JUDGE_COMPILE_TIMEOUT_MS"] = 30000
    k1 = svc._compile_key("cpp", "int main(){return 0;}")
    app.config["SANDBOX_ENABLED"] = False
    k2 = svc._compile_key("cpp", "int main(){return 0;}")
    app.config["SANDBOX_ENABLED"] = True
    app.config["JUDGE_COMPILE_TIMEOUT_MS"] = 10000
    k3 = svc._compile_key("cpp", "int main(){return 0;}")
    assert len({k1, k2, k3}) == 3


def test_r38_account_service_stale_actor_blocked_and_no_tx_leak(tmp_path):
    """P0: Demoted/disabled actor cannot mutate another user and early return leaves no open SQLite tx."""
    app = _make_app(tmp_path, "r38_acct.db")
    with app.app_context():
        a1 = User(username="r38_a1", email="r38_a1@example.com", role="admin", is_active=True)
        a2 = User(username="r38_a2", email="r38_a2@example.com", role="admin", is_active=False)
        u1 = User(username="r38_u1", email="r38_u1@example.com", role="user", is_active=True)
        for u in (a1, a2, u1):
            u.set_password("StrongPass123!")
        db.session.add_all([a1, a2, u1])
        db.session.commit()

        # Disabled admin a2 must be rejected and leave no leaked transaction
        assert AccountService.toggle_active(u1, a2) is False
        assert not session_in_transaction(db.session)
        assert AccountService.toggle_role(u1, a2) is False
        assert not session_in_transaction(db.session)

        # Active admin a1 can still toggle u1
        assert AccountService.toggle_active(u1, a1) is True
        assert not session_in_transaction(db.session)


def test_r38_contest_ranklist_standard_competition_ties(tmp_path):
    """Tied (solved, penalty) participants receive shared ranks (1, 1, 3)."""
    app = _make_app(tmp_path, "r38_rank.db")
    with app.app_context():
        now = utc_now()
        admin = User(username="r38_radm", email="r38_radm@example.com", role="admin")
        u1 = User(username="r38_r1", email="r38_r1@example.com", role="user")
        u2 = User(username="r38_r2", email="r38_r2@example.com", role="user")
        u3 = User(username="r38_r3", email="r38_r3@example.com", role="user")
        for u in (admin, u1, u2, u3):
            u.set_password("StrongPass123!")
        p1 = Problem(title="R38 Rank P1", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, u1, u2, u3, p1])
        db.session.flush()

        c = Contest(title="R38 Tie Contest", start_time=now - timedelta(minutes=30), end_time=now + timedelta(hours=1), is_public=True, created_by=admin.id)
        db.session.add(c)
        db.session.flush()
        db.session.add(ContestProblem(contest_id=c.id, problem_id=p1.id, display_order=1, alias="A"))
        for u in (u1, u2, u3):
            db.session.add(ContestParticipant(contest_id=c.id, user_id=u.id))
        ac_time = c.start_time + timedelta(minutes=10)
        db.session.add_all([
            Submission(user_id=u1.id, problem_id=p1.id, contest_id=c.id, language="python", code="print(1)", status="AC", submitted_at=ac_time),
            Submission(user_id=u2.id, problem_id=p1.id, contest_id=c.id, language="python", code="print(1)", status="AC", submitted_at=ac_time),
        ])
        db.session.commit()

        rl = c.get_ranklist()
        ranks = [row["rank"] for row in rl]
        assert ranks == [1, 1, 3]


def test_r38_problem_paired_testcase_count_and_judge_log_toctou(tmp_path, monkeypatch):
    """Problem.test_case_count counts only valid paired positive-int .in/.out regular files, and _load_submission_judge_log handles TOCTOU."""
    from app.web.problems import _load_submission_judge_log

    app = _make_app(tmp_path, "r38_tc.db")
    tc_dir = tmp_path / "tc_999"
    tc_dir.mkdir()
    (tc_dir / "1.in").write_text("1\n", encoding="utf-8")
    (tc_dir / "1.out").write_text("1\n", encoding="utf-8")
    (tc_dir / "2.in").write_text("2\n", encoding="utf-8")  # unpaired
    (tc_dir / "01.in").write_text("x\n", encoding="utf-8")  # leading zero
    (tc_dir / "01.out").write_text("x\n", encoding="utf-8")
    os.symlink(str(tc_dir / "1.in"), str(tc_dir / "3.in"))
    (tc_dir / "3.out").write_text("1\n", encoding="utf-8")

    monkeypatch.setattr("app.utils.file_utils.testcase_dir", lambda _pid: str(tc_dir))
    with app.app_context():
        p = Problem(id=999, title="TC Count", description="d", is_public=True, time_limit=1000, memory_limit=128)
        assert p.test_case_count == 1

        # Simulate _is_reparse_or_symlink raising TestcaseDataError (ValueError) on vanished log
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "submission_77.json").write_text("{}", encoding="utf-8")
        app.config["JUDGE_LOG_DIR"] = str(log_dir)
        from app.utils.file_utils import TestcaseDataError
        monkeypatch.setattr("app.utils.file_utils._is_reparse_or_symlink", lambda _p: (_ for _ in ()).throw(TestcaseDataError("gone")))
        assert _load_submission_judge_log(77) is None


def test_r38_admission_slot_rolls_back_and_submit_again_preserves_language(tmp_path):
    """admission_slot leaves no open transaction; submit_again link passes language query param."""
    from app.judge.admission import admission_slot

    app = _make_app(tmp_path, "r38_adm.db")
    with app.app_context():
        u = User(username="r38_adm_u", email="r38_adm_u@example.com", role="user")
        u.set_password("StrongPass123!")
        p = Problem(title="R38 Lang P", description="d", is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([u, p])
        db.session.commit()
        sub = Submission(user_id=u.id, problem_id=p.id, language="python", code="print(1)", status="AC")
        db.session.add(sub)
        db.session.commit()
        sid, pid = sub.id, p.id

        with admission_slot(u.id) as decision:
            assert decision.accepted is True
        assert not session_in_transaction(db.session)

    client = app.test_client()
    client.post("/login", data={"username": "r38_adm_u", "password": "StrongPass123!"}, follow_redirects=True)
    detail_html = client.get(f"/submission/{sid}").get_data(as_text=True)
    assert f"/problem/{pid}/submit?language=python" in detail_html
    submit_html = client.get(f"/problem/{pid}/submit?language=python").get_data(as_text=True)
    assert 'value="python" selected' in submit_html


def test_r38_ops_shutdown_toolchain_sigpipe_and_deploy_core_cleanup(tmp_path, monkeypatch):
    """Verify start_service/run shutdown hooks, SIGPIPE-safe toolchain scripts, and deploy_core temp cleanup."""
    assert "_close_waitress" in Path("scripts/start_service.py").read_text(encoding="utf-8")
    run_src = Path("run.py").read_text(encoding="utf-8")
    assert "stop_background_schedulers" in run_src and "_close_waitress" in run_src

    for sh in ("scripts/deploy/linux/setup_toolchain.sh", "scripts/deploy/macos/setup_toolchain.sh"):
        src = Path(sh).read_text(encoding="utf-8")
        assert '"$GPP_PATH" --version | head -n 1' not in src
    assert "prlimit" in Path("scripts/deploy/linux/setup_toolchain.sh").read_text(encoding="utf-8")
    assert "g++-15" in Path("scripts/deploy/macos/setup_toolchain.sh").read_text(encoding="utf-8")

    # deploy_core cleans up tmp file if os.replace fails
    import scripts.deploy.windows.deploy_core as dc
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app").mkdir()
    (proj / "run.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("locked")))
    with pytest.raises(OSError):
        dc.generate_env_file(proj)
    assert list(proj.glob(".env.*.tmp")) == []
