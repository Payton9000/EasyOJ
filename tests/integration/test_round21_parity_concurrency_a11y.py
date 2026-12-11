import io
import json
import os
import re
import shutil
import sys
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

from app import db
from app.judge.admission import check_submission_admission
from app.judge.comparator import Comparator
from app.judge.languages import _java_memory_budget, _java_runtime_options
from app.judge.sandbox import _resolve_allow_paths
from app.judge.sandbox_linux import LinuxSandboxRunner, _build_command, is_supported as linux_sandbox_supported
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.backup import create_backup, list_backups
from app.utils.logging_utils import request_id_var


def test_comparator_strict_ascii_whitespace_and_streaming_memory():
    comp = Comparator()
    assert comp.compare("1 \t\r\n\r\n", "1\n") is True
    assert comp.compare("1\u3000\n", "1\n") is False
    assert comp.compare("1\x0c\n", "1\n") is False
    assert comp.compare("1\u00a0\n", "1\n") is False
    assert comp.compare("a\r\n\r\nb\r\n", "a\n\nb") is True

    # Streaming early exit on line-1 mismatch avoids materializing full 4 MiB line list
    big_u = "WRONG\n" + ("1234567890\n" * 200_000)
    big_e = "RIGHT\n" + ("1234567890\n" * 200_000)
    tracemalloc.start()
    try:
        assert comp.compare(big_u, big_e) is False
        _, peak = tracemalloc.get_traced_memory()
        assert peak < 512 * 1024
    finally:
        tracemalloc.stop()


def test_linux_sandbox_inner_prlimit_and_error_cleanup(monkeypatch, tmp_path):
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux only")
    if not linux_sandbox_supported():
        pytest.skip("bwrap not installed")

    cmd = _build_command(
        ["/bin/true"],
        str(tmp_path),
        {},
        "cpp",
        1000,
        128,
        max_file_bytes=1024 * 1024,
        max_processes=8,
    )
    sep_idx = cmd.index("--")
    assert cmd[0].endswith("bwrap")
    if any("prlimit" in part for part in cmd):
        prlimit_idx = next(i for i, p in enumerate(cmd) if "prlimit" in p)
        assert prlimit_idx > sep_idx
        assert "--nproc=8:8" in cmd

    # Java omits --as and --nproc
    java_cmd = _build_command(["/usr/bin/java"], str(tmp_path), {}, "java", 1000, 128, max_processes=8)
    assert not any(p.startswith("--nproc=") for p in java_cmd)
    assert not any(p.startswith("--as=") for p in java_cmd)

    # Error in _build_command leaves zero stale stdin files
    import app.judge.sandbox_linux as sl

    def _boom(*_a, **_k):
        raise sl.SandboxError("boom")

    monkeypatch.setattr(sl, "_build_command", _boom)
    runner = LinuxSandboxRunner({"SANDBOX_MAX_PROCESSES": 8})
    with pytest.raises(sl.SandboxError):
        runner.run(["/bin/true"], str(tmp_path), "hello", 1000, 128, {}, "cpp")
    assert list(tmp_path.iterdir()) == []


def test_linux_sandbox_post_exit_workspace_quota_parity(tmp_path):
    if not sys.platform.startswith("linux") or not linux_sandbox_supported():
        pytest.skip("Linux bwrap required")
    script = tmp_path / "spam.py"
    script.write_text("for i in range(15):\n    open(f'f{i}.txt', 'w').write('x')\n", encoding="utf-8")
    runner = LinuxSandboxRunner(
        {
            "SANDBOX_MAX_PROCESSES": 8,
            "SANDBOX_MAX_WORKSPACE_FILES": 5,
            "SANDBOX_MAX_WORKSPACE_BYTES": 64 * 1024 * 1024,
        }
    )
    res = runner.run([sys.executable, str(script)], str(tmp_path), "", 2000, 256, {"python": sys.executable}, "python")
    assert res["status"] == "OLE"
    assert res["workspace_files"] > 5


def test_windows_venv_pyvenv_cfg_allow_paths_and_java_small_budget(tmp_path):
    base_py = tmp_path / "BasePython"
    (base_py / "Lib").mkdir(parents=True)
    (base_py / "DLLs").mkdir(parents=True)
    venv_dir = tmp_path / ".venv"
    scripts_dir = venv_dir / "Scripts"
    scripts_dir.mkdir(parents=True)
    py_exe = scripts_dir / "python.exe"
    py_exe.write_bytes(b"")
    (venv_dir / "pyvenv.cfg").write_text(f"home = {base_py}\ninclude-system-site-packages = false\n", encoding="utf-8")

    paths = _resolve_allow_paths(str(tmp_path), {"python": str(py_exe)}, "python")
    assert str(base_py) in paths
    assert str(base_py / "Lib") in paths
    assert str(base_py / "DLLs") in paths

    for limit in (16, 24, 32, 40, 48, 64, 128, 256):
        heap, meta, code = _java_memory_budget(limit)
        native = min(24, max(8, limit // 8)) if limit >= 40 else max(2, min(8, limit // 5))
        assert heap + meta + code + native <= limit
    opts48 = _java_runtime_options(48)
    assert "-Xms8m" in opts48 and "-Xmx16m" in opts48


def test_admission_single_query_and_lock_free_notify(app):
    with app.app_context():
        u = User(username="adm_u1", email="adm_u1@example.com")
        u.set_password("StrongPass123!")
        p = Problem(title="AdmP", description="d", time_limit=1000, memory_limit=128)
        db.session.add_all([u, p])
        db.session.commit()
        uid = u.id

        queries = []

        def _count_sql(_conn, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith("SELECT"):
                queries.append(statement)

        event.listen(db.engine, "before_cursor_execute", _count_sql)
        try:
            decision = check_submission_admission(uid)
        finally:
            event.remove(db.engine, "before_cursor_execute", _count_sql)
        assert decision.accepted is True
        assert len(queries) == 1

        # Verify notify_new_task runs after _state_lock release
        sub = Submission(user_id=u.id, problem_id=p.id, language="python", code="print(1)", status="Pending")
        db.session.add(sub)
        db.session.commit()
        eng = app.judge_engine
        notified_unlocked = []

        def _check_notify():
            # Probe from another thread: if current thread still held _state_lock, acquire(blocking=False) would fail
            import threading

            res = []

            def _probe():
                acquired = eng._state_lock.acquire(blocking=False)
                if acquired:
                    eng._state_lock.release()
                res.append(acquired)

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2)
            notified_unlocked.append(res[0] if res else False)

        orig_notify = eng.notify_new_task
        eng.notify_new_task = _check_notify
        try:
            assert eng.submit_judge_task(sub.id) is True
            assert notified_unlocked == [True]
        finally:
            eng.notify_new_task = orig_notify


def test_upload_testcase_outside_lock_and_no_double_counting(app, client, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "BASE_DIR", str(tmp_path))
    monkeypatch.setitem(app.config, "TESTCASE_MAX_GLOBAL_BYTES", 32)
    monkeypatch.setitem(app.config, "TESTCASE_MAX_PROBLEM_BYTES", 32)
    monkeypatch.setitem(app.config, "TESTCASE_MIN_FREE_SPACE_BYTES", 0)
    with app.app_context():
        admin = User(username="up_admin", email="up_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        prob = Problem(title="UpP", description="d", time_limit=1000, memory_limit=128)
        db.session.add_all([admin, prob])
        db.session.commit()
        pid = prob.id

    login_resp = client.post("/login", data={"username": "up_admin", "password": "StrongPass123!"}, follow_redirects=False)
    assert login_resp.status_code == 302

    import app.web.admin as admin_mod

    orig_save = admin_mod._save_upload_stream
    lock_states = []

    def _wrapped_save(*args, **kwargs):
        lock_states.append(admin_mod._TESTCASE_UPLOAD_LOCK.locked())
        return orig_save(*args, **kwargs)

    monkeypatch.setattr(admin_mod, "_save_upload_stream", _wrapped_save)

    # Exactly 32 bytes total (16 + 16) would fail if double-counted
    resp = client.post(
        f"/admin/problem/{pid}/upload_testcase",
        data={
            "input_file": (io.BytesIO(b"1234567890123456"), "1.in"),
            "output_file": (io.BytesIO(b"abcdefghijklmnop"), "1.out"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert lock_states and all(locked is False for locked in lock_states)
    tc_dir = tmp_path / "data" / "problems" / str(pid) / "testcases"
    assert (tc_dir / "1.in").read_bytes() == b"1234567890123456"
    assert (tc_dir / "1.out").read_bytes() == b"abcdefghijklmnop"


def test_importer_symlink_guard_and_backup_free_space_collision(tmp_path, monkeypatch):
    from problem_bank.importer import _write_case_files, repair_legacy_problem_data

    # Symlink testcase dir must be rejected
    outside = tmp_path / "outside"
    outside.mkdir()
    prob_dir = tmp_path / "data" / "problems" / "7"
    prob_dir.mkdir(parents=True)
    (prob_dir / "testcases").symlink_to(outside)

    class _Case:
        input_data = "1\n"
        expected_output = "1\n"

    with pytest.raises(Exception):
        _write_case_files(tmp_path, 7, [_Case()])

    # Backup free space precheck + same-second collision
    db_file = tmp_path / "app.db"
    import sqlite3

    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    backup_dir = tmp_path / "backups"
    uri = f"sqlite:///{db_file}"
    fixed_now = datetime(2026, 12, 11, 5, 0, 0, tzinfo=timezone.utc)

    r1 = create_backup(uri, backup_dir, now=fixed_now)
    r2 = create_backup(uri, backup_dir, now=fixed_now)
    assert r1.created is True and r2.created is True
    assert r1.path != r2.path
    assert r2.path.name.endswith("-01.db")
    assert len(list_backups(backup_dir)) == 2

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(100, 99, 1))
    r3 = create_backup(uri, backup_dir, min_free_bytes=1024 * 1024, now=fixed_now)
    assert r3.created is False
    assert "free disk space" in r3.reason


def test_frontend_csp_nonce_request_id_live_refresh_and_a11y(app, client):
    # 1. Per-request unique CSP nonce + X-Request-ID propagation + teardown reset
    r1 = client.get("/problems", headers={"X-Request-ID": "req-abc-123"})
    r2 = client.get("/problems", headers={"X-Request-ID": "bad value!@# with spaces"})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers.get("X-Request-ID") == "req-abc-123"
    assert r2.headers.get("X-Request-ID") != "bad value!@# with spaces"
    assert request_id_var.get("-") == "-"

    csp1 = r1.headers.get("Content-Security-Policy", "")
    csp2 = r2.headers.get("Content-Security-Policy", "")
    assert "'unsafe-inline'" not in csp1 and "'unsafe-inline'" not in csp2
    m1 = re.search(r"'nonce-([^']+)'", csp1)
    m2 = re.search(r"'nonce-([^']+)'", csp2)
    assert m1 and m2 and m1.group(1) != m2.group(1)
    assert f'<meta name="csp-nonce" content="{m1.group(1)}">' in r1.get_data(as_text=True)

    # 2. CodeMirror CSP nonce wiring & source/dist CSS parity
    assert Path("frontend/src/editor.css").read_text(encoding="utf-8") == Path(
        "app/static/vendor/codemirror/easyoj-editor.css"
    ).read_text(encoding="utf-8")
    assert "cspNonce" in Path("frontend/src/editor.mjs").read_text(encoding="utf-8")
    assert "cspNonce" in Path("app/static/vendor/codemirror/easyoj-editor.js").read_text(encoding="utf-8")
    assert "cspNonce" in Path("app/static/js/code_workspace.js").read_text(encoding="utf-8")

    # 3. Zero bare <meta http-equiv="refresh"> outside <noscript> across all templates
    for tpl in Path("app/templates").rglob("*.html"):
        text = tpl.read_text(encoding="utf-8")
        cleaned = re.sub(r"<noscript>.*?</noscript>", "", text, flags=re.DOTALL | re.IGNORECASE)
        assert 'http-equiv="refresh"' not in cleaned.lower(), f"Bare meta refresh in {tpl}"

    # 4. Admin /judge_status.json endpoint & admin_judge_status.js contract
    with app.app_context():
        admin = User(username="js_admin", email="js_admin@example.com", role="admin")
        admin.set_password("StrongPass123!")
        db.session.add(admin)
        db.session.commit()
    login_resp = client.post("/login", data={"username": "js_admin", "password": "StrongPass123!"}, follow_redirects=False)
    assert login_resp.status_code == 302

    rj = client.get("/admin/judge_status.json")
    assert rj.status_code == 200
    assert "no-store" in rj.headers.get("Cache-Control", "")
    payload = rj.get_json()
    for key in ("service_health", "judge_observability", "active_task_list", "queued_task_list", "recent_tasks"):
        assert key in payload

    js_src = Path("app/static/js/admin_judge_status.js").read_text(encoding="utf-8")
    for token in ("visibilitychange", "AbortController", "inFlight", "aria-pressed"):
        assert token in js_src
    assert "innerHTML" not in js_src

    # 5. WCAG 2.1 AA: skip-link, #main-content, single <h1> on admin pages, 100% i18n parity
    html_home = r1.get_data(as_text=True)
    assert 'class="skip-link"' in html_home
    assert 'id="main-content"' in html_home
    admin_dash = client.get("/admin/").get_data(as_text=True)
    assert len(re.findall(r"<h1\b", admin_dash)) == 1

    catalogs = json.loads(Path("app/i18n/catalogs.json").read_text(encoding="utf-8"))
    assert set(catalogs["en"].keys()) == set(catalogs["zh-CN"].keys())
