"""Round 20 regression tests: cross-platform judge, frontend perf/a11y/polling, logging, pagination & schema v5."""
import logging
from pathlib import Path
import sqlite3
import sys

import pytest

from app import create_app, db
from app.judge.executor import Executor
from app.judge.languages import DEFAULT_LANGUAGE_SPECS
from app.utils.logging_utils import (
    ContextFilter,
    RedactingFilter,
    configure_logging,
    redact_sensitive_text,
    request_id_var,
    sanitize_request_id,
    submission_id_var,
)
from app.utils.startup_maintenance import run_app_schema_migrations


def test_shim_c_ipc_isolation_signal_exit_code_and_java_basename():
    src = Path("app/judge/easyoj_shim.c").read_text(encoding="utf-8")
    assert "is_java_exec(" in src
    assert 'strstr(c_argv[0], "java")' not in src
    assert "if (in_fd < 0) return -1;" in src
    assert "setpgid(pid, pid);" in src
    assert "exit_code = -term_sig;" in src
    assert 'open("/dev/null", O_RDWR | O_CLOEXEC)' in src


def test_java_compile_args_include_utf8_encoding():
    args = DEFAULT_LANGUAGE_SPECS["java"]["compile_args"]
    assert "-encoding" in args
    assert "UTF-8" in args


def test_executor_nonsandbox_large_stdin_does_not_deadlock(app, tmp_path):
    with app.app_context():
        app.config["SANDBOX_ENABLED"] = False
        app.config["JUDGE_REQUIRE_SANDBOX"] = False
        app.config["COMPILER_PATHS"] = {"python": sys.executable}
        script = tmp_path / "main.py"
        script.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
        exe = Executor(app)
        big_input = "A" * (256 * 1024)
        res = exe.execute(str(tmp_path), "python", big_input, time_limit=200, memory_limit=128)
        assert res["status"] == "TLE"


def test_sandbox_linux_pool_fidelity_and_chunking_guards():
    src = Path("app/judge/sandbox_linux.py").read_text(encoding="utf-8")
    assert "session.memory_limit_mb = eff_mem" in src
    assert "session.max_bytes = int(" in src
    assert "with os.scandir(path) as it:" in src
    assert "def close(self, tainted=False):" in src
    assert "max_frame = 48 * 1024 * 1024" in src


def test_sandbox_windows_live_ole_and_post_exit_workspace_check():
    src = Path("app/judge/sandbox.py").read_text(encoding="utf-8")
    assert "GetFileSizeEx" in src
    assert "_temp_output_exceeded" in src
    assert "final_ws_bytes, final_ws_files, final_ws_exceeded = _workspace_usage(" in src
    assert "_HARDENED_PATHS_LOCK" in src


def test_frontend_perf_polling_wcag_and_i18n_contracts():
    ws_js = Path("app/static/js/code_workspace.js").read_text(encoding="utf-8")
    assert "syncLineNumberScroll" in ws_js
    assert "{ passive: true }" in ws_js
    assert "event.isComposing" in ws_js
    assert "event.metaKey" in ws_js
    assert "evictOtherDrafts" in ws_js

    poll_js = Path("app/static/js/submission_detail.js").read_text(encoding="utf-8")
    assert "visibilitychange" in poll_js
    assert "MAX_BACKOFF_MS = 30000" in poll_js
    assert "response.status === 401 || response.status === 403 || response.status === 404" in poll_js
    assert "inFlight" in poll_js

    site_css = Path("app/static/css/site.css").read_text(encoding="utf-8")
    cm_css = Path("app/static/vendor/codemirror/easyoj-editor.css").read_text(encoding="utf-8")
    assert "#475467" in site_css
    assert "#475467" in cm_css
    assert ".site-header :focus-visible" in site_css

    contest_prob_tpl = Path("app/templates/contests/problem_detail.html").read_text(encoding="utf-8")
    assert "<main" not in contest_prob_tpl

    for tpl_path in (
        "app/templates/problems/list.html",
        "app/templates/problems/_workspace.html",
        "app/templates/contests/detail.html",
    ):
        assert "| capitalize" not in Path(tpl_path).read_text(encoding="utf-8")


def test_livez_endpoint_and_bounded_web_pagination(app, client):
    resp = client.get("/livez")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"

    for route in ("/problems?page=999999999", "/problems?page=-5", "/contests?page=999999999"):
        r = client.get(route)
        assert r.status_code == 200


def test_logging_utils_redaction_and_context_filters():
    assert sanitize_request_id("req-123_abc.1") == "req-123_abc.1"
    assert sanitize_request_id("bad\r\ninjection") is None
    redacted = redact_sensitive_text("password=SuperSecret123 Authorization: Bearer tok_xyz session_token=abcdef")
    assert "SuperSecret123" not in redacted
    assert "tok_xyz" not in redacted
    assert "abcdef" not in redacted
    assert "[REDACTED]" in redacted

    tok_req = request_id_var.set("req-42")
    tok_sub = submission_id_var.set("sub-99")
    try:
        rec = logging.LogRecord("test", logging.INFO, __file__, 1, "secret_key=%s", ("mysecret",), None)
        assert ContextFilter().filter(rec)
        assert RedactingFilter().filter(rec)
        assert rec.request_id == "req-42"
        assert rec.submission_id == "sub-99"
        assert "mysecret" not in rec.getMessage()
    finally:
        request_id_var.reset(tok_req)
        submission_id_var.reset(tok_sub)

    root = configure_logging()
    assert getattr(root, "_easyoj_logging_configured", False) is True


def test_schema_v5_covering_indexes_and_uri_query_stripping(tmp_path):
    db_path = tmp_path / "r20_v5.db"
    test_app = create_app(
        "testing",
        start_judge_engine=False,
        config_overrides={"SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}?timeout=15"},
    )
    with test_app.app_context():
        run_app_schema_migrations(f"sqlite:///{db_path}?timeout=15", timeout_seconds=5)
    con = sqlite3.connect(str(db_path))
    try:
        ver = con.execute("SELECT version FROM easyoj_schema_meta WHERE name='application'").fetchone()[0]
        assert ver >= 5
        idx_names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_submission_contest_ranklist" in idx_names
        assert "idx_judge_task_status_completed" in idx_names
        assert "idx_submission_problem_submitted_at" in idx_names
        assert "idx_submission_status_submitted_at" in idx_names
    finally:
        con.close()
