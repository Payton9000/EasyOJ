from app.utils.time_utils import utc_now
from contextlib import suppress
import json, logging, multiprocessing, os, queue, signal, sys, tempfile, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
def _orm():
    from app import db
    from app.models.judge_task import JudgeTask
    from app.models.submission import Submission
    return (db, JudgeTask, Submission)
from sqlalchemy.exc import IntegrityError
logger = logging.getLogger(__name__)
HEARTBEAT_MIN_INTERVAL_SECONDS, TASK_RECOVERY_MESSAGE, STALE_QUEUE_MESSAGE, WORKER_LOST_MESSAGE = (0.5, 'Judge task recovered after worker restart.', 'Judge task remained queued beyond the watchdog limit.', 'Judge worker exited before completing the task.')
def _compute_parallel_workers(cfg_max, free_ram_mb, memory_limit_mb, num_cases, min_available_mb=0):
    cfg_max = max(1, int(cfg_max))
    num_cases = max(1, int(num_cases))
    eff_mem = max(64, int(memory_limit_mb or 64))
    reserve_mb = max(0, int(min_available_mb or 0))
    free_mb = max(0, int(free_ram_mb or 0) - reserve_mb)
    budget_cap = max(1, free_mb // eff_mem) if free_mb >= eff_mem else 1
    return max(1, min(cfg_max, budget_cap, num_cases))
def _free_ram_mb():
    try:
        import psutil
        return int(psutil.virtual_memory().available // (1024 * 1024))
    except Exception:
        return 4096
class _TaskHeartbeat:
    def __init__(self, app, task, task_timeout_ms=180000):
        self.app = app
        self.task_id = getattr(task, 'id', None)
        self.worker_id = getattr(task, 'worker_id', None)
        self.retry_count = getattr(task, 'retry_count', 0) or 0
        self.interval = max(2.0, min(10.0, float(task_timeout_ms or 180000) / 4000.0))
        self.stop_event = threading.Event()
        self.superseded_event = threading.Event()
        self._thread = None
    def __enter__(self):
        if self.app is not None and self.task_id is not None and self.worker_id is not None:
            self._thread = threading.Thread(target=self._run, name=f'TaskHeartbeat-{self.task_id}', daemon=True)
            self._thread.start()
        return self
    def _run(self):
        while not self.stop_event.wait(self.interval):
            try:
                with self.app.app_context():
                    db, JudgeTask, _ = _orm()
                    try:
                        updated = JudgeTask.query.filter(JudgeTask.id == self.task_id, JudgeTask.status == 'Running', JudgeTask.worker_id == self.worker_id, JudgeTask.retry_count == self.retry_count).update({JudgeTask.last_heartbeat_at: utc_now()}, synchronize_session=False)
                        if updated:
                            db.session.commit()
                        else:
                            db.session.rollback()
                            self.superseded_event.set()
                            return
                    except Exception:
                        with suppress(Exception):
                            db.session.rollback()
                    finally:
                        with suppress(Exception):
                            db.session.remove()
            except Exception:
                return
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        return False
class _JudgeExecutionService:
    def __init__(self, app, max_retries, log_dir):
        self.app, self.max_retries, self.log_dir = (app, max_retries, log_dir)
        if self.log_dir:
            os.makedirs(self.log_dir, exist_ok=True)
    def execute_judge(self, submission, task) -> dict:
        from app import db
        from app.judge.comparator import Comparator
        from app.judge.compiler import Compiler
        from app.judge.executor import Executor
        from app.utils.file_utils import cleanup_dir, create_judge_workspace, iter_testcase_files, read_test_case_input, read_test_case_output, write_code_file
        work_dir, case_logs = (None, [])
        try:
            work_dir = create_judge_workspace(submission.id)
            source_path = write_code_file(work_dir, submission.code, submission.language)
            compiler = Compiler(self.app)
            executor = Executor(self.app)
            comparator = Comparator()
            cfg = self.app.config
            task_timeout_ms = cfg.get('JUDGE_TASK_TIMEOUT_MS', 180000)
            cases = list(iter_testcase_files(submission.problem_id))
            total = len(cases)
            if not total:
                return {'status': 'Failed', 'error_message': 'No test cases', 'passed': 0, 'total': 0}
            from app.judge.languages import get_language_spec
            lang_spec = get_language_spec(cfg, submission.language)
            if lang_spec.get('compile_args') or submission.language == 'python':
                with _TaskHeartbeat(self.app, task, task_timeout_ms) as hb:
                    compile_result = compiler.compile(source_path, submission.language, work_dir)
                if hb.superseded_event.is_set():
                    self.write_judge_log(submission.id, case_logs, 'Superseded', task=task)
                    return {'status': 'Superseded', 'error_message': 'Task was requeued by the supervisor', 'passed': 0, 'total': total}
                if not compile_result['success']:
                    if compile_result.get('system_error'):
                        return {'status': 'SystemError', 'error_message': 'Compilation sandbox error', 'passed': 0, 'total': 0}
                    ce_err = str(compile_result.get('error') or '')
                    for base in (work_dir, os.path.realpath(work_dir), cfg.get('JUDGE_TEMP_DIR', '')):
                        if base:
                            for pfx in (base + os.sep, base.replace('\\', '/') + '/', base):
                                ce_err = ce_err.replace(pfx, '')
                    return {'status': 'CE', 'error_message': ce_err, 'passed': 0, 'total': 0}
            problem = submission.problem
            default_time = cfg.get('JUDGE_TIMEOUT', 30000)
            max_time = cfg.get('MAX_TIME_LIMIT_MS', default_time)
            time_limit = max(1, min(int((problem.time_limit if problem else None) or default_time), int(max_time)))
            default_memory = 256
            max_memory = cfg.get('MAX_MEMORY_LIMIT_MB', 512)
            memory_limit = max(1, min(int((problem.memory_limit if problem else None) or default_memory), int(max_memory)))
            max_time_used, max_memory_used, passed = (0, 0, 0)
            last_heartbeat = time.monotonic()
            batch_session = None
            if len(cases) >= 2 and type(executor).execute is Executor.execute:
                try:
                    batch_session = executor.open_batch_session(work_dir, submission.language, time_limit, memory_limit)
                except Exception:
                    batch_session = None
            win_parallel = 1
            if batch_session is None and sys.platform == 'win32' and (len(cases) >= 2) and (type(executor).execute is Executor.execute):
                raw_par = cfg.get('WIN_PARALLEL_CASES', os.environ.get('EASYOJ_WIN_PARALLEL_CASES', 4))
                try:
                    cfg_max = max(1, int(raw_par))
                except (TypeError, ValueError):
                    cfg_max = 1
                if cfg_max > 1:
                    min_avail = cfg.get('JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB', 256)
                    win_parallel = _compute_parallel_workers(cfg_max, _free_ram_mb(), memory_limit, len(cases), min_available_mb=min_avail)
            def _retire_case(i, exec_result, expected_output=None, case=None, skip_heartbeat=False):
                nonlocal last_heartbeat, passed, max_time_used, max_memory_used
                status = exec_result.get('status', 'RE')
                case_log = {'case': i, 'status': status, 'time_ms': exec_result.get('time_used', 0), 'memory_kb': exec_result.get('memory_used', 0), 'error': exec_result.get('error', ''), 'output_sample': exec_result.get('output', '')[:512]}
                case_logs.append(case_log)
                now = time.monotonic()
                if not skip_heartbeat and now - last_heartbeat >= HEARTBEAT_MIN_INTERVAL_SECONDS:
                    from app.models.judge_task import JudgeTask
                    updated = JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Running', JudgeTask.worker_id == task.worker_id, JudgeTask.retry_count == (task.retry_count or 0)).update({JudgeTask.last_heartbeat_at: utc_now()}, synchronize_session=False)
                    if updated:
                        db.session.commit()
                    else:
                        db.session.rollback()
                        self.write_judge_log(submission.id, case_logs, 'Superseded', task=task)
                        return {'status': 'Superseded', 'error_message': 'Task was requeued by the supervisor', 'passed': passed, 'total': total}
                    last_heartbeat = now
                if status != 'OK':
                    self.write_judge_log(submission.id, case_logs, status, task=task)
                    return {'status': status, 'error_message': exec_result.get('error', ''), 'time_used': exec_result.get('time_used', 0), 'memory_used': exec_result.get('memory_used', 0), 'passed': passed, 'total': total}
                if expected_output is None and case is not None:
                    expected_output = read_test_case_output(case)
                if not comparator.compare(exec_result.get('output', ''), expected_output):
                    case_log['status'] = 'WA'
                    case_log['expected_sample'] = expected_output[:512]
                    self.write_judge_log(submission.id, case_logs, 'WA', task=task)
                    return {'status': 'WA', 'error_message': f'Wrong answer on test case {i}', 'time_used': exec_result.get('time_used', 0), 'memory_used': exec_result.get('memory_used', 0), 'passed': passed, 'total': total}
                passed += 1
                max_time_used = max(max_time_used, exec_result.get('time_used', 0))
                max_memory_used = max(max_memory_used, exec_result.get('memory_used', 0))
                return None
            try:
                if win_parallel > 1:
                    import queue as _queue
                    import shutil as _shutil
                    case_inputs = [read_test_case_input(c) for c in cases]
                    expected_cache = {}
                    abort_lock = threading.Lock()
                    abort_watermark = [total]
                    slot_pool = _queue.Queue()
                    slot_dirs = []
                    for _sidx in range(win_parallel):
                        _sdir = os.path.join(work_dir, f'_case_slot_{_sidx}')
                        slot_dirs.append(_sdir)
                        slot_pool.put(_sdir)
                    def _stage_case_slot(dst_dir):
                        cleanup_dir(dst_dir)
                        os.makedirs(dst_dir, exist_ok=True)
                        with os.scandir(work_dir) as _it:
                            for _ent in _it:
                                if _ent.name.startswith('_case_slot_') or _ent.is_symlink():
                                    continue
                                _target = os.path.join(dst_dir, _ent.name)
                                if _ent.is_dir(follow_symlinks=False):
                                    _shutil.copytree(_ent.path, _target, symlinks=False, ignore=lambda src, names: [n for n in names if os.path.islink(os.path.join(src, n))])
                                else:
                                    _shutil.copy2(_ent.path, _target)
                    def _run_one(idx_0):
                        with abort_lock:
                            if idx_0 >= abort_watermark[0]:
                                return None
                        slot_dir = slot_pool.get()
                        try:
                            _stage_case_slot(slot_dir)
                            inp = case_inputs[idx_0]
                            res = executor.execute(slot_dir, submission.language, inp, time_limit, memory_limit)
                        finally:
                            cleanup_dir(slot_dir)
                            _slot_norm = os.path.normcase(os.path.abspath(slot_dir))
                            _hp = getattr(executor, 'hardened_paths', None)
                            if isinstance(_hp, set) and _hp:
                                from app.judge.sandbox import _HARDENED_PATHS_LOCK
                                with _HARDENED_PATHS_LOCK:
                                    for _k in [k for k in _hp if isinstance(k, tuple) and k and (k[0] == _slot_norm or k[0].startswith(_slot_norm + os.sep))]:
                                        _hp.discard(_k)
                            slot_pool.put(slot_dir)
                        st = res.get('status', 'RE')
                        is_ok = False
                        if st == 'OK':
                            exp = read_test_case_output(cases[idx_0])
                            expected_cache[idx_0] = exp
                            is_ok = comparator.compare(res.get('output', ''), exp)
                        if st != 'TLE' and not is_ok:
                            with abort_lock:
                                if idx_0 < abort_watermark[0]:
                                    abort_watermark[0] = idx_0
                        return res
                    try:
                        with _TaskHeartbeat(self.app, task, task_timeout_ms) as hb:
                            with ThreadPoolExecutor(max_workers=win_parallel) as pool:
                                futures = [pool.submit(_run_one, idx_0) for idx_0 in range(total)]
                                raw_results = [fut.result() for fut in futures]
                            if hb.superseded_event.is_set():
                                self.write_judge_log(submission.id, case_logs, 'Superseded', task=task)
                                return {'status': 'Superseded', 'error_message': 'Task was requeued by the supervisor', 'passed': passed, 'total': total}
                            for i, exec_result in enumerate(raw_results, 1):
                                if hb.superseded_event.is_set():
                                    self.write_judge_log(submission.id, case_logs, 'Superseded', task=task)
                                    return {'status': 'Superseded', 'error_message': 'Task was requeued by the supervisor', 'passed': passed, 'total': total}
                                inp = case_inputs[i - 1]
                                rerun_slot = slot_dirs[0]
                                if exec_result is None:
                                    _stage_case_slot(rerun_slot)
                                    try:
                                        exec_result = executor.execute(rerun_slot, submission.language, inp, time_limit, memory_limit)
                                    finally:
                                        cleanup_dir(rerun_slot)
                                else:
                                    st = exec_result.get('status', 'RE')
                                    if st == 'TLE' or (st == 'OK' and exec_result.get('time_used', 0) >= int(time_limit * 0.85)):
                                        _stage_case_slot(rerun_slot)
                                        try:
                                            exec_result = executor.execute(rerun_slot, submission.language, inp, time_limit, memory_limit)
                                        finally:
                                            cleanup_dir(rerun_slot)
                                early = _retire_case(i, exec_result, expected_cache.get(i - 1), case=cases[i - 1], skip_heartbeat=True)
                                if early is not None:
                                    return early
                    finally:
                        for _sdir in slot_dirs:
                            cleanup_dir(_sdir)
                elif batch_session is not None and hasattr(batch_session, 'run_batch') and (total <= 64):
                    case_inputs = [read_test_case_input(c) for c in cases]
                    second_session = None
                    if total >= 10 and _compute_parallel_workers(2, _free_ram_mb(), memory_limit, total, min_available_mb=cfg.get('JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB', 256)) >= 2:
                        try:
                            second_session = executor.open_batch_session(work_dir, submission.language, time_limit, memory_limit, non_blocking=True)
                        except Exception:
                            second_session = None
                    used_dual_session = second_session is not None
                    with _TaskHeartbeat(self.app, task, task_timeout_ms) as hb:
                        if second_session is not None:
                            try:
                                even_in = [case_inputs[idx] for idx in range(0, total, 2)]
                                odd_in = [case_inputs[idx] for idx in range(1, total, 2)]
                                with ThreadPoolExecutor(max_workers=2) as bpool:
                                    f_even = bpool.submit(batch_session.run_batch, even_in, True)
                                    f_odd = bpool.submit(second_session.run_batch, odd_in, True)
                                    try:
                                        even_res = f_even.result()
                                        odd_res = f_odd.result()
                                    except BaseException:
                                        for _sess in (batch_session, second_session):
                                            with suppress(Exception):
                                                _sess._tainted = True
                                                _raw = getattr(_sess, '_slot', _sess)
                                                if hasattr(_raw, '_kill_and_reap'):
                                                    _raw._kill_and_reap()
                                        raise
                                batch_results = []
                                for idx in range(total):
                                    src = even_res if idx % 2 == 0 else odd_res
                                    pos = idx // 2
                                    if pos >= len(src):
                                        break
                                    batch_results.append(src[pos])
                            finally:
                                with suppress(Exception):
                                    second_session.close()
                        else:
                            batch_results = batch_session.run_batch(case_inputs, stop_on_fault=True)
                    if hb.superseded_event.is_set():
                        self.write_judge_log(submission.id, case_logs, 'Superseded', task=task)
                        return {'status': 'Superseded', 'error_message': 'Task was requeued by the supervisor', 'passed': passed, 'total': total}
                    for i, exec_result in enumerate(batch_results, 1):
                        if used_dual_session:
                            st = exec_result.get('status', 'RE')
                            if st == 'TLE' or (st == 'OK' and exec_result.get('time_used', 0) >= int(time_limit * 0.85)):
                                exec_result = batch_session.run_case(i, case_inputs[i - 1])
                        early = _retire_case(i, exec_result, case=cases[i - 1])
                        if early is not None:
                            return early
                    if len(batch_results) < total:
                        for i in range(len(batch_results) + 1, total + 1):
                            exec_result = batch_session.run_case(i, case_inputs[i - 1])
                            early = _retire_case(i, exec_result, case=cases[i - 1])
                            if early is not None:
                                return early
                else:
                    import shutil as _shutil
                    seq_slot = os.path.join(work_dir, '_case_slot_seq') if (batch_session is None and total >= 2) else None
                    def _stage_seq_slot(dst_dir):
                        cleanup_dir(dst_dir)
                        os.makedirs(dst_dir, exist_ok=True)
                        with os.scandir(work_dir) as _it:
                            for _ent in _it:
                                if _ent.name.startswith('_case_slot_') or _ent.is_symlink():
                                    continue
                                _target = os.path.join(dst_dir, _ent.name)
                                if _ent.is_dir(follow_symlinks=False):
                                    _shutil.copytree(_ent.path, _target, symlinks=False, ignore=lambda src, names: [n for n in names if os.path.islink(os.path.join(src, n))])
                                else:
                                    _shutil.copy2(_ent.path, _target)
                    try:
                        with _TaskHeartbeat(self.app, task, task_timeout_ms) as hb:
                            for i, case in enumerate(cases, 1):
                                if hb.superseded_event.is_set():
                                    self.write_judge_log(submission.id, case_logs, 'Superseded', task=task)
                                    return {'status': 'Superseded', 'error_message': 'Task was requeued by the supervisor', 'passed': passed, 'total': total}
                                input_data = read_test_case_input(case)
                                if batch_session is not None:
                                    exec_result = batch_session.run_case(i, input_data)
                                elif seq_slot is not None:
                                    _stage_seq_slot(seq_slot)
                                    try:
                                        exec_result = executor.execute(seq_slot, submission.language, input_data, time_limit, memory_limit)
                                    finally:
                                        cleanup_dir(seq_slot)
                                else:
                                    exec_result = executor.execute(work_dir, submission.language, input_data, time_limit, memory_limit)
                                early = _retire_case(i, exec_result, case=case, skip_heartbeat=True)
                                if early is not None:
                                    return early
                    finally:
                        if seq_slot is not None:
                            cleanup_dir(seq_slot)
            finally:
                if batch_session is not None:
                    with suppress(Exception):
                        batch_session.close()
            if passed != total:
                self.write_judge_log(submission.id, case_logs, 'SystemError', 'Incomplete test case evaluation', task=task)
                return {'status': 'SystemError', 'error_message': 'Incomplete test case evaluation', 'passed': passed, 'total': total}
            self.write_judge_log(submission.id, case_logs, 'AC', task=task)
            return {'status': 'AC', 'time_used': max_time_used, 'memory_used': max_memory_used, 'passed': passed, 'total': total}
        except Exception as e:
            self.write_judge_log(submission.id, case_logs, 'SystemError', str(e), task=task)
            return {'status': 'SystemError', 'error_message': 'Internal judge error', 'passed': 0, 'total': 0}
        finally:
            if work_dir:
                cleanup_dir(work_dir)
    def should_retry(self, status, error_message=''):
        if status == 'SystemError':
            return True
        return status == 'Failed' and error_message not in {'No test cases'}
    def handle_task_failure(self, task, submission, error_message, retryable=False, expected_status=None, expected_worker_id=None, expected_retry_count=None):
        db, JudgeTask, Submission = _orm()
        error_text = (error_message or '')[:1000]
        now = utc_now()
        retry = bool(retryable and task.retry_count < self.max_retries)
        values = {JudgeTask.last_error: error_text, JudgeTask.last_heartbeat_at: now, JudgeTask.status: 'Queued' if retry else 'Failed'}
        if retry:
            values[JudgeTask.retry_count] = JudgeTask.retry_count + 1
            values[JudgeTask.started_at] = None
            values[JudgeTask.worker_id] = None
            values[JudgeTask.completed_at] = None
            values[JudgeTask.debug_log_path] = None
        else:
            values[JudgeTask.completed_at] = now
        query = JudgeTask.query.filter(JudgeTask.id == task.id)
        if expected_status is not None:
            query = query.filter(JudgeTask.status == expected_status)
        if expected_worker_id is not None:
            query = query.filter(JudgeTask.worker_id == expected_worker_id)
        if expected_retry_count is not None:
            query = query.filter(JudgeTask.retry_count == expected_retry_count)
        if retry:
            query = query.filter(JudgeTask.retry_count < self.max_retries)
        if query.update(values, synchronize_session=False) == 0:
            db.session.rollback()
            return None
        if retry:
            if submission:
                submission.status = 'Queued'
                submission.time_used = None
                submission.memory_used = None
                submission.test_case_passed = 0
                submission.test_case_total = 0
                submission.judged_at = None
                submission.error_message = None
            db.session.commit()
            if task in db.session:
                db.session.expire(task)
            logger.warning('Re-queued submission_id=%s (attempt %s)', task.submission_id, task.retry_count)
            return True
        if submission:
            submission.status = 'Failed'
        db.session.commit()
        if task in db.session:
            db.session.expire(task)
        return False
    def write_judge_log(self, submission_id, case_logs, final_status, error_message=None, task=None):
        if not self.log_dir:
            return None
        payload = {'submission_id': submission_id, 'final_status': final_status, 'error': error_message or '', 'cases': case_logs, 'generated_at': utc_now().isoformat() + 'Z'}
        attempt = getattr(task, 'retry_count', 0) or 0
        suffix = f'_{task.id}_{attempt}_{time.time_ns()}' if task is not None else ''
        log_path = os.path.join(self.log_dir, f'submission_{submission_id}{suffix}.json')
        temporary = log_path + '.tmp'
        try:
            with open(temporary, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle, ensure_ascii=True, indent=2)
            os.replace(temporary, log_path)
            if task is None:
                return log_path
            from app import db
            from app.models.judge_task import JudgeTask
            updated = JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Running', JudgeTask.worker_id == task.worker_id, JudgeTask.retry_count == attempt).update({JudgeTask.debug_log_path: log_path}, synchronize_session=False)
            if updated:
                db.session.commit()
            else:
                db.session.rollback()
            return log_path
        except Exception as e:
            with suppress(Exception):
                from app import db
                db.session.rollback()
            logger.error('Failed to write judge log: %s', e)
            with suppress(OSError):
                os.remove(temporary)
            return None
def _load_rows_in_chunks(model, column, values, chunk_size=500):
    rows = {}
    values = list(values)
    for start in range(0, len(values), chunk_size):
        chunk = values[start:start + chunk_size]
        if not chunk:
            continue
        for row in model.query.filter(column.in_(chunk)).all():
            rows[getattr(row, column.key)] = row
    return rows
class JudgeEngine:
    def __init__(self, app, config_name='default'):
        from app.judge.host_guard import HostCapacityGuard
        from app.judge.policy import JudgePolicy
        self.app, self.config_name, self.policy = (app, config_name, JudgePolicy.from_config(app.config))
        from app.utils.file_utils import TESTCASE_LIMIT_KEYS
        self.worker_config = {'SQLALCHEMY_DATABASE_URI': app.config.get('SQLALCHEMY_DATABASE_URI'), 'BASE_DIR': app.config.get('BASE_DIR'), 'JUDGE_TEMP_DIR': app.config.get('JUDGE_TEMP_DIR'), 'JUDGE_TASK_TIMEOUT_MS': app.config.get('JUDGE_TASK_TIMEOUT_MS', 180000), 'WIN_PARALLEL_CASES': app.config.get('WIN_PARALLEL_CASES'), 'SQLITE_BUSY_TIMEOUT_MS': app.config.get('SQLITE_BUSY_TIMEOUT_MS', 30000), 'WINDOWS_SANDBOX_TEMP_STDIO': app.config.get('WINDOWS_SANDBOX_TEMP_STDIO'), 'SANDBOX_ENABLED': app.config.get('SANDBOX_ENABLED', True), 'JUDGE_REQUIRE_SANDBOX': app.config.get('JUDGE_REQUIRE_SANDBOX', True), 'SANDBOX_APP_CONTAINER': app.config.get('SANDBOX_APP_CONTAINER', True), 'SANDBOX_STRICT_APP_CONTAINER': app.config.get('SANDBOX_STRICT_APP_CONTAINER', True), 'SANDBOX_PROFILE_NAME': app.config.get('SANDBOX_PROFILE_NAME', 'EasyOJ.Sandbox'), 'SANDBOX_MAX_PROCESSES': self.policy.max_processes, 'SANDBOX_MAX_WORKSPACE_BYTES': self.policy.max_workspace_bytes, 'SANDBOX_MAX_WORKSPACE_FILES': self.policy.max_workspace_files, 'MAX_OUTPUT_SIZE': self.policy.max_output_size, 'MAX_TIME_LIMIT_MS': self.policy.max_time_limit_ms, 'MAX_MEMORY_LIMIT_MB': self.policy.max_memory_limit_mb, 'JUDGE_COMPILE_TIMEOUT_MS': min(max(1, int(app.config.get('JUDGE_COMPILE_TIMEOUT_MS', 30000))), 120000), 'JUDGE_COMPILE_MEMORY_MB': min(max(1, int(app.config.get('JUDGE_COMPILE_MEMORY_MB', 512))), self.policy.max_memory_limit_mb), 'JUDGE_TIMEOUT': app.config.get('JUDGE_TIMEOUT', 30000), 'COMPILER_PATHS': app.config.get('COMPILER_PATHS', {}), 'SUPPORTED_LANGUAGES': app.config.get('SUPPORTED_LANGUAGES', {}), **{k: app.config[k] for k in TESTCASE_LIMIT_KEYS if k in app.config}}
        queue_size = self.policy.queue_maxsize
        self.mp_ctx = multiprocessing.get_context('spawn')
        self.task_queue, self.workers, self.worker_processes, self._next_worker_index = (self.mp_ctx.JoinableQueue(maxsize=queue_size), [], [], 0)
        self.instance_id, self.max_workers = (f'{os.getpid()}-{uuid.uuid4().hex[:8]}', self.policy.max_workers)
        self.warm_workers, self.task_timeout_ms = (min(max(1, int(app.config.get('JUDGE_WARM_WORKERS', 2))), self.max_workers), max(1, int(app.config.get('JUDGE_TASK_TIMEOUT_MS', 180000))))
        configured_queue_timeout = int(app.config.get('JUDGE_QUEUED_TIMEOUT_MS', self.task_timeout_ms * 2))
        self.queued_task_timeout_ms, self.max_retries, self.host_backoff_seconds, self.dispatch_poll_seconds = (min(max(1000, configured_queue_timeout), 86400000), app.config.get('JUDGE_TASK_MAX_RETRIES', 2), min(max(0.1, int(app.config.get('JUDGE_HOST_BACKOFF_MS', 1000)) / 1000.0), 10.0), min(max(0.05, int(app.config.get('JUDGE_DISPATCH_POLL_MS', 500)) / 1000.0), 10.0))
        self.dispatch_interval_seconds, self.log_dir, self.is_running, self.stop_event = (self.host_backoff_seconds, app.config.get('JUDGE_LOG_DIR'), False, self.mp_ctx.Event())
        self.execution_service, self._task_timeout_cache, self.host_guard, self.dispatch_pause_reason = (_JudgeExecutionService(app, self.max_retries, self.log_dir), {}, HostCapacityGuard(app.config.get('JUDGE_HOST_MAX_CPU_PERCENT', 100), app.config.get('JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB', 1024), reserved_memory_budget_mb=app.config.get('JUDGE_RESERVED_MEMORY_BUDGET_MB'), reserved_process_budget=app.config.get('JUDGE_RESERVED_PROCESS_BUDGET')), '')
        self._state_lock, self._last_worker_restart_at, self._task_reservations, self._wakeup_event = (threading.RLock(), None, {}, threading.Event())
        from app.judge.engine_lease import EngineLease
        database_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
        base_dir = app.config.get('BASE_DIR', os.getcwd())
        label = str(id(app)) if database_uri.endswith(':memory:') else ''
        self.lease = EngineLease(database_uri, base_dir, label=label)
        if self.log_dir:
            os.makedirs(self.log_dir, exist_ok=True)
    def start(self):
        with self._state_lock:
            if self.is_running or any((self._worker_is_alive(worker) for worker in self.workers)):
                logger.warning('JudgeEngine start ignored because workers are already running')
                return False
            if not self.lease.acquire():
                logger.error('JudgeEngine not started: another engine owns this database (%s)', self.lease.path)
                return False
            if sys.platform.startswith('linux'):
                with suppress(Exception):
                    from app.judge.sandbox_linux import sweep_orphaned_slots
                    sweep_orphaned_slots([self.app.config.get('JUDGE_TEMP_DIR'), tempfile.gettempdir()])
            reconciled = False
            for attempt in range(3):
                try:
                    with self.app.app_context():
                        self._reconcile_persisted_tasks()
                    reconciled = True
                    break
                except Exception:
                    logger.exception('JudgeEngine startup reconciliation failed (attempt %s/3)', attempt + 1)
                    time.sleep(0.5 * (attempt + 1))
            if not reconciled:
                self.lease.release()
                return False
            self.workers.clear()
            self.worker_processes.clear()
            if getattr(self.task_queue, '_closed', False):
                self.task_queue = self.mp_ctx.JoinableQueue(maxsize=self.policy.queue_maxsize)
            self.stop_event.clear()
            for _ in range(self.warm_workers):
                worker = self._spawn_worker(self._allocate_worker_index())
                if worker is not None:
                    self.worker_processes.append(worker)
                    self.workers.append(worker)
            if not self.worker_processes:
                self.stop_event.set()
                self.is_running = False
                self.lease.release()
                logger.error('JudgeEngine could not start any worker')
                return False
            self.is_running = True
            dispatcher = threading.Thread(target=self._dispatcher_loop, name='JudgeDispatcher', daemon=True)
            try:
                dispatcher.start()
            except Exception:
                logger.exception('Judge dispatcher failed to start')
                self.is_running = False
                self.stop_event.set()
                for worker in list(self.worker_processes):
                    terminate = getattr(worker, 'terminate', None)
                    if callable(terminate):
                        with suppress(Exception):
                            terminate()
                for worker in list(self.worker_processes):
                    with suppress(Exception):
                        worker.join(timeout=2.0)
                self.lease.release()
                return False
            self.workers.append(dispatcher)
        logger.info('JudgeEngine started with %d workers', self.max_workers)
        return True
    def stop(self):
        with self._state_lock:
            if not self.is_running and (not self.workers):
                return True
            self.is_running = False
            self.stop_event.set()
            self._wakeup_event.set()
            workers = list(self.workers)
        survivors = []
        grace_deadline = time.monotonic() + 5.0
        for worker in workers:
            remaining = max(0.0, grace_deadline - time.monotonic())
            worker.join(timeout=remaining)
            if self._worker_is_alive(worker):
                survivors.append(worker)
        for worker in survivors:
            terminate = getattr(worker, 'terminate', None)
            if callable(terminate):
                try:
                    terminate()
                except Exception:
                    logger.exception('Could not terminate surviving judge worker')
        kill_deadline = time.monotonic() + 2.0
        for worker in survivors:
            remaining = max(0.0, kill_deadline - time.monotonic())
            worker.join(timeout=remaining)
        survivors = [worker for worker in survivors if self._worker_is_alive(worker)]
        for worker in survivors:
            kill_fn = getattr(worker, 'kill', None)
            if callable(kill_fn):
                with suppress(Exception):
                    kill_fn()
        if survivors:
            for worker in survivors:
                worker.join(timeout=1.0)
            survivors = [worker for worker in survivors if self._worker_is_alive(worker)]
        if not survivors:
            with suppress(Exception):
                with self.app.app_context():
                    db, JudgeTask, Submission = _orm()
                    reverted_rows = JudgeTask.query.filter(JudgeTask.status.in_(['Dispatched', 'Running'])).all()
                    sub_ids = [row.submission_id for row in reverted_rows]
                    if sub_ids:
                        now_ts = utc_now()
                        JudgeTask.query.filter(JudgeTask.status.in_(['Dispatched', 'Running'])).update({JudgeTask.status: 'Queued', JudgeTask.worker_id: None, JudgeTask.started_at: None, JudgeTask.last_heartbeat_at: now_ts}, synchronize_session=False)
                        for idx in range(0, len(sub_ids), 400):
                            chunk = sub_ids[idx:idx + 400]
                            Submission.query.filter(Submission.id.in_(chunk), Submission.status == 'Judging').update({Submission.status: 'Queued'}, synchronize_session=False)
                        db.session.commit()
            for attr in ('close', 'cancel_join_thread'):
                fn = getattr(self.task_queue, attr, None)
                if callable(fn):
                    with suppress(Exception):
                        fn()
        with self._state_lock:
            self.workers = survivors
            self.worker_processes = [worker for worker in self.worker_processes if self._worker_is_alive(worker)]
            for reservation in self._task_reservations.values():
                self.host_guard.release(reservation)
            self._task_reservations.clear()
            if not survivors:
                self.lease.release()
        if survivors:
            logger.warning('JudgeEngine stopped with %d worker(s) still alive', len(survivors))
        else:
            logger.info('JudgeEngine stopped')
        return not survivors
    @staticmethod
    def _worker_is_alive(worker):
        try:
            return bool(worker.is_alive())
        except Exception:
            return False
    def _live_worker_processes(self):
        with self._state_lock:
            processes = list(self.worker_processes) or [worker for worker in self.workers if not isinstance(worker, threading.Thread)]
        return [worker for worker in processes if self._worker_is_alive(worker)]
    def _live_worker_count(self):
        return len(self._live_worker_processes())
    def _allocate_worker_index(self):
        index = self._next_worker_index
        self._next_worker_index += 1
        return index
    def _spawn_worker(self, index):
        try:
            worker = self.mp_ctx.Process(target=_worker_process, name=f'JudgeWorker-{self.instance_id}-{index}', args=(self.config_name, self.task_queue, self.stop_event, self.max_retries, self.log_dir, self.worker_config), daemon=True)
            worker.start()
            self._last_worker_restart_at = utc_now()
            return worker
        except Exception:
            logger.exception('Failed to start judge worker %s', index)
            return None
    def _reconcile_persisted_tasks(self, chunk_size=200):
        from sqlalchemy.orm import defer
        db, JudgeTask, Submission = _orm()
        now = utc_now()
        has_active_task = JudgeTask.query.filter(JudgeTask.submission_id == Submission.id, JudgeTask.status.in_(['Queued', 'Dispatched', 'Running'])).exists().correlate(Submission)
        last_task_id = 0
        while True:
            active_tasks = JudgeTask.query.filter(JudgeTask.status.in_(['Queued', 'Dispatched', 'Running']), JudgeTask.id > last_task_id).order_by(JudgeTask.id.asc()).limit(chunk_size).all()
            if not active_tasks:
                break
            last_task_id = active_tasks[-1].id
            sub_ids = {t.submission_id for t in active_tasks}
            subs = {s.id: s for s in Submission.query.options(defer(Submission.code)).filter(Submission.id.in_(sub_ids)).all()} if sub_ids else {}
            for task in active_tasks:
                requeued = task.status in ('Dispatched', 'Running')
                if requeued:
                    task.status = 'Queued'
                    task.started_at = None
                    task.worker_id = None
                    task.last_heartbeat_at = now
                    task.last_error = TASK_RECOVERY_MESSAGE
                    task.debug_log_path = None
                submission = subs.get(task.submission_id)
                if submission:
                    submission.status = 'Queued'
                    if requeued:
                        submission.time_used = None
                        submission.memory_used = None
                        submission.test_case_passed = 0
                        submission.test_case_total = 0
                        submission.judged_at = None
                        submission.error_message = None
            db.session.commit()
            db.session.expire_all()
        last_sub_id = 0
        while True:
            orphaned_queued = Submission.query.options(defer(Submission.code)).filter(Submission.status.in_(['Pending', 'Queued']), ~has_active_task, Submission.id > last_sub_id).order_by(Submission.id.asc()).limit(chunk_size).all()
            if not orphaned_queued:
                break
            last_sub_id = orphaned_queued[-1].id
            existing_tasks = _load_rows_in_chunks(JudgeTask, JudgeTask.submission_id, [s.id for s in orphaned_queued], chunk_size=chunk_size)
            for submission in orphaned_queued:
                submission.status = 'Queued'
                existing = existing_tasks.get(submission.id)
                if existing:
                    existing.status = 'Queued'
                    existing.started_at = None
                    existing.completed_at = None
                    existing.worker_id = None
                    existing.last_heartbeat_at = now
                    existing.last_error = TASK_RECOVERY_MESSAGE
                else:
                    db.session.add(JudgeTask(submission_id=submission.id, status='Queued', last_heartbeat_at=now, last_error=TASK_RECOVERY_MESSAGE))
            db.session.commit()
            db.session.expire_all()
        last_judging_id = 0
        while True:
            orphaned_judging = Submission.query.options(defer(Submission.code)).filter(Submission.status == 'Judging', ~has_active_task, Submission.id > last_judging_id).order_by(Submission.id.asc()).limit(chunk_size).all()
            if not orphaned_judging:
                break
            last_judging_id = orphaned_judging[-1].id
            for submission in orphaned_judging:
                submission.status = 'Failed'
                submission.error_message = TASK_RECOVERY_MESSAGE
            db.session.commit()
            db.session.expire_all()
    def _reconcile_dead_workers(self):
        db, JudgeTask, Submission = _orm()
        live_names = {getattr(worker, 'name', None) for worker in self._live_worker_processes()}
        live_names.discard(None)
        for task in JudgeTask.query.filter_by(status='Running').all():
            if task.worker_id and task.worker_id not in live_names:
                submission = db.session.get(Submission, task.submission_id)
                if self.execution_service.handle_task_failure(task, submission, WORKER_LOST_MESSAGE, retryable=True, expected_status='Running', expected_worker_id=task.worker_id, expected_retry_count=task.retry_count) is not None:
                    self._release_task_reservation(task.id)
    def _ensure_live_workers(self):
        with self._state_lock:
            if not self.is_running or self.stop_event.is_set():
                return
            self.worker_processes = [worker for worker in self.worker_processes if self._worker_is_alive(worker)]
            self.workers = [worker for worker in self.workers if self._worker_is_alive(worker) or isinstance(worker, threading.Thread)]
            live_count = len(self.worker_processes)
            if live_count >= self.max_workers:
                return
        from app.models.judge_task import JudgeTask
        pending = JudgeTask.query.filter(JudgeTask.status.in_(['Queued', 'Dispatched'])).count()
        active = JudgeTask.query.filter(JudgeTask.status.in_(['Queued', 'Dispatched', 'Running'])).count() if pending > 0 else 0
        with self._state_lock:
            if not self.is_running or self.stop_event.is_set():
                return
            self.worker_processes = [worker for worker in self.worker_processes if self._worker_is_alive(worker)]
            self.workers = [worker for worker in self.workers if self._worker_is_alive(worker) or isinstance(worker, threading.Thread)]
            live_count = len(self.worker_processes)
            if live_count >= self.max_workers:
                return
            target = min(self.max_workers, max(self.warm_workers, active))
            if live_count >= target:
                return
            now = utc_now()
            if self._last_worker_restart_at:
                cooldown = 0.5 if active > live_count and live_count > 0 else 5
                if now - self._last_worker_restart_at < timedelta(seconds=cooldown):
                    return
            spawn_budget = min(4, target - live_count) if active > live_count else 1
            for _ in range(max(1, spawn_budget)):
                worker = self._spawn_worker(self._allocate_worker_index())
                if worker is None:
                    break
                self.worker_processes.append(worker)
                self.workers.append(worker)
    def submit_judge_task(self, submission_id) -> bool:
        from contextlib import nullcontext
        from flask import has_app_context
        from app.utils.logging_utils import submission_id_var
        db, JudgeTask, Submission = _orm()
        sub_token = submission_id_var.set(str(submission_id))
        should_notify = False
        result = False
        try:
            with self._state_lock:
                engine_unavailable = not self.is_running or self.stop_event.is_set()
            if engine_unavailable:
                logger.warning('Queuing submission_id=%s while the judge engine is unavailable', submission_id)
            with (nullcontext() if has_app_context() else self.app.app_context()):
                submission = db.session.get(Submission, submission_id)
                if not submission:
                    return False
                existing = JudgeTask.query.filter_by(submission_id=submission_id).first()
                if existing:
                    if existing.status in ('Queued', 'Running', 'Dispatched'):
                        return True
                    now = utc_now()
                    updated = JudgeTask.query.filter(
                        JudgeTask.id == existing.id,
                        JudgeTask.status.notin_(('Queued', 'Running', 'Dispatched')),
                    ).update({
                        JudgeTask.status: 'Queued',
                        JudgeTask.worker_id: None,
                        JudgeTask.started_at: None,
                        JudgeTask.completed_at: None,
                        JudgeTask.last_error: None,
                        JudgeTask.debug_log_path: None,
                        JudgeTask.retry_count: 0,
                        JudgeTask.created_at: now,
                        JudgeTask.last_heartbeat_at: now,
                    }, synchronize_session=False)
                    if updated == 0:
                        db.session.rollback()
                        return True
                    submission.status = 'Queued'
                    submission.time_used = None
                    submission.memory_used = None
                    submission.test_case_passed = 0
                    submission.test_case_total = 0
                    submission.error_message = None
                    submission.judged_at = None
                    db.session.commit()
                    should_notify = True
                    result = True
                else:
                    task = JudgeTask(submission_id=submission_id, status='Queued', last_heartbeat_at=utc_now())
                    db.session.add(task)
                    submission.status = 'Queued'
                    try:
                        db.session.commit()
                    except IntegrityError:
                        db.session.rollback()
                        active = JudgeTask.query.filter(JudgeTask.submission_id == submission_id, JudgeTask.status.in_(['Queued', 'Running', 'Dispatched'])).first()
                        return active is not None
                    should_notify = True
                    result = True
            if should_notify:
                self.notify_new_task()
            return result
        finally:
            submission_id_var.reset(sub_token)
    def _dispatcher_loop(self):
        while self.is_running and (not self.stop_event.is_set()):
            self._wakeup_event.clear()
            paused = False
            try:
                with self.app.app_context():
                    self._reconcile_dead_workers()
                    self._refresh_backpressure_state()
                    self._cleanup_stale_tasks()
                    self._ensure_live_workers()
                    self._skip_reservation_refresh = True
                    try:
                        self._dispatch_queued_tasks(limit=max(1, self.max_workers))
                    finally:
                        self._skip_reservation_refresh = False
                    paused = bool(self.dispatch_pause_reason)
            except Exception as e:
                logger.error('Dispatcher error: %s', e)
            wait_seconds = self.host_backoff_seconds if paused else self.dispatch_poll_seconds
            if self.stop_event.is_set():
                break
            self._wakeup_event.wait(wait_seconds)
    def notify_new_task(self):
        self._wakeup_event.set()
    def _refresh_backpressure_state(self):
        self._release_inactive_task_reservations()
        required_memory_mb = self.policy.max_memory_limit_mb
        required_processes = self.policy.max_processes
        try:
            can_dispatch, reason = self.host_guard.can_dispatch(memory_mb=required_memory_mb, processes=required_processes)
        except TypeError:
            can_dispatch, reason = self.host_guard.can_dispatch()
        self.dispatch_pause_reason = '' if can_dispatch else reason or 'host capacity paused'
        return can_dispatch
    def _dispatch_queued_tasks(self, limit=5):
        db, JudgeTask, Submission = _orm()
        if not getattr(self, '_skip_reservation_refresh', False):
            self._release_inactive_task_reservations()
        required_memory_mb = self.policy.max_memory_limit_mb
        required_processes = self.policy.max_processes
        try:
            can_dispatch, reason = self.host_guard.can_dispatch(memory_mb=required_memory_mb, processes=required_processes)
        except TypeError:
            can_dispatch, reason = self.host_guard.can_dispatch()
        self.dispatch_pause_reason = reason
        if not can_dispatch:
            return 0
        live_procs = self._live_worker_processes()
        live_workers = len(live_procs)
        if self.is_running and live_workers == 0:
            return 0
        if live_workers > 0:
            live_names = [w.name for w in live_procs if getattr(w, 'name', None)]
            busy_running = db.session.query(db.func.count(db.distinct(JudgeTask.worker_id))).filter(JudgeTask.status == 'Running', JudgeTask.worker_id.in_(live_names)).scalar() or 0 if live_names else 0
            dispatched_waiting = JudgeTask.query.filter(JudgeTask.status == 'Dispatched').count()
            available_slots = max(0, live_workers - (busy_running + dispatched_waiting))
            if available_slots == 0:
                return 0
            limit = min(limit, available_slots)
        tasks = JudgeTask.query.filter_by(status='Queued').order_by(JudgeTask.created_at.asc()).limit(limit).all()
        dispatched = 0
        for task in tasks:
            try_reserve = getattr(self.host_guard, 'try_reserve', None)
            if callable(try_reserve):
                reservation, step_reason = try_reserve(required_memory_mb, required_processes)
                if reservation is None:
                    self.dispatch_pause_reason = step_reason or 'reserved judge resource budget is exhausted'
                    break
            else:
                try:
                    can_step, step_reason = self.host_guard.can_dispatch(memory_mb=required_memory_mb, processes=required_processes)
                except TypeError:
                    can_step, step_reason = self.host_guard.can_dispatch()
                if not can_step:
                    self.dispatch_pause_reason = step_reason or 'host capacity paused'
                    break
                reserve = getattr(self.host_guard, 'reserve', None)
                reservation = reserve(required_memory_mb, required_processes) if callable(reserve) else None
                if callable(reserve) and reservation is None:
                    self.dispatch_pause_reason = 'reserved judge resource budget is exhausted'
                    break
            if not self.is_running or self.stop_event.is_set():
                self._release_reservation(reservation)
                break
            recorded = False
            try:
                dispatched_at = utc_now()
                claimed = JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Queued').update({JudgeTask.status: 'Dispatched', JudgeTask.last_heartbeat_at: dispatched_at}, synchronize_session=False)
                if claimed == 0:
                    db.session.rollback()
                    continue
                db.session.commit()
                try:
                    self.task_queue.put_nowait(task.submission_id)
                except Exception:
                    reverted = JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Dispatched').update({JudgeTask.status: 'Queued', JudgeTask.last_heartbeat_at: utc_now()}, synchronize_session=False)
                    if reverted:
                        db.session.commit()
                    else:
                        db.session.rollback()
                    break
                if reservation is not None:
                    with self._state_lock:
                        if self.stop_event.is_set() or not self.is_running:
                            break
                        self._release_reservation(self._task_reservations.pop(task.id, None))
                        self._task_reservations[task.id] = reservation
                    recorded = True
                dispatched += 1
            except BaseException:
                db.session.rollback()
                raise
            finally:
                if not recorded:
                    self._release_reservation(reservation)
        return dispatched
    def _release_reservation(self, reservation):
        if reservation is not None:
            release = getattr(self.host_guard, 'release', None)
            if callable(release):
                release(reservation)
    def _release_task_reservation(self, task_id):
        with self._state_lock:
            reservation = self._task_reservations.pop(task_id, None)
        self._release_reservation(reservation)
    def _release_inactive_task_reservations(self):
        with self._state_lock:
            task_ids = list(self._task_reservations)
        if not task_ids:
            return
        db, JudgeTask, _ = _orm()
        statuses = {}
        for i in range(0, len(task_ids), 400):
            for tid, status in db.session.query(JudgeTask.id, JudgeTask.status).filter(JudgeTask.id.in_(task_ids[i:i + 400])).all():
                statuses[tid] = status
        for task_id in task_ids:
            if statuses.get(task_id) not in ('Dispatched', 'Running'):
                self._release_task_reservation(task_id)
    def _release_finished_task_reservations(self):
        self._release_inactive_task_reservations()
    def _release_requeued_task_reservations(self):
        self._release_inactive_task_reservations()
    def _cleanup_stale_tasks(self):
        db, JudgeTask, Submission = _orm()
        now = utc_now()
        last_seen_column = db.func.coalesce(JudgeTask.last_heartbeat_at, JudgeTask.started_at, JudgeTask.created_at)
        dispatched_timeout_ms = min(self.task_timeout_ms, max(1000, int(getattr(self, 'dispatch_claim_timeout_ms', 15000))))
        stale_running = JudgeTask.query.filter(
            JudgeTask.status == 'Running',
            last_seen_column.isnot(None),
            last_seen_column < now - timedelta(milliseconds=self.task_timeout_ms),
        ).order_by(JudgeTask.id.asc()).limit(200).all()
        live_procs = self._live_worker_processes()
        live_workers = len(live_procs)
        live_names = [w.name for w in live_procs if getattr(w, 'name', None)]
        running_count = db.session.query(db.func.count(db.distinct(JudgeTask.worker_id))).filter(JudgeTask.status == 'Running', JudgeTask.worker_id.in_(live_names)).scalar() or 0 if live_names else 0
        if (live_workers > 0 and running_count >= live_workers) or self.dispatch_pause_reason:
            stale_dispatched = []
        else:
            stale_dispatched = JudgeTask.query.filter(
                JudgeTask.status == 'Dispatched',
                last_seen_column.isnot(None),
                last_seen_column < now - timedelta(milliseconds=dispatched_timeout_ms),
            ).order_by(JudgeTask.id.asc()).limit(200).all()
        stale_queued = JudgeTask.query.filter(
            JudgeTask.status == 'Queued',
            last_seen_column.isnot(None),
            last_seen_column < now - timedelta(milliseconds=self.queued_task_timeout_ms),
        ).order_by(JudgeTask.id.asc()).limit(200).all()
        stale_tasks = [*stale_running, *stale_dispatched, *stale_queued]
        for task in stale_tasks:
            try:
                last_seen = task.last_heartbeat_at or task.started_at or task.created_at
                if not last_seen:
                    continue
                if task.status == 'Queued':
                    timeout_ms = self.queued_task_timeout_ms
                elif task.status == 'Running':
                    timeout_ms = self._dynamic_task_timeout(task)
                else:
                    timeout_ms = dispatched_timeout_ms
                if now - last_seen <= timedelta(milliseconds=timeout_ms):
                    continue
                if task.status == 'Queued' and self.dispatch_pause_reason:
                    JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Queued').update({JudgeTask.last_heartbeat_at: now}, synchronize_session=False)
                    db.session.commit()
                    continue
                if task.status == 'Queued':
                    claimed = JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Queued').update({JudgeTask.status: 'Failed', JudgeTask.completed_at: now, JudgeTask.last_error: STALE_QUEUE_MESSAGE}, synchronize_session=False)
                    if claimed == 0:
                        db.session.rollback()
                        continue
                    submission = db.session.get(Submission, task.submission_id)
                    if submission:
                        submission.status = 'Failed'
                        submission.error_message = STALE_QUEUE_MESSAGE
                    db.session.commit()
                    self._release_task_reservation(task.id)
                    continue
                submission = db.session.get(Submission, task.submission_id)
                if task.status == 'Dispatched':
                    transitioned = self.execution_service.handle_task_failure(task, submission, 'Dispatched task timeout cleanup', retryable=True, expected_status='Dispatched', expected_retry_count=task.retry_count)
                    if transitioned is not None:
                        self._release_task_reservation(task.id)
                    self._task_timeout_cache.pop((task.id, task.submission_id, task.retry_count), None)
                    continue
                transitioned = self.execution_service.handle_task_failure(task, submission, 'Task timeout cleanup', retryable=True, expected_status='Running', expected_worker_id=task.worker_id, expected_retry_count=task.retry_count)
                if transitioned is not None:
                    self._release_task_reservation(task.id)
                self._task_timeout_cache.pop((task.id, task.submission_id, task.retry_count), None)
            except Exception as exc:
                db.session.rollback()
                logger.warning('Failed to clean up stale task id=%s: %s', getattr(task, 'id', None), exc)
    def _dynamic_task_timeout(self, task):
        cache_key = (task.id, task.submission_id, task.retry_count)
        cached = self._task_timeout_cache.get(cache_key)
        if cached is not None:
            return cached
        timeout = self._compute_task_timeout(task.submission_id)
        if len(self._task_timeout_cache) >= 10000:
            self._task_timeout_cache.clear()
        self._task_timeout_cache[cache_key] = timeout
        return timeout
    def _compute_task_timeout(self, submission_id):
        from app import db
        from app.models.problem import Problem
        from app.models.submission import Submission
        from app.utils.file_utils import count_test_cases
        base_timeout = self.task_timeout_ms
        if not submission_id:
            return base_timeout
        sub = Submission.query.filter_by(id=submission_id).first()
        if not sub or not sub.problem_id:
            return base_timeout
        problem = db.session.get(Problem, sub.problem_id)
        if not problem:
            return base_timeout
        time_limit_ms = problem.time_limit or 1000
        try:
            case_count = count_test_cases(sub.problem_id)
        except Exception as exc:
            logger.warning('Failed to count test cases for problem_id=%s during timeout calculation: %s', sub.problem_id, exc)
            return base_timeout
        if case_count <= 0:
            case_count = 1
        max_runtime_ms = time_limit_ms * case_count
        safety_margin = max(30000, base_timeout)
        dynamic = max_runtime_ms + safety_margin
        return max(base_timeout, min(dynamic, 7200000))
def _worker_process(config_name, task_queue, stop_event, max_retries, log_dir, worker_config):
    from app import create_app
    from app.judge.sandbox import apply_judge_background_priority
    if hasattr(signal, 'SIGTERM'):
        def _on_sigterm(_signum, _frame):
            raise SystemExit(143)
        with suppress(Exception):
            signal.signal(signal.SIGTERM, _on_sigterm)
    apply_judge_background_priority()
    overrides = {k: v for k, v in worker_config.items() if v is not None}
    app = create_app(config_name, start_judge_engine=False, config_overrides=overrides, initialize_database=False)
    engine = _WorkerJudge(app, task_queue, max_retries, log_dir)
    try:
        engine.run(stop_event)
    finally:
        if sys.platform.startswith('linux'):
            with suppress(Exception):
                from app.judge.sandbox_linux import _WORKER_BATCH_POOL
                _WORKER_BATCH_POOL.close_all()
class _WorkerJudge:
    def __init__(self, app, task_queue, max_retries, log_dir):
        self.app, self.task_queue, self.execution_service = (app, task_queue, _JudgeExecutionService(app, max_retries, log_dir))
    def run(self, stop_event):
        from multiprocessing import current_process
        with self.app.app_context():
            while not stop_event.is_set():
                try:
                    submission_id = self.task_queue.get(timeout=1)
                    if submission_id is None:
                        break
                    try:
                        self._judge_submission(submission_id, current_process().name)
                    finally:
                        self.task_queue.task_done()
                except queue.Empty:
                    continue
                except Exception as e:
                    from app import db
                    db.session.rollback()
                    logger.error('Worker error: %s', e)
    def _judge_submission(self, submission_id, worker_name):
        from app.utils.logging_utils import submission_id_var
        sub_token = submission_id_var.set(str(submission_id))
        try:
            self._judge_submission_inner(submission_id, worker_name)
        finally:
            submission_id_var.reset(sub_token)
            with suppress(Exception):
                db, _, _ = _orm()
                db.session.remove()
    def _judge_submission_inner(self, submission_id, worker_name):
        db, JudgeTask, Submission = _orm()
        try:
            task = JudgeTask.query.filter_by(submission_id=submission_id).first()
            if not task:
                logger.error('Task not found for submission_id=%s', submission_id)
                return
            started_at = utc_now()
            claimed = JudgeTask.query.filter(JudgeTask.id == task.id, JudgeTask.status == 'Dispatched').update({JudgeTask.status: 'Running', JudgeTask.started_at: started_at, JudgeTask.last_heartbeat_at: started_at, JudgeTask.worker_id: worker_name}, synchronize_session=False)
            if claimed == 0:
                db.session.rollback()
                logger.info('Skip submission_id=%s because task is not in Dispatched state', submission_id)
                return
            submission = db.session.get(Submission, submission_id)
            if submission:
                submission.status = 'Judging'
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception('Failed to claim submission_id=%s', submission_id)
            return
        task = db.session.get(JudgeTask, task.id) if task else None
        if not task or not submission:
            if task:
                self.execution_service.handle_task_failure(task, None, 'Task or submission not found before judging', retryable=False, expected_status='Running', expected_worker_id=worker_name)
            return
        try:
            task_id = task.id
            claimed_retry_count = task.retry_count
            prob = submission.problem
            sub_snap = SimpleNamespace(id=submission.id, code=submission.code, language=submission.language, problem_id=submission.problem_id, problem=SimpleNamespace(time_limit=prob.time_limit, memory_limit=prob.memory_limit) if prob else None)
            task_snap = SimpleNamespace(id=task_id, worker_id=task.worker_id, retry_count=claimed_retry_count)
            db.session.remove()
            result = self.execution_service.execute_judge(sub_snap, task_snap)
            if result.get('status') == 'Superseded':
                logger.info('Execution for submission_id=%s reported Superseded; discarding result from %s', submission_id, worker_name)
                return
            refreshed_task = db.session.get(JudgeTask, task_id)
            refreshed_submission = db.session.get(Submission, submission_id)
            if not refreshed_task or not refreshed_submission:
                return
            if refreshed_task.status != 'Running' or refreshed_task.worker_id != worker_name or refreshed_task.retry_count != claimed_retry_count:
                logger.info('Task for submission_id=%s was superseded (status=%s, worker=%s, retry=%s); discarding result from %s', submission_id, refreshed_task.status, refreshed_task.worker_id, refreshed_task.retry_count, worker_name)
                return
            refreshed_submission.status = result.get('status', 'Failed')
            refreshed_submission.time_used = result.get('time_used')
            refreshed_submission.memory_used = result.get('memory_used')
            refreshed_submission.error_message = result.get('error_message')
            refreshed_submission.test_case_passed = result.get('passed', 0)
            refreshed_submission.test_case_total = result.get('total', 0)
            refreshed_submission.judged_at = utc_now()
            if self.execution_service.should_retry(result.get('status'), result.get('error_message', '')):
                self.execution_service.handle_task_failure(refreshed_task, refreshed_submission, result.get('error_message', ''), retryable=True, expected_status='Running', expected_worker_id=worker_name, expected_retry_count=claimed_retry_count)
            else:
                completed = JudgeTask.query.filter(JudgeTask.id == refreshed_task.id, JudgeTask.status == 'Running', JudgeTask.worker_id == worker_name, JudgeTask.retry_count == claimed_retry_count).update({JudgeTask.status: 'Completed', JudgeTask.completed_at: utc_now()}, synchronize_session=False)
                if completed == 0:
                    db.session.rollback()
                    logger.info('Task for submission_id=%s changed before completion; discarding result', submission_id)
                    return
                db.session.commit()
        except Exception as e:
            logger.error('Judge submission error: %s', e)
            db.session.rollback()
            try:
                failed_task = JudgeTask.query.filter_by(submission_id=submission_id).first()
                failed_submission = db.session.get(Submission, submission_id)
                if failed_task:
                    self.execution_service.handle_task_failure(failed_task, failed_submission, str(e), retryable=True, expected_status='Running', expected_worker_id=worker_name, expected_retry_count=claimed_retry_count)
            except Exception:
                db.session.rollback()
