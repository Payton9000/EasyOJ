from app.utils.time_utils import utc_now
from datetime import datetime
import secrets
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash
from app import db


def _new_session_token():
    return secrets.token_hex(16)


class User(UserMixin, db.Model):
    __tablename__ = 'user'
    __table_args__ = (db.Index('idx_user_role_active', 'role', 'is_active'),)
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default='user', nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)
    is_active = db.Column(db.Boolean, default=True)
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)
    failed_login_count = db.Column(db.Integer, default=0, nullable=False)
    last_failed_login_at = db.Column(db.DateTime)
    locked_until = db.Column(db.DateTime)
    last_login_at = db.Column(db.DateTime)
    session_token = db.Column(db.String(64), default=_new_session_token, server_default='', nullable=False)
    submissions = db.relationship('Submission', backref='author', lazy=True)
    contest_participants = db.relationship('ContestParticipant', backref='user', lazy=True)
    def get_id(self):
        token = self.session_token or ''
        return f'{self.id}:{token}'
    def rotate_session_token(self):
        self.session_token = _new_session_token()
        return self.session_token
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)
    @property
    def is_admin(self):
        return self.role == 'admin'
    def __repr__(self):
        return f'<User {self.id}: {self.username} ({self.role})>'
