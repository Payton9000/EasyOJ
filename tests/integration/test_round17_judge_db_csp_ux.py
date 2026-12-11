import glob
import json
import re
from datetime import timedelta

from app import create_app, db
from app.judge.comparator import Comparator
from app.judge.practice import PracticeRunService
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.time_utils import utc_now


def _make_app(tmp_path):
    return create_app(
        "testing",
        config_overrides={
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'r17.db'}",
            "WTF_CSRF_ENABLED": False,
        },
    )


def test_r17_zero_inline_styles_and_strict_style_csp(tmp_path):
    app = _make_app(tmp_path)
    csp = app.config["SECURITY_CSP"]
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "'unsafe-inline'" not in csp

    for path in sorted(glob.glob("app/templates/**/*.html", recursive=True)):
        txt = open(path, encoding="utf-8").read()
        assert not re.search(r"\sstyle\s*=", txt, re.I), f"Inline style= found in {path}"
        assert not re.search(r"<style\b", txt, re.I), f"<style> tag found in {path}"
        assert not re.search(r"\son[a-z]+\s*=", txt, re.I), f"Inline event found in {path}"


def test_r17_comparator_preserves_line1_leading_whitespace():
    comp = Comparator()
    assert comp.compare("  *\n ***", "  *\n ***") is True
    assert comp.compare("*\n ***", "  *\n ***") is False
    assert comp.compare("  hello   \n\n", "  hello") is True
    assert comp.compare("hello", "  hello") is False


def test_r17_practice_rejects_surrogate(tmp_path):
    app = _make_app(tmp_path)
    with app.app_context():
        svc = PracticeRunService(app)
        res = svc.validate_request("python", "print('\ud800')", "")
        assert res is not None and res.status == "Invalid"
        res2 = svc.validate_request("python", "print(1)", "\ud800")
        assert res2 is not None and res2.status == "Invalid"


def test_r17_user_detail_destructive_buttons_have_confirm_and_semantic_labels(tmp_path):
    app = _make_app(tmp_path)
    with app.app_context():
        admin = User(username="r17admin", email="r17a@example.com", role="admin")
        admin.set_password("StrongPass123!")
        target = User(username="r17user", email="r17u@example.com", role="user")
        target.set_password("StrongPass123!")
        db.session.add_all([admin, target])
        db.session.commit()
        target_id = target.id

    client = app.test_client()
    login_resp = client.post("/login", data={"username": "r17admin", "password": "StrongPass123!"})
    assert login_resp.status_code in (200, 302)
    resp = client.get(f"/admin/user/{target_id}/detail")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "data-confirm-message=" in html
    assert "/toggle_active" in html
    assert "/toggle_role" in html


def test_r17_contest_submit_preserves_code_on_validation_error(tmp_path):
    app = _make_app(tmp_path)
    with app.app_context():
        user = User(username="r17contestant", email="r17c@example.com", role="user")
        user.set_password("StrongPass123!")
        prob = Problem(title="R17 P1", description="desc", is_public=True)
        db.session.add_all([user, prob])
        db.session.flush()
        now = utc_now()
        contest = Contest(
            title="R17 Contest",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=1),
            is_public=True,
            created_by=user.id,
        )
        db.session.add(contest)
        db.session.flush()
        db.session.add(ContestProblem(contest_id=contest.id, problem_id=prob.id, alias="A", display_order=0))
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=user.id))
        db.session.commit()
        cid = contest.id

    client = app.test_client()
    client.post("/login", data={"username": "r17contestant", "password": "StrongPass123!"})
    sentinel_code = "int r17_preserved_code = 42;"
    resp = client.post(
        f"/contest/{cid}/submit/A",
        data={"language": "nonexistent_lang", "code": sentinel_code},
    )
    assert resp.status_code == 200
    assert sentinel_code in resp.get_data(as_text=True)


def test_r17_ranklist_respects_start_and_end_window(tmp_path):
    app = _make_app(tmp_path)
    with app.app_context():
        user = User(username="r17ranker", email="r17r@example.com", role="user")
        user.set_password("StrongPass123!")
        prob = Problem(title="R17 Rank P", description="desc", is_public=True)
        db.session.add_all([user, prob])
        db.session.flush()
        now = utc_now()
        contest = Contest(
            title="R17 Rank Contest",
            start_time=now - timedelta(minutes=30),
            end_time=now + timedelta(minutes=30),
            is_public=True,
            created_by=user.id,
        )
        db.session.add(contest)
        db.session.flush()
        db.session.add(ContestProblem(contest_id=contest.id, problem_id=prob.id, alias="A", display_order=0))
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=user.id))
        db.session.add(
            Submission(
                user_id=user.id,
                problem_id=prob.id,
                contest_id=contest.id,
                language="python",
                code="print(1)",
                status="AC",
                submitted_at=now - timedelta(minutes=60),
            )
        )
        db.session.commit()
        rl = contest.get_ranklist()
        assert len(rl) == 1
        assert rl[0]["solved"] == 0


def test_r17_i18n_catalogs_symmetric_and_400_429_handlers(tmp_path):
    with open("app/i18n/catalogs.json", encoding="utf-8") as f:
        cats = json.load(f)
    assert set(cats["en"].keys()) == set(cats["zh-CN"].keys())
    assert "error.too_many_requests" in cats["en"]
    assert "admin.testcase_upload_rejected" in cats["en"]

    app = _make_app(tmp_path)
    assert 400 in app.error_handler_spec[None]
    assert 429 in app.error_handler_spec[None]
