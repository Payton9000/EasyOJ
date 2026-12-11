from app.utils.time_utils import utc_now
from datetime import datetime
from app import db
class JudgeTask(db.Model):
    __tablename__ = 'judge_task'
    __table_args__ = (
        db.UniqueConstraint('submission_id', name='uq_judge_task_submission'),
        db.Index('idx_judge_task_status_created', 'status', 'created_at'),
        db.Index('idx_judge_task_status_heartbeat', 'status', 'last_heartbeat_at'),
        db.Index('idx_judge_task_status_started', 'status', 'started_at'),
        db.Index('idx_judge_task_status_sub', 'status', 'submission_id'),
        db.Index('idx_judge_task_status_completed', 'status', 'completed_at'),
    )
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    submission_id = db.Column(db.Integer, db.ForeignKey('submission.id'), nullable=False)
    status = db.Column(db.String(20), default='Queued')
    created_at = db.Column(db.DateTime, default=utc_now)
    started_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    last_heartbeat_at = db.Column(db.DateTime)
    worker_id = db.Column(db.String(100))
    retry_count = db.Column(db.Integer, default=0)
    last_error = db.Column(db.Text)
    debug_log_path = db.Column(db.String(255))
    submission = db.relationship('Submission', backref=db.backref('judge_task', uselist=False), lazy='select')
    def __repr__(self):
        return f'<JudgeTask {self.id}: submission={self.submission_id} status={self.status}>'
