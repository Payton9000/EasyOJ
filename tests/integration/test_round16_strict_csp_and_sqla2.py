import ast
import re
from pathlib import Path

import pytest

from app import create_app, db
from app.models import Problem, Submission, User


@pytest.fixture
def r16_app():
    app = create_app("testing", start_judge_engine=False)
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.drop_all()
        db.create_all()
        u = User(username="r16user", email="r16@example.com", role="user")
        u.set_password("UserPass!2026")
        admin = User(username="r16admin", email="r16admin@example.com", role="admin")
        admin.set_password("AdminPass!2026")
        p = Problem(title="R16 Problem", description="desc", is_public=True)
        db.session.add_all([u, admin, p])
        db.session.flush()
        sub = Submission(user_id=u.id, problem_id=p.id, language="python", code="print(1)", status="Queued")
        db.session.add(sub)
        db.session.commit()
        app._r16_ids = (u.id, p.id, sub.id)
    return app


def test_zero_inline_scripts_or_event_handlers_across_all_templates():
    repo_root = Path(__file__).resolve().parents[2]
    templates_dir = repo_root / "app" / "templates"
    offenders = []
    for html_file in sorted(templates_dir.rglob("*.html")):
        content = html_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(content.splitlines(), 1):
            if re.search(r"<script(?![^>]*\bsrc=)", line, re.I):
                offenders.append(f"{html_file.relative_to(repo_root)}:{lineno}:inline-script")
            if re.search(r"\bon[a-z]+\s*=", line, re.I):
                offenders.append(f"{html_file.relative_to(repo_root)}:{lineno}:inline-event")
    assert offenders == [], f"Inline JS found in templates: {offenders}"


def test_strict_csp_disallows_unsafe_inline_scripts(r16_app):
    client = r16_app.test_client()
    for path in ("/", "/login", "/api/problems", "/nonexistent-r16"):
        resp = client.get(path)
        csp = resp.headers.get("Content-Security-Policy") or ""
        m = re.search(r"script-src\s+([^;]+)", csp)
        assert m is not None, f"Missing script-src in CSP on {path}: {csp}"
        script_src = m.group(1)
        assert "'self'" in script_src
        assert "'unsafe-inline'" not in script_src, f"unsafe-inline leaked in script-src: {csp}"


def test_external_js_assets_and_templates_render_cleanly(r16_app):
    u_id, p_id, sub_id = r16_app._r16_ids
    client = r16_app.test_client()

    # Static JS assets served cleanly
    for js_path in ("/static/js/site.js", "/static/js/admin.js", "/static/js/submission_detail.js"):
        r = client.get(js_path)
        assert r.status_code == 200, js_path

    # Error page uses data-action="history-back" and zero onclick
    r404 = client.get("/does-not-exist-r16")
    assert r404.status_code == 404
    err_html = r404.get_data(as_text=True)
    assert 'data-action="history-back"' in err_html
    assert "onclick=" not in err_html

    # Submission detail uses submission_detail.js + data-submission-poll-url
    client.post("/login", data={"username": "r16user", "password": "UserPass!2026"})
    rsub = client.get(f"/submission/{sub_id}")
    assert rsub.status_code == 200
    sub_html = rsub.get_data(as_text=True)
    assert "submission_detail.js" in sub_html
    assert 'data-submission-should-poll="true"' in sub_html
    assert "<script>" not in sub_html


def test_zero_legacy_sqlalchemy_query_get_across_app():
    repo_root = Path(__file__).resolve().parents[2]
    offenders = []
    for py_file in sorted((repo_root / "app").rglob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(src.splitlines(), 1):
            if re.search(r"\.query\.(get_or_404|get)\(", line):
                offenders.append(f"{py_file.relative_to(repo_root)}:{lineno}")
    assert offenders == [], f"Legacy SQLAlchemy Query.get calls remain: {offenders}"


def test_zero_utcnow_across_app_and_scripts():
    repo_root = Path(__file__).resolve().parents[2]
    offenders = []
    for folder in ("app", "scripts"):
        for py_file in sorted((repo_root / folder).rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in ("utcnow", "utcfromtimestamp"):
                    offenders.append(f"{py_file.relative_to(repo_root)}:{node.lineno}:{node.attr}")
    assert offenders == [], f"Deprecated datetime methods found: {offenders}"
