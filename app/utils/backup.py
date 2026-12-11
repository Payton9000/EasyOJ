from __future__ import annotations
from contextlib import suppress
import logging, os, re, secrets, shutil, sqlite3, threading, time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from app.utils.startup_maintenance import _is_link_or_reparse

def _is_unsafe_link(path: Path) -> bool:
    try:
        return _is_link_or_reparse(os.lstat(path))
    except OSError:
        return path.is_symlink()

logger = logging.getLogger(__name__)
BACKUP_PREFIX, BACKUP_SUFFIX = ('easyoj-', '.db')
_BACKUP_PATTERN = re.compile('^easyoj-(\\d{8})-(\\d{6})(?:-(\\d{2,4}))?\\.db$')
DEFAULT_KEEP = 14
_LOCK_STALE_SECONDS = 300
_BACKUP_LOCK = threading.Lock()


@dataclass(frozen=True)
class BackupResult:
    path: Path | None
    created: bool
    reason: str = ''
    removed: int = 0
    size_bytes: int = 0


def _database_path(database_uri: str) -> Path | None:
    if not database_uri.startswith('sqlite:///'):
        return None
    raw = database_uri[len('sqlite:///'):].split('?', 1)[0]
    if not raw or raw == ':memory:':
        return None
    return Path(raw)


def list_backups(backup_dir: str | os.PathLike[str]) -> list[Path]:
    directory = Path(backup_dir)
    if _is_unsafe_link(directory) or not directory.is_dir():
        return []
    matched = []
    for entry in directory.iterdir():
        if _is_unsafe_link(entry) or not entry.is_file():
            continue
        m = _BACKUP_PATTERN.match(entry.name)
        if m:
            matched.append(((m.group(1), m.group(2), int(m.group(3) or 0)), entry))
    matched.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in matched]


def latest_backup(backup_dir: str | os.PathLike[str]) -> Path | None:
    backups = list_backups(backup_dir)
    return backups[0] if backups else None


def _prune(backup_dir: Path, keep: int, protect: Path | None = None) -> int:
    keep = max(1, int(keep))
    removed = 0
    backups = list_backups(backup_dir)
    kept = []
    if protect is not None and protect in backups:
        kept.append(protect)
    for entry in backups:
        if entry == protect:
            continue
        if len(kept) < keep:
            kept.append(entry)
        elif not _is_unsafe_link(entry):
            try:
                entry.unlink()
                removed += 1
            except OSError as exc:
                logger.warning('Could not remove old backup %s: %s', entry, exc)
    return removed


def _acquire_lock_file(directory: Path):
    lock_path = directory / '.backup.lock'
    if _is_unsafe_link(lock_path):
        return None
    if os.name == 'posix':
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(str(lock_path), flags, 0o600)
        except OSError:
            return None
        handle = os.fdopen(fd, 'r+b')
    else:
        handle = open(lock_path, 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        handle.seek(0)
        handle.truncate()
        handle.write(f'{os.getpid()}\n'.encode('ascii'))
        handle.flush()
        return handle
    except OSError:
        with suppress(OSError):
            handle.close()
        return None


def _release_lock_file(handle) -> None:
    if handle is None:
        return
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            with suppress(OSError):
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            with suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        with suppress(OSError):
            handle.close()


def _verify_sqlite_file(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        row = conn.execute('PRAGMA quick_check').fetchone()
        return bool(row and str(row[0]).lower() == 'ok')
    finally:
        conn.close()


def create_backup(
    database_uri: str,
    backup_dir: str | os.PathLike[str],
    *,
    keep: int = DEFAULT_KEEP,
    min_interval_seconds: float | None = None,
    min_free_bytes: int = 0,
    now: datetime | None = None,
) -> BackupResult:
    source = _database_path(database_uri)
    if source is None:
        return BackupResult(None, False, 'backups need a file-based SQLite database')
    if _is_unsafe_link(source):
        return BackupResult(None, False, 'database file cannot be a symlink')
    if not source.is_file():
        return BackupResult(None, False, f'database file is missing: {source}')
    directory = Path(backup_dir)
    if _is_unsafe_link(directory):
        return BackupResult(None, False, 'backup directory cannot be a symlink')
    now_dt = now or datetime.now(timezone.utc)
    now_utc = now_dt.astimezone(timezone.utc) if now_dt.tzinfo else now_dt.replace(tzinfo=timezone.utc)
    if not _BACKUP_LOCK.acquire(blocking=False):
        return BackupResult(None, False, 'another backup is already running')
    lock_handle = None
    staging: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if _is_unsafe_link(directory):
            return BackupResult(None, False, 'backup directory cannot be a symlink')
        if os.name == 'posix':
            with suppress(OSError):
                os.chmod(directory, 0o700)
        lock_handle = _acquire_lock_file(directory)
        if lock_handle is None:
            return BackupResult(None, False, 'another backup is already running')
        if min_interval_seconds:
            newest = latest_backup(directory)
            if newest is not None:
                age = now_utc.timestamp() - newest.stat().st_mtime
                if 0 <= age < float(min_interval_seconds):
                    hours = age / 3600
                    return BackupResult(newest, False, f'a backup from {hours:.1f}h ago is still recent')
        wal_path = Path(f'{source}-wal')
        wal_size = wal_path.stat().st_size if wal_path.is_file() else 0
        needed_bytes = int(min_free_bytes or 0) + int(source.stat().st_size * 1.2) + wal_size
        if shutil.disk_usage(directory).free < needed_bytes:
            return BackupResult(None, False, 'insufficient free disk space for backup')
        stamp = f'{now_utc:%Y%m%d-%H%M%S}'
        target = directory / f'{BACKUP_PREFIX}{stamp}{BACKUP_SUFFIX}'
        if target.exists() or _is_unsafe_link(target):
            for seq in range(1, 1000):
                candidate = directory / f'{BACKUP_PREFIX}{stamp}-{seq:02d}{BACKUP_SUFFIX}'
                if not candidate.exists() and not _is_unsafe_link(candidate):
                    target = candidate
                    break
            else:
                return BackupResult(None, False, 'backup filename collision limit reached')
        staging = directory / f'.{target.name}.{os.getpid()}.{secrets.token_hex(4)}.partial'
        connection = sqlite3.connect(str(source), timeout=30)
        try:
            connection.execute('PRAGMA busy_timeout=30000')
            connection.execute('VACUUM INTO ?', (str(staging),))
        finally:
            connection.close()
        if not _verify_sqlite_file(staging):
            raise sqlite3.DatabaseError('backup integrity check failed')
        if os.name == 'posix':
            with suppress(OSError):
                os.chmod(staging, 0o600)
        with open(staging, 'rb') as staged_fh:
            os.fsync(staged_fh.fileno())
        os.replace(staging, target)
        staging = None
        if os.name == 'posix':
            with suppress(OSError):
                dir_fd = os.open(str(directory), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        size = target.stat().st_size
        removed = _prune(directory, keep, protect=target)
        logger.info('Wrote database backup %s (%d bytes)', target.name, size)
        return BackupResult(target, True, '', removed=removed, size_bytes=size)
    except (sqlite3.Error, OSError) as exc:
        logger.warning('Database backup failed: %s', exc)
        return BackupResult(None, False, str(exc))
    finally:
        if staging is not None:
            with suppress(OSError):
                staging.unlink(missing_ok=True)
        if lock_handle is not None:
            _release_lock_file(lock_handle)
        _BACKUP_LOCK.release()
