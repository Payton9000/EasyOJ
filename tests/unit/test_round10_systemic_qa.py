from app.utils.time_utils import utc_now
"""Round 10 systemic QA regression & contract tests."""
from datetime import datetime, timedelta

from app import db
from app.judge.practice import _redact_work_dir
from app.models import Contest, ContestParticipant, ContestProblem, Problem, User


def test_redact_work_dir_strips_host_paths():
    wd = "/home/user/EasyOJ/data/temp/judge_practice_12345_67890"
    raw_cpp = f"{wd}/main.cpp: In function 'int main()':\n{wd}/main.cpp:1:15: error: expected ';'"
    cleaned = _redact_work_dir(raw_cpp, wd)
    assert wd not in cleaned
    assert "/home/user/EasyOJ" not in cleaned
    assert cleaned.startswith("main.cpp:")


def test_api_run_rejects_invisible_unicode_pre_sandbox(app, client):
    with app.app_context():
        u = User(username="r10u_run", email="r10u_run@test.local", role="user", is_active=True)
        u.set_password("UserPass!2026")
        p = Problem(title="R10 Run Prob", description="desc", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([u, p])
        db.session.commit()
        pid = p.id

    client.post("/login", data={"username": "r10u_run", "password": "UserPass!2026"}, follow_redirects=True)
    for bad in ("", "   \n\t ", "\ufeff ", "\u200b\u200c\u200d\u2060\n"):
        resp = client.post(f"/api/run/{pid}", json={"language": "python", "code": bad, "input": ""})
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["data"]["status"] == "Invalid"


def test_contest_problem_guard_redirects_unregistered_and_403s_disqualified(app, client):
    with app.app_context():
        adm = User(username="r10adm_g", email="r10adm_g@test.local", role="admin", is_active=True)
        adm.set_password("AdminPass!2026")
        u_unreg = User(username="r10unreg", email="r10unreg@test.local", role="user", is_active=True)
        u_unreg.set_password("UserPass!2026")
        u_dq = User(username="r10dq", email="r10dq@test.local", role="user", is_active=True)
        u_dq.set_password("UserPass!2026")
        p = Problem(title="R10 Guard Prob", description="desc", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add_all([adm, u_unreg, u_dq, p])
        db.session.commit()

        now = utc_now()
        c = Contest(
            title="R10 Guard Contest",
            description="desc",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            is_public=True,
            created_by=adm.id,
        )
        db.session.add(c)
        db.session.commit()
        db.session.add(ContestProblem(contest_id=c.id, problem_id=p.id, alias="A", display_order=0))
        db.session.add(ContestParticipant(contest_id=c.id, user_id=u_dq.id, is_disqualified=True))
        db.session.commit()
        cid = c.id

    with client.session_transaction() as sess:
        sess["locale"] = "en"
    client.post("/login", data={"username": "r10unreg", "password": "UserPass!2026"}, follow_redirects=True)
    r_unreg = client.get(f"/contest/{cid}/problem/A", follow_redirects=False)
    assert r_unreg.status_code == 302
    assert f"/contest/{cid}" in r_unreg.headers["Location"]
    r_followed = client.get(f"/contest/{cid}/problem/A", follow_redirects=True)
    assert "Please register for this contest before viewing its problems." in r_followed.get_data(as_text=True)

    client.post("/logout", follow_redirects=True)
    client.post("/login", data={"username": "r10dq", "password": "UserPass!2026"}, follow_redirects=True)
    r_dq = client.get(f"/contest/{cid}/problem/A", follow_redirects=False)
    assert r_dq.status_code == 403


def test_admin_problems_newest_first_on_page_1(app, client):
    with app.app_context():
        adm = User(username="r10adm_p", email="r10adm_p@test.local", role="admin", is_active=True)
        adm.set_password("AdminPass!2026")
        db.session.add(adm)
        for i in range(25):
            db.session.add(
                Problem(title=f"Older Problem {i:02d}", description="desc", is_public=True, time_limit=1000, memory_limit=256)
            )
        newest = Problem(title="Brand New R10 Problem", description="desc", is_public=True, time_limit=1000, memory_limit=256)
        db.session.add(newest)
        db.session.commit()

    client.post("/login", data={"username": "r10adm_p", "password": "AdminPass!2026"}, follow_redirects=True)
    resp = client.get("/admin/problems")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Brand New R10 Problem" in html
    assert html.index("Brand New R10 Problem") < html.index("Older Problem 24")
