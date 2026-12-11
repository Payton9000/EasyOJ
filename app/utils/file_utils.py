from contextlib import suppress
import logging, os, shutil, stat, time
from dataclasses import dataclass
from threading import Lock
logger = logging.getLogger(__name__)
TESTCASE_MUTATION_LOCK = Lock()
def session_in_transaction(session):
    """Return whether a SQLAlchemy Session or scoped_session has an open transaction."""
    target = session() if callable(session) else session
    in_tx = getattr(target, 'in_transaction', None)
    return bool(in_tx()) if callable(in_tx) else False


def begin_sqlite_immediate(session):
    """Acquire SQLite RESERVED write lock immediately to serialize cross-process writers."""
    try:
        bind = session.get_bind()
        if bind is not None and getattr(bind.dialect, 'name', '') == 'sqlite':
            from sqlalchemy import text
            if not session_in_transaction(session):
                session.execute(text('BEGIN IMMEDIATE'))
    except Exception as exc:
        from sqlalchemy.exc import OperationalError
        if isinstance(exc, OperationalError):
            logger.warning('SQLite BEGIN IMMEDIATE failed: %s', exc)
            raise
_BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
FILE_EXTENSION = {'cpp': 'main.cpp', 'java': 'Main.java', 'python': 'main.py'}
TESTCASE_LIMIT_KEYS = ('TESTCASE_MAX_INPUT_BYTES', 'TESTCASE_MAX_OUTPUT_BYTES', 'TESTCASE_MAX_COUNT', 'TESTCASE_MAX_PROBLEM_BYTES', 'TESTCASE_MAX_GLOBAL_BYTES', 'TESTCASE_MIN_FREE_SPACE_BYTES', 'TESTCASE_UPLOAD_CHUNK_BYTES')
class TestcaseDataError(ValueError):
    """Raised when stored test data is missing, malformed, or unsafe."""
class TestcaseUploadError(TestcaseDataError):
    """Raised when an upload cannot be accepted within the configured policy."""
@dataclass(frozen=True)
class TestcaseFile:
    number: int
    input_path: str
    output_path: str
    input_size: int
    output_size: int
def language_source_filename(language):
    try:
        from flask import current_app
        config = current_app.config
    except RuntimeError:
        config = {'SUPPORTED_LANGUAGES': {}}
    from app.judge.languages import source_filename
    try:
        return source_filename(config, language)
    except ValueError:
        if language in FILE_EXTENSION:
            return FILE_EXTENSION[language]
        raise
def _base_dir():
    try:
        from flask import current_app
        return current_app.config.get('BASE_DIR', _BASE_DIR)
    except RuntimeError:
        return _BASE_DIR
def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
def testcase_limits(config=None):
    if config is None:
        try:
            from flask import current_app
            config = current_app.config
        except RuntimeError as exc:
            raise TestcaseDataError('testcase limits require an application config') from exc
    result = {}
    for key in TESTCASE_LIMIT_KEYS:
        value = config.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TestcaseDataError(f'invalid testcase limit: {key}')
        if value <= 0 and key != 'TESTCASE_MIN_FREE_SPACE_BYTES':
            raise TestcaseDataError(f'invalid testcase limit: {key}')
        if value < 0:
            raise TestcaseDataError(f'invalid testcase limit: {key}')
        result[key] = value
    return result
_WINDOWS_RESERVED_NAMES = frozenset({'CON', 'PRN', 'AUX', 'NUL'} | {f'COM{i}' for i in range(1, 10)} | {f'LPT{i}' for i in range(1, 10)})
def validate_upload_filename(filename, extension):
    if not isinstance(filename, str) or not filename or '\x00' in filename or (':' in filename):
        raise TestcaseUploadError('invalid upload filename')
    ext_lower = extension.lower()
    normalized = filename.replace('\\', '/')
    if '/' in normalized or normalized in {'.', '..'} or (not normalized.lower().endswith(ext_lower)):
        raise TestcaseUploadError('invalid upload filename')
    stem = normalized[:-len(ext_lower)]
    if not stem or stem in {'.', '..'} or stem.split('.')[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise TestcaseUploadError('invalid upload filename')
    return normalized
def _is_reparse_or_symlink(path, stat_result=None):
    if stat_result is None:
        try:
            stat_result = os.lstat(path)
        except OSError as exc:
            raise TestcaseDataError(f'cannot inspect testcase path: {path}') from exc
    if stat.S_ISLNK(stat_result.st_mode):
        return True
    return bool(getattr(stat_result, 'st_file_attributes', 0) & 1024)
def testcase_dir(problem_id, base_dir=None):
    if isinstance(problem_id, bool) or not isinstance(problem_id, int) or problem_id <= 0:
        raise ValueError(f'Invalid problem_id: {problem_id!r}')
    root = base_dir or _base_dir()
    return os.path.abspath(os.path.join(root, 'data', 'problems', str(problem_id), 'testcases'))
def validate_testcase_directory(testcase_dir):
    testcase_dir = os.path.abspath(testcase_dir)
    base_dir = os.path.abspath(os.path.join(testcase_dir, '..', '..', '..', '..'))
    paths = (os.path.join(base_dir, 'data'), os.path.join(base_dir, 'data', 'problems'), os.path.dirname(testcase_dir), testcase_dir)
    for path in paths:
        if os.path.lexists(path) and (_is_reparse_or_symlink(path) or not os.path.isdir(path)):
            raise TestcaseDataError(f'unsafe testcase directory: {path}')
def _scan_testcase_files(testcase_dir, limits, *, enforce_file_limits=True, enforce_quotas=True):
    validate_testcase_directory(testcase_dir)
    if not os.path.lexists(testcase_dir):
        return []
    if _is_reparse_or_symlink(testcase_dir) or not os.path.isdir(testcase_dir):
        raise TestcaseDataError(f'unsafe testcase directory: {testcase_dir}')
    pairs = {}
    try:
        with os.scandir(testcase_dir) as entries:
            for entry in entries:
                lower = entry.name.lower()
                if not (lower.endswith('.in') or lower.endswith('.out')):
                    continue
                extension = '.in' if lower.endswith('.in') else '.out'
                validate_upload_filename(entry.name, extension)
                stem = entry.name[:-len(extension)]
                if not (stem.isascii() and stem.isdigit()) or stem.startswith('0') or int(stem) <= 0:
                    raise TestcaseDataError(f'invalid testcase number: {entry.name}')
                path = os.path.join(testcase_dir, entry.name)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise TestcaseDataError(f'cannot inspect testcase file: {path}') from exc
                if _is_reparse_or_symlink(path, info) or not stat.S_ISREG(info.st_mode):
                    raise TestcaseDataError(f'unsafe testcase file: {path}')
                limit_key = 'TESTCASE_MAX_INPUT_BYTES' if extension == '.in' else 'TESTCASE_MAX_OUTPUT_BYTES'
                if enforce_file_limits and info.st_size > limits[limit_key]:
                    raise TestcaseDataError(f'testcase file exceeds limit: {entry.name}')
                pairs.setdefault(int(stem), {})[extension] = (path, info.st_size)
    except OSError as exc:
        raise TestcaseDataError(f'cannot list testcase directory: {testcase_dir}') from exc
    result = []
    for number in sorted(pairs):
        pair = pairs[number]
        if '.in' not in pair or '.out' not in pair:
            raise TestcaseDataError(f'missing matching testcase file: {number}')
        result.append(TestcaseFile(number, pair['.in'][0], pair['.out'][0], pair['.in'][1], pair['.out'][1]))
    if enforce_quotas and len(result) > limits['TESTCASE_MAX_COUNT']:
        raise TestcaseDataError('testcase count exceeds limit')
    if enforce_quotas and sum((case.input_size + case.output_size for case in result)) > limits['TESTCASE_MAX_PROBLEM_BYTES']:
        raise TestcaseDataError('problem testcase quota exceeded')
    return result
def _iter_problem_dirs(base_dir):
    problems_dir = os.path.join(base_dir, 'data', 'problems')
    if not os.path.lexists(problems_dir):
        return []
    if _is_reparse_or_symlink(problems_dir) or not os.path.isdir(problems_dir):
        raise TestcaseDataError(f'unsafe problems directory: {problems_dir}')
    result = []
    for name in os.listdir(problems_dir):
        path = os.path.join(problems_dir, name)
        if not name.isdigit():
            continue
        if _is_reparse_or_symlink(path) or not os.path.isdir(path):
            raise TestcaseDataError(f'unsafe problem directory: {path}')
        result.append(path)
    return result
def testcase_storage_usage(base_dir=None, config=None):
    limits = testcase_limits(config)
    root = base_dir or _base_dir()
    total = 0
    for problem_dir in _iter_problem_dirs(root):
        tc_dir = os.path.join(problem_dir, 'testcases')
        if not os.path.lexists(tc_dir):
            continue
        if _is_reparse_or_symlink(tc_dir) or not os.path.isdir(tc_dir):
            raise TestcaseDataError(f'unsafe testcase directory: {tc_dir}')
        with os.scandir(tc_dir) as entries:
            for entry in entries:
                if _is_reparse_or_symlink(entry.path):
                    raise TestcaseDataError(f'unsafe testcase file: {entry.path}')
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        total += info.st_size
                except OSError:
                    continue
    if total > limits['TESTCASE_MAX_GLOBAL_BYTES']:
        raise TestcaseDataError('global testcase quota exceeded')
    return total
def available_disk_bytes(path):
    try:
        disk_path = os.path.abspath(path)
        while disk_path and (not os.path.exists(disk_path)):
            parent = os.path.dirname(disk_path)
            if parent == disk_path:
                break
            disk_path = parent
        return shutil.disk_usage(disk_path).free
    except OSError as exc:
        raise TestcaseUploadError('cannot determine available disk space') from exc
def validate_testcase_storage(problem_id, config=None, base_dir=None):
    limits = testcase_limits(config)
    root = base_dir or _base_dir()
    directory = testcase_dir(problem_id, root)
    cases = _scan_testcase_files(directory, limits, enforce_file_limits=False)
    usage = testcase_storage_usage(root, limits)
    if available_disk_bytes(directory) < limits['TESTCASE_MIN_FREE_SPACE_BYTES']:
        raise TestcaseUploadError('minimum free disk space would be violated')
    return (cases, usage)
def validate_testcase_upload(problem_id, input_size, output_size, config=None, base_dir=None):
    limits = testcase_limits(config)
    if any((isinstance(size, bool) or not isinstance(size, int) for size in (input_size, output_size))):
        raise TestcaseUploadError('invalid testcase size')
    if input_size > limits['TESTCASE_MAX_INPUT_BYTES']:
        raise TestcaseUploadError('input testcase file exceeds limit')
    if output_size > limits['TESTCASE_MAX_OUTPUT_BYTES']:
        raise TestcaseUploadError('output testcase file exceeds limit')
    if input_size < 0 or output_size < 0:
        raise TestcaseUploadError('invalid testcase size')
    root = base_dir or _base_dir()
    directory = testcase_dir(problem_id, root)
    existing = _scan_testcase_files(directory, limits, enforce_file_limits=False)
    existing_problem_bytes = sum((case.input_size + case.output_size for case in existing))
    if len(existing) + 1 > limits['TESTCASE_MAX_COUNT']:
        raise TestcaseUploadError('testcase count limit reached')
    incoming = input_size + output_size
    if existing_problem_bytes + incoming > limits['TESTCASE_MAX_PROBLEM_BYTES']:
        raise TestcaseUploadError('problem testcase quota reached')
    if testcase_storage_usage(root, limits) + incoming > limits['TESTCASE_MAX_GLOBAL_BYTES']:
        raise TestcaseUploadError('global testcase quota reached')
    if available_disk_bytes(directory) < limits['TESTCASE_MIN_FREE_SPACE_BYTES'] + incoming:
        raise TestcaseUploadError('insufficient free disk space')
    return limits
def _judge_temp_dir():
    try:
        from flask import current_app
        configured = current_app.config.get('JUDGE_TEMP_DIR')
        if configured:
            return os.path.abspath(configured)
    except RuntimeError:
        pass
    return os.path.join(_base_dir(), 'data', 'temp')
def create_judge_workspace(submission_id):
    temp_dir = _judge_temp_dir()
    ensure_dir(temp_dir)
    workspace_name = f'judge_{submission_id}_{int(time.time() * 1000)}_{os.urandom(4).hex()}'
    workspace = os.path.join(temp_dir, workspace_name)
    ensure_dir(workspace)
    return os.path.abspath(workspace)
def cleanup_dir(path):
    abs_path = os.path.abspath(path)
    base_temp = _judge_temp_dir()
    try:
        if os.path.lexists(abs_path) and _is_reparse_or_symlink(abs_path):
            logger.error('Refusing to delete symlink or reparse point: %s', abs_path)
            return
        temp_root = os.path.realpath(base_temp)
        real_path = os.path.realpath(abs_path)
    except (ValueError, OSError):
        temp_root = os.path.abspath(base_temp)
        real_path = abs_path
    norm_temp = os.path.normcase(temp_root)
    norm_path = os.path.normcase(real_path)
    try:
        inside = os.path.commonpath([norm_temp, norm_path]) == norm_temp and norm_path != norm_temp
    except ValueError:
        inside = False
    if not inside:
        logger.error('Refusing to delete path outside data/temp: %s', abs_path)
        return
    def _is_link_safe(target):
        try:
            st = os.lstat(target)
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode):
            return True
        return bool(getattr(st, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
    def _within_root(target):
        try:
            norm_target = os.path.normcase(os.path.realpath(target))
            return os.path.commonpath([norm_path, norm_target]) == norm_path
        except (ValueError, OSError):
            return False
    def _chmod_retry(func, target, _exc):
        with suppress(OSError):
            if not _is_link_safe(target) and _within_root(target):
                os.chmod(target, 0o700)
            parent = os.path.dirname(target)
            if parent and not _is_link_safe(parent) and _within_root(parent):
                os.chmod(parent, 0o700)
        if func is not os.open:
            with suppress(OSError, TypeError):
                func(target)
    def _unlock_tree_topdown(root_dir):
        stack = [root_dir]
        while stack:
            cur = stack.pop()
            if _is_link_safe(cur) or not _within_root(cur):
                continue
            with suppress(OSError):
                os.chmod(cur, 0o700)
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        if _is_link_safe(entry.path) or not _within_root(entry.path):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            with suppress(OSError):
                                os.chmod(entry.path, 0o700)
            except OSError:
                continue
    try:
        shutil.rmtree(abs_path, onerror=_chmod_retry)
        if os.path.lexists(abs_path):
            _unlock_tree_topdown(abs_path)
            shutil.rmtree(abs_path, onerror=_chmod_retry)
    except Exception:
        try:
            _unlock_tree_topdown(abs_path)
            shutil.rmtree(abs_path, onerror=_chmod_retry)
        except Exception as e:
            logger.error('Failed to cleanup directory %s: %s', abs_path, e)
def write_code_file(work_dir, code, language):
    filename = language_source_filename(language)
    file_path = os.path.join(work_dir, filename)
    with open(file_path, 'w', encoding='utf-8') as f:
        f.write(code)
    return os.path.abspath(file_path)
def iter_testcase_files(problem_id):
    limits = testcase_limits()
    yield from _scan_testcase_files(testcase_dir(problem_id), limits)
def read_test_case_input(case):
    try:
        with open(case.input_path, encoding='utf-8') as input_file:
            return input_file.read()
    except (OSError, UnicodeError) as exc:
        raise TestcaseDataError(f'cannot read testcase {case.number}') from exc
def read_test_case_output(case):
    try:
        with open(case.output_path, encoding='utf-8') as output_file:
            return output_file.read()
    except (OSError, UnicodeError) as exc:
        raise TestcaseDataError(f'cannot read testcase {case.number}') from exc
def read_test_case(case):
    return (read_test_case_input(case), read_test_case_output(case))
def iter_test_cases(problem_id):
    for case in iter_testcase_files(problem_id):
        yield read_test_case(case)
def load_test_cases(problem_id):
    return list(iter_test_cases(problem_id))
def count_test_cases(problem_id):
    return sum((1 for _ in iter_testcase_files(problem_id)))
def get_submission_dir(submission_id):
    return os.path.abspath(os.path.join(_base_dir(), 'data', 'submissions', str(submission_id)))
