from __future__ import annotations
from contextlib import contextmanager, suppress
import os, secrets, shutil, sqlite3, stat, time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None
Migration = Callable[[sqlite3.Connection], None]
def _try_acquire_os_lock(fd: int) -> bool:
    if _fcntl is not None:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    if _msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return True
def _release_os_lock(fd: int) -> None:
    if _fcntl is not None:
        with suppress(OSError):
            _fcntl.flock(fd, _fcntl.LOCK_UN)
    elif _msvcrt is not None:
        with suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
@contextmanager
def sqlite_migration_lock(db_uri: str, timeout_seconds: float = 30.0):
    if not db_uri or not db_uri.startswith('sqlite:///'):
        yield False
        return
    db_path = db_uri.replace('sqlite:///', '', 1).split('?', 1)[0]
    if not db_path or db_path == ':memory:':
        yield False
        return
    database = Path(db_path).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    lock_path = database.with_name(database.name + '.migration.lock')
    try:
        if _is_link_or_reparse(os.lstat(lock_path)):
            raise RuntimeError(f'sqlite migration lock refuses symlink: {lock_path}')
    except FileNotFoundError:
        pass
    except OSError:
        if lock_path.is_symlink():
            raise RuntimeError(f'sqlite migration lock refuses symlink: {lock_path}')
    deadline = time.monotonic() + max(0.01, float(timeout_seconds))
    open_flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(lock_path, open_flags, 0o600)
    locked = False
    try:
        while not locked:
            if _try_acquire_os_lock(descriptor):
                locked = True
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(f'sqlite migration lock timeout: {lock_path}')
            time.sleep(0.05)
        with suppress(OSError):
            os.ftruncate(descriptor, 0)
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, f'pid={os.getpid()}\n'.encode('ascii'))
        yield True
    finally:
        if locked:
            _release_os_lock(descriptor)
        os.close(descriptor)
def run_sqlite_migrations(database_path: str | os.PathLike[str], migrations: Iterable[Migration], timeout_seconds: float=30.0, *, _lock_held: bool=False) -> None:
    database = Path(database_path).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    def _apply() -> None:
        connection = sqlite3.connect(str(database), timeout=max(0.1, float(timeout_seconds)), isolation_level=None)
        try:
            busy_ms = int(max(100, float(timeout_seconds) * 1000))
            connection.execute(f'PRAGMA busy_timeout={busy_ms}')
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('CREATE TABLE IF NOT EXISTS easyoj_schema_meta (name TEXT PRIMARY KEY, version INTEGER NOT NULL)')
            row = connection.execute("SELECT version FROM easyoj_schema_meta WHERE name = 'application'").fetchone()
            current_version = int(row[0]) if row else 0
            migration_list = list(migrations)
            if current_version > len(migration_list):
                raise RuntimeError(f'database schema version {current_version} is newer than this application')
            for version, migration in enumerate(migration_list, start=1):
                if version <= current_version:
                    continue
                migration(connection)
                connection.execute(
                    "INSERT INTO easyoj_schema_meta(name, version) VALUES ('application', ?) "
                    "ON CONFLICT(name) DO UPDATE SET version = excluded.version",
                    (version,),
                )
            connection.execute('COMMIT')
        except Exception as exc:
            with suppress(sqlite3.Error):
                connection.execute('ROLLBACK')
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f'sqlite schema migration failed: {exc}') from exc
        finally:
            connection.close()
    if _lock_held:
        _apply()
        return
    with sqlite_migration_lock(f'sqlite:///{database}', timeout_seconds=timeout_seconds):
        _apply()
@dataclass(frozen=True)
class CleanupResult:
    removed_files: int = 0
    removed_directories: int = 0
    skipped_files: int = 0
def _is_link_or_reparse(stat_result) -> bool:
    if stat.S_ISLNK(stat_result.st_mode):
        return True
    return bool(getattr(stat_result, 'st_file_attributes', 0) & 1024)
def cleanup_expired_files(root: str | os.PathLike[str], *, max_age_seconds: float, max_files: int=100) -> CleanupResult:
    if not root:
        return CleanupResult()
    raw_path = Path(root)
    try:
        root_stat = os.lstat(raw_path)
    except OSError:
        return CleanupResult()
    if _is_link_or_reparse(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
        return CleanupResult()
    root_path = raw_path.resolve()
    now = time.time()
    candidates, skipped = ([], 0)
    try:
        entries = os.scandir(root_path)
    except OSError:
        return CleanupResult()
    with entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
                if _is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
                    skipped += 1
                    continue
                if now - info.st_mtime >= max(0.0, float(max_age_seconds)):
                    candidates.append((info.st_mtime, entry))
            except OSError:
                skipped += 1
    removed = 0
    for _, entry in sorted(candidates, key=lambda item: (item[0], item[1].name))[:max(0, int(max_files))]:
        try:
            os.unlink(entry.path)
            removed += 1
        except OSError:
            skipped += 1
    return CleanupResult(removed_files=removed, skipped_files=skipped)
def cleanup_expired_directories(root: str | os.PathLike[str], *, max_age_seconds: float, max_dirs: int=20) -> CleanupResult:
    if not root:
        return CleanupResult()
    raw_path = Path(root)
    try:
        root_stat = os.lstat(raw_path)
    except OSError:
        return CleanupResult()
    if _is_link_or_reparse(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
        return CleanupResult()
    root_path = raw_path.resolve()
    now = time.time()
    candidates, skipped = ([], 0)
    try:
        entries = os.scandir(root_path)
    except OSError:
        return CleanupResult()
    with entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
                if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
                    skipped += 1
                    continue
                if now - info.st_mtime >= max(0.0, float(max_age_seconds)):
                    candidates.append((info.st_mtime, entry))
            except OSError:
                skipped += 1
    root_norm = os.path.normcase(str(root_path))
    def _within_root(candidate: str) -> bool:
        try:
            norm_cand = os.path.normcase(os.path.realpath(candidate))
            return norm_cand != root_norm and os.path.commonpath([root_norm, norm_cand]) == root_norm
        except (OSError, ValueError):
            return False
    def _unlock_tree_topdown(base_dir: str) -> None:
        stack = [base_dir]
        while stack:
            cur = stack.pop()
            if not _within_root(cur):
                continue
            with suppress(OSError):
                st = os.lstat(cur)
                if _is_link_or_reparse(st) or not stat.S_ISDIR(st.st_mode):
                    continue
                os.chmod(cur, 0o700)
                with os.scandir(cur) as sub_it:
                    for sub in sub_it:
                        with suppress(OSError):
                            sst = sub.stat(follow_symlinks=False)
                            if not _is_link_or_reparse(sst) and stat.S_ISDIR(sst.st_mode):
                                stack.append(sub.path)
    def _chmod_retry(func, target, _exc):
        with suppress(OSError):
            st = os.lstat(target)
            if not _is_link_or_reparse(st) and _within_root(target):
                os.chmod(target, 0o700)
            parent = os.path.dirname(target)
            if parent:
                pst = os.lstat(parent)
                if not _is_link_or_reparse(pst) and _within_root(parent):
                    os.chmod(parent, 0o700)
        with suppress(OSError, TypeError):
            if func is not os.open:
                func(target)
    removed = 0
    for _, entry in sorted(candidates, key=lambda item: (item[0], item[1].name))[:max(0, int(max_dirs))]:
        try:
            shutil.rmtree(entry, onerror=_chmod_retry)
            if os.path.lexists(entry.path):
                _unlock_tree_topdown(entry.path)
                shutil.rmtree(entry, onerror=_chmod_retry)
            if not os.path.lexists(entry.path):
                removed += 1
            else:
                skipped += 1
        except OSError:
            _unlock_tree_topdown(entry.path)
            try:
                shutil.rmtree(entry, onerror=_chmod_retry)
                if not os.path.lexists(entry.path):
                    removed += 1
                else:
                    skipped += 1
            except OSError:
                skipped += 1
    return CleanupResult(removed_directories=removed, skipped_files=skipped)
_SCHEMA_COLUMNS = {'user': {'must_change_password': 'BOOLEAN DEFAULT 0', 'failed_login_count': 'INTEGER DEFAULT 0', 'last_failed_login_at': 'DATETIME', 'locked_until': 'DATETIME', 'last_login_at': 'DATETIME', 'session_token': "VARCHAR(64) DEFAULT ''"}, 'judge_task': {'last_heartbeat_at': 'DATETIME', 'retry_count': 'INTEGER DEFAULT 0', 'last_error': 'TEXT', 'debug_log_path': 'VARCHAR(255)'}, 'submission': {'client_token': 'VARCHAR(128)'}, 'contest': {'close_registration_at_start': 'BOOLEAN DEFAULT 0 NOT NULL'}}
_SCHEMA_INDEXES = ('CREATE INDEX IF NOT EXISTS idx_contest_problem_status ON submission (contest_id, problem_id, status)', 'CREATE INDEX IF NOT EXISTS idx_contest_user_submitted_at ON submission (contest_id, user_id, submitted_at)', 'CREATE UNIQUE INDEX IF NOT EXISTS uq_contest_submission_client_token ON submission (user_id, contest_id, problem_id, client_token)', 'CREATE INDEX IF NOT EXISTS idx_judge_task_status_created ON judge_task (status, created_at)', 'CREATE INDEX IF NOT EXISTS idx_judge_task_status_heartbeat ON judge_task (status, last_heartbeat_at)', 'CREATE INDEX IF NOT EXISTS idx_submission_submitted_at ON submission (submitted_at)', 'CREATE INDEX IF NOT EXISTS idx_submission_user_submitted_at ON submission (user_id, submitted_at)', 'CREATE INDEX IF NOT EXISTS idx_submission_problem ON submission (problem_id)', 'CREATE INDEX IF NOT EXISTS idx_contest_problem_problem ON contest_problem (problem_id)', 'CREATE INDEX IF NOT EXISTS idx_contest_problem_contest_alias ON contest_problem (contest_id, alias)', 'CREATE INDEX IF NOT EXISTS idx_contest_participant_user ON contest_participant (user_id)', 'CREATE INDEX IF NOT EXISTS idx_contest_start_time ON contest (start_time)', 'CREATE INDEX IF NOT EXISTS idx_user_role_active ON user (role, is_active)')
def run_app_schema_migrations(db_uri, timeout_seconds=30, *, _lock_held=False):
    if not db_uri.startswith('sqlite:///'):
        return
    db_path = db_uri.replace('sqlite:///', '', 1).split('?', 1)[0]
    if db_path == ':memory:':
        return
    def migrate_columns_and_indexes(connection):
        for table, additions in _SCHEMA_COLUMNS.items():
            existing = {row[1] for row in connection.execute(f"PRAGMA table_info('{table}')").fetchall()}
            for name, col_type in additions.items():
                if name not in existing:
                    connection.execute(f'ALTER TABLE {table} ADD COLUMN {name} {col_type}')
        for stmt in _SCHEMA_INDEXES:
            connection.execute(stmt)
    def migrate_contest_problem_aliases(connection):
        rows = connection.execute("SELECT id, contest_id, display_order FROM contest_problem WHERE alias IS NULL OR TRIM(alias) = '' ORDER BY contest_id, display_order, id").fetchall()
        if not rows:
            return
        taken = {}
        for cid, alias in connection.execute("SELECT contest_id, alias FROM contest_problem WHERE alias IS NOT NULL AND TRIM(alias) <> ''").fetchall():
            taken.setdefault(cid, set()).add(str(alias).strip().upper())
        for row_id, cid, _ in rows:
            used = taken.setdefault(cid, set())
            label = next((chr(ord('A') + i) for i in range(26) if chr(ord('A') + i) not in used), None)
            if label is None:
                label = next((f'P{n}' for n in range(1, 10000) if f'P{n}' not in used))
            used.add(label)
            connection.execute('UPDATE contest_problem SET alias = ? WHERE id = ?', (label, row_id))
    def migrate_user_session_tokens(connection):
        existing = {row[1] for row in connection.execute("PRAGMA table_info('user')").fetchall()}
        if 'session_token' not in existing:
            connection.execute("ALTER TABLE user ADD COLUMN session_token VARCHAR(64) DEFAULT ''")
        rows = connection.execute("SELECT id FROM user WHERE session_token IS NULL OR TRIM(session_token) = ''").fetchall()
        for (uid,) in rows:
            connection.execute('UPDATE user SET session_token = ? WHERE id = ?', (secrets.token_hex(16), uid))
    def migrate_v4_perf_indexes(connection):
        perf_indexes = (
            ('user', ('username',), 'CREATE INDEX IF NOT EXISTS idx_user_lower_username ON user (lower(username))'),
            ('user', ('email',), 'CREATE INDEX IF NOT EXISTS idx_user_lower_email ON user (lower(email))'),
            ('problem', ('is_public', 'difficulty', 'id'), 'CREATE INDEX IF NOT EXISTS idx_problem_public_diff_id ON problem (is_public, difficulty, id)'),
            ('contest', ('is_public', 'is_sealed', 'end_time'), 'CREATE INDEX IF NOT EXISTS idx_contest_public_sealed_end ON contest (is_public, is_sealed, end_time)'),
            ('contest', ('start_time', 'end_time'), 'CREATE INDEX IF NOT EXISTS idx_contest_start_end ON contest (start_time, end_time)'),
            ('contest_participant', ('contest_id', 'is_disqualified', 'user_id'), 'CREATE INDEX IF NOT EXISTS idx_contest_participant_cid_disq_uid ON contest_participant (contest_id, is_disqualified, user_id)'),
            ('submission', ('user_id', 'status', 'problem_id', 'contest_id'), 'CREATE INDEX IF NOT EXISTS idx_submission_uid_status_pid_cid ON submission (user_id, status, problem_id, contest_id)'),
            ('submission', ('contest_id', 'submitted_at', 'status', 'judged_at'), 'CREATE INDEX IF NOT EXISTS idx_submission_cid_sub_status_judged ON submission (contest_id, submitted_at, status, judged_at)'),
            ('submission', ('problem_id', 'status', 'user_id'), 'CREATE INDEX IF NOT EXISTS idx_submission_pid_status_uid ON submission (problem_id, status, user_id)'),
            ('judge_task', ('status', 'started_at'), 'CREATE INDEX IF NOT EXISTS idx_judge_task_status_started ON judge_task (status, started_at)'),
            ('judge_task', ('status', 'submission_id'), 'CREATE INDEX IF NOT EXISTS idx_judge_task_status_sub ON judge_task (status, submission_id)'),
        )
        col_cache = {}
        for table, req_cols, stmt in perf_indexes:
            if table not in col_cache:
                col_cache[table] = {row[1] for row in connection.execute(f"PRAGMA table_info('{table}')").fetchall()}
            if col_cache[table] and all(col in col_cache[table] for col in req_cols):
                connection.execute(stmt)
    def migrate_v5_covering_indexes(connection):
        covering_indexes = (
            ('submission', ('contest_id', 'user_id', 'problem_id', 'submitted_at', 'status'), 'CREATE INDEX IF NOT EXISTS idx_submission_contest_ranklist ON submission (contest_id, user_id, problem_id, submitted_at, status)'),
            ('judge_task', ('status', 'completed_at'), 'CREATE INDEX IF NOT EXISTS idx_judge_task_status_completed ON judge_task (status, completed_at)'),
            ('submission', ('problem_id', 'submitted_at'), 'CREATE INDEX IF NOT EXISTS idx_submission_problem_submitted_at ON submission (problem_id, submitted_at)'),
            ('submission', ('status', 'submitted_at'), 'CREATE INDEX IF NOT EXISTS idx_submission_status_submitted_at ON submission (status, submitted_at)'),
        )
        col_cache = {}
        for table, req_cols, stmt in covering_indexes:
            if table not in col_cache:
                col_cache[table] = {row[1] for row in connection.execute(f"PRAGMA table_info('{table}')").fetchall()}
            if col_cache[table] and all(col in col_cache[table] for col in req_cols):
                connection.execute(stmt)
    def migrate_v6_hot_indexes(connection):
        hot_indexes = (
            ('contest', ('is_public', 'start_time'), 'CREATE INDEX IF NOT EXISTS idx_contest_public_start_time ON contest (is_public, start_time)'),
            ('problem', ('is_public', 'id'), 'CREATE INDEX IF NOT EXISTS idx_problem_public_id ON problem (is_public, id)'),
            ('contest_participant', ('contest_id', 'joined_at', 'id'), 'CREATE INDEX IF NOT EXISTS idx_contest_participant_cid_joined ON contest_participant (contest_id, joined_at, id)'),
            ('submission', ('user_id', 'status', 'submitted_at'), 'CREATE INDEX IF NOT EXISTS idx_submission_user_status_submitted_at ON submission (user_id, status, submitted_at)'),
            ('submission', ('user_id', 'problem_id', 'submitted_at'), 'CREATE INDEX IF NOT EXISTS idx_submission_user_problem_submitted_at ON submission (user_id, problem_id, submitted_at)'),
            ('submission', ('contest_id', 'problem_id', 'submitted_at', 'user_id', 'status'), 'CREATE INDEX IF NOT EXISTS idx_submission_cid_pid_sub_uid_status ON submission (contest_id, problem_id, submitted_at, user_id, status)'),
        )
        col_cache = {}
        for table, req_cols, stmt in hot_indexes:
            if table not in col_cache:
                col_cache[table] = {row[1] for row in connection.execute(f"PRAGMA table_info('{table}')").fetchall()}
            if col_cache[table] and all(col in col_cache[table] for col in req_cols):
                connection.execute(stmt)
    def migrate_v7_login_failure_window(connection):
        existing = {row[1] for row in connection.execute("PRAGMA table_info('user')").fetchall()}
        if 'last_failed_login_at' not in existing:
            connection.execute('ALTER TABLE user ADD COLUMN last_failed_login_at DATETIME')
    def migrate_v8_unique_contest_problem_alias(connection):
        cols = {row[1] for row in connection.execute("PRAGMA table_info('contest_problem')").fetchall()}
        if not {'id', 'contest_id', 'alias'}.issubset(cols):
            return
        rows = connection.execute('SELECT id, contest_id, alias FROM contest_problem ORDER BY contest_id, display_order, id').fetchall()
        taken = {}
        to_fix = []
        for row_id, cid, raw_alias in rows:
            used = taken.setdefault(cid, set())
            norm = str(raw_alias).strip().upper() if raw_alias is not None else ''
            if not norm or norm in used:
                to_fix.append((row_id, cid))
            else:
                used.add(norm)
        for row_id, cid in to_fix:
            used = taken.setdefault(cid, set())
            label = next((chr(ord('A') + i) for i in range(26) if chr(ord('A') + i) not in used), None)
            if label is None:
                label = next((f'P{n}' for n in range(1, 10000) if f'P{n}' not in used))
            used.add(label)
            connection.execute('UPDATE contest_problem SET alias = ? WHERE id = ?', (label, row_id))
        connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_contest_problem_alias ON contest_problem (contest_id, alias)')
    def migrate_v9_practice_idempotency_index(connection):
        cols = {row[1] for row in connection.execute("PRAGMA table_info('submission')").fetchall()}
        if {'user_id', 'problem_id', 'contest_id', 'client_token'}.issubset(cols):
            connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_practice_submission_client_token ON submission (user_id, problem_id, client_token) WHERE contest_id IS NULL AND client_token IS NOT NULL')
    run_sqlite_migrations(db_path, [migrate_columns_and_indexes, migrate_contest_problem_aliases, migrate_user_session_tokens, migrate_v4_perf_indexes, migrate_v5_covering_indexes, migrate_v6_hot_indexes, migrate_v7_login_failure_window, migrate_v8_unique_contest_problem_alias, migrate_v9_practice_idempotency_index], timeout_seconds=max(1, timeout_seconds), _lock_held=_lock_held)
