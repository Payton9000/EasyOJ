from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock
from flask import current_app
from sqlalchemy import case, func
from app import db
from app.models.judge_task import JudgeTask
from app.models.submission import Submission
_ACTIVE_STATUSES = ('Queued', 'Dispatched', 'Running')
_ADMISSION_LOCK = RLock()
@dataclass(frozen=True)
class AdmissionDecision:
    accepted: bool
    reason: str = ''
    retry_after: int = 0
def _active_counts(user_id):
    total_active, user_active = (
        db.session.query(
            func.count(JudgeTask.id),
            func.coalesce(func.sum(case((Submission.user_id == user_id, 1), else_=0)), 0),
        )
        .join(Submission, Submission.id == JudgeTask.submission_id)
        .filter(JudgeTask.status.in_(_ACTIVE_STATUSES))
        .one()
    )
    return (int(total_active or 0), int(user_active or 0))
def check_submission_admission(user_id):
    total_limit = max(1, int(current_app.config.get('JUDGE_TOTAL_ACTIVE_MAX', 100)))
    user_limit = max(1, int(current_app.config.get('JUDGE_USER_ACTIVE_MAX', 3)))
    total_active, user_active = _active_counts(user_id)
    if total_active >= total_limit:
        return AdmissionDecision(False, 'system active submission limit reached', 15)
    if user_active >= user_limit:
        return AdmissionDecision(False, 'user active submission limit reached', 30)
    return AdmissionDecision(True)
@contextmanager
def admission_slot(user_id):
    from app.utils.file_utils import begin_sqlite_immediate, session_in_transaction
    with _ADMISSION_LOCK:
        db.session.rollback()
        try:
            begin_sqlite_immediate(db.session)
            yield check_submission_admission(user_id)
        finally:
            if session_in_transaction(db.session):
                db.session.rollback()
