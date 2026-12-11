from contextlib import suppress
import ctypes, logging, os, subprocess, threading, time
from functools import lru_cache
logger = logging.getLogger(__name__)
IS_WINDOWS = os.name == 'nt'
try:
    import pywintypes, win32api, win32con, win32event, win32file, win32job, win32pipe, win32process, win32security
    PYWIN32_AVAILABLE = True
except Exception:
    PYWIN32_AVAILABLE = False
try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    _userenv = ctypes.WinDLL('userenv', use_last_error=True)
    _LPWSTR = ctypes.c_wchar_p
    _DWORD = ctypes.c_ulong
    _HANDLE = ctypes.c_void_p
    _PSID = ctypes.c_void_p
    _HRESULT = ctypes.c_long
    class _SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [('AppContainerSid', _PSID), ('Capabilities', ctypes.c_void_p), ('CapabilityCount', _DWORD), ('Reserved', _DWORD)]
    class _STARTUPINFO(ctypes.Structure):
        _fields_ = [('cb', _DWORD), ('lpReserved', _LPWSTR), ('lpDesktop', _LPWSTR), ('lpTitle', _LPWSTR), ('dwX', _DWORD), ('dwY', _DWORD), ('dwXSize', _DWORD), ('dwYSize', _DWORD), ('dwXCountChars', _DWORD), ('dwYCountChars', _DWORD), ('dwFillAttribute', _DWORD), ('dwFlags', _DWORD), ('wShowWindow', ctypes.c_ushort), ('cbReserved2', ctypes.c_ushort), ('lpReserved2', ctypes.c_void_p), ('hStdInput', _HANDLE), ('hStdOutput', _HANDLE), ('hStdError', _HANDLE)]
    class _STARTUPINFOEX(ctypes.Structure):
        _fields_ = [('StartupInfo', _STARTUPINFO), ('lpAttributeList', ctypes.c_void_p)]
    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [('hProcess', _HANDLE), ('hThread', _HANDLE), ('dwProcessId', _DWORD), ('dwThreadId', _DWORD)]
    def _bind(lib, name, argtypes, restype):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = (argtypes, restype)
        return fn
    _CreateAppContainerProfile = _bind(_userenv, 'CreateAppContainerProfile', [_LPWSTR, _LPWSTR, _LPWSTR, ctypes.c_void_p, _DWORD, ctypes.POINTER(_PSID)], _HRESULT)
    _DeriveAppContainerSidFromAppContainerName = _bind(_userenv, 'DeriveAppContainerSidFromAppContainerName', [_LPWSTR, ctypes.POINTER(_PSID)], _HRESULT)
    _ConvertSidToStringSidW = _bind(_advapi32, 'ConvertSidToStringSidW', [_PSID, ctypes.POINTER(_LPWSTR)], ctypes.c_bool)
    _ConvertStringSidToSidW = _bind(_advapi32, 'ConvertStringSidToSidW', [_LPWSTR, ctypes.POINTER(_PSID)], ctypes.c_bool)
    _GetLengthSid = _bind(_advapi32, 'GetLengthSid', [_PSID], _DWORD)
    _FreeSid = _bind(_advapi32, 'FreeSid', [_PSID], _PSID)
    _LocalFree = _bind(_kernel32, 'LocalFree', [ctypes.c_void_p], ctypes.c_void_p)
    _InitializeProcThreadAttributeList = _bind(_kernel32, 'InitializeProcThreadAttributeList', [ctypes.c_void_p, _DWORD, _DWORD, ctypes.POINTER(ctypes.c_size_t)], ctypes.c_bool)
    _UpdateProcThreadAttribute = _bind(_kernel32, 'UpdateProcThreadAttribute', [ctypes.c_void_p, _DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p], ctypes.c_bool)
    _DeleteProcThreadAttributeList = _bind(_kernel32, 'DeleteProcThreadAttributeList', [ctypes.c_void_p], None)
    _CreateProcessW = _bind(_kernel32, 'CreateProcessW', [_LPWSTR, _LPWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool, _DWORD, ctypes.c_void_p, _LPWSTR, ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)], ctypes.c_bool)
    _OpenThread = _bind(_kernel32, 'OpenThread', [_DWORD, ctypes.c_bool, _DWORD], _HANDLE)
    _CancelSynchronousIo = _bind(_kernel32, 'CancelSynchronousIo', [_HANDLE], ctypes.c_bool)
    _CloseHandle = _bind(_kernel32, 'CloseHandle', [_HANDLE], ctypes.c_bool)
ERROR_ALREADY_EXISTS = 183
APP_CONTAINER_EXISTS_HRESULT = 2147942400 | ERROR_ALREADY_EXISTS
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, EXTENDED_STARTUPINFO_PRESENT, CREATE_NO_WINDOW, CREATE_UNICODE_ENVIRONMENT = (131081, 524288, 134217728, 1024)
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 131074
PROC_THREAD_ATTRIBUTE_JOB_LIST, _STDIN_FILENAME, WAIT_SLICE_MS, TERMINATE_GRACE_MS = (131085, '__easyoj_stdin__', 50, 5000)
_SPAWN_HANDLE_LOCK = threading.Lock()
TERMINATE_FORCE_MS, READER_JOIN_TIMEOUT_SECONDS = (1000, 5)
from app.judge.sandbox_common import SandboxError, classify_verdict, workspace_usage as _workspace_usage
def _process_tree_usage(pid):
    if not PSUTIL_AVAILABLE:
        return (0, 1)
    try:
        root = psutil.Process(pid)
        processes = [root, *root.children(recursive=True)]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return (0, 0)
    seen = set()
    total_kb, count = (0, 0)
    for proc in processes:
        proc_pid = getattr(proc, 'pid', None)
        if proc_pid in seen:
            continue
        seen.add(proc_pid)
        try:
            total_kb += int(proc.memory_info().rss / 1024)
            count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return (total_kb, count)
def _job_sample(job):
    if not job:
        return None
    try:
        extended = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        peak_kb = int(extended.get('PeakJobMemoryUsed', 0) or 0) // 1024
        accounting = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
        return (peak_kb, int(accounting.get('ActiveProcesses', 0) or 0))
    except Exception:
        return None
class _MemoryMonitor:
    DEFAULT_INTERVAL_SECONDS = 0.05
    def __init__(self, pid, limit_mb, on_limit, max_processes=None, interval=None, job=None):
        self.pid, self.limit_kb, self.on_limit, self.max_memory_kb = (pid, limit_mb * 1024, on_limit, 0)
        self.max_processes, self.max_process_count, self.killed_due_to_memory, self.killed_due_to_process_limit = (max_processes, 0, False, False)
        self.interval, self.job, self._thread, self._running = (max(0.001, float(interval or self.DEFAULT_INTERVAL_SECONDS)), job, None, False)
        self._wakeup = threading.Event()
    def start(self):
        if not PSUTIL_AVAILABLE and self.job is None:
            return
        self._running = True
        self._wakeup.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
    def stop(self):
        self._running = False
        self._wakeup.set()
        if self._thread:
            self._thread.join(timeout=1)
    def _sample(self):
        if self.job is not None:
            sample = _job_sample(self.job)
            if sample is not None:
                return sample
        return _process_tree_usage(self.pid)
    def _run(self):
        while self._running:
            if self._wakeup.wait(self.interval):
                return
            mem_kb, process_count = self._sample()
            if process_count == 0:
                return
            self.max_memory_kb = max(self.max_memory_kb, mem_kb)
            self.max_process_count = max(self.max_process_count, process_count)
            if mem_kb > self.limit_kb:
                self.killed_due_to_memory = True
                self.on_limit()
                return
            if self.max_processes and process_count > self.max_processes:
                self.killed_due_to_process_limit = True
                self.on_limit()
                return
class _WorkspaceMonitor:
    DEFAULT_INTERVAL_SECONDS = 0.025
    def __init__(self, root, max_bytes, max_files, on_limit, interval=None, ignore_names=()):
        self.root, self.max_bytes, self.max_files, self.on_limit = (os.path.abspath(root), max(1, int(max_bytes)), max(1, int(max_files)), on_limit)
        self.ignore_names = tuple(ignore_names or ())
        self.interval, self.killed_due_to_limit, self.bytes_used, self.files_used = (max(0.001, float(interval or self.DEFAULT_INTERVAL_SECONDS)), False, 0, 0)
        self._thread, self._running, self._wakeup = (None, False, threading.Event())
    def start(self):
        self._running = True
        self._wakeup.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
    def stop(self):
        self._running = False
        self._wakeup.set()
        if self._thread:
            self._thread.join(timeout=1)
    def _run(self):
        while self._running:
            if self._wakeup.wait(self.interval):
                return
            size, files, exceeded = _workspace_usage(self.root, self.max_bytes, self.max_files, ignore_names=self.ignore_names)
            self.bytes_used = max(self.bytes_used, size)
            self.files_used = max(self.files_used, files)
            if exceeded:
                self.killed_due_to_limit = True
                try:
                    self.on_limit()
                except Exception:
                    logger.exception('Workspace limit callback failed')
                return
@lru_cache(maxsize=1)
def _get_appcontainer_sid_string(profile_name):
    if not IS_WINDOWS:
        raise SandboxError('AppContainer requires Windows')
    sid_ptr = _PSID()
    hr = _CreateAppContainerProfile(profile_name, profile_name, 'EasyOJ sandbox profile', None, 0, ctypes.byref(sid_ptr))
    if hr & 4294967295 not in (0, APP_CONTAINER_EXISTS_HRESULT):
        raise SandboxError(f'CreateAppContainerProfile failed: 0x{hr & 4294967295:08X}')
    if not sid_ptr:
        hr = _DeriveAppContainerSidFromAppContainerName(profile_name, ctypes.byref(sid_ptr))
        if hr != 0:
            raise SandboxError(f'DeriveAppContainerSidFromAppContainerName failed: 0x{hr:08X}')
    sid_str_ptr = _LPWSTR()
    try:
        if not _ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str_ptr)):
            raise SandboxError('ConvertSidToStringSidW failed')
        try:
            sid_str = sid_str_ptr.value
        finally:
            if sid_str_ptr:
                _LocalFree(sid_str_ptr)
    finally:
        if sid_ptr:
            _FreeSid(sid_ptr)
    return sid_str
def _build_security_capabilities(appcontainer_sid_ptr):
    caps = _SECURITY_CAPABILITIES()
    caps.AppContainerSid = appcontainer_sid_ptr
    caps.CapabilityCount = 0
    caps.Capabilities = None
    caps.Reserved = 0
    return caps
def _create_attribute_list(security_capabilities=None, job=None, inherit_handles=None):
    valid_handles = [int(h) for h in (inherit_handles or ()) if h]
    attribute_count = int(security_capabilities is not None) + int(job is not None) + int(bool(valid_handles))
    if not attribute_count:
        raise SandboxError('No process attributes requested')
    size = ctypes.c_size_t(0)
    _InitializeProcThreadAttributeList(None, attribute_count, 0, ctypes.byref(size))
    attr_buf = ctypes.create_string_buffer(size.value)
    attr_list = ctypes.cast(attr_buf, ctypes.c_void_p)
    if not _InitializeProcThreadAttributeList(attr_list, attribute_count, 0, ctypes.byref(size)):
        raise SandboxError('InitializeProcThreadAttributeList failed')
    keepalive = []
    if security_capabilities is not None and (not _UpdateProcThreadAttribute(attr_list, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, ctypes.byref(security_capabilities), ctypes.sizeof(security_capabilities), None, None)):
        _DeleteProcThreadAttributeList(attr_list)
        raise SandboxError('UpdateProcThreadAttribute failed')
    if job is not None:
        try:
            job_value = int(job)
        except (TypeError, ValueError):
            job_value = int(getattr(job, 'handle'))
        job_list = (ctypes.c_void_p * 1)(ctypes.c_void_p(job_value))
        if not _UpdateProcThreadAttribute(attr_list, 0, PROC_THREAD_ATTRIBUTE_JOB_LIST, ctypes.cast(job_list, ctypes.c_void_p), ctypes.sizeof(job_list), None, None):
            _DeleteProcThreadAttributeList(attr_list)
            raise SandboxError('UpdateProcThreadAttribute for Job Object failed')
        keepalive.append(job_list)
    if valid_handles:
        handle_arr = (ctypes.c_void_p * len(valid_handles))(*(ctypes.c_void_p(h) for h in valid_handles))
        if not _UpdateProcThreadAttribute(attr_list, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, ctypes.cast(handle_arr, ctypes.c_void_p), ctypes.sizeof(handle_arr), None, None):
            _DeleteProcThreadAttributeList(attr_list)
            raise SandboxError('UpdateProcThreadAttribute for Handle List failed')
        keepalive.append(handle_arr)
    return (attr_list, attr_buf, keepalive)
@lru_cache(maxsize=8)
def _sid_buf_from_string(sid_str):
    sid_ptr = _PSID()
    if not _ConvertStringSidToSidW(sid_str, ctypes.byref(sid_ptr)):
        raise SandboxError('ConvertStringSidToSidW failed')
    try:
        length = int(_GetLengthSid(sid_ptr))
        raw = ctypes.string_at(sid_ptr, length)
        buf = ctypes.create_string_buffer(raw, length)
        return (buf, ctypes.cast(buf, _PSID))
    finally:
        _LocalFree(sid_ptr)
def _sid_ptr_from_string(sid_str):
    return _sid_buf_from_string(sid_str)[1]
def _close_handle(handle):
    with suppress(Exception):
        win32api.CloseHandle(handle)
def _terminate_sandbox_process(job, process_handle, pid=None):
    if job:
        try:
            win32job.TerminateJobObject(job, 1)
            return
        except Exception:
            logger.exception('Failed to terminate sandbox job object')
    if process_handle:
        try:
            win32process.TerminateProcess(process_handle, 1)
        except Exception:
            logger.warning('Direct sandbox process termination failed; retrying by PID')
    if pid:
        termination_handle = None
        try:
            termination_handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pid)
            win32process.TerminateProcess(termination_handle, 1)
        except Exception:
            logger.exception('Failed to terminate sandbox root process by PID')
        finally:
            if termination_handle:
                _close_handle(termination_handle)
def _job_usage(job):
    usage = {}
    if not job:
        return usage
    try:
        extended = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        peak_bytes = int(extended.get('PeakJobMemoryUsed', 0) or 0)
        if peak_bytes:
            usage['peak_memory_kb'] = peak_bytes // 1024
        accounting = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
        user_time_100ns = int(accounting.get('TotalUserTime', 0) or 0)
        if user_time_100ns:
            usage['user_time_ms'] = user_time_100ns // 10000
    except Exception:
        logger.debug('Job Object usage query failed', exc_info=True)
    return usage
def _terminate_and_wait(job, process_handle, pid=None):
    _terminate_sandbox_process(job, process_handle, pid)
    if win32event.WaitForSingleObject(process_handle, TERMINATE_GRACE_MS) == win32con.WAIT_TIMEOUT:
        _terminate_sandbox_process(None, process_handle, pid)
        win32event.WaitForSingleObject(process_handle, TERMINATE_FORCE_MS)
def _terminate_process_tree(pid):
    if not pid or not PSUTIL_AVAILABLE:
        return
    try:
        root = psutil.Process(pid)
        children = root.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return
    for proc in reversed(children):
        with suppress(Exception):
            proc.kill()
def _get_current_user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        _close_handle(token)
@lru_cache(maxsize=1)
def _get_current_user_sid_cached():
    return _get_current_user_sid()
@lru_cache(maxsize=1)
def _get_system_sid():
    return win32security.LookupAccountName(None, 'SYSTEM')[0]
def _add_access_ace(path, sid, access_mask, inherit=True):
    flags = 0
    if inherit:
        flags = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    try:
        sd = win32security.GetNamedSecurityInfo(path, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
        dacl = sd.GetSecurityDescriptorDacl()
    except Exception:
        dacl = None
    if dacl is None:
        dacl = win32security.ACL()
    else:
        sid_string = win32security.ConvertSidToStringSid(sid)
        for index in range(dacl.GetAceCount()):
            ace_header, ace_mask, ace_sid = dacl.GetAce(index)
            ace_type, ace_flags = ace_header
            if ace_type == win32con.ACCESS_ALLOWED_ACE_TYPE and ace_flags == flags and (ace_mask == access_mask) and (win32security.ConvertSidToStringSid(ace_sid) == sid_string):
                return
    dacl.AddAccessAllowedAceEx(win32con.ACL_REVISION, flags, access_mask, sid)
    win32security.SetNamedSecurityInfo(path, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION, None, None, dacl, None)
def _apply_restrictive_dacl(path, appcontainer_sid):
    import ntsecuritycon
    user_sid = _get_current_user_sid_cached()
    dacl = win32security.ACL()
    inherit_flags = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    appcontainer_mask = ntsecuritycon.FILE_ALL_ACCESS & ~(win32con.WRITE_DAC | win32con.WRITE_OWNER)
    dacl.AddAccessAllowedAceEx(win32con.ACL_REVISION, inherit_flags, appcontainer_mask, appcontainer_sid)
    dacl.AddAccessAllowedAceEx(win32con.ACL_REVISION, inherit_flags, ntsecuritycon.FILE_ALL_ACCESS, user_sid)
    with suppress(Exception):
        system_sid = _get_system_sid()
        dacl.AddAccessAllowedAceEx(win32con.ACL_REVISION, inherit_flags, ntsecuritycon.FILE_ALL_ACCESS, system_sid)
    win32security.SetNamedSecurityInfo(path, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION, None, None, dacl, None)
_STATIC_GRANT_CACHE = set()
_STATIC_GRANT_LOCK = threading.Lock()
def _static_grant_pending(kind, path, appcontainer_sid):
    try:
        sid_key = win32security.ConvertSidToStringSid(appcontainer_sid)
    except Exception:
        return (True, None)
    key = (kind, os.path.normcase(os.path.abspath(path)), sid_key)
    with _STATIC_GRANT_LOCK:
        if key in _STATIC_GRANT_CACHE:
            return (False, None)
    return (True, key)
def _remember_static_grant(key):
    if key is None:
        return
    with _STATIC_GRANT_LOCK:
        if len(_STATIC_GRANT_CACHE) > 4096:
            _STATIC_GRANT_CACHE.clear()
        _STATIC_GRANT_CACHE.add(key)
def _ensure_traverse_paths(paths, appcontainer_sid):
    for path in paths:
        if not os.path.isdir(path):
            continue
        pending, key = _static_grant_pending('traverse', path, appcontainer_sid)
        if not pending:
            continue
        import ntsecuritycon
        _add_access_ace(path, appcontainer_sid, ntsecuritycon.FILE_TRAVERSE, inherit=False)
        _remember_static_grant(key)
def apply_judge_background_priority():
    if not IS_WINDOWS or not PYWIN32_AVAILABLE:
        return False
    try:
        win32process.SetPriorityClass(win32api.GetCurrentProcess(), win32process.BELOW_NORMAL_PRIORITY_CLASS)
        return True
    except Exception as exc:
        logger.warning('Could not lower judge process priority: %s', exc)
        return False
def _grant_read_execute(path, appcontainer_sid):
    if not os.path.exists(path):
        return
    pending, key = _static_grant_pending('read_execute', path, appcontainer_sid)
    if not pending:
        return
    import ntsecuritycon
    try:
        _add_access_ace(path, appcontainer_sid, ntsecuritycon.FILE_GENERIC_READ | ntsecuritycon.FILE_GENERIC_EXECUTE, inherit=True)
        _remember_static_grant(key)
    except Exception as e:
        logger.warning('Could not grant read/execute to %s: %s', path, e)
def _create_job_object(time_limit_ms, memory_limit_mb, max_processes):
    job = win32job.CreateJobObject(None, '')
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits = info['BasicLimitInformation']
    limits['LimitFlags'] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
    die_flag = getattr(win32job, 'JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION', 0x400)
    if die_flag:
        limits['LimitFlags'] |= die_flag
    limits['ActiveProcessLimit'] = max_processes
    if time_limit_ms:
        time_100ns = int(time_limit_ms * 10000)
        limits['PerProcessUserTimeLimit'] = time_100ns
        limits['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_PROCESS_TIME
        job_time_flag = getattr(win32job, 'JOB_OBJECT_LIMIT_JOB_TIME', 0)
        if job_time_flag:
            limits['PerJobUserTimeLimit'] = time_100ns
            limits['LimitFlags'] |= job_time_flag
    if memory_limit_mb:
        memory_flag = getattr(win32job, 'JOB_OBJECT_LIMIT_PROCESS_MEMORY', 0)
        job_memory_flag = getattr(win32job, 'JOB_OBJECT_LIMIT_JOB_MEMORY', 0)
        if not memory_flag and (not job_memory_flag):
            _close_handle(job)
            raise SandboxError('Job Object memory limit flags are unavailable in this pywin32 build')
        if memory_flag:
            info['ProcessMemoryLimit'] = int(memory_limit_mb * 1024 * 1024)
            limits['LimitFlags'] |= memory_flag
        if job_memory_flag:
            info['JobMemoryLimit'] = int(memory_limit_mb * 1024 * 1024)
            limits['LimitFlags'] |= job_memory_flag
    priority_flag = getattr(win32job, 'JOB_OBJECT_LIMIT_PRIORITY_CLASS', 0)
    priority_class = getattr(win32process, 'BELOW_NORMAL_PRIORITY_CLASS', 0)
    if priority_flag and priority_class:
        limits['LimitFlags'] |= priority_flag
        limits['PriorityClass'] = int(priority_class)
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    return job
def _verify_process_in_job(job, process_handle, pid=None):
    if not job or not process_handle:
        return
    checker = getattr(win32job, 'IsProcessInJob', None)
    if not callable(checker):
        return
    try:
        in_job = bool(checker(process_handle, job))
    except Exception as exc:
        _terminate_sandbox_process(job, process_handle, pid)
        _terminate_process_tree(pid)
        raise SandboxError(f'IsProcessInJob check failed: {exc}') from exc
    if not in_job:
        _terminate_sandbox_process(job, process_handle, pid)
        _terminate_process_tree(pid)
        raise SandboxError('sandbox process was not admitted to its Job Object')
def _read_handle(handle, max_bytes, output_container, key, limit_event=None):
    chunks, total, truncated = ([], 0, False)
    while True:
        try:
            _, data = win32file.ReadFile(handle, 4096)
        except pywintypes.error as e:
            if getattr(e, 'winerror', None) in (109, 232):
                break
            break
        if not data:
            break
        remaining = max_bytes - total
        if remaining <= 0:
            truncated = True
            if limit_event is not None:
                limit_event.set()
            continue
        if len(data) > remaining:
            chunks.append(data[:remaining])
            total += remaining
            truncated = True
            if limit_event is not None:
                limit_event.set()
            continue
        chunks.append(data)
        total += len(data)
    output_container[key] = (b''.join(chunks), truncated)
def build_sandbox_environment(work_dir, compiler_paths, language, base_environment=None):
    source = base_environment if base_environment is not None else os.environ
    env = {}
    for name in ('SystemRoot', 'WINDIR', 'ComSpec', 'PATHEXT'):
        if source.get(name):
            env[name] = source[name]
    env['TEMP'] = os.path.abspath(work_dir)
    env['TMP'] = os.path.abspath(work_dir)
    env['LOCALAPPDATA'] = os.path.join(os.path.abspath(work_dir), 'localappdata')
    path_entries = []
    system_root = env.get('SystemRoot') or env.get('WINDIR')
    if system_root:
        path_entries.append(os.path.join(system_root, 'System32'))
    language_tool_keys = {'cpp': ('g++',), 'java': ('javac', 'java'), 'python': ('python',)}.get(language, (language, f'{language}c', f'{language}cc'))
    for tool_key in language_tool_keys:
        executable = compiler_paths.get(tool_key)
        if executable and os.path.isabs(executable):
            path_entries.append(os.path.dirname(os.path.abspath(executable)))
    path_entries.append(os.path.abspath(work_dir))
    env['PATH'] = os.pathsep.join(dict.fromkeys(path_entries))
    if language == 'python':
        env['PYTHONNOUSERSITE'] = '1'
        env['PYTHONUTF8'] = '1'
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env
def _create_pipes():
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = True
    created = []
    try:
        stdout_read, stdout_write = win32pipe.CreatePipe(sa, 0)
        created.extend((stdout_read, stdout_write))
        stderr_read, stderr_write = win32pipe.CreatePipe(sa, 0)
        created.extend((stderr_read, stderr_write))
        win32api.SetHandleInformation(stdout_read, win32con.HANDLE_FLAG_INHERIT, 0)
        win32api.SetHandleInformation(stderr_read, win32con.HANDLE_FLAG_INHERIT, 0)
    except Exception:
        for handle in created:
            _close_handle(handle)
        raise
    return (stdout_read, stdout_write, stderr_read, stderr_write)
_DEFAULT_CREATE_PIPES = _create_pipes
def _host_stdio_dir(work_dir):
    parent = os.path.dirname(os.path.abspath(work_dir))
    if parent and parent != os.path.abspath(work_dir) and os.path.isdir(parent):
        return parent
    return work_dir
def _open_temp_stdio_handles(work_dir):
    tid = threading.get_ident()
    tok = os.urandom(4).hex()
    flags = win32con.FILE_ATTRIBUTE_TEMPORARY | win32con.FILE_FLAG_DELETE_ON_CLOSE
    share = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = False
    cur_proc = win32api.GetCurrentProcess()
    stdio_dir = _host_stdio_dir(work_dir)
    in_work_dir = os.path.normcase(os.path.abspath(stdio_dir)) == os.path.normcase(os.path.abspath(work_dir))
    created = []
    try:
        out_path = os.path.join(stdio_dir, f'__eoj_out_{tid}_{tok}')
        err_path = os.path.join(stdio_dir, f'__eoj_err_{tid}_{tok}')
        out_rw = win32file.CreateFile(out_path, win32con.GENERIC_READ | win32con.GENERIC_WRITE, share, sa, win32con.CREATE_ALWAYS, flags, None)
        created.append(out_rw)
        err_rw = win32file.CreateFile(err_path, win32con.GENERIC_READ | win32con.GENERIC_WRITE, share, sa, win32con.CREATE_ALWAYS, flags, None)
        created.append(err_rw)
        out_w = win32api.DuplicateHandle(cur_proc, out_rw, cur_proc, win32con.GENERIC_WRITE, True, 0)
        created.append(out_w)
        err_w = win32api.DuplicateHandle(cur_proc, err_rw, cur_proc, win32con.GENERIC_WRITE, True, 0)
        created.append(err_w)
        ignore = (os.path.basename(out_path), os.path.basename(err_path)) if in_work_dir else ()
        return (out_rw, out_w, err_rw, err_w, ignore)
    except Exception:
        for handle in created:
            _close_handle(handle)
        raise
def _temp_handle_size(handle):
    try:
        if hasattr(win32file, 'GetFileSizeEx'):
            return int(win32file.GetFileSizeEx(handle))
        return int(win32file.GetFileSize(handle))
    except Exception:
        return 0
def _read_temp_handle(handle, max_bytes):
    try:
        size = _temp_handle_size(handle)
        truncated = size > max_bytes
        to_read = min(size, max_bytes)
        if to_read <= 0:
            return (b'', truncated)
        win32file.SetFilePointer(handle, 0, win32file.FILE_BEGIN)
        _, data = win32file.ReadFile(handle, to_read)
        return (bytes(data), truncated)
    except Exception as exc:
        raise SandboxError(f'Failed to read sandbox output handle: {exc}') from exc
def _open_stdin_file(work_dir, input_data):
    stdio_dir = _host_stdio_dir(work_dir)
    stdin_path = os.path.join(stdio_dir, f'{_STDIN_FILENAME}_{threading.get_ident()}_{os.urandom(4).hex()}')
    payload = b''
    if input_data:
        payload = input_data if isinstance(input_data, bytes) else input_data.encode('utf-8', errors='replace')
    with open(stdin_path, 'wb') as handle:
        handle.write(payload)
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = True
    return (win32file.CreateFile(stdin_path, win32con.GENERIC_READ, win32con.FILE_SHARE_READ, sa, win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None), stdin_path)
def _spawn_appcontainer_process(cmd, work_dir, appcontainer_sid_ptr, stdin_read, stdout_write, stderr_write, environment, job=None):
    startup = _STARTUPINFOEX()
    startup.StartupInfo.cb = ctypes.sizeof(startup)
    startup.StartupInfo.dwFlags = win32con.STARTF_USESTDHANDLES
    startup.StartupInfo.hStdInput = _HANDLE(int(stdin_read))
    startup.StartupInfo.hStdOutput = _HANDLE(int(stdout_write))
    startup.StartupInfo.hStdError = _HANDLE(int(stderr_write))
    sec_caps = _build_security_capabilities(appcontainer_sid_ptr)
    attr_list, attr_buf, keepalive = _create_attribute_list(sec_caps, job=job, inherit_handles=[stdin_read, stdout_write, stderr_write])
    startup.lpAttributeList = attr_list
    cmdline = subprocess.list2cmdline(cmd)
    creation_flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
    environment_block = ctypes.create_unicode_buffer('\x00'.join((f'{key}={value}' for key, value in sorted(environment.items()))) + '\x00\x00')
    try:
        pi = _PROCESS_INFORMATION()
        with _SPAWN_HANDLE_LOCK:
            success = _CreateProcessW(None, cmdline, None, None, True, creation_flags, ctypes.cast(environment_block, ctypes.c_void_p), work_dir, ctypes.byref(startup), ctypes.byref(pi))
        if not success:
            error_code = ctypes.get_last_error()
            raise SandboxError(f'CreateProcessW failed: {ctypes.FormatError(error_code)} ({error_code})')
        return pi
    finally:
        _DeleteProcThreadAttributeList(attr_list)
        del attr_buf, keepalive
def _spawn_process_with_job(cmd, work_dir, stdin_read, stdout_write, stderr_write, environment, job):
    startup = _STARTUPINFOEX()
    startup.StartupInfo.cb = ctypes.sizeof(startup)
    startup.StartupInfo.dwFlags = win32con.STARTF_USESTDHANDLES
    startup.StartupInfo.hStdInput = _HANDLE(int(stdin_read))
    startup.StartupInfo.hStdOutput = _HANDLE(int(stdout_write))
    startup.StartupInfo.hStdError = _HANDLE(int(stderr_write))
    attr_list, attr_buf, keepalive = _create_attribute_list(job=job, inherit_handles=[stdin_read, stdout_write, stderr_write])
    startup.lpAttributeList = attr_list
    cmdline = subprocess.list2cmdline(cmd)
    creation_flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
    environment_block = ctypes.create_unicode_buffer('\x00'.join((f'{key}={value}' for key, value in sorted(environment.items()))) + '\x00\x00')
    try:
        pi = _PROCESS_INFORMATION()
        with _SPAWN_HANDLE_LOCK:
            success = _CreateProcessW(None, cmdline, None, None, True, creation_flags, ctypes.cast(environment_block, ctypes.c_void_p), work_dir, ctypes.byref(startup), ctypes.byref(pi))
        if not success:
            error_code = ctypes.get_last_error()
            raise SandboxError(f'CreateProcessW failed: {ctypes.FormatError(error_code)} ({error_code})')
        return (pywintypes.HANDLE(int(pi.hProcess)), pywintypes.HANDLE(int(pi.hThread)), pi.dwProcessId, pi.dwThreadId)
    finally:
        _DeleteProcThreadAttributeList(attr_list)
        del attr_buf, keepalive
def _decode_output(data):
    return data.decode('utf-8', errors='replace')
_HARDENED_PATHS_LOCK = threading.Lock()
def _harden_directory_once(path, appcontainer_sid, sid_key, applied):
    key = (os.path.normcase(os.path.abspath(path)), sid_key)
    with _HARDENED_PATHS_LOCK:
        if key in applied:
            return
        _apply_restrictive_dacl(path, appcontainer_sid)
        applied.add(key)
@lru_cache(maxsize=16)
def _pyvenv_base_dirs(python_dir):
    found = []
    candidates = (os.path.join(os.path.dirname(python_dir), 'pyvenv.cfg'), os.path.join(python_dir, 'pyvenv.cfg'))
    for cfg_path in candidates:
        if not os.path.isfile(cfg_path):
            continue
        with suppress(OSError):
            with open(cfg_path, 'r', encoding='utf-8', errors='replace') as fh:
                content = fh.read(16384)
            for raw_line in content.splitlines():
                if '=' not in raw_line:
                    continue
                key, _, value = raw_line.partition('=')
                if key.strip().lower() not in ('home', 'base-prefix', 'base-exec-prefix'):
                    continue
                base_dir = value.strip()
                if base_dir and os.path.isabs(base_dir):
                    found.append(os.path.abspath(base_dir))
        break
    return tuple(dict.fromkeys(found))
def _is_safe_win_allow_root(path, base_dir=None):
    if not path:
        return False
    raw = str(path).strip()
    if not raw:
        return False
    import ntpath
    # Handle Windows drive-letter paths portably even when tested on POSIX
    is_drive = len(raw) >= 2 and raw[1] == ':' and raw[0].isalpha()
    if is_drive:
        norm_raw = ntpath.normpath(raw.replace('/', '\\'))
        if len(norm_raw) < 2 or norm_raw[1] != ':' or not norm_raw[0].isalpha():
            return False
        tail = norm_raw[2:].strip('\\').lower()
        parts = [p for p in tail.split('\\') if p]
        if not parts or any(p == '..' for p in parts) or tail in ('users', 'windows', 'programdata', 'program files', 'program files (x86)'):
            return False
        if parts[0] == 'users' and (len(parts) == 2 or (len(parts) == 3 and parts[2] == 'appdata')):
            return False
        norm = norm_raw.rstrip('\\').lower()
    else:
        norm = os.path.normcase(os.path.normpath(os.path.abspath(raw)))
        if len(norm) <= 3 or os.path.dirname(norm) == norm:
            return False
        _, tail = os.path.splitdrive(norm)
        rel = tail.strip('\\/').lower()
        parts = [p for p in rel.replace('/', '\\').split('\\') if p]
        if not parts or rel in ('users', 'windows', 'programdata', 'program files', 'program files (x86)'):
            return False
        if parts[0] == 'users' and (len(parts) == 2 or (len(parts) == 3 and parts[2] == 'appdata')):
            return False
    if base_dir:
        base_raw = str(base_dir).strip()
        if is_drive and len(base_raw) >= 2 and base_raw[1] == ':' and base_raw[0].isalpha():
            norm_base = ntpath.normpath(base_raw.replace('/', '\\')).rstrip('\\').lower()
            data_root = ntpath.normpath(ntpath.join(norm_base, 'data')).rstrip('\\').lower()
            sep = '\\'
        else:
            norm_base = os.path.normcase(os.path.normpath(os.path.abspath(base_raw))).rstrip('\\/')
            data_root = os.path.normcase(os.path.normpath(os.path.join(norm_base, 'data'))).rstrip('\\/')
            sep = os.sep
        if norm == norm_base or norm_base.startswith(norm + sep) or norm == data_root or norm.startswith(data_root + sep):
            return False
    return True
def _resolve_allow_paths(work_dir, compiler_paths, language, language_config=None, base_dir=None):
    allow_paths = [work_dir]
    spec = (language_config or {}).get(language, {})
    default_compiler_keys = {'cpp': 'g++', 'java': 'javac', 'python': 'python'}
    compiler_key = spec.get('compiler_key', default_compiler_keys.get(language, language))
    compiler_exe = compiler_paths.get(compiler_key)
    if compiler_exe and os.path.isabs(compiler_exe):
        bin_dir = os.path.dirname(os.path.abspath(compiler_exe))
        if language in ('cpp', 'java') or spec.get('compiler_key'):
            if _is_safe_win_allow_root(bin_dir, base_dir):
                allow_paths.append(bin_dir)
            if language == 'cpp':
                parent_dir = os.path.dirname(bin_dir)
                if _is_safe_win_allow_root(parent_dir, base_dir):
                    allow_paths.append(parent_dir)
            elif language == 'java':
                parent_dir = os.path.abspath(os.path.join(bin_dir, os.pardir))
                if _is_safe_win_allow_root(parent_dir, base_dir):
                    allow_paths.append(parent_dir)
    if language == 'java':
        java_exe = compiler_paths.get(spec.get('run_tool_key', 'java'))
        if java_exe and os.path.isabs(java_exe):
            java_parent = os.path.abspath(os.path.join(os.path.dirname(java_exe), os.pardir))
            if _is_safe_win_allow_root(java_parent, base_dir):
                allow_paths.append(java_parent)
    if language == 'python' or spec.get('interpreter_key'):
        python_exe = compiler_paths.get(spec.get('interpreter_key', 'python'))
        if python_exe and os.path.isabs(python_exe):
            path_python_dir = os.path.dirname(os.path.abspath(python_exe))
            if _is_safe_win_allow_root(path_python_dir, base_dir):
                allow_paths.append(path_python_dir)
            parent_py = os.path.dirname(path_python_dir)
            if _is_safe_win_allow_root(parent_py, base_dir):
                allow_paths.append(parent_py)
            allow_paths.append(os.path.join(path_python_dir, 'Lib'))
            allow_paths.append(os.path.join(path_python_dir, 'DLLs'))
            real_dir = os.path.dirname(os.path.realpath(python_exe))
            if real_dir and real_dir != path_python_dir and _is_safe_win_allow_root(real_dir, base_dir):
                allow_paths.append(real_dir)
                allow_paths.append(os.path.join(real_dir, 'Lib'))
                allow_paths.append(os.path.join(real_dir, 'DLLs'))
            for py_base_dir in _pyvenv_base_dirs(path_python_dir):
                if _is_safe_win_allow_root(py_base_dir, base_dir):
                    allow_paths.append(py_base_dir)
                    allow_paths.append(os.path.join(py_base_dir, 'Lib'))
                    allow_paths.append(os.path.join(py_base_dir, 'DLLs'))
    return list(dict.fromkeys(allow_paths))
def is_supported():
    return IS_WINDOWS and PYWIN32_AVAILABLE
class SandboxRunner:
    def __init__(self, config, hardened_paths=None):
        self.config, self.hardened_paths = (config, hardened_paths if hardened_paths is not None else set())
    def run(self, cmd, work_dir, input_data, time_limit_ms, memory_limit_mb, compiler_paths, language, compile_mode=False):
        if not is_supported():
            raise SandboxError('Sandbox requires Windows with pywin32 installed')
        profile_name = self.config.get('SANDBOX_PROFILE_NAME', 'EasyOJ.Sandbox')
        strict_appcontainer = self.config.get('SANDBOX_STRICT_APP_CONTAINER', True)
        use_appcontainer = self.config.get('SANDBOX_APP_CONTAINER', True)
        if strict_appcontainer and self.config.get('JUDGE_REQUIRE_SANDBOX', True) and (not use_appcontainer):
            raise SandboxError('AppContainer is required by the sandbox policy')
        max_output = self.config.get('MAX_OUTPUT_SIZE', 64 * 1024)
        max_processes = self.config.get('SANDBOX_MAX_PROCESSES', 8)
        max_workspace_bytes = self.config.get('SANDBOX_MAX_WORKSPACE_BYTES', 64 * 1024 * 1024)
        max_workspace_files = self.config.get('SANDBOX_MAX_WORKSPACE_FILES', 1024)
        if use_appcontainer:
            sid_str = _get_appcontainer_sid_string(profile_name)
            appcontainer_sid = win32security.ConvertStringSidToSid(sid_str)
        else:
            appcontainer_sid = None
        allow_paths = _resolve_allow_paths(work_dir, compiler_paths, language, self.config.get('SUPPORTED_LANGUAGES', {}), base_dir=self.config.get('BASE_DIR'))
        sandbox_environment = build_sandbox_environment(work_dir, compiler_paths, language)
        if use_appcontainer and appcontainer_sid:
            work_key = (os.path.normcase(os.path.abspath(work_dir)), sid_str)
            local_appdata = sandbox_environment['LOCALAPPDATA']
            with _HARDENED_PATHS_LOCK:
                if work_key not in self.hardened_paths or not os.path.isdir(local_appdata):
                    profile_dir_name = ''.join((char if char.isalnum() or char in '._-' else '_' for char in profile_name))
                    profile_dir = os.path.join(local_appdata, 'Packages', profile_dir_name)
                    os.makedirs(os.path.join(profile_dir, 'AC', 'Temp'), exist_ok=True)
                    os.makedirs(os.path.join(profile_dir, 'AC', 'INetCache'), exist_ok=True)
                    for target_dir in (work_dir, local_appdata, profile_dir, os.path.join(profile_dir, 'AC'), os.path.join(profile_dir, 'AC', 'Temp'), os.path.join(profile_dir, 'AC', 'INetCache')):
                        tkey = (os.path.normcase(os.path.abspath(target_dir)), sid_str)
                        _apply_restrictive_dacl(target_dir, appcontainer_sid)
                        self.hardened_paths.add(tkey)
            base_dir = os.path.abspath(self.config.get('BASE_DIR', os.getcwd()))
            temp_root = os.path.abspath(self.config.get('JUDGE_TEMP_DIR') or os.path.join(base_dir, 'data', 'temp'))
            data_root = os.path.join(base_dir, 'data')
            work_parent = os.path.dirname(os.path.abspath(work_dir))
            traverse_dirs = list(dict.fromkeys([base_dir, data_root, temp_root, work_parent]))
            _ensure_traverse_paths(traverse_dirs, appcontainer_sid)
            for path in allow_paths[1:]:
                _grant_read_execute(path, appcontainer_sid)
        use_temp_stdio = bool(self.config.get('WINDOWS_SANDBOX_TEMP_STDIO', False)) and _create_pipes is _DEFAULT_CREATE_PIPES and hasattr(win32file, 'GetFileSize')
        temp_stdio_names = ()
        if use_temp_stdio:
            _stdio_res = _open_temp_stdio_handles(work_dir)
            stdout_read, stdout_write, stderr_read, stderr_write = _stdio_res[:4]
            temp_stdio_names = tuple(_stdio_res[4]) if len(_stdio_res) > 4 else ()
        else:
            stdout_read, stdout_write, stderr_read, stderr_write = _create_pipes()
        try:
            stdin_read, stdin_path = _open_stdin_file(work_dir, input_data)
        except Exception:
            for handle in (stdout_read, stdout_write, stderr_read, stderr_write):
                _close_handle(handle)
            raise
        stdin_in_work_dir = os.path.normcase(os.path.dirname(os.path.abspath(stdin_path))) == os.path.normcase(os.path.abspath(work_dir))
        ws_ignore = ((os.path.basename(stdin_path),) if stdin_in_work_dir else ()) + tuple(temp_stdio_names)
        sid_ptr, process_handle, thread_handle, job = (None, None, None, None)
        monitor, workspace_monitor = (None, None)
        stdout_thread, stderr_thread = (None, None)
        limit_event = threading.Event()
        timed_out, process_finished, pid = (False, False, None)
        closed_handles = set()
        def close_once(handle):
            if handle is None:
                return
            key = int(handle)
            if key in closed_handles:
                return
            closed_handles.add(key)
            _close_handle(handle)
        try:
            job = _create_job_object(time_limit_ms, memory_limit_mb, max_processes)
            if use_appcontainer:
                sid_ptr = _sid_ptr_from_string(sid_str)
                pi = _spawn_appcontainer_process(cmd, work_dir, sid_ptr, stdin_read, stdout_write, stderr_write, sandbox_environment, job=job)
                process_handle = pywintypes.HANDLE(int(pi.hProcess))
                thread_handle = pywintypes.HANDLE(int(pi.hThread))
            else:
                process_handle, thread_handle, _, _ = _spawn_process_with_job(cmd, work_dir, stdin_read, stdout_write, stderr_write, sandbox_environment, job)
            pid = win32process.GetProcessId(process_handle)
            _verify_process_in_job(job, process_handle, pid)
            close_once(stdin_read)
            close_once(stdout_write)
            close_once(stderr_write)
            output_container, stdout_thread, stderr_thread = ({}, None, None)
            if not use_temp_stdio:
                stdout_thread = threading.Thread(target=_read_handle, args=(stdout_read, max_output, output_container, 'stdout', limit_event), daemon=True)
                stderr_thread = threading.Thread(target=_read_handle, args=(stderr_read, max_output, output_container, 'stderr', limit_event), daemon=True)
                stdout_thread.start()
                stderr_thread.start()
            start_ts = time.monotonic()
            deadline = start_ts + max(0.001, int(time_limit_ms) / 1000)
            fast_slice = min(15, max(1, int((deadline - start_ts) * 1000)))
            wait_code = win32event.WaitForSingleObject(process_handle, fast_slice)
            limit_triggered = False
            output_limit_triggered = False
            def _temp_output_exceeded():
                if not use_temp_stdio:
                    return False
                return _temp_handle_size(stdout_read) > max_output or _temp_handle_size(stderr_read) > max_output
            if wait_code == win32con.WAIT_TIMEOUT:
                if _temp_output_exceeded():
                    output_limit_triggered = True
                    limit_triggered = True
                    _terminate_and_wait(job, process_handle, pid)
                else:
                    workspace_monitor = _WorkspaceMonitor(work_dir, max_workspace_bytes, max_workspace_files, limit_event.set, ignore_names=ws_ignore)
                    workspace_monitor.start()
                    monitor = _MemoryMonitor(pid, memory_limit_mb, limit_event.set, max_processes=max_processes, job=job)
                    monitor.start()
                    while wait_code == win32con.WAIT_TIMEOUT:
                        if _temp_output_exceeded():
                            output_limit_triggered = True
                            limit_triggered = True
                            _terminate_and_wait(job, process_handle, pid)
                            break
                        if limit_event.is_set():
                            limit_triggered = True
                            _terminate_and_wait(job, process_handle, pid)
                            break
                        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
                        wait_code = win32event.WaitForSingleObject(process_handle, min(WAIT_SLICE_MS, remaining_ms))
                        if wait_code == win32con.WAIT_TIMEOUT and _temp_output_exceeded():
                            output_limit_triggered = True
                            limit_triggered = True
                            _terminate_and_wait(job, process_handle, pid)
                            break
                        if limit_event.is_set() and wait_code == win32con.WAIT_TIMEOUT:
                            limit_triggered = True
                            _terminate_and_wait(job, process_handle, pid)
                            break
                        if time.monotonic() >= deadline and wait_code == win32con.WAIT_TIMEOUT:
                            break
            if wait_code == win32con.WAIT_TIMEOUT and (not limit_triggered):
                timed_out = True
                _terminate_and_wait(job, process_handle, pid)
            process_finished = True
            job_usage = _job_usage(job)
            if job and (not timed_out) and (not limit_triggered):
                with suppress(Exception):
                    win32job.TerminateJobObject(job, 0)
            if use_temp_stdio:
                output_container['stdout'] = _read_temp_handle(stdout_read, max_output)
                output_container['stderr'] = _read_temp_handle(stderr_read, max_output)
            else:
                stdout_thread.join(timeout=READER_JOIN_TIMEOUT_SECONDS)
                stderr_thread.join(timeout=READER_JOIN_TIMEOUT_SECONDS)
            end_ts = time.monotonic()
            if monitor:
                monitor.stop()
            if workspace_monitor:
                workspace_monitor.stop()
            exit_code = win32process.GetExitCodeProcess(process_handle)
            wall_ms = int((end_ts - start_ts) * 1000)
            final_ws_bytes, final_ws_files, final_ws_exceeded = _workspace_usage(work_dir, max_workspace_bytes, max_workspace_files, ignore_names=ws_ignore)
            ws_bytes = max(workspace_monitor.bytes_used if workspace_monitor else 0, final_ws_bytes)
            ws_files = max(workspace_monitor.files_used if workspace_monitor else 0, final_ws_files)
            ws_limit_hit = bool((workspace_monitor and workspace_monitor.killed_due_to_limit) or final_ws_exceeded)
            memory_used = max(int(monitor.max_memory_kb) if monitor else 0, job_usage.get('peak_memory_kb', 0))
            stdout_data, stdout_truncated = output_container.get('stdout', (b'', False))
            stderr_data, stderr_truncated = output_container.get('stderr', (b'', False))
            error_text = _decode_output(stderr_data)
            output_text = _decode_output(stdout_data)
            cpu_limit_hit = bool(time_limit_ms and (exit_code == 1816 or job_usage.get('user_time_ms', 0) >= max(1, int(time_limit_ms) - 16)))
            oom_exit = exit_code in (0xC0000017, -1073741801)
            java_oom = language == 'java' and (exit_code == 3 or (exit_code != 0 and 'OutOfMemoryError' in error_text))
            native_oom = language in ('cpp', 'c') and exit_code != 0 and 'std::bad_alloc' in error_text
            python_oom = language == 'python' and exit_code != 0 and 'MemoryError' in error_text
            memory_limit_hit = (memory_limit_mb and job_usage.get('peak_memory_kb', 0) > int(memory_limit_mb * 1024)) or oom_exit or java_oom or native_oom or python_oom
            status, error_text = classify_verdict(
                timed_out=bool(timed_out),
                cpu_limit_hit=bool(exit_code != 0 and cpu_limit_hit),
                memory_limit_hit=bool((monitor and monitor.killed_due_to_memory) or memory_limit_hit),
                output_limit_hit=bool(output_limit_triggered or stdout_truncated or stderr_truncated),
                workspace_limit_hit=ws_limit_hit,
                process_limit_hit=bool(monitor and monitor.killed_due_to_process_limit),
                exit_code=exit_code,
                error_text=error_text,
            )
            return {'status': status, 'output': output_text, 'error': error_text, 'time_used': wall_ms, 'memory_used': memory_used, 'workspace_bytes': ws_bytes, 'workspace_files': ws_files}
        except SandboxError as e:
            logger.error('Sandbox error: %s', e)
            return {'status': 'SystemError', 'output': '', 'error': str(e), 'time_used': 0, 'memory_used': 0}
        except Exception as e:
            logger.error('Sandbox execution failure: %s', e)
            if strict_appcontainer:
                return {'status': 'SystemError', 'output': '', 'error': str(e), 'time_used': 0, 'memory_used': 0}
            raise
        finally:
            if monitor:
                monitor.stop()
            if workspace_monitor:
                workspace_monitor.stop()
            if process_handle and (not process_finished):
                _terminate_sandbox_process(job, process_handle, pid)
                _terminate_process_tree(pid)
            if job:
                close_once(job)
            close_once(stdin_read)
            close_once(stdout_write)
            close_once(stderr_write)
            for reader_thread in (stdout_thread, stderr_thread):
                if reader_thread is not None and reader_thread.is_alive():
                    reader_thread.join(timeout=READER_JOIN_TIMEOUT_SECONDS)
                    if reader_thread.is_alive():
                        with suppress(Exception):
                            tid = getattr(reader_thread, 'native_id', None) or reader_thread.ident
                            if tid:
                                th = _OpenThread(0x0001, False, int(tid))
                                if th:
                                    try:
                                        _CancelSynchronousIo(th)
                                    finally:
                                        _CloseHandle(th)
                        reader_thread.join(timeout=0.5)
            close_once(stdout_read)
            close_once(stderr_read)
            if process_handle:
                close_once(process_handle)
            if thread_handle:
                close_once(thread_handle)
            with suppress(OSError):
                os.remove(stdin_path)
