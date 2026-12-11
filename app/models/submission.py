from app.utils.time_utils import utc_now
from datetime import datetime
from app import db
class Submission(db.Model):
    __tablename__ = 'submission'
    __table_args__ = (
        db.Index('idx_user_problem', 'user_id', 'problem_id'),
        db.Index('idx_status', 'status'),
        db.Index('idx_contest_problem_status', 'contest_id', 'problem_id', 'status'),
        db.Index('idx_contest_user_submitted_at', 'contest_id', 'user_id', 'submitted_at'),
        db.Index('idx_submission_submitted_at', 'submitted_at'),
        db.Index('idx_submission_user_submitted_at', 'user_id', 'submitted_at'),
        db.Index('idx_submission_problem', 'problem_id'),
        db.Index('uq_contest_submission_client_token', 'user_id', 'contest_id', 'problem_id', 'client_token', unique=True),
        db.Index('uq_practice_submission_client_token', 'user_id', 'problem_id', 'client_token', unique=True, sqlite_where=db.text('contest_id IS NULL AND client_token IS NOT NULL')),
        db.Index('idx_submission_uid_status_pid_cid', 'user_id', 'status', 'problem_id', 'contest_id'),
        db.Index('idx_submission_cid_sub_status_judged', 'contest_id', 'submitted_at', 'status', 'judged_at'),
        db.Index('idx_submission_pid_status_uid', 'problem_id', 'status', 'user_id'),
        db.Index('idx_submission_contest_ranklist', 'contest_id', 'user_id', 'problem_id', 'submitted_at', 'status'),
        db.Index('idx_submission_problem_submitted_at', 'problem_id', 'submitted_at'),
        db.Index('idx_submission_status_submitted_at', 'status', 'submitted_at'),
        db.Index('idx_submission_user_status_submitted_at', 'user_id', 'status', 'submitted_at'),
        db.Index('idx_submission_user_problem_submitted_at', 'user_id', 'problem_id', 'submitted_at'),
        db.Index('idx_submission_cid_pid_sub_uid_status', 'contest_id', 'problem_id', 'submitted_at', 'user_id', 'status'),
    )
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    problem_id = db.Column(db.Integer, db.ForeignKey('problem.id'), nullable=False)
    contest_id = db.Column(db.Integer, db.ForeignKey('contest.id'))
    client_token = db.Column(db.String(128), nullable=True)
    language = db.Column(db.String(20), nullable=False)
    code = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(30), default='Pending')
    time_used = db.Column(db.Integer)
    memory_used = db.Column(db.Integer)
    error_message = db.Column(db.Text)
    test_case_passed = db.Column(db.Integer, default=0)
    test_case_total = db.Column(db.Integer, default=0)
    submitted_at = db.Column(db.DateTime, default=utc_now)
    judged_at = db.Column(db.DateTime)
    def __repr__(self):
        return f'<Submission {self.id}: user={self.user_id} problem={self.problem_id} status={self.status}>'
