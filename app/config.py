from contextlib import suppress
from datetime import timedelta
import copy, os, secrets, shutil, sys
BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None
if load_dotenv is not None:
    load_dotenv(os.path.join(BASE_DIR, '.env'), override=False, interpolate=False)
_CPP_PORTABILITY_FLAGS = ['-fno-canonical-system-headers', '-pipe'] if os.name == 'nt' or sys.platform.startswith('linux') else ['-pipe']
_CPP_SAFETY_FLAGS = (
    ['-ftemplate-depth=128', '-ferror-limit=20', '-fconstexpr-depth=128', '-fconstexpr-steps=1000000']
    if sys.platform == 'darwin'
    else ['-ftemplate-depth=128', '-fmax-errors=20', '-fconstexpr-depth=128', '-fconstexpr-ops-limit=1000000', '-fconstexpr-loop-limit=65536']
)
DEFAULT_LANGUAGE_SPECS = {
    'cpp': {'name': 'C++', 'file_ext': '.cpp', 'source_file': 'main.cpp', 'compiler_key': 'g++', 'compile_args': ['{source}', '-o', '{output}', *_CPP_PORTABILITY_FLAGS, *_CPP_SAFETY_FLAGS, '-O2', '-std=c++17'], 'output_name': 'main.exe', 'run_args': ['{executable}']},
    'java': {'name': 'Java', 'file_ext': '.java', 'source_file': 'Main.java', 'compiler_key': 'javac', 'compile_args': ['-J-Xms16m', '-J-Xmx256m', '-J-XX:+UseSerialGC', '-J-XX:ActiveProcessorCount=1', '-encoding', 'UTF-8', '{source}'], 'run_tool_key': 'java', 'run_args': ['{runtime}', '-cp', '{classpath}', 'Main']},
    'python': {'name': 'Python', 'file_ext': '.py', 'source_file': 'main.py', 'interpreter_key': 'python', 'compile_args': None, 'run_args': ['{interpreter}', '{source}']},
}
MAX_WORKER_LIMIT = 256
def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
def _env_int(name, default, lo=None, hi=None, environ=None):
    val = _safe_int((os.environ if environ is None else environ).get(name), default)
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val
def _env_bool(name, default=True):
    raw = os.environ.get(name)
    if raw is None:
        return bool(default)
    normalized = str(raw).strip().lower()
    if normalized in ('1', 'true', 'yes', 'on'):
        return True
    if normalized in ('0', 'false', 'no', 'off'):
        return False
    return bool(default)
def _has_jdk_executables(directory):
    if not directory or not os.path.isdir(directory):
        return False
    suffix = '.exe' if os.name == 'nt' else ''
    for tool in ('javac', 'java'):
        exe = os.path.join(directory, tool + suffix)
        if not os.path.isfile(exe):
            return False
        if os.name != 'nt' and not os.access(exe, os.X_OK):
            return False
    return True
def _find_jdk_bin(base_dir):
    for direct in (
        os.path.join(base_dir, 'toolchain', 'jdk', 'bin'),
        os.path.join(base_dir, 'toolchain', 'jdk', 'Contents', 'Home', 'bin'),
    ):
        if _has_jdk_executables(direct):
            return direct
    jdk_root = os.path.join(base_dir, 'toolchain', 'jdk')
    if os.path.isdir(jdk_root):
        with suppress(OSError):
            for name in sorted(os.listdir(jdk_root)):
                for cand in (
                    os.path.join(jdk_root, name, 'bin'),
                    os.path.join(jdk_root, name, 'Contents', 'Home', 'bin'),
                ):
                    if _has_jdk_executables(cand):
                        return cand
    if os.name != 'nt':
        java_home = (os.environ.get('JAVA_HOME') or '').strip()
        if java_home and _has_jdk_executables(os.path.join(java_home, 'bin')):
            return os.path.join(java_home, 'bin')
        javac = shutil.which('javac')
        if javac and _has_jdk_executables(os.path.dirname(javac)):
            return os.path.dirname(javac)
        return None
    return os.path.join(base_dir, 'toolchain', 'jdk', 'bin')
def _find_python_exe(base_dir):
    for rel in (('runtime', 'python', 'python.exe'), ('toolchain', 'python', 'python.exe'), ('.venv', 'Scripts', 'python.exe'), ('runtime', 'python', 'bin', 'python3'), ('toolchain', 'python', 'bin', 'python3'), ('.venv', 'bin', 'python')):
        path = os.path.join(base_dir, *rel)
        if os.path.isfile(path):
            return path
    if os.name != 'nt':
        return shutil.which('python3') or shutil.which('python') or (sys.executable if os.path.isfile(sys.executable) else 'python3')
    base_py = os.path.join(getattr(sys, 'base_prefix', sys.prefix), 'python.exe')
    return base_py if os.path.isfile(base_py) else 'python'
def calculate_judge_workers(cpu_count=None, cap=None):
    cpu = max(1, _safe_int(cpu_count, os.cpu_count() or 1))
    if cap is None:
        return min(cpu, MAX_WORKER_LIMIT)
    return min(cpu, max(1, _safe_int(cap, cpu)), MAX_WORKER_LIMIT)
def judge_worker_limits(cpu_count=None, environ=None):
    cpu_workers = calculate_judge_workers(cpu_count)
    worker_cap = _env_int('JUDGE_WORKER_CAP', cpu_workers, lo=1, hi=MAX_WORKER_LIMIT, environ=environ)
    max_workers = _env_int('MAX_JUDGE_WORKERS', cpu_workers, lo=1, hi=worker_cap, environ=environ)
    return (max_workers, worker_cap)
def host_cpu_limit(environ=None):
    return _env_int('JUDGE_HOST_MAX_CPU_PERCENT', 100, lo=1, hi=100, environ=environ)
class Config:
    BASE_DIR = BASE_DIR
    _DEFAULT_EPHEMERAL_SECRET = secrets.token_hex(32)
    SECRET_KEY = os.environ.get('SECRET_KEY') or _DEFAULT_EPHEMERAL_SECRET
    SQLALCHEMY_DATABASE_URI = 'sqlite:///' + os.path.join(BASE_DIR, 'data', 'database.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLITE_BUSY_TIMEOUT_MS = _env_int('SQLITE_BUSY_TIMEOUT_MS', 30000, lo=5000)
    MAX_JUDGE_WORKERS, JUDGE_WORKER_CAP = judge_worker_limits()
    JUDGE_WARM_WORKERS = _env_int('JUDGE_WARM_WORKERS', 4, lo=1, hi=MAX_JUDGE_WORKERS)
    JUDGE_TIMEOUT = 30000
    JUDGE_COMPILE_TIMEOUT_MS = 30000
    JUDGE_COMPILE_MEMORY_MB = 512
    JUDGE_TASK_TIMEOUT_MS = 180000
    JUDGE_QUEUED_TIMEOUT_MS = _env_int('JUDGE_QUEUED_TIMEOUT_MS', 2 * JUDGE_TASK_TIMEOUT_MS, lo=1000, hi=86400000)
    JUDGE_TASK_MAX_RETRIES = 2
    JUDGE_QUEUE_MAXSIZE = _env_int('JUDGE_QUEUE_MAXSIZE', 100, lo=1, hi=1000)
    JUDGE_TOTAL_ACTIVE_MAX = _env_int('JUDGE_TOTAL_ACTIVE_MAX', 100, lo=1, hi=1000)
    JUDGE_USER_ACTIVE_MAX = _env_int('JUDGE_USER_ACTIVE_MAX', 3, lo=1, hi=20)
    JUDGE_HOST_MAX_CPU_PERCENT = host_cpu_limit()
    JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB = _env_int('JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB', 1024, lo=256, hi=32768)
    JUDGE_HOST_BACKOFF_MS = _env_int('JUDGE_HOST_BACKOFF_MS', 1000, lo=100, hi=10000)
    JUDGE_DISPATCH_POLL_MS = _env_int('JUDGE_DISPATCH_POLL_MS', 500, lo=50, hi=10000)
    PRACTICE_RUN_TIMEOUT_MS = _env_int('PRACTICE_RUN_TIMEOUT_MS', 5000, lo=100, hi=20000)
    PRACTICE_RUN_MAX_CONCURRENCY = _env_int('PRACTICE_RUN_MAX_CONCURRENCY', 1, lo=1, hi=2)
    MAX_TIME_LIMIT_MS = 20000
    MAX_MEMORY_LIMIT_MB = _env_int('MAX_MEMORY_LIMIT_MB', 512, lo=1, hi=2048)
    MAX_OUTPUT_SIZE = _env_int('MAX_OUTPUT_SIZE', 64 * 1024, lo=1, hi=4 * 1024 * 1024)
    JUDGE_REQUIRE_SANDBOX = _env_bool('JUDGE_REQUIRE_SANDBOX', True)
    JUDGE_LOG_DIR = os.path.join(BASE_DIR, 'data', 'judge_logs')
    LOG_DIR = os.environ.get('EASYOJ_LOG_DIR') or os.path.join(BASE_DIR, 'data', 'logs')
    SITE_NAME = (os.environ.get('EASYOJ_SITE_NAME') or 'EasyOJ').strip()[:60] or 'EasyOJ'
    BACKUP_ENABLED = _env_bool('BACKUP_ENABLED', True)
    BACKUP_DIR = os.path.join(BASE_DIR, 'data', 'backups')
    BACKUP_KEEP = _env_int('BACKUP_KEEP', 14, lo=1, hi=365)
    BACKUP_INTERVAL_SECONDS = _env_int('BACKUP_INTERVAL_SECONDS', 24 * 3600, lo=600, hi=30 * 24 * 3600)
    RETENTION_INTERVAL_SECONDS = _env_int('RETENTION_INTERVAL_SECONDS', 24 * 3600, lo=600, hi=30 * 24 * 3600)
    TESTCASE_MAX_INPUT_BYTES = _env_int('TESTCASE_MAX_INPUT_BYTES', 4 * 1024 * 1024, lo=1, hi=64 * 1024 * 1024)
    TESTCASE_MAX_OUTPUT_BYTES = _env_int('TESTCASE_MAX_OUTPUT_BYTES', 4 * 1024 * 1024, lo=1, hi=64 * 1024 * 1024)
    _UPLOAD_ENVELOPE_BYTES = TESTCASE_MAX_INPUT_BYTES + TESTCASE_MAX_OUTPUT_BYTES + 64 * 1024
    MAX_CONTENT_LENGTH = _env_int('MAX_CONTENT_LENGTH', _UPLOAD_ENVELOPE_BYTES, lo=max(64 * 1024, _UPLOAD_ENVELOPE_BYTES), hi=256 * 1024 * 1024)
    TESTCASE_MAX_COUNT = _env_int('TESTCASE_MAX_COUNT', 2000, lo=1, hi=10000)
    TESTCASE_MAX_PROBLEM_BYTES = _env_int('TESTCASE_MAX_PROBLEM_BYTES', 64 * 1024 * 1024, lo=1, hi=1024 * 1024 * 1024)
    TESTCASE_MAX_GLOBAL_BYTES = _env_int('TESTCASE_MAX_GLOBAL_BYTES', 512 * 1024 * 1024, lo=1, hi=4 * 1024 * 1024 * 1024)
    TESTCASE_MIN_FREE_SPACE_BYTES = _env_int('TESTCASE_MIN_FREE_SPACE_BYTES', 128 * 1024 * 1024, lo=0, hi=16 * 1024 * 1024 * 1024)
    TESTCASE_UPLOAD_CHUNK_BYTES = _env_int('TESTCASE_UPLOAD_CHUNK_BYTES', 64 * 1024, lo=4096, hi=1024 * 1024)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = _env_bool('SESSION_COOKIE_SECURE', False)
    PERMANENT_SESSION_LIFETIME = timedelta(seconds=_env_int('SESSION_LIFETIME_SECONDS', 8 * 3600, lo=300, hi=7 * 24 * 3600))
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    SECURITY_CSP = os.environ.get(
        'EASYOJ_CSP',
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    )
    LOGIN_MAX_FAILURES = _env_int('LOGIN_MAX_FAILURES', 5, lo=1)
    LOGIN_LOCKOUT_SECONDS = _env_int('LOGIN_LOCKOUT_SECONDS', 60, lo=1)
    LOGIN_FAILURE_WINDOW_SECONDS = _env_int('LOGIN_FAILURE_WINDOW_SECONDS', 300, lo=LOGIN_LOCKOUT_SECONDS)
    LOGIN_RATE_MAX_ENTRIES = _env_int('LOGIN_RATE_MAX_ENTRIES', 10000, lo=100)
    SUBMISSION_RATE_MAX = _env_int('SUBMISSION_RATE_MAX', 30, lo=1)
    SUBMISSION_RATE_WINDOW_SECONDS = _env_int('SUBMISSION_RATE_WINDOW_SECONDS', 60, lo=1)
    SUBMISSION_RATE_MAX_ENTRIES = _env_int('SUBMISSION_RATE_MAX_ENTRIES', 10000, lo=100)
    SANDBOX_ENABLED = _env_bool('SANDBOX_ENABLED', True)
    SANDBOX_APP_CONTAINER = _env_bool('SANDBOX_APP_CONTAINER', True)
    SANDBOX_STRICT_APP_CONTAINER = _env_bool('SANDBOX_STRICT_APP_CONTAINER', os.name == 'nt')
    SANDBOX_PROFILE_NAME = os.environ.get('SANDBOX_PROFILE_NAME', 'EasyOJ.Sandbox')
    SANDBOX_MAX_PROCESSES = _env_int('SANDBOX_MAX_PROCESSES', 8, lo=1, hi=64)
    SANDBOX_MAX_WORKSPACE_BYTES = _env_int('SANDBOX_MAX_WORKSPACE_BYTES', 64 * 1024 * 1024, lo=1, hi=512 * 1024 * 1024)
    SANDBOX_MAX_WORKSPACE_FILES = _env_int('SANDBOX_MAX_WORKSPACE_FILES', 1024, lo=1, hi=10000)
    JUDGE_RESERVED_MEMORY_BUDGET_MB = _env_int('JUDGE_RESERVED_MEMORY_BUDGET_MB', MAX_MEMORY_LIMIT_MB * MAX_JUDGE_WORKERS, lo=MAX_MEMORY_LIMIT_MB, hi=16384)
    JUDGE_RESERVED_PROCESS_BUDGET = _env_int('JUDGE_RESERVED_PROCESS_BUDGET', SANDBOX_MAX_PROCESSES * MAX_JUDGE_WORKERS, lo=min(SANDBOX_MAX_PROCESSES, 256), hi=256)
    SUPPORTED_LANGUAGES = copy.deepcopy(DEFAULT_LANGUAGE_SPECS)
    _JDK_BIN = _find_jdk_bin(BASE_DIR)
    if os.name == 'nt':
        COMPILER_PATHS = {'g++': os.path.join(BASE_DIR, 'toolchain', 'mingw64', 'bin', 'g++.exe'), 'javac': os.path.join(_JDK_BIN, 'javac.exe'), 'java': os.path.join(_JDK_BIN, 'java.exe'), 'python': _find_python_exe(BASE_DIR)}
    else:
        COMPILER_PATHS = {'g++': shutil.which('g++') or 'g++', 'javac': os.path.join(_JDK_BIN, 'javac') if _JDK_BIN else 'javac', 'java': os.path.join(_JDK_BIN, 'java') if _JDK_BIN else 'java', 'python': _find_python_exe(BASE_DIR)}
class DevelopmentConfig(Config):
    DEBUG = True
class ProductionConfig(Config):
    DEBUG = False
    @classmethod
    def init_app(cls, app):
        secret = str(app.config.get('SECRET_KEY') or '').strip()
        if secret == cls._DEFAULT_EPHEMERAL_SECRET or len(secret) < 32 or secret.lower() in {'change-me-to-a-random-string', 'change-me'}:
            raise RuntimeError('SECRET_KEY must be a private random value of at least 32 characters in production. Generate one with: python -c "import secrets; print(secrets.token_hex(32))"')
class TestingConfig(Config):
    TESTING = True
    LOG_DIR = None
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    WTF_CSRF_ENABLED = False
    MAX_JUDGE_WORKERS = 1
    JUDGE_WORKER_CAP = 2
    SANDBOX_ENABLED = False
    JUDGE_REQUIRE_SANDBOX = False
    SANDBOX_STRICT_APP_CONTAINER = False
    JUDGE_HOST_MAX_CPU_PERCENT = 100
    JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB = 1
    BACKUP_ENABLED = False
config = {'development': DevelopmentConfig, 'production': ProductionConfig, 'testing': TestingConfig, 'default': ProductionConfig}
