from contextlib import suppress
import logging, os, signal, subprocess, threading, time
from app.judge.languages import DEFAULT_LANGUAGE_SPECS, build_run_command
logger = logging.getLogger(__name__)
try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
    logger.warning('psutil not available; memory monitoring disabled')
class ProcessMonitor:
    def __init__(self, process, memory_limit_mb):
        self.process, self.memory_limit_kb, self.max_time_ms, self.max_memory_kb = (process, memory_limit_mb * 1024, 0, 0)
        self.killed_due_to_memory, self.running, self._thread = (False, False, None)
    def start(self):
        self.running = True
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()
    def stop(self):
        self.running = False
        if self._thread:
            self._thread.join(timeout=1)
    def _monitor_loop(self):
        if not PSUTIL_AVAILABLE:
            return
        try:
            proc = psutil.Process(self.process.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return
        while self.running and self.process.poll() is None:
            try:
                procs = [proc]
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    procs.extend(proc.children(recursive=True))
                total_mem_kb = 0.0
                total_cpu_ms = 0.0
                root_alive = False
                for p in procs:
                    try:
                        total_mem_kb += p.memory_info().rss / 1024
                        cpu = p.cpu_times()
                        total_cpu_ms += (cpu.user + cpu.system) * 1000
                        if p is proc:
                            root_alive = True
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        if p is proc:
                            break
                if not root_alive:
                    break
                self.max_memory_kb = max(self.max_memory_kb, total_mem_kb)
                if total_mem_kb > self.memory_limit_kb:
                    self.killed_due_to_memory = True
                    _kill_process_tree(self.process.pid)
                    break
                self.max_time_ms = max(self.max_time_ms, total_cpu_ms)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                break
            time.sleep(0.01)
def _kill_process_tree(pid):
    if os.name != 'nt':
        with suppress(ProcessLookupError, PermissionError, OSError):
            pgid = os.getpgid(pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
    if not PSUTIL_AVAILABLE:
        return
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        targets = [*reversed(children), proc]
        for target in targets:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                target.terminate()
        _gone, alive = psutil.wait_procs(targets, timeout=0.5)
        for p in alive:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                p.kill()
class Executor:
    def __init__(self, app=None):
        self.app, self.hardened_paths = (app, set())
    def _get_config(self):
        if self.app:
            return self.app.config
        from flask import current_app
        return current_app.config
    def build_run_command(self, work_dir, language, memory_limit_mb=256):
        try:
            config = self._get_config()
        except RuntimeError:
            config = {'SUPPORTED_LANGUAGES': DEFAULT_LANGUAGE_SPECS}
        return build_run_command(config, work_dir, language, config.get('COMPILER_PATHS', {}), memory_limit_mb)
    def execute(self, work_dir, language, input_data, time_limit, memory_limit) -> dict:
        cfg = self._get_config()
        time_limit = max(1, int(time_limit))
        memory_limit = max(1, int(memory_limit))
        try:
            cmd = self.build_run_command(work_dir, language, memory_limit)
        except ValueError as exc:
            return {'status': 'RE', 'output': '', 'time_used': 0, 'memory_used': 0, 'error': str(exc)}
        compiler_paths = cfg.get('COMPILER_PATHS', {})
        sandbox_enabled = bool(cfg.get('SANDBOX_ENABLED', True))
        if sandbox_enabled:
            try:
                from app.judge.sandbox_backend import create_runner, is_supported
                if not is_supported():
                    return {'status': 'SystemError', 'output': '', 'time_used': 0, 'memory_used': 0, 'error': 'Sandbox enabled but not supported on this host'}
                runner = create_runner(cfg, hardened_paths=self.hardened_paths)
                return runner.run(cmd, work_dir, input_data or '', time_limit, memory_limit, compiler_paths, language)
            except Exception as e:
                return {'status': 'SystemError', 'output': '', 'time_used': 0, 'memory_used': 0, 'error': f'Sandbox failure: {e}'}
        if cfg.get('JUDGE_REQUIRE_SANDBOX', True):
            return {'status': 'SystemError', 'output': '', 'time_used': 0, 'memory_used': 0, 'error': 'Sandbox is required and cannot be disabled for this environment.'}
        from app.judge.sandbox_common import BoundedOutputReader, classify_verdict
        max_output = max(1, int(self._get_config().get('MAX_OUTPUT_SIZE', 64 * 1024)))
        payload = (input_data or '').encode('utf-8', errors='replace') if isinstance(input_data, str) else (input_data or b'')
        stdin_path = os.path.join(work_dir, f'__eoj_exec_in_{threading.get_ident()}_{os.urandom(4).hex()}')
        stdin_fh = None
        try:
            with open(stdin_path, 'wb') as _sf:
                _sf.write(payload)
            stdin_fh = open(stdin_path, 'rb')
            kwargs = {'stdin': stdin_fh, 'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE, 'text': False, 'cwd': work_dir, 'shell': False}
            if os.name == 'nt':
                if hasattr(subprocess, 'CREATE_NEW_PROCESS_GROUP'):
                    kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs['start_new_session'] = True
            status, output, error, time_used = ('OK', '', '', 0)
            memory_used = 0
            try:
                process = subprocess.Popen(cmd, **kwargs)
            finally:
                if stdin_fh is not None:
                    try:
                        stdin_fh.close()
                    except OSError:
                        pass
                    stdin_fh = None
            output_limit = threading.Event()
            def _kill_on_ole():
                _kill_process_tree(process.pid)
                try:
                    process.kill()
                except Exception:
                    pass
            stdout_reader = BoundedOutputReader(process.stdout, max_output, output_limit, _kill_on_ole)
            stderr_reader = BoundedOutputReader(process.stderr, max_output, output_limit, _kill_on_ole)
            stdout_reader.start()
            stderr_reader.start()
            monitor = ProcessMonitor(process, memory_limit)
            monitor.start()
            start_ts = time.monotonic()
            end_ts = None
            timed_out = False
            try:
                process.wait(timeout=time_limit / 1000.0)
                end_ts = time.monotonic()
            except subprocess.TimeoutExpired:
                end_ts = time.monotonic()
                timed_out = True
                _kill_process_tree(process.pid)
                with suppress(OSError):
                    process.kill()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
            finally:
                if end_ts is None:
                    end_ts = time.monotonic()
                if process.poll() is None:
                    _kill_process_tree(process.pid)
                    with suppress(OSError):
                        process.kill()
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=2)
                monitor.stop()
                stdout_reader.join(timeout=2)
                stderr_reader.join(timeout=2)
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            output = stdout_reader.text()
            error = stderr_reader.text()
            wall_ms = int((end_ts - start_ts) * 1000)
            time_used = int(max(monitor.max_time_ms, wall_ms))
            memory_used = int(monitor.max_memory_kb)
            exit_code = process.returncode if process.returncode is not None else -1
            java_oom = language == 'java' and exit_code != 0 and ('OutOfMemoryError' in error or 'OutOfMemoryError' in output)
            native_oom = language in ('c', 'cpp') and exit_code != 0 and ('std::bad_alloc' in error or 'bad_alloc' in error)
            python_oom = language == 'python' and exit_code != 0 and 'MemoryError' in error
            status, error = classify_verdict(
                timed_out=timed_out,
                memory_limit_hit=monitor.killed_due_to_memory or java_oom or native_oom or python_oom,
                output_limit_hit=output_limit.is_set() or stdout_reader.truncated or stderr_reader.truncated,
                exit_code=exit_code,
                error_text=error,
            )
        except FileNotFoundError as e:
            return {'status': 'RE', 'output': '', 'time_used': 0, 'memory_used': 0, 'error': f'Executable not found: {e}'}
        except Exception as e:
            return {'status': 'RE', 'output': '', 'time_used': 0, 'memory_used': 0, 'error': str(e)}
        finally:
            if stdin_fh is not None:
                try:
                    stdin_fh.close()
                except OSError:
                    pass
            try:
                os.remove(stdin_path)
            except OSError:
                pass
        return {'status': status, 'output': output, 'time_used': time_used, 'memory_used': memory_used, 'error': error}
    def open_batch_session(self, work_dir, language, time_limit, memory_limit, non_blocking=False):
        cfg = self._get_config()
        if not cfg.get('SANDBOX_ENABLED', True):
            return None
        import sys
        if not sys.platform.startswith('linux'):
            return None
        from app.judge.sandbox_linux import BatchSandboxSession, _WORKER_BATCH_POOL
        if not BatchSandboxSession.is_available():
            return None
        cmd = self.build_run_command(work_dir, language, memory_limit)
        if not cmd:
            return None
        compiler_paths = cfg.get('COMPILER_PATHS', {})
        fn = _WORKER_BATCH_POOL.try_acquire if non_blocking else _WORKER_BATCH_POOL.acquire
        return fn(cfg, cmd, work_dir, compiler_paths, language, max(1, int(time_limit)), max(1, int(memory_limit)))
