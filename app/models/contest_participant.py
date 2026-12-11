from app.utils.time_utils import utc_now
from datetime import datetime
from app import db
class ContestParticipant(db.Model):
    __tablename__ = 'contest_participant'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    contest_id = db.Column(db.Integer, db.ForeignKey('contest.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    joined_at = db.Column(db.DateTime, default=utc_now)
    is_disqualified = db.Column(db.Boolean, default=False)
    __table_args__ = (
        db.UniqueConstraint('contest_id', 'user_id', name='uq_contest_user'),
        db.Index('idx_contest_participant_user', 'user_id'),
        db.Index('idx_contest_participant_cid_disq_uid', 'contest_id', 'is_disqualified', 'user_id'),
        db.Index('idx_contest_participant_cid_joined', 'contest_id', 'joined_at', 'id'),
    )
    def __repr__(self):
        return f'<ContestParticipant {self.contest_id}-{self.user_id}>'
