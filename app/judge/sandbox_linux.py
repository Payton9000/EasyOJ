from contextlib import suppress
from functools import lru_cache
import glob, logging, os, selectors, shutil, signal, subprocess, sys, threading, time
logger = logging.getLogger(__name__)
IS_LINUX = sys.platform.startswith('linux')
try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
STDIN_FILENAME = '__easyoj_stdin__'
READER_CHUNK = 64 * 1024
MEMORY_SAMPLE_SECONDS, WORKSPACE_SAMPLE_SECONDS = (0.02, 0.05)
from app.judge.sandbox_common import BoundedOutputReader as _OutputReader, READER_CHUNK, STDIN_FILENAME, SandboxError, build_sandbox_result, classify_verdict, workspace_usage as _workspace_usage
@lru_cache(maxsize=4)
def _bwrap_binary():
    return shutil.which('bwrap')
@lru_cache(maxsize=4)
def _prlimit_binary():
    return shutil.which('prlimit')
_probe_lock = threading.Lock()
_probe_result, _probe_at, PROBE_RETRY_SECONDS = (None, 0.0, 30.0)
def _namespace_works():
    global _probe_result, _probe_at
    with _probe_lock:
        now = time.monotonic()
        if _probe_result is True:
            return True
        if _probe_result is False and now - _probe_at < PROBE_RETRY_SECONDS:
            return False
        bwrap = _bwrap_binary()
        if not bwrap:
            _probe_result = False
            return False
        true_bin = '/bin/true' if os.path.exists('/bin/true') else '/usr/bin/true'
        try:
            probe = subprocess.run([bwrap, '--unshare-all', '--size', '4096', '--tmpfs', '/tmp', '--ro-bind', '/', '/', '--', true_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
            _probe_result = probe.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _probe_result = False
        _probe_at = time.monotonic()
        return _probe_result
_hardening_lock = threading.Lock()
_hardening_flags = None
def _userns_hardening_flags():
    global _hardening_flags
    with _hardening_lock:
        if _hardening_flags is not None:
            return _hardening_flags
        bwrap = _bwrap_binary()
        flags = ('--disable-userns', '--assert-userns-disabled')
        if not bwrap:
            _hardening_flags = ()
            return _hardening_flags
        true_bin = '/bin/true' if os.path.exists('/bin/true') else '/usr/bin/true'
        try:
            probe = subprocess.run([bwrap, '--unshare-all', '--unshare-user', *flags, '--ro-bind', '/', '/', '--', true_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
            _hardening_flags = flags if probe.returncode == 0 else ()
        except (OSError, subprocess.SubprocessError):
            _hardening_flags = ()
        return _hardening_flags
def is_supported():
    return bool(IS_LINUX and PSUTIL_AVAILABLE and _bwrap_binary() and _prlimit_binary() and _namespace_works())
def _existing(path):
    return path if os.path.exists(path) else None
@lru_cache(maxsize=1)
def _system_binds():
    binds = []
    for path in ('/usr', '/lib', '/lib64', '/lib32', '/bin', '/sbin'):
        if os.path.exists(path):
            binds.extend(['--ro-bind', path, path])
    for path in ('/etc/ld.so.cache', '/etc/alternatives', '/etc/passwd', '/etc/group', '/etc/nsswitch.conf', '/etc/localtime', '/etc/ssl', '/etc/crypto-policies', '/etc/pki'):
        if os.path.exists(path):
            binds.extend(['--ro-bind', path, path])
    for pattern in ('/etc/java-*', '/etc/ld-musl-*'):
        for path in glob.glob(pattern):
            binds.extend(['--ro-bind', path, path])
    return tuple(binds)
_SYSTEM_BIND_ROOTS = ('/usr', '/lib', '/lib64', '/lib32', '/bin', '/sbin')
_FORBIDDEN_TOOL_ROOTS = frozenset(('/', '/home', '/root', '/etc', '/var', '/tmp', '/proc', '/sys', '/dev'))
_FORBIDDEN_TOOL_SUBTREES = ('/root', '/etc', '/var', '/tmp', '/proc', '/sys', '/dev')
_LANGUAGE_TOOL_KEYS = {
    'cpp': ('g++', 'gcc', 'cpp'),
    'c': ('gcc', 'g++', 'c'),
    'java': ('java', 'javac'),
    'python': ('python', 'python3'),
}
def _is_safe_tool_root(path, base_dir=None):
    if not path or not os.path.isabs(path):
        return False
    norm = os.path.normpath(path)
    if norm in _FORBIDDEN_TOOL_ROOTS or os.path.dirname(norm) == '/home':
        return False
    if any(norm.startswith(pref + '/') for pref in _FORBIDDEN_TOOL_SUBTREES):
        return False
    if base_dir:
        norm_base = os.path.normpath(os.path.abspath(base_dir))
        data_root = os.path.join(norm_base, 'data')
        if norm == norm_base or norm_base.startswith(norm + '/') or norm == data_root or norm.startswith(data_root + '/'):
            return False
    if norm in _SYSTEM_BIND_ROOTS or any(norm.startswith(pref + '/') for pref in _SYSTEM_BIND_ROOTS):
        return False
    return True
def _tool_binds(compiler_paths, language, base_dir=None):
    roots = []
    paths_map = compiler_paths or {}
    lang_keys = _LANGUAGE_TOOL_KEYS.get(language)
    if lang_keys:
        selected = [paths_map[k] for k in lang_keys if k in paths_map]
    else:
        selected = list(paths_map.values())
    for path in selected:
        if not path or not os.path.isabs(path):
            continue
        original = os.path.abspath(path)
        parent = os.path.dirname(original)
        if _is_safe_tool_root(parent, base_dir=base_dir):
            roots.append(parent)
        if os.path.basename(parent) == 'bin':
            grandparent = os.path.dirname(parent)
            if _is_safe_tool_root(grandparent, base_dir=base_dir):
                roots.append(grandparent)
        resolved = os.path.realpath(original)
        resolved_dir = os.path.dirname(resolved)
        if _is_safe_tool_root(resolved_dir, base_dir=base_dir):
            roots.append(resolved_dir)
        if os.path.basename(resolved_dir) == 'bin':
            resolved_parent = os.path.dirname(resolved_dir)
            if _is_safe_tool_root(resolved_parent, base_dir=base_dir):
                roots.append(resolved_parent)
    binds = []
    for root in dict.fromkeys(roots):
        if os.path.isdir(root):
            binds.extend(['--ro-bind', root, root])
    return binds
def _build_command(cmd, work_dir, compiler_paths, language, time_limit_ms, memory_limit_mb, max_file_bytes=None, max_processes=None, compile_mode=False, base_dir=None):
    bwrap = _bwrap_binary()
    if not bwrap:
        raise SandboxError('bubblewrap (bwrap) is not installed')
    tmpfs_bytes = max(64, int(memory_limit_mb or 64)) * 1024 * 1024
    tmp_limit_bytes = min(tmpfs_bytes, int(max_file_bytes)) if max_file_bytes else tmpfs_bytes
    shm_limit_bytes = min(8 * 1024 * 1024, tmp_limit_bytes)
    dev_masks = ['--ro-bind', '/dev/null', '/dev/zero', '--ro-bind', '/dev/null', '/dev/full', '--ro-bind', '/dev/null', '/dev/random', '--ro-bind', '/dev/null', '/dev/urandom'] if compile_mode else []
    args = [bwrap, '--die-with-parent', '--new-session', '--unshare-all', *_userns_hardening_flags(), *(['--unshare-user'] if _userns_hardening_flags() else []), '--clearenv', *_system_binds(), *_tool_binds(compiler_paths, language, base_dir=base_dir), '--proc', '/proc', '--dev', '/dev', *dev_masks, '--size', str(shm_limit_bytes), '--tmpfs', '/dev/shm', '--size', str(tmp_limit_bytes), '--tmpfs', '/tmp', '--bind', work_dir, work_dir, '--chdir', work_dir, '--setenv', 'PATH', '/usr/bin:/bin:/usr/local/bin', '--setenv', 'HOME', '/tmp', '--setenv', 'TMPDIR', '/tmp', '--setenv', 'LANG', 'C.UTF-8', '--setenv', 'LC_ALL', 'C.UTF-8']
    if language == 'python':
        args.extend(['--setenv', 'PYTHONNOUSERSITE', '1'])
        args.extend(['--setenv', 'PYTHONDONTWRITEBYTECODE', '1'])
    prlimit = _prlimit_binary()
    inner_prlimit = []
    if prlimit:
        cpu_seconds = max(1, int((time_limit_ms + 999) // 1000) + 1)
        inner_prlimit = [prlimit, f'--cpu={cpu_seconds}:{cpu_seconds + 1}', '--core=0:0']
        nofile = 512 if language == 'java' else 256
        inner_prlimit.append(f'--nofile={nofile}:{nofile}')
        file_limit = min(tmpfs_bytes, int(max_file_bytes or tmpfs_bytes))
        inner_prlimit.append(f'--fsize={file_limit}:{file_limit}')
        if language != 'java' and memory_limit_mb:
            address_space = max(int(memory_limit_mb) * 2, int(memory_limit_mb) + 256) * 1024 * 1024
            inner_prlimit.append(f'--as={address_space}:{address_space}')
        if language != 'java' and max_processes and not compile_mode:
            nproc = max(1, int(max_processes))
            inner_prlimit.append(f'--nproc={nproc}:{nproc}')
    if inner_prlimit:
        return [*args, '--', *inner_prlimit, '--', *cmd]
    return [*args, '--', *cmd]
def _descendant_pids(root_pid):
    pids = [root_pid]
    seen = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        task_dir = f'/proc/{cur}/task'
        try:
            tids = os.listdir(task_dir)
        except OSError:
            continue
        for tid in tids:
            try:
                with open(f'{task_dir}/{tid}/children', 'r') as fh:
                    for tok in fh.read().split():
                        cpid = int(tok)
                        if cpid not in seen:
                            seen.add(cpid)
                            pids.append(cpid)
                            stack.append(cpid)
            except (OSError, ValueError):
                continue
    return pids
def _is_bwrap_helper_pid(p, root_pid, bwrap_real):
    if p == root_pid:
        return True
    if not bwrap_real:
        return False
    try:
        if os.path.realpath(f'/proc/{p}/exe') != bwrap_real:
            return False
        with open(f'/proc/{p}/stat', 'r', encoding='utf-8', errors='replace') as fh:
            stat_text = fh.read()
        rparen = stat_text.rfind(')')
        if rparen != -1:
            fields = stat_text[rparen + 2:].split()
            if len(fields) >= 2 and int(fields[1]) == root_pid:
                return True
    except (OSError, ValueError):
        return False
    return False
def _process_tree_usage(pid, include_threads=False):
    if not PSUTIL_AVAILABLE:
        return (0, 0, 0, 0.0) if include_threads else (0, 0, 0.0)
    bwrap_bin = _bwrap_binary()
    bwrap_real = os.path.realpath(bwrap_bin) if bwrap_bin else None
    processes = []
    for p in _descendant_pids(pid):
        if _is_bwrap_helper_pid(p, pid, bwrap_real):
            continue
        try:
            processes.append(psutil.Process(p))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if not processes:
        return (0, 0, 0, 0.0) if include_threads else (0, 0, 0.0)
    total_kb, count, total_threads, cpu_seconds = (0, 0, 0, 0.0)
    for proc in processes:
        try:
            total_kb += int(proc.memory_info().rss / 1024)
            times = proc.cpu_times()
            cpu_seconds += (
                float(times.user)
                + float(times.system)
                + float(getattr(times, 'children_user', 0.0))
                + float(getattr(times, 'children_system', 0.0))
            )
            if include_threads:
                total_threads += int(proc.num_threads())
            count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return (total_kb, count, total_threads, cpu_seconds) if include_threads else (total_kb, count, cpu_seconds)
class _Monitor(threading.Thread):
    def __init__(self, pid, process, work_dir, memory_limit_mb, max_processes, max_bytes, max_files, cpu_limit_seconds, language=None, ignore_names=()):
        super().__init__(daemon=True)
        self.pid, self.process, self.work_dir, self.memory_limit_kb = (pid, process, work_dir, memory_limit_mb * 1024)
        self.max_processes, self.max_bytes, self.max_files, self.cpu_limit_seconds = (max_processes, max_bytes, max_files, cpu_limit_seconds)
        self.language = language
        self.ignore_names = tuple(ignore_names or ())
        self.max_java_threads = max(32, 4 * int(max_processes))
        self.max_threads = self.max_java_threads if language == 'java' else max(16, 2 * int(max_processes))
        self.peak_memory_kb, self.max_process_count, self.max_cpu_seconds, self.workspace_bytes = (0, 0, 0.0, 0)
        self.workspace_files, self.killed_due_to_memory, self.killed_due_to_process_limit, self.killed_due_to_workspace = (0, False, False, False)
        self.killed_due_to_cpu, self._stop_event = (False, threading.Event())
    def stop(self):
        self._stop_event.set()
    def _kill(self):
        try:
            os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            with suppress(ProcessLookupError):
                self.process.kill()
    def run(self):
        next_workspace = 0.0
        first_iteration = True
        while self.process.poll() is None:
            if not first_iteration and self._stop_event.wait(MEMORY_SAMPLE_SECONDS):
                break
            first_iteration = False
            if self.process.poll() is not None:
                break
            mem_kb, count, total_threads, cpu_seconds = _process_tree_usage(self.pid, include_threads=True)
            if count:
                self.peak_memory_kb = max(self.peak_memory_kb, mem_kb)
                self.max_process_count = max(self.max_process_count, count)
                self.max_cpu_seconds = max(self.max_cpu_seconds, cpu_seconds)
                if mem_kb > self.memory_limit_kb:
                    self.killed_due_to_memory = True
                    self._kill()
                    return
                if count > self.max_processes or total_threads > self.max_threads:
                    self.killed_due_to_process_limit = True
                    self._kill()
                    return
                if cpu_seconds > self.cpu_limit_seconds:
                    self.killed_due_to_cpu = True
                    self._kill()
                    return
            now = time.monotonic()
            if now >= next_workspace:
                next_workspace = now + WORKSPACE_SAMPLE_SECONDS
                size, files, exceeded = _workspace_usage(self.work_dir, self.max_bytes, self.max_files, ignore_names=self.ignore_names)
                self.workspace_bytes = max(self.workspace_bytes, size)
                self.workspace_files = max(self.workspace_files, files)
                if exceeded:
                    self.killed_due_to_workspace = True
                    self._kill()
                    return
class LinuxSandboxRunner:
    def __init__(self, config, hardened_paths=None):
        self.config, self.hardened_paths = (config, hardened_paths or set())
    def run(self, cmd, work_dir, input_data, time_limit_ms, memory_limit_mb, compiler_paths, language, compile_mode=False):
        if not is_supported():
            raise SandboxError('Linux sandbox requires bubblewrap (bwrap)')
        max_output = self.config.get('MAX_OUTPUT_SIZE', 64 * 1024)
        max_processes = self.config.get('SANDBOX_MAX_PROCESSES', 8)
        max_bytes = self.config.get('SANDBOX_MAX_WORKSPACE_BYTES', 64 * 1024 * 1024)
        max_files = self.config.get('SANDBOX_MAX_WORKSPACE_FILES', 1024)
        work_dir = os.path.abspath(work_dir)
        args = _build_command(cmd, work_dir, compiler_paths, language, time_limit_ms, memory_limit_mb, max_file_bytes=max_bytes, max_processes=max_processes, compile_mode=compile_mode, base_dir=self.config.get('BASE_DIR'))
        stdin_path = os.path.join(work_dir, f'{STDIN_FILENAME}_{threading.get_ident()}_{os.urandom(4).hex()}')
        payload = input_data or ''
        if isinstance(payload, str):
            payload = payload.encode('utf-8', errors='replace')
        stdin_handle = None
        try:
            with open(stdin_path, 'wb') as handle:
                handle.write(payload)
            stdin_handle = open(stdin_path, 'rb')
            with suppress(OSError):
                os.unlink(stdin_path)
        except OSError as exc:
            if stdin_handle is not None:
                with suppress(OSError):
                    stdin_handle.close()
            with suppress(OSError):
                os.remove(stdin_path)
            raise SandboxError(f'cannot create sandbox stdin: {exc}') from exc
        started = time.monotonic()
        try:
            process = subprocess.Popen(args, stdin=stdin_handle, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, shell=False)
        except OSError as exc:
            with suppress(OSError):
                os.remove(stdin_path)
            raise SandboxError(f'cannot start sandbox: {exc}') from exc
        finally:
            with suppress(OSError):
                stdin_handle.close()
        output_limit = threading.Event()
        def kill_on_output_limit():
            _kill_process_group(process)
        stdout_reader = _OutputReader(process.stdout, max_output, output_limit, kill_on_output_limit)
        stderr_reader = _OutputReader(process.stderr, max_output, output_limit, kill_on_output_limit)
        ws_ignore = ()
        monitor = _Monitor(process.pid, process, work_dir, memory_limit_mb, max_processes, max_bytes, max_files, max(0.001, int(time_limit_ms) / 1000.0), language=language, ignore_names=ws_ignore)
        timed_out = False
        remaining = max(0.001, int(time_limit_ms) / 1000.0)
        try:
            stdout_reader.start()
            stderr_reader.start()
            monitor.start()
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_process_group(process)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
        finally:
            if process.poll() is None:
                _kill_process_group(process)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2)
            monitor.stop()
            if monitor.is_alive():
                monitor.join(timeout=1)
            if stdout_reader.is_alive():
                stdout_reader.join(timeout=2)
            if stderr_reader.is_alive():
                stderr_reader.join(timeout=2)
            for stream in (process.stdout, process.stderr):
                with suppress(OSError):
                    stream.close()
            with suppress(OSError):
                os.remove(stdin_path)
        final_ws_bytes, final_ws_files, final_ws_exceeded = _workspace_usage(work_dir, max_bytes, max_files, ignore_names=ws_ignore)
        ws_bytes = max(int(monitor.workspace_bytes), final_ws_bytes)
        ws_files = max(int(monitor.workspace_files), final_ws_files)
        ws_limit_hit = bool(monitor.killed_due_to_workspace or final_ws_exceeded)
        wall_ms = int((time.monotonic() - started) * 1000)
        cpu_ms = int(monitor.max_cpu_seconds * 1000)
        memory_used = int(monitor.peak_memory_kb)
        exit_code = process.returncode
        output = stdout_reader.text()
        error = stderr_reader.text()
        java_oom = language == 'java' and (exit_code == 3 or (exit_code != 0 and 'OutOfMemoryError' in error))
        native_oom = language in ('cpp', 'c') and exit_code != 0 and 'std::bad_alloc' in error
        python_oom = language == 'python' and exit_code != 0 and 'MemoryError' in error
        status, error = classify_verdict(
            timed_out=bool(timed_out),
            cpu_limit_hit=bool(monitor.killed_due_to_cpu or exit_code in (-signal.SIGXCPU, 128 + signal.SIGXCPU)),
            memory_limit_hit=bool(monitor.killed_due_to_memory or java_oom or native_oom or python_oom),
            output_limit_hit=bool(output_limit.is_set() or stdout_reader.truncated or stderr_reader.truncated),
            file_size_limit_hit=bool(exit_code in (-signal.SIGXFSZ, 128 + signal.SIGXFSZ)),
            workspace_limit_hit=ws_limit_hit,
            process_limit_hit=bool(monitor.killed_due_to_process_limit),
            exit_code=exit_code,
            error_text=error,
        )
        return {'status': status, 'output': output, 'error': error, 'time_used': wall_ms, 'cpu_time_used': cpu_ms, 'memory_used': memory_used, 'workspace_bytes': ws_bytes, 'workspace_files': ws_files}
def _kill_process_group(process):
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        with suppress(ProcessLookupError):
            process.kill()
_SHIM_BINARY = os.path.join(os.path.dirname(__file__), 'easyoj_shim')
_MAGIC_EOJ1, _OP_RUN_CASE, _OP_SHUTDOWN, _OP_RESP_CASE = (1162824241, 1, 2, 129)
_MAX_RESP_FRAME_BYTES = 64 * 1024 * 1024
_SHIM_STATUS_MAP = {0: 'OK', 1: 'TLE', 2: 'MLE', 3: 'OLE', 4: 'RE', 5: 'SystemError'}
class BatchSandboxSession:
    @staticmethod
    def is_available():
        return is_supported() and os.path.isfile(_SHIM_BINARY) and os.access(_SHIM_BINARY, os.X_OK)
    def __init__(self, config, cmd, work_dir, compiler_paths, language, time_limit_ms, memory_limit_mb):
        import struct
        self._struct, self.config, self.cmd, self.work_dir = (struct, config, list(cmd), os.path.abspath(work_dir))
        self.language = language
        self.time_limit_ms, self.memory_limit_mb, self.max_output, self.max_bytes = (max(1, int(time_limit_ms)), max(1, int(memory_limit_mb)), int(config.get('MAX_OUTPUT_SIZE', 64 * 1024)), int(config.get('SANDBOX_MAX_WORKSPACE_BYTES', 64 * 1024 * 1024)))
        self.max_processes = max(1, int(config.get('SANDBOX_MAX_PROCESSES', 8)))
        bwrap = _bwrap_binary()
        if not bwrap:
            raise SandboxError('bubblewrap (bwrap) is not installed')
        tmpfs_bytes = min(max(64, int(memory_limit_mb or 64)) * 1024 * 1024, self.max_bytes)
        shm_bytes = min(8 * 1024 * 1024, tmpfs_bytes)
        shim_abs = os.path.abspath(_SHIM_BINARY)
        shim_container_path = '/.easyoj_shim'
        py_env = ['--setenv', 'PYTHONNOUSERSITE', '1', '--setenv', 'PYTHONDONTWRITEBYTECODE', '1'] if language == 'python' else []
        bwrap_args = [bwrap, '--die-with-parent', '--new-session', '--unshare-all', *_userns_hardening_flags(), *(['--unshare-user'] if _userns_hardening_flags() else []), '--clearenv', *_system_binds(), *_tool_binds(compiler_paths, language, base_dir=config.get('BASE_DIR')), '--ro-bind', shim_abs, shim_container_path, '--proc', '/proc', '--dev', '/dev', '--size', str(shm_bytes), '--tmpfs', '/dev/shm', '--size', str(tmpfs_bytes), '--tmpfs', '/tmp', '--ro-bind', self.work_dir, self.work_dir, '--chdir', self.work_dir, '--setenv', 'PATH', '/usr/bin:/bin:/usr/local/bin', '--setenv', 'HOME', '/tmp', '--setenv', 'TMPDIR', '/tmp', '--setenv', 'LANG', 'C.UTF-8', '--setenv', 'LC_ALL', 'C.UTF-8', '--setenv', 'EOJ_MAX_PROCS', str(self.max_processes), *py_env, '--', shim_container_path]
        self.proc = subprocess.Popen(bwrap_args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True, shell=False)
        self._selector = selectors.DefaultSelector()
        try:
            self._selector.register(self.proc.stdout.fileno(), selectors.EVENT_READ)
        except Exception:
            self.close(tainted=True)
            raise
    def _write_all(self, data, timeout_seconds=15.0):
        view = memoryview(data)
        total = 0
        stdin = self.proc.stdin
        fd = None
        if hasattr(stdin, 'fileno'):
            with suppress(OSError, ValueError, TypeError):
                fd = stdin.fileno()
        if fd is None:
            try:
                while total < len(view):
                    written = stdin.write(view[total:])
                    if written is None or written <= 0:
                        self._kill_and_reap()
                        raise SandboxError('Short or failed write to batch sandbox shim')
                    total += written
                stdin.flush()
                return
            except SandboxError:
                raise
            except (BrokenPipeError, OSError) as exc:
                self._kill_and_reap()
                raise SandboxError(f'Failed writing to batch sandbox shim: {exc}') from exc
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        sel = selectors.DefaultSelector()
        prev_blocking = True
        try:
            if hasattr(os, 'get_blocking') and hasattr(os, 'set_blocking'):
                prev_blocking = os.get_blocking(fd)
                os.set_blocking(fd, False)
            sel.register(fd, selectors.EVENT_WRITE)
            while total < len(view):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._kill_and_reap()
                    raise SandboxError('Batch sandbox shim write timed out')
                events = sel.select(timeout=remaining)
                if not events:
                    self._kill_and_reap()
                    raise SandboxError('Batch sandbox shim write timed out')
                try:
                    written = os.write(fd, view[total:])
                except BlockingIOError:
                    continue
                if written <= 0:
                    self._kill_and_reap()
                    raise SandboxError('Short or failed write to batch sandbox shim')
                total += written
        except SandboxError:
            raise
        except (BrokenPipeError, OSError) as exc:
            self._kill_and_reap()
            raise SandboxError(f'Failed writing to batch sandbox shim: {exc}') from exc
        finally:
            with suppress(Exception):
                sel.close()
            if hasattr(os, 'set_blocking'):
                with suppress(OSError):
                    os.set_blocking(fd, prev_blocking)
    def _kill_and_reap(self):
        _kill_process_group(self.proc)
        with suppress(Exception):
            self.proc.wait(timeout=2)
    def _read_exact(self, n, deadline=None):
        if n < 0 or n > _MAX_RESP_FRAME_BYTES:
            self._kill_and_reap()
            raise SandboxError(f'Invalid response frame length from batch shim: {n}')
        if n == 0:
            return b''
        buf = bytearray()
        if deadline is None:
            while len(buf) < n:
                chunk = self.proc.stdout.read(n - len(buf))
                if not chunk:
                    raise SandboxError('Batch sandbox shim exited unexpectedly')
                buf.extend(chunk)
            return bytes(buf)
        fd = self.proc.stdout.fileno()
        sel = self._selector
        while len(buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill_and_reap()
                raise SandboxError('Batch sandbox shim read timed out')
            events = sel.select(timeout=remaining)
            if not events:
                self._kill_and_reap()
                raise SandboxError('Batch sandbox shim read timed out')
            chunk = os.read(fd, n - len(buf))
            if not chunk:
                raise SandboxError('Batch sandbox shim exited unexpectedly')
            buf.extend(chunk)
        return bytes(buf)
    def _pack_case_body(self, case_id, input_data):
        struct = self._struct
        payload_bytes = (input_data or '').encode('utf-8', errors='replace') if isinstance(input_data, str) else input_data or b''
        mem_kb = self.memory_limit_mb * 1024
        fsize_bytes = min(max(64, self.memory_limit_mb) * 1024 * 1024, self.max_bytes)
        body = bytearray(struct.pack('<IIQQIH', case_id, getattr(self, 'wall_limit_ms', self.time_limit_ms), mem_kb, fsize_bytes, self.max_output, len(self.cmd)))
        for arg in self.cmd:
            ab = arg.encode('utf-8')
            body.extend(struct.pack('<H', len(ab)) + ab)
        body.extend(struct.pack('<I', len(payload_bytes)) + payload_bytes)
        return bytes(body)
    def _unpack_case_resp(self, rbody):
        if len(rbody) < 25:
            self._kill_and_reap()
            raise SandboxError('Truncated response frame from batch shim')
        cid, st_code, exit_code, wall_ms, peak_kb, out_len, err_len = self._struct.unpack('<IBiIIII', rbody[:25])
        if 25 + out_len + err_len > len(rbody):
            self._kill_and_reap()
            raise SandboxError('Malformed response payload length from batch shim')
        out_raw = rbody[25:25 + out_len]
        err_raw = rbody[25 + out_len:25 + out_len + err_len]
        status = _SHIM_STATUS_MAP.get(st_code, 'RE')
        error = err_raw.decode('utf-8', errors='replace')
        lang = getattr(self, 'language', None)
        if status == 'RE' and lang == 'java' and (exit_code == 3 or 'OutOfMemoryError' in error):
            status = 'MLE'
        elif status == 'RE' and lang in ('cpp', 'c') and exit_code != 0 and 'std::bad_alloc' in error:
            status = 'MLE'
        elif status == 'RE' and lang == 'python' and exit_code != 0 and 'MemoryError' in error:
            status = 'MLE'
        if status == 'OLE':
            error += ' [Output limit exceeded]'
        elif status == 'RE' and exit_code != 0:
            error += f' [Exit Code: {exit_code}]'
        return build_sandbox_result(status, out_raw.decode('utf-8', errors='replace'), error, wall_ms, peak_kb)
    def run_case(self, case_id, input_data):
        body = self._pack_case_body(case_id, input_data)
        self._write_all(self._struct.pack('<IBI', _MAGIC_EOJ1, _OP_RUN_CASE, len(body)) + body)
        wall_s = max(1, int(getattr(self, 'wall_limit_ms', self.time_limit_ms))) / 1000.0
        deadline = time.monotonic() + max(5.0, wall_s + 5.0)
        magic, op, rlen = self._struct.unpack('<IBI', self._read_exact(9, deadline))
        if magic != _MAGIC_EOJ1 or op != _OP_RESP_CASE:
            self._kill_and_reap()
            raise SandboxError('Invalid response frame from batch shim')
        return self._unpack_case_resp(self._read_exact(rlen, deadline))
    def run_batch(self, inputs, stop_on_fault=True):
        struct = self._struct
        items = [self._pack_case_body(i, inp) for i, inp in enumerate(inputs, 1)]
        max_frame = 48 * 1024 * 1024
        est_resp_per_case = 29 + 2 * max(1, int(self.max_output))
        max_cases_per_chunk = max(1, min(512, (max_frame - 4) // est_resp_per_case))
        chunks, cur, cur_sz = ([], [], 5)
        for item in items:
            item_sz = 4 + len(item)
            if cur and (cur_sz + item_sz > max_frame or len(cur) >= max_cases_per_chunk):
                chunks.append(cur)
                cur, cur_sz = ([item], 5 + item_sz)
            else:
                cur.append(item)
                cur_sz += item_sz
        if cur:
            chunks.append(cur)
        all_results = []
        wall_s = max(1, int(getattr(self, 'wall_limit_ms', self.time_limit_ms))) / 1000.0
        for chunk in chunks:
            body = bytearray(struct.pack('<IB', len(chunk), 1 if stop_on_fault else 0))
            for item in chunk:
                body.extend(struct.pack('<I', len(item)) + item)
            self._write_all(struct.pack('<IBI', _MAGIC_EOJ1, 3, len(body)) + body)
            deadline = time.monotonic() + max(10.0, len(chunk) * wall_s + 10.0)
            magic, op, rlen = struct.unpack('<IBI', self._read_exact(9, deadline))
            if magic != _MAGIC_EOJ1 or op != 131:
                self._kill_and_reap()
                raise SandboxError('Invalid batch response frame from shim')
            rbody = self._read_exact(rlen, deadline)
            if len(rbody) < 4:
                self._kill_and_reap()
                raise SandboxError('Truncated batch response frame from shim')
            executed, = struct.unpack('<I', rbody[:4])
            pos = 4
            fault_seen = False
            for _ in range(executed):
                if pos + 4 > len(rbody):
                    self._kill_and_reap()
                    raise SandboxError('Truncated batch item header from shim')
                ilen, = struct.unpack('<I', rbody[pos:pos + 4])
                pos += 4
                if pos + ilen > len(rbody):
                    self._kill_and_reap()
                    raise SandboxError('Truncated batch item payload from shim')
                res = self._unpack_case_resp(rbody[pos:pos + ilen])
                all_results.append(res)
                if res.get('status') != 'OK':
                    fault_seen = True
                pos += ilen
            if stop_on_fault and (fault_seen or executed < len(chunk)):
                break
        return all_results
    def close(self, tainted=False):
        if self.proc.poll() is None:
            if tainted:
                self._kill_and_reap()
            else:
                try:
                    self._write_all(self._struct.pack('<IBI', _MAGIC_EOJ1, _OP_SHUTDOWN, 0))
                    self.proc.stdin.close()
                    self.proc.wait(timeout=2)
                except Exception:
                    self._kill_and_reap()
        if getattr(self, '_selector', None) is not None:
            with suppress(Exception):
                self._selector.close()
            self._selector = None
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
class _PooledBatchHandle:
    def __init__(self, pool, key, slot):
        self._pool, self._key, self._slot, self._tainted = (pool, key, slot, False)
        self._closed = False
    def run_case(self, case_id, input_data):
        try:
            res = self._slot.run_case(case_id, input_data)
            if res.get('status') == 'SystemError':
                self._tainted = True
            return res
        except BaseException:
            self._tainted = True
            raise
    def run_batch(self, inputs, stop_on_fault=True):
        try:
            results = self._slot.run_batch(inputs, stop_on_fault=stop_on_fault)
            if any((r.get('status') == 'SystemError' for r in results)):
                self._tainted = True
            return results
        except BaseException:
            self._tainted = True
            raise
    def close(self):
        if not self._closed:
            self._closed = True
            self._pool.release(self._key, self._slot, tainted=self._tainted)
class BatchSandboxPool:
    MAX_SUBMISSIONS_PER_SLOT = 200
    MAX_SLOTS_PER_KEY = 2
    MAX_TOTAL_SLOTS = 8
    def __init__(self):
        self._lock, self._slots, self._in_use = (threading.Lock(), {}, {})
        self._lru_keys = []
    @staticmethod
    def _wipe_dir(path):
        import shutil
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            return True
        real_root = os.path.normcase(os.path.realpath(path))
        def _chmod_retry(func, target, _exc):
            with suppress(OSError):
                if not os.path.islink(target):
                    os.chmod(target, 0o700)
                parent = os.path.dirname(target)
                if parent and not os.path.islink(parent):
                    norm_parent = os.path.normcase(os.path.realpath(parent))
                    if os.path.commonpath([real_root, norm_parent]) == real_root:
                        os.chmod(parent, 0o700)
            with suppress(OSError):
                func(target)
        try:
            with os.scandir(path) as it:
                for entry in it:
                    with suppress(OSError):
                        if entry.is_dir(follow_symlinks=False):
                            with suppress(OSError):
                                os.chmod(entry.path, 0o700)
                            shutil.rmtree(entry.path, onerror=_chmod_retry)
                        else:
                            os.unlink(entry.path)
        except OSError:
            return False
        try:
            with os.scandir(path) as it:
                return next(it, None) is None
        except OSError:
            return False
    @staticmethod
    def _stage_work_dir(src_work_dir, slot_dir):
        import shutil
        if not BatchSandboxPool._wipe_dir(slot_dir):
            raise SandboxError(f'failed to wipe batch sandbox slot directory: {slot_dir}')
        with os.scandir(src_work_dir) as it:
            for entry in it:
                if entry.is_symlink():
                    continue
                dst = os.path.join(slot_dir, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    shutil.copytree(entry.path, dst, symlinks=False, ignore=lambda src, names: [n for n in names if os.path.islink(os.path.join(src, n))])
                else:
                    try:
                        os.link(entry.path, dst)
                    except OSError:
                        shutil.copy2(entry.path, dst)
    def acquire(self, config, cmd, src_work_dir, compiler_paths, language, time_limit_ms, memory_limit_mb, non_blocking_cap=None):
        import tempfile
        src_abs = os.path.abspath(src_work_dir)
        eff_mem = max(1, int(memory_limit_mb or 64))
        mem_bucket = max(64, eff_mem)
        max_procs = max(1, int(config.get('SANDBOX_MAX_PROCESSES', 8)))
        tool_key = tuple(_tool_binds(compiler_paths, language, base_dir=config.get('BASE_DIR')))
        key = (language, mem_bucket, max_procs, tool_key)
        with self._lock:
            bucket = self._slots.get(key)
            entry = bucket.pop() if bucket else None
            if entry is None and non_blocking_cap is not None and (self._in_use.get(key, 0) >= non_blocking_cap):
                return None
            self._in_use[key] = self._in_use.get(key, 0) + 1
        session, slot_dir, served = (None, None, 0)
        try:
            if entry is not None:
                session, slot_dir, served = entry
                if session.proc.poll() is not None or served >= self.MAX_SUBMISSIONS_PER_SLOT:
                    with suppress(Exception):
                        session.close(tainted=True)
                    session = None
            if session is None:
                if not slot_dir or not os.path.isdir(slot_dir):
                    base_tmp = config.get('JUDGE_TEMP_DIR') or tempfile.gettempdir()
                    os.makedirs(base_tmp, exist_ok=True)
                    slot_dir = tempfile.mkdtemp(prefix=f'_eoj_slot_{os.getpid()}_{language}_', dir=base_tmp)
                self._stage_work_dir(src_abs, slot_dir)
                rewritten_cmd = [arg.replace(src_abs, slot_dir) for arg in cmd]
                session = BatchSandboxSession(config, rewritten_cmd, slot_dir, compiler_paths, language, time_limit_ms, mem_bucket)
                session.memory_limit_mb = eff_mem
                served = 1
            else:
                self._stage_work_dir(src_abs, slot_dir)
                session.cmd = [arg.replace(src_abs, slot_dir) for arg in cmd]
                session.time_limit_ms = max(1, int(time_limit_ms))
                session.memory_limit_mb = eff_mem
                session.max_output = int(config.get('MAX_OUTPUT_SIZE', 64 * 1024))
                session.max_bytes = int(config.get('SANDBOX_MAX_WORKSPACE_BYTES', 64 * 1024 * 1024))
                served += 1
        except BaseException:
            if session is not None:
                with suppress(Exception):
                    session.close(tainted=True)
            if slot_dir and os.path.isdir(slot_dir):
                import shutil
                shutil.rmtree(slot_dir, ignore_errors=True)
            with self._lock:
                self._in_use[key] = max(0, self._in_use.get(key, 1) - 1)
            raise
        session._pool_slot_dir = slot_dir
        session._pool_served = served
        return _PooledBatchHandle(self, key, session)
    def try_acquire(self, config, cmd, src_work_dir, compiler_paths, language, time_limit_ms, memory_limit_mb):
        return self.acquire(config, cmd, src_work_dir, compiler_paths, language, time_limit_ms, memory_limit_mb, non_blocking_cap=self.MAX_SLOTS_PER_KEY)
    def release(self, key, session, tainted=False):
        import shutil
        slot_dir = getattr(session, '_pool_slot_dir', None)
        served = getattr(session, '_pool_served', self.MAX_SUBMISSIONS_PER_SLOT)
        pre_recycle = tainted or session.proc.poll() is not None or served >= self.MAX_SUBMISSIONS_PER_SLOT
        wipe_ok = True
        if not pre_recycle and slot_dir:
            try:
                wipe_ok = self._wipe_dir(slot_dir)
            except Exception:
                wipe_ok = False
        should_recycle = pre_recycle or (not wipe_ok)
        evicted_list = []
        with self._lock:
            self._in_use[key] = max(0, self._in_use.get(key, 1) - 1)
            if not should_recycle:
                bucket = self._slots.setdefault(key, [])
                if len(bucket) >= self.MAX_SLOTS_PER_KEY:
                    evicted_list.append(bucket.pop(0))
                bucket.append((session, slot_dir, served))
                if key in self._lru_keys:
                    self._lru_keys.remove(key)
                self._lru_keys.append(key)
                total_idle = sum(len(b) for b in self._slots.values())
                while total_idle > self.MAX_TOTAL_SLOTS and self._lru_keys:
                    oldest_key = self._lru_keys[0]
                    oldest_bucket = self._slots.get(oldest_key)
                    if not oldest_bucket:
                        self._lru_keys.pop(0)
                        self._slots.pop(oldest_key, None)
                        continue
                    evicted_list.append(oldest_bucket.pop(0))
                    total_idle -= 1
                    if not oldest_bucket:
                        self._lru_keys.pop(0)
                        self._slots.pop(oldest_key, None)
        if should_recycle:
            with suppress(Exception):
                session.close(tainted=tainted)
            if slot_dir:
                shutil.rmtree(slot_dir, ignore_errors=True)
        for ev_session, ev_slot_dir, _ in evicted_list:
            with suppress(Exception):
                ev_session.close()
            if ev_slot_dir:
                shutil.rmtree(ev_slot_dir, ignore_errors=True)
    def close_all(self):
        import shutil
        with self._lock:
            entries = [item for bucket in self._slots.values() for item in bucket]
            self._slots.clear()
            self._in_use.clear()
            self._lru_keys.clear()
        for session, slot_dir, _ in entries:
            with suppress(Exception):
                session.close()
            if slot_dir:
                shutil.rmtree(slot_dir, ignore_errors=True)
_WORKER_BATCH_POOL = BatchSandboxPool()
import atexit as _atexit
_atexit.register(_WORKER_BATCH_POOL.close_all)
def sweep_orphaned_slots(dirs=None):
    import shutil, tempfile
    scan_dirs = [d for d in (dirs or [tempfile.gettempdir()]) if d and os.path.isdir(d)]
    removed = 0
    my_pid = os.getpid()
    for base in dict.fromkeys(scan_dirs):
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if not name.startswith('_eoj_slot_') or not entry.is_dir(follow_symlinks=False):
                continue
            parts = name.split('_')
            if len(parts) < 4:
                continue
            try:
                owner_pid = int(parts[3])
            except ValueError:
                continue
            if owner_pid <= 0 or owner_pid == my_pid:
                continue
            alive = True
            try:
                os.kill(owner_pid, 0)
            except ProcessLookupError:
                alive = False
            except PermissionError:
                alive = True
            except OSError:
                alive = False
            if alive:
                continue
            def _onerror(func, path, _exc_info):
                with suppress(OSError):
                    if not os.path.islink(path):
                        os.chmod(path, 0o700)
                with suppress(OSError):
                    func(path)
            with suppress(OSError):
                os.chmod(entry.path, 0o700)
            shutil.rmtree(entry.path, onerror=_onerror)
            if not os.path.exists(entry.path):
                removed += 1
    return removed
