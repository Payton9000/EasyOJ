from contextlib import suppress
import hashlib, os, re, threading
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None
class EngineLease:
    def __init__(self, database_uri, base_dir, label=''):
        self._lock = threading.Lock()
        self._handle = None
        prefix = 'sqlite:///'
        if database_uri.startswith(prefix):
            database_path = database_uri[len(prefix):]
            if database_path and database_path != ':memory:' and (not database_path.startswith('file:')):
                suffix = '.engine.lock'
                if label:
                    safe = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(label)).strip('._')[:24] or 'lease'
                    label_hash = hashlib.sha1(str(label).encode('utf-8')).hexdigest()[:8]
                    suffix = f'.{safe}_{label_hash}.engine.lock'
                self.path = os.path.abspath(database_path) + suffix
                return
        digest = hashlib.sha1(f'{database_uri}|{label}'.encode()).hexdigest()[:16]
        self.path = os.path.join(base_dir, 'data', f'judge_engine_{digest}.lock')
    def acquire(self):
        with self._lock:
            if self._handle is not None:
                return True
            if fcntl is None and msvcrt is None:
                return False
            fd = None
            handle = None
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                if os.path.islink(self.path):
                    return False
                flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
                fd = os.open(self.path, flags, 0o600)
                handle = os.fdopen(fd, 'r+b', buffering=0)
                fd = None
                handle.seek(0)
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                if handle is not None:
                    with suppress(OSError):
                        handle.close()
                elif fd is not None:
                    with suppress(OSError):
                        os.close(fd)
                return False
            try:
                payload = f'{os.getpid():<31}\n'.encode('ascii')
                handle.seek(0)
                handle.write(payload)
                if fcntl is not None:
                    handle.truncate(len(payload))
            except OSError:
                pass
            self._handle = handle
            return True
    def release(self):
        with self._lock:
            handle, self._handle = (self._handle, None)
            if handle is None:
                return
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            finally:
                handle.close()
