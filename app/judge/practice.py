from contextlib import suppress
import hashlib, json, os, re, threading, uuid
from collections import OrderedDict
from dataclasses import dataclass
from app.judge.compiler import Compiler
from app.judge.executor import Executor
from app.judge.host_guard import HostCapacityGuard
from app.utils.file_utils import cleanup_dir, create_judge_workspace, write_code_file
from app.utils.security import check_submission_code, sanitize_code
def _redact_work_dir(text, work_dir):
    if not text or not work_dir:
        return text or ''
    cleaned = str(text)
    candidates = [work_dir, os.path.realpath(work_dir)]
    for base in candidates:
        if not base:
            continue
        for prefix in (base + os.sep, base.replace('\\', '/') + '/', base):
            if prefix:
                cleaned = cleaned.replace(prefix, '')
    return cleaned
PRACTICE_CACHE_MAX_ENTRIES = 32
PRACTICE_CACHE_MAX_BYTES = 8 * 1024 * 1024
PRACTICE_CACHE_EPOCH = 1
def _strip_java_comments_and_literals(code: str) -> str:
    out = []
    i, n = (0, len(code))
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if ch == '/' and nxt == '/':
            i += 2
            while i < n and code[i] != '\n':
                i += 1
        elif ch == '/' and nxt == '*':
            i += 2
            while i + 1 < n and (not (code[i] == '*' and code[i + 1] == '/')):
                i += 1
            i += 2
        elif code[i:i + 3] == '"""':
            out.append(' ')
            i += 3
            while i < n:
                if code[i] == '\\':
                    i += 2
                elif code[i:i + 3] == '"""':
                    i += 3
                    break
                else:
                    i += 1
        elif ch in ('"', "'"):
            quote = ch
            out.append(' ')
            i += 1
            while i < n:
                if code[i] == '\\':
                    i += 2
                elif code[i] == quote:
                    i += 1
                    break
                else:
                    i += 1
        else:
            out.append(ch)
            i += 1
    return ''.join(out)
def _java_has_package_declaration(code: str) -> bool:
    return bool(re.search('\\bpackage\\b', _strip_java_comments_and_literals(code)))
@dataclass(frozen=True)
class PracticeRunResult:
    status: str
    output: str
    error: str
    time_used: int
    memory_used: int
class PracticeRunService:
    def __init__(self, app):
        self.app, self.host_guard, self._semaphore, self._compile_cache = (app, HostCapacityGuard(app.config.get('JUDGE_HOST_MAX_CPU_PERCENT', 100), app.config.get('JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB', 1024)), threading.BoundedSemaphore(max(1, int(app.config.get('PRACTICE_RUN_MAX_CONCURRENCY', 1)))), OrderedDict())
        self._compile_cache_bytes, self._compile_cache_lock = (0, threading.Lock())
    def _compile_key(self, language, code):
        compiler_paths = self.app.config.get('COMPILER_PATHS', {})
        signature = []
        for name, path in sorted(compiler_paths.items()):
            try:
                real = os.path.realpath(path)
                info = os.stat(real)
                signature.append((name, real, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
            except OSError:
                signature.append((name, path, None, None, None, None))
        spec = json.dumps(self.app.config.get('SUPPORTED_LANGUAGES', {}).get(language), sort_keys=True, default=str)
        policy = (
            bool(self.app.config.get('SANDBOX_ENABLED', True)),
            bool(self.app.config.get('JUDGE_REQUIRE_SANDBOX', True)),
            int(self.app.config.get('JUDGE_COMPILE_TIMEOUT_MS', 30000)),
            int(self.app.config.get('JUDGE_COMPILE_MEMORY_MB', 512)),
        )
        payload = repr((PRACTICE_CACHE_EPOCH, language, hashlib.sha256(code.encode('utf-8')).hexdigest(), spec, policy, signature))
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()
    def _load_cached_artifacts(self, key):
        if key is None:
            return None
        with self._compile_cache_lock:
            entry = self._compile_cache.get(key)
            if entry is None:
                return None
            self._compile_cache.move_to_end(key)
            return entry[0]
    def _snapshot_artifacts(self, work_dir, source_path):
        source_name = os.path.basename(source_path)
        artifacts, total = ({}, 0)
        try:
            with os.scandir(work_dir) as entries:
                for entry in entries:
                    if entry.name == source_name or not entry.is_file(follow_symlinks=False):
                        continue
                    size = entry.stat(follow_symlinks=False).st_size
                    if total + size > PRACTICE_CACHE_MAX_BYTES:
                        return (None, 0)
                    with open(entry.path, 'rb') as handle:
                        data = handle.read()
                    total += len(data)
                    artifacts[entry.name] = (data, entry.stat(follow_symlinks=False).st_mode)
        except OSError:
            return (None, 0)
        return (artifacts, total) if artifacts else (None, 0)
    def _store_artifacts(self, key, artifacts, total):
        if key is None or not artifacts:
            return
        with self._compile_cache_lock:
            previous = self._compile_cache.pop(key, None)
            if previous is not None:
                self._compile_cache_bytes -= previous[1]
            self._compile_cache[key] = (artifacts, total)
            self._compile_cache_bytes += total
            while len(self._compile_cache) > PRACTICE_CACHE_MAX_ENTRIES or self._compile_cache_bytes > PRACTICE_CACHE_MAX_BYTES:
                _, (_, size) = self._compile_cache.popitem(last=False)
                self._compile_cache_bytes -= size
    def validate_request(self, language, code, input_data):
        if not isinstance(language, str) or language not in self.app.config['SUPPORTED_LANGUAGES']:
            return PracticeRunResult('Invalid', '', 'Unsupported language', 0, 0)
        if not isinstance(code, str):
            return PracticeRunResult('Invalid', '', 'Code is required', 0, 0)
        try:
            code_bytes = code.encode('utf-8')
        except UnicodeEncodeError:
            return PracticeRunResult('Invalid', '', 'Code contains invalid Unicode characters', 0, 0)
        if len(code_bytes) > 64 * 1024:
            return PracticeRunResult('Invalid', '', 'Code exceeds 64KB limit', 0, 0)
        if not isinstance(input_data, str):
            return PracticeRunResult('Invalid', '', 'Custom input must be text', 0, 0)
        try:
            input_bytes = input_data.encode('utf-8')
        except UnicodeEncodeError:
            return PracticeRunResult('Invalid', '', 'Custom input contains invalid Unicode characters', 0, 0)
        if len(input_bytes) > 32 * 1024:
            return PracticeRunResult('Invalid', '', 'Custom input exceeds 32KB limit', 0, 0)
        reason, feature = check_submission_code(language, code, self.app.config['SUPPORTED_LANGUAGES'])
        if reason == 'code_empty':
            return PracticeRunResult('Invalid', '', 'Code is required', 0, 0)
        if reason == 'code_limit':
            return PracticeRunResult('Invalid', '', 'Code exceeds 64KB limit', 0, 0)
        if reason == 'code_feature_blocked':
            return PracticeRunResult('Invalid', '', f'Code uses a feature that is not allowed here: {feature or ""}', 0, 0)
        if reason:
            return PracticeRunResult('Invalid', '', 'Unsupported language', 0, 0)
        return None
    def try_acquire(self):
        if self._semaphore.acquire(blocking=False):
            return None
        return PracticeRunResult('Busy', '', 'A custom run is already in progress', 0, 0)
    def run(self, problem, language, code, input_data):
        invalid = self.validate_request(language, code, input_data)
        if invalid:
            return invalid
        can_run, reason = self.host_guard.can_dispatch()
        if not can_run:
            return PracticeRunResult('Busy', '', 'Judge host is currently busy, please retry shortly', 0, 0)
        busy = self.try_acquire()
        if busy:
            return busy
        work_dir = None
        try:
            work_dir = create_judge_workspace(f'practice_{uuid.uuid4().hex[:12]}')
            source_path = write_code_file(work_dir, code, language)
            compiler = Compiler(self.app)
            from app.judge.languages import get_language_spec
            lang_spec = get_language_spec(self.app.config, language)
            if lang_spec.get('compile_args'):
                if self.app.config.get('SANDBOX_ENABLED', True):
                    from app.judge.sandbox_backend import is_supported
                    if not is_supported():
                        return PracticeRunResult('SystemError', '', 'Compilation sandbox error', 0, 0)
                elif self.app.config.get('JUDGE_REQUIRE_SANDBOX', True):
                    return PracticeRunResult('SystemError', '', 'Compilation sandbox error', 0, 0)
                cacheable = language == 'cpp' or (language == 'java' and not _java_has_package_declaration(code))
                cache_key = self._compile_key(language, code) if cacheable else None
                artifacts = self._load_cached_artifacts(cache_key) if cache_key else None
                if artifacts is not None:
                    for name, (data, mode) in artifacts.items():
                        target = os.path.join(work_dir, name)
                        with open(target, 'wb') as handle:
                            handle.write(data)
                        with suppress(OSError):
                            os.chmod(target, mode)
                else:
                    compile_result = compiler.compile(source_path, language, work_dir)
                    if not compile_result.get('success'):
                        if compile_result.get('system_error'):
                            return PracticeRunResult('SystemError', '', 'Compilation sandbox error', 0, 0)
                        return PracticeRunResult('CE', '', _redact_work_dir(compile_result.get('error', 'Compilation failed'), work_dir), 0, 0)
                    if cache_key:
                        cached, total = self._snapshot_artifacts(work_dir, source_path)
                        self._store_artifacts(cache_key, cached, total)
            elif language == 'python':
                compile_result = compiler.compile(source_path, language, work_dir)
                if not compile_result.get('success'):
                    if compile_result.get('system_error'):
                        return PracticeRunResult('SystemError', '', 'Compilation sandbox error', 0, 0)
                    return PracticeRunResult('CE', '', _redact_work_dir(compile_result.get('error', 'Compilation failed'), work_dir), 0, 0)
            time_limit = min(max(1, int(problem.time_limit or 1000)), int(self.app.config.get('PRACTICE_RUN_TIMEOUT_MS', 5000)), int(self.app.config.get('MAX_TIME_LIMIT_MS', 20000)))
            memory_limit = min(max(1, int(problem.memory_limit or 256)), int(self.app.config.get('MAX_MEMORY_LIMIT_MB', 512)))
            result = Executor(self.app).execute(work_dir, language, input_data, time_limit, memory_limit)
            return PracticeRunResult(result.get('status', 'SystemError'), result.get('output', ''), _redact_work_dir(result.get('error', ''), work_dir), int(result.get('time_used', 0) or 0), int(result.get('memory_used', 0) or 0))
        except Exception:
            self.app.logger.exception('Practice run failed')
            return PracticeRunResult('SystemError', '', 'Internal judge error', 0, 0)
        finally:
            if work_dir:
                cleanup_dir(work_dir)
            self._semaphore.release()
