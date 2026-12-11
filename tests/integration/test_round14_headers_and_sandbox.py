import ast
import os
import subprocess
import sys
import warnings
from pathlib import Path
from unittest.mock import patch

import pytest

from app import create_app, db
from app.judge.compiler import Compiler
from app.judge.executor import Executor
from app.judge.practice import _java_has_package_declaration
from app.judge.sandbox_linux import BatchSandboxPool, LinuxSandboxRunner
from app.models import Problem, User
from app.utils.file_utils import create_judge_workspace


@pytest.fixture
def r14_app():
    app = create_app("testing", start_judge_engine=False)
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["SANDBOX_ENABLED"] = False
    app.config["JUDGE_REQUIRE_SANDBOX"] = False
    with app.app_context():
        db.drop_all()
        db.create_all()
        user = User(username="r14user", email="r14@example.com", role="user")
        user.set_password("StrongPass!2026")
        admin = User(username="r14admin", email="r14admin@example.com", role="admin")
        admin.set_password("AdminPass!2026")
        db.session.add_all([user, admin])
        db.session.commit()
    return app


def test_security_headers_and_cache_control(r14_app):
    client = r14_app.test_client()

    # Public routes + API + 404 all carry baseline security headers
    for path in ("/", "/login", "/api/problems", "/nonexistent-r14-404"):
        resp = client.get(path)
        assert resp.headers.get("X-Content-Type-Options") == "nosniff", path
        assert resp.headers.get("X-Frame-Options") == "DENY", path
        assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin", path
        assert "default-src" in (resp.headers.get("Content-Security-Policy") or ""), path

    # Sensitive unauthenticated routes (auth forms + API) enforce no-store
    for path in ("/login", "/register", "/api/problems"):
        resp = client.get(path)
        assert resp.headers.get("Cache-Control") == "no-store", path
        assert resp.headers.get("Pragma") == "no-cache", path

    # Static assets remain cacheable (never forced to no-store)
    static_resp = client.get("/static/css/site.css")
    assert static_resp.status_code == 200
    assert static_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert "no-store" not in (static_resp.headers.get("Cache-Control") or "")

    # Authenticated user routes and /admin enforce no-store
    login_resp = client.post(
        "/login",
        data={"username": "r14admin", "password": "AdminPass!2026"},
        follow_redirects=False,
    )
    assert login_resp.status_code in (302, 303)
    for path in ("/", "/submissions", "/admin/"):
        resp = client.get(path)
        assert resp.headers.get("Cache-Control") == "no-store", path


def test_cookie_hardening_defaults(r14_app):
    assert r14_app.config.get("SESSION_COOKIE_HTTPONLY") is True
    assert r14_app.config.get("SESSION_COOKIE_SAMESITE") == "Lax"
    assert r14_app.config.get("REMEMBER_COOKIE_HTTPONLY") is True
    assert r14_app.config.get("REMEMBER_COOKIE_SAMESITE") == "Lax"
    assert r14_app.config.get("REMEMBER_COOKIE_SECURE") == r14_app.config.get("SESSION_COOKIE_SECURE")


def test_zero_deprecated_utcnow_calls_across_app():
    repo_root = Path(__file__).resolve().parents[2]
    app_dir = repo_root / "app"
    offenders = []
    for py_file in sorted(app_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("utcnow", "utcfromtimestamp"):
                offenders.append(f"{py_file.relative_to(repo_root)}:{node.lineno}:{node.attr}")
    assert offenders == [], f"Deprecated datetime methods found: {offenders}"


def test_no_utcnow_deprecation_warnings_at_runtime(r14_app):
    from app.utils.rate_limit import LoginRateLimiter

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        limiter = LoginRateLimiter()
        limiter.record_failure("r14-key")
        client = r14_app.test_client()
        client.get("/api/problems")

    utcnow_warns = [
        str(w.message)
        for w in caught
        if issubclass(w.category, DeprecationWarning) and "utcnow" in str(w.message)
    ]
    assert utcnow_warns == []


def test_compiler_handles_non_utf8_and_oversized_stderr(r14_app, tmp_path):
    r14_app.config["MAX_OUTPUT_SIZE"] = 2048
    compiler = Compiler(r14_app)
    src = tmp_path / "main.cpp"
    src.write_text("int main(){return 0;}", encoding="utf-8")

    import io

    huge_non_utf8 = b"\xff\xfe\x80" + (b"E" * 5000)

    class _FakePopen:
        def __init__(self, *args, **kwargs):
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(huge_non_utf8)
            self.returncode = 1
            self.pid = 99999

        def wait(self, timeout=None):
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.judge.compiler.subprocess.Popen", side_effect=_FakePopen):
        res = compiler.compile(str(src), "cpp", str(tmp_path))

    assert res["success"] is False
    assert res["error"].endswith(" [truncated]")
    assert len(res["error"]) <= 2048 + len(" [truncated]") + 16


def test_executor_nonsandbox_ole_and_non_utf8_output(r14_app, tmp_path):
    r14_app.config["MAX_OUTPUT_SIZE"] = 2048
    r14_app.config["COMPILER_PATHS"] = {"python": sys.executable}
    src = tmp_path / "main.py"
    src.write_text(
        "import sys\nsys.stdout.buffer.write(b'\\xff\\xfe' + b'A' * 16384)\nsys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    executor = Executor(r14_app)
    res = executor.execute(str(tmp_path), "python", "", time_limit=3000, memory_limit=256)

    assert res["status"] == "OLE"
    assert len(res["output"]) <= 4096


def test_java_text_block_package_detection():
    safe_code = '''
public class Main {
    static final String DOC = """
        package fake.inside.textblock;
        """;
    public static void main(String[] args) {
        System.out.println(DOC);
    }
}
'''
    bad_code = '''
package real.pkg;
public class Main {
    public static void main(String[] args) {}
}
'''
    assert _java_has_package_declaration(safe_code) is False
    assert _java_has_package_declaration(bad_code) is True


def test_linux_sandbox_cleans_stdin_file_on_popen_failure(tmp_path):
    from app.judge.sandbox_common import SandboxError

    runner = LinuxSandboxRunner({"MAX_OUTPUT_SIZE": 65536})
    work_dir = str(tmp_path)
    with patch("app.judge.sandbox_linux.is_supported", return_value=True), \
         patch("app.judge.sandbox_linux._bwrap_binary", return_value="/usr/bin/bwrap"), \
         patch("app.judge.sandbox_linux.subprocess.Popen", side_effect=OSError("boom")):
        with pytest.raises(SandboxError, match="boom"):
            runner.run(["/bin/true"], work_dir, "hello", 1000, 128, {}, "cpp")

    assert not (tmp_path / "__easyoj_stdin__").exists()


def test_batch_sandbox_pool_cleans_slot_on_init_failure(tmp_path):
    pool = BatchSandboxPool()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    temp_root = tmp_path / "temp_root"
    temp_root.mkdir()
    cfg = {"JUDGE_TEMP_DIR": str(temp_root), "MAX_OUTPUT_SIZE": 65536}

    with patch("app.judge.sandbox_linux.BatchSandboxSession", side_effect=RuntimeError("shim failed")):
        with pytest.raises(RuntimeError, match="shim failed"):
            pool.acquire(cfg, ["/bin/true"], str(work_dir), {}, "cpp", 1000, 128)

    # No leaked _eoj_slot_* dirs and _in_use restored to 0
    leaked = list(temp_root.glob("_eoj_slot_*"))
    assert leaked == []
    assert all(v == 0 for v in pool._in_use.values())


def test_create_judge_workspace_unique_under_rapid_calls(r14_app, tmp_path):
    r14_app.config["BASE_DIR"] = str(tmp_path)
    with r14_app.app_context():
        paths = [create_judge_workspace(42) for _ in range(20)]
    assert len(set(paths)) == 20
    for p in paths:
        assert os.path.isdir(p)
