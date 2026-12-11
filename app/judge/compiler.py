from contextlib import suppress
import logging, signal, stat, subprocess, hashlib, os, tempfile
from collections import OrderedDict
from threading import Lock
from app.judge.sandbox_common import BoundedOutputReader
_COMPILE_CACHE_LOCK = Lock()
_COMPILE_CACHE = OrderedDict()
_COMPILE_CACHE_MAX_ENTRIES = 64
_COMPILE_CACHE_MAX_BYTES = 32 * 1024 * 1024
_COMPILE_CACHE_BYTES = 0
def _compile_cache_key(language, source_path, cmd, cfg=None):
    try:
        with open(source_path, 'rb') as fh:
            src_bytes = fh.read()
        comp_bin = cmd[0] if cmd else ''
        comp_real = os.path.realpath(comp_bin) if comp_bin and os.path.exists(comp_bin) else comp_bin
        st = os.stat(comp_real) if comp_real and os.path.exists(comp_real) else None
        abs_src = os.path.abspath(source_path)
        work_dir = os.path.dirname(abs_src)
        norm_cmd = []
        for i, c in enumerate(cmd):
            if i == 0:
                norm_cmd.append(c)
                continue
            norm_c = c
            if abs_src and abs_src in norm_c:
                norm_c = norm_c.replace(abs_src, '<SRC>')
            if source_path and source_path in norm_c:
                norm_c = norm_c.replace(source_path, '<SRC>')
            if work_dir and work_dir in norm_c:
                norm_c = norm_c.replace(work_dir, '<WORKDIR>')
            norm_cmd.append(norm_c)
        cfg = cfg or {}
        compile_timeout = int(cfg.get('JUDGE_COMPILE_TIMEOUT_MS', 30000))
        compile_memory = int(cfg.get('JUDGE_COMPILE_MEMORY_MB', 512))
        sandbox_enabled = int(bool(cfg.get('SANDBOX_ENABLED', True)))
        h = hashlib.blake2b(digest_size=24)
        h.update(
            f"{language}|{' '.join(norm_cmd)}|{comp_real}|{(st.st_dev if st else 0)}|{(st.st_ino if st else 0)}|"
            f"{(st.st_size if st else 0)}|{(st.st_mtime_ns if st else 0)}|{compile_timeout}|{compile_memory}|{sandbox_enabled}|".encode('utf-8')
        )
        h.update(src_bytes)
        return h.hexdigest()
    except OSError:
        return None
def _compile_cache_get(key):
    with _COMPILE_CACHE_LOCK:
        entry = _COMPILE_CACHE.get(key)
        if entry is not None:
            _COMPILE_CACHE.move_to_end(key)
        return entry
def _compile_cache_put(key, artifact_bytes):
    global _COMPILE_CACHE_BYTES
    size = len(artifact_bytes)
    if size > _COMPILE_CACHE_MAX_BYTES // 2:
        return
    with _COMPILE_CACHE_LOCK:
        if key in _COMPILE_CACHE:
            _COMPILE_CACHE_BYTES -= len(_COMPILE_CACHE.pop(key))
        while _COMPILE_CACHE and (len(_COMPILE_CACHE) >= _COMPILE_CACHE_MAX_ENTRIES or _COMPILE_CACHE_BYTES + size > _COMPILE_CACHE_MAX_BYTES):
            _, old_bytes = _COMPILE_CACHE.popitem(last=False)
            _COMPILE_CACHE_BYTES -= len(old_bytes)
        _COMPILE_CACHE[key] = artifact_bytes
        _COMPILE_CACHE_BYTES += size
from app.judge.languages import DEFAULT_LANGUAGE_SPECS, _absolute_tool, build_compile_command as build_language_compile_command
logger = logging.getLogger(__name__)
class Compiler:
    compile_uses_shell = False
    def __init__(self, app=None):
        self.app = app
    def _get_config(self):
        if self.app:
            return self.app.config
        from flask import current_app
        return current_app.config
    def build_compile_command(self, source_path, language, work_dir, compiler_paths=None):
        try:
            config = self._get_config()
        except RuntimeError:
            config = {'SUPPORTED_LANGUAGES': DEFAULT_LANGUAGE_SPECS}
        if compiler_paths is None:
            compiler_paths = config.get('COMPILER_PATHS', {})
        return build_language_compile_command(config, source_path, language, work_dir, compiler_paths)
    def compile(self, source_path, language, work_dir) -> dict:
        try:
            cfg = self._get_config()
            compiler_paths = cfg.get('COMPILER_PATHS', {})
            cmd, executable = self.build_compile_command(source_path, language, work_dir, compiler_paths)
            if language == 'python':
                if cfg.get('SANDBOX_ENABLED', True):
                    from app.judge.sandbox_backend import create_runner, is_supported
                    if not is_supported():
                        return {'success': False, 'error': 'Sandbox is enabled but not supported on this host.', 'executable': '', 'system_error': True}
                    import sys as _sys
                    python_exe = _absolute_tool((compiler_paths or {}).get('python') or _sys.executable)
                    py_compiler_paths = {**(compiler_paths or {}), 'python': python_exe}
                    py_cmd = [python_exe, '-S', '-B', '-c', "import sys; compile(open(sys.argv[1], 'rb').read(), sys.argv[1], 'exec')", source_path]
                    runner = create_runner(cfg)
                    try:
                        result = runner.run(py_cmd, work_dir, '', cfg.get('JUDGE_COMPILE_TIMEOUT_MS', 30000), cfg.get('JUDGE_COMPILE_MEMORY_MB', 512), py_compiler_paths, 'python', compile_mode=True)
                    except TypeError:
                        result = runner.run(py_cmd, work_dir, '', cfg.get('JUDGE_COMPILE_TIMEOUT_MS', 30000), cfg.get('JUDGE_COMPILE_MEMORY_MB', 512), py_compiler_paths, 'python')
                    if result.get('status') == 'OK':
                        return {'success': True, 'error': '', 'executable': source_path}
                    if result.get('status') == 'SystemError':
                        return {'success': False, 'error': str(result.get('error') or 'Sandbox system error'), 'executable': '', 'system_error': True}
                    max_err = max(1024, int(cfg.get('MAX_OUTPUT_SIZE', 64 * 1024)))
                    err_text = str(result.get('error') or '').strip() or f"Compilation failed ({result.get('status') or 'CE'})"
                    if len(err_text) > max_err:
                        err_text = err_text[:max_err] + ' [truncated]'
                    return {'success': False, 'error': err_text, 'executable': ''}
                if cfg.get('JUDGE_REQUIRE_SANDBOX', True):
                    return {'success': False, 'error': 'Sandbox is required and cannot be disabled for this environment.', 'executable': '', 'system_error': True}
                try:
                    with open(source_path, encoding='utf-8') as handle:
                        source_text = handle.read()
                    compile(source_text, source_path, 'exec')
                except (SyntaxError, ValueError, UnicodeError, RecursionError, MemoryError) as exc:
                    return {'success': False, 'error': f'{type(exc).__name__}: {exc}', 'executable': ''}
                return {'success': True, 'error': '', 'executable': source_path}
            if not cmd:
                return {'success': True, 'error': '', 'executable': executable or source_path}
            if cfg.get('SANDBOX_ENABLED', True):
                from app.judge.sandbox_backend import create_runner, is_supported
                if not is_supported():
                    return {'success': False, 'error': 'Sandbox is enabled but not supported on this host.', 'executable': '', 'system_error': True}
            elif cfg.get('JUDGE_REQUIRE_SANDBOX', True):
                return {'success': False, 'error': 'Sandbox is required and cannot be disabled for this environment.', 'executable': '', 'system_error': True}
            cache_key = None
            if language == 'cpp' and executable and os.path.isfile(source_path):
                cache_key = _compile_cache_key(language, source_path, cmd, cfg=cfg)
                if cache_key:
                    cached_bytes = _compile_cache_get(cache_key)
                    if cached_bytes is not None:
                        tmp_exe = None
                        try:
                            with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(executable)), prefix='.compile_cache_', suffix='.tmp', delete=False) as fh:
                                tmp_exe = fh.name
                                fh.write(cached_bytes)
                            os.chmod(tmp_exe, 493)
                            os.replace(tmp_exe, executable)
                            tmp_exe = None
                            return {'success': True, 'error': '', 'executable': executable}
                        except OSError:
                            if tmp_exe:
                                with suppress(OSError):
                                    os.unlink(tmp_exe)
            if cfg.get('SANDBOX_ENABLED', True):
                runner = create_runner(cfg)
                try:
                    result = runner.run(cmd, work_dir, '', cfg.get('JUDGE_COMPILE_TIMEOUT_MS', 30000), cfg.get('JUDGE_COMPILE_MEMORY_MB', 512), compiler_paths, language, compile_mode=True)
                except TypeError:
                    result = runner.run(cmd, work_dir, '', cfg.get('JUDGE_COMPILE_TIMEOUT_MS', 30000), cfg.get('JUDGE_COMPILE_MEMORY_MB', 512), compiler_paths, language)
                if result.get('status') == 'OK':
                    if executable and os.path.abspath(executable) != os.path.abspath(work_dir):
                        try:
                            exe_st = os.lstat(executable)
                        except OSError:
                            return {'success': False, 'error': 'Compiler did not produce an executable.', 'executable': ''}
                        if not stat.S_ISREG(exe_st.st_mode):
                            return {'success': False, 'error': 'Compiler output must be a regular file.', 'executable': ''}
                        if cache_key and exe_st.st_size <= _COMPILE_CACHE_MAX_BYTES // 2:
                            with suppress(OSError):
                                with open(executable, 'rb') as fh:
                                    _compile_cache_put(cache_key, fh.read())
                    return {'success': True, 'error': '', 'executable': executable}
                if result.get('status') == 'SystemError':
                    return {'success': False, 'error': str(result.get('error') or 'Sandbox system error'), 'executable': '', 'system_error': True}
                max_err = max(1024, int(cfg.get('MAX_OUTPUT_SIZE', 64 * 1024)))
                err_text = str(result.get('error') or '').strip()
                if not err_text:
                    err_text = f"Compilation failed ({result.get('status') or 'CE'})"
                if len(err_text) > max_err:
                    err_text = err_text[:max_err] + ' [truncated]'
                return {'success': False, 'error': err_text, 'executable': ''}
            if cfg.get('JUDGE_REQUIRE_SANDBOX', True):
                return {'success': False, 'error': 'Sandbox is required and cannot be disabled for this environment.', 'executable': '', 'system_error': True}
            compile_timeout = max(1, int(cfg.get('JUDGE_COMPILE_TIMEOUT_MS', 30000))) / 1000.0
            max_err = max(1024, int(cfg.get('MAX_OUTPUT_SIZE', 64 * 1024)))
            popen_kwargs = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.PIPE, 'cwd': work_dir, 'shell': self.compile_uses_shell}
            if os.name == 'posix':
                popen_kwargs['start_new_session'] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            err_reader = BoundedOutputReader(proc.stderr, max_err)
            err_reader.start()
            try:
                proc.wait(timeout=compile_timeout)
            except subprocess.TimeoutExpired:
                if os.name == 'posix':
                    with suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                with suppress(OSError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=2)
                err_reader.join(timeout=1)
                with suppress(OSError):
                    proc.stderr.close()
                return {'success': False, 'error': 'Compilation timed out', 'executable': ''}
            err_reader.join(timeout=2)
            with suppress(OSError):
                proc.stderr.close()
            if proc.returncode == 0:
                return {'success': True, 'error': '', 'executable': executable}
            err_text = err_reader.text()
            if err_reader.truncated:
                err_text += ' [truncated]'
            return {'success': False, 'error': err_text, 'executable': ''}
        except subprocess.TimeoutExpired:
            return {'success': False, 'error': 'Compilation timed out', 'executable': ''}
        except FileNotFoundError:
            return {'success': False, 'error': 'Compiler not found. Please check configuration.', 'executable': '', 'system_error': True}
        except Exception as e:
            return {'success': False, 'error': str(e), 'executable': '', 'system_error': True}
