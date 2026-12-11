from contextlib import suppress
import glob, os
from flask import jsonify
from app import db
from app.judge import judge_bp
from app.models.judge_task import JudgeTask
from app.models.submission import Submission
from app.services.submission_service import QUEUE_UNAVAILABLE_MESSAGE
from app.utils.decorators import admin_required
@judge_bp.route('/rejudge/<int:submission_id>', methods=['POST'])
@admin_required
def judge_rejudge(submission_id):
    from flask import current_app
    from app.services.submission_service import rejudge_submission_atomic
    db.get_or_404(Submission, submission_id)
    ok, reason = rejudge_submission_atomic(submission_id)
    if not ok:
        if reason == 'in_progress':
            return (jsonify({'code': 409, 'message': 'Submission is still active'}), 409)
        return (jsonify({'code': 503, 'message': QUEUE_UNAVAILABLE_MESSAGE}), 503)
    return jsonify({'code': 0, 'message': 'OK'})
