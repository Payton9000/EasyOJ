from contextlib import suppress
import os, threading
from app.utils.time_utils import utc_now
from flask import current_app
from sqlalchemy.exc import IntegrityError
from app import db
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.submission import Submission
from app.utils.file_utils import ensure_dir, get_submission_dir
QUEUE_UNAVAILABLE_MESSAGE = 'Judge queue is full or unavailable.'
STORAGE_UNAVAILABLE_MESSAGE = 'Submission storage is unavailable.'
_REJUDGE_LOCK = threading.Lock()
def _stage_submission_judge_logs(submission_id):
    log_dir = current_app.config.get('JUDGE_LOG_DIR', '')
    staged = []
    if not log_dir or not os.path.isdir(log_dir):
        return staged
    base_real = os.path.realpath(log_dir)
    exact_name = f'submission_{submission_id}.json'
    prefix = f'submission_{submission_id}_'
    with suppress(OSError):
        with os.scandir(log_dir) as entries:
            for entry in entries:
                name = entry.name
                if name != exact_name and not (name.startswith(prefix) and name.endswith('.json')):
                    continue
                from app.utils.file_utils import _is_reparse_or_symlink
                if _is_reparse_or_symlink(entry.path):
                    continue
                candidate_real = os.path.realpath(entry.path)
                if os.path.dirname(candidate_real) != base_real:
                    continue
                backup_path = entry.path + '.rejudge-bak'
                try:
                    os.replace(entry.path, backup_path)
                    staged.append((entry.path, backup_path))
                except OSError:
                    pass
    return staged
def _commit_staged_judge_logs(staged):
    for _, backup_path in staged:
        with suppress(OSError):
            os.remove(backup_path)
def _restore_staged_judge_logs(staged):
    for orig_path, backup_path in staged:
        with suppress(OSError):
            if os.path.exists(backup_path) and not os.path.exists(orig_path):
                os.replace(backup_path, orig_path)
def _cleanup_submission_judge_logs(submission_id):
    staged = _stage_submission_judge_logs(submission_id)
    _commit_staged_judge_logs(staged)
def _mark_submission_failed(submission, message):
    if submission.status == 'Pending':
        submission.status = 'Failed'
        submission.error_message = message
        submission.client_token = None
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
def enqueue_submission(submission):
    engine = getattr(current_app, 'judge_engine', None)
    if engine is None:
        _mark_submission_failed(submission, QUEUE_UNAVAILABLE_MESSAGE)
        return False
    from app.judge.admission import _ADMISSION_LOCK, check_submission_admission
    from app.utils.file_utils import TESTCASE_MUTATION_LOCK, begin_sqlite_immediate, session_in_transaction
    fail_reason = None
    enqueue_exc = None
    sub_id = submission.id
    sub_user_id = submission.user_id
    with TESTCASE_MUTATION_LOCK:
        with _ADMISSION_LOCK:
            db.session.rollback()
            try:
                begin_sqlite_immediate(db.session)
                decision = check_submission_admission(sub_user_id)
                if not decision.accepted:
                    fail_reason = decision.reason or QUEUE_UNAVAILABLE_MESSAGE
                else:
                    try:
                        if engine.submit_judge_task(sub_id):
                            return True
                        fail_reason = QUEUE_UNAVAILABLE_MESSAGE
                    except Exception as exc:
                        enqueue_exc = exc
                        fail_reason = QUEUE_UNAVAILABLE_MESSAGE
            except Exception as exc:
                enqueue_exc = exc
                fail_reason = QUEUE_UNAVAILABLE_MESSAGE
            finally:
                if session_in_transaction(db.session):
                    db.session.rollback()
    if enqueue_exc is not None:
        current_app.logger.error('Failed to enqueue submission %s', sub_id, exc_info=(type(enqueue_exc), enqueue_exc, enqueue_exc.__traceback__))
    fresh_sub = db.session.get(Submission, sub_id)
    if fresh_sub is not None:
        _mark_submission_failed(fresh_sub, fail_reason or QUEUE_UNAVAILABLE_MESSAGE)
    return False
def find_active_contest_problem(problem_id, user_id):
    now = utc_now()
    return ContestProblem.query.join(Contest, Contest.id == ContestProblem.contest_id).join(ContestParticipant, ContestParticipant.contest_id == Contest.id).filter(ContestProblem.problem_id == problem_id, ContestParticipant.user_id == user_id, ContestParticipant.is_disqualified.is_(False), Contest.is_public.is_(True), Contest.start_time <= now, Contest.end_time > now).first()
def problem_in_running_contest(problem_id):
    now = utc_now()
    return ContestProblem.query.join(Contest, Contest.id == ContestProblem.contest_id).filter(ContestProblem.problem_id == problem_id, Contest.start_time <= now, Contest.end_time > now).first() is not None
def submission_is_in_active_contest(submission):
    if not submission:
        return False
    if submission.contest_id:
        contest = db.session.get(Contest, submission.contest_id)
        if not contest:
            return False
        now = utc_now()
        return contest.start_time <= now < contest.end_time
    return problem_in_running_contest(submission.problem_id)


def rejudge_submission_atomic(submission_id):
    """Atomically reset Submission and JudgeTask for rejudging in a single transaction.

    Returns a tuple (ok, reason) where reason is one of:
    'ok', 'not_found', 'in_progress', 'engine_unavailable'.
    """
    from app.models.judge_task import JudgeTask
    from app.utils.file_utils import TESTCASE_MUTATION_LOCK, begin_sqlite_immediate, session_in_transaction

    engine = getattr(current_app, 'judge_engine', None)
    if engine is None:
        return (False, 'engine_unavailable')
    with TESTCASE_MUTATION_LOCK:
        with _REJUDGE_LOCK:
            db.session.rollback()
            try:
                begin_sqlite_immediate(db.session)
                submission = db.session.get(Submission, submission_id)
                if submission is None:
                    db.session.rollback()
                    return (False, 'not_found')

                existing_task = JudgeTask.query.filter_by(submission_id=submission.id).first()
                if existing_task is None and submission.status == 'Pending':
                    db.session.rollback()
                    return (False, 'in_progress')
                if existing_task is not None and existing_task.status in ('Queued', 'Dispatched', 'Running'):
                    db.session.rollback()
                    return (False, 'in_progress')

                staged_logs = _stage_submission_judge_logs(submission.id)
                try:
                    queued = bool(engine.submit_judge_task(submission.id))
                except Exception:
                    current_app.logger.exception('Rejudge enqueue failed for %s', submission.id)
                    queued = False

                if not queued:
                    _restore_staged_judge_logs(staged_logs)
                    db.session.rollback()
                    return (False, 'engine_unavailable')

                fresh_sub = db.session.get(Submission, submission.id)
                if fresh_sub is not None and (
                    fresh_sub.time_used is not None
                    or fresh_sub.memory_used is not None
                    or fresh_sub.test_case_passed != 0
                    or fresh_sub.test_case_total != 0
                    or fresh_sub.error_message is not None
                    or fresh_sub.judged_at is not None
                    or fresh_sub.status not in ('Pending', 'Queued', 'Judging')
                ):
                    fresh_sub.status = 'Queued'
                    fresh_sub.time_used = None
                    fresh_sub.memory_used = None
                    fresh_sub.test_case_passed = 0
                    fresh_sub.test_case_total = 0
                    fresh_sub.error_message = None
                    fresh_sub.judged_at = None
                    db.session.commit()

                _commit_staged_judge_logs(staged_logs)
                return (True, 'ok')
            finally:
                if session_in_transaction(db.session):
                    db.session.rollback()
def _ensure_duplicate_enqueued(existing):
    from app.models.judge_task import JudgeTask
    if existing.status == 'Pending' and JudgeTask.query.filter_by(submission_id=existing.id).first() is None:
        return enqueue_submission(existing)
    return True
def create_and_enqueue_submission(user_id, problem_id, language, code, contest_id=None, client_token=None, ensure_dir_flag=False):
    if client_token:
        existing = Submission.query.filter_by(user_id=user_id, problem_id=problem_id, contest_id=contest_id, client_token=client_token).first()
        if existing:
            return (existing, True, _ensure_duplicate_enqueued(existing))
    submission = Submission(user_id=user_id, problem_id=problem_id, contest_id=contest_id, language=language, code=code, status='Pending', client_token=client_token)
    db.session.add(submission)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if client_token:
            existing = Submission.query.filter_by(user_id=user_id, problem_id=problem_id, contest_id=contest_id, client_token=client_token).first()
            if existing:
                return (existing, True, _ensure_duplicate_enqueued(existing))
        raise
    if ensure_dir_flag:
        try:
            ensure_dir(get_submission_dir(submission.id))
        except OSError:
            current_app.logger.exception('Failed to create submission dir for %s', submission.id)
            _mark_submission_failed(submission, STORAGE_UNAVAILABLE_MESSAGE)
            return (submission, False, False)
    enqueued = enqueue_submission(submission)
    return (submission, False, enqueued)
