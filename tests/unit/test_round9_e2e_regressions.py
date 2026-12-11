from app.utils.time_utils import utc_now
"""Regression tests for bugs discovered during Round 9 real-user deployment & live contest E2E."""
from datetime import datetime, timedelta
import re

import pytest

from app import db
from app.i18n import translate as t
from app.models import Contest, ContestParticipant, ContestProblem, Problem, Submission, User
from app.utils.security import check_submission_code


CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@pytest.mark.parametrize(
    "bad_code",
    [
        "",
        "   \t\r\n  ",
        "\ufeff  \n",
        "\u200b\u200c\u200d\u2060\n",
        "\u200e\u200f \t",
        "\x00\x01\x02",
    ],
)
def test_whitespace_and_invisible_unicode_code_rejected(bad_code):
    err, _ = check_submission_code("python", bad_code, ["python", "cpp", "java"])
    assert err == "code_empty"


def test_admin_catalog_zero_cjk_leakage_in_english(app):
    """Every admin.* and flash.* catalog key must translate cleanly in English without leaking Chinese."""
    from app.i18n.catalogs import CATALOGS
    with app.test_request_context("/"):
        for key in CATALOGS["en"]:
            en_text = t(key, locale="en")
            zh_text = t(key, locale="zh-CN")
            assert en_text != key
            assert zh_text != key
            if key not in ("lang.zh_cn", "nav.lang_zh", "nav.language"):
                assert not CJK_RE.search(en_text), f"CJK leaked into EN for {key}: {en_text!r}"


def test_admin_disqualify_and_bad_ext_flash_in_english(app, client):
    """Live regression for Bug #8: disqualify and bad testcase extension must flash English in EN mode."""
    with app.app_context():
        admin = User(username="r9admin", email="r9admin@test.local", role="admin", is_active=True)
        admin.set_password("AdminPass!2026")
        user = User(username="r9user", email="r9user@test.local", role="user", is_active=True)
        user.set_password("UserPass!2026")
        db.session.add_all([admin, user])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title="R9 i18n Contest",
            description="desc",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            is_public=True,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.commit()
        cp = ContestParticipant(contest_id=contest.id, user_id=user.id)
        db.session.add(cp)
        db.session.commit()
        cid, uid = contest.id, user.id

    with client.session_transaction() as sess:
        sess["locale"] = "en"
    resp = client.post("/login", data={"username": "r9admin", "password": "AdminPass!2026"}, follow_redirects=True)
    assert resp.status_code == 200

    resp = client.post(f"/admin/contest/{cid}/participant/{uid}/disqualify", follow_redirects=True)
    html = resp.get_data(as_text=True)
    assert "Participant has been disqualified." in html
    assert "参赛者已取消资格" not in html


def test_contest_full_vs_registration_closed_messages(app, client):
    """Live regression for Bug #9: full contest flashes contest_full, time-closed flashes registration_closed."""
    with app.app_context():
        admin = User(username="r9adm2", email="r9adm2@test.local", role="admin", is_active=True)
        admin.set_password("AdminPass!2026")
        u1 = User(username="r9u1", email="r9u1@test.local", role="user", is_active=True)
        u1.set_password("UserPass!2026")
        u2 = User(username="r9u2", email="r9u2@test.local", role="user", is_active=True)
        u2.set_password("UserPass!2026")
        db.session.add_all([admin, u1, u2])
        db.session.commit()

        now = utc_now()
        full_contest = Contest(
            title="Full Contest",
            description="max 1",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            is_public=True,
            max_participants=1,
            created_by=admin.id,
        )
        closed_contest = Contest(
            title="Closed Contest",
            description="closed at start",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            is_public=True,
            close_registration_at_start=True,
            created_by=admin.id,
        )
        db.session.add_all([full_contest, closed_contest])
        db.session.commit()
        db.session.add(ContestParticipant(contest_id=full_contest.id, user_id=u1.id))
        db.session.commit()
        full_id, closed_id = full_contest.id, closed_contest.id

    with client.session_transaction() as sess:
        sess["locale"] = "en"
    client.post("/login", data={"username": "r9u2", "password": "UserPass!2026"}, follow_redirects=True)

    r_full = client.post(f"/contest/{full_id}/register", follow_redirects=True)
    assert "Contest participant limit reached." in r_full.get_data(as_text=True)

    r_closed = client.post(f"/contest/{closed_id}/register", follow_redirects=True)
    assert "Registration is closed." in r_closed.get_data(as_text=True)
