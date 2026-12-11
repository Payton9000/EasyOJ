from app.utils.time_utils import utc_now
import secrets, string, threading
from datetime import datetime, timedelta
from flask import current_app, g
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash
from app import db
from app.models.user import User
from app.utils.rate_limit import BoundedWindowLimiter, LoginRateLimiter
from app.utils.validation import MAX_PASSWORD_LENGTH, validate_email, validate_password, validate_username
_DUMMY_PASSWORD_HASH = generate_password_hash('EasyOJ-Timing-Equalizer-Dummy-2026!')
_ADMIN_MUTATION_LOCK = threading.Lock()
_AUTH_LOCKS_GUARD = threading.Lock()
_AUTH_LOCKS = {}
_AUTH_LOCKS_MAX = 4096
def _auth_lock_for(username):
    with _AUTH_LOCKS_GUARD:
        lock = _AUTH_LOCKS.get(username)
        if lock is None:
            if len(_AUTH_LOCKS) >= _AUTH_LOCKS_MAX:
                for key in list(_AUTH_LOCKS.keys())[: _AUTH_LOCKS_MAX // 2]:
                    cand = _AUTH_LOCKS.get(key)
                    if cand is not None and not cand.locked():
                        _AUTH_LOCKS.pop(key, None)
            lock = threading.Lock()
            _AUTH_LOCKS[username] = lock
        return lock
class AccountService:
    @staticmethod
    def _window_limiter(ext_key, max_events, window_seconds):
        limiter = current_app.extensions.get(ext_key)
        if limiter is None:
            candidate = BoundedWindowLimiter(max_events=max_events, window_seconds=window_seconds, max_entries=current_app.config.get('LOGIN_RATE_MAX_ENTRIES', 10000))
            limiter = current_app.extensions.setdefault(ext_key, candidate)
        return limiter
    @classmethod
    def allow_ip_action(cls, action, client_ip, max_events, window_seconds):
        key = f'{action}:{client_ip or "unknown"}'
        return cls._window_limiter(f'rate_limiter_{action}', max_events, window_seconds).allow(key)
    @staticmethod
    def _limiter():
        limiter = current_app.extensions.get('login_rate_limiter')
        if limiter is None:
            candidate = LoginRateLimiter(max_failures=current_app.config.get('LOGIN_MAX_FAILURES', 5), lockout_seconds=current_app.config.get('LOGIN_LOCKOUT_SECONDS', 60), window_seconds=current_app.config.get('LOGIN_FAILURE_WINDOW_SECONDS', 300), max_entries=current_app.config.get('LOGIN_RATE_MAX_ENTRIES', 10000))
            limiter = current_app.extensions.setdefault('login_rate_limiter', candidate)
        return limiter
    @staticmethod
    def register(username, email, password):
        username = validate_username(username)
        email = validate_email(email)
        password = validate_password(password)
        existing = User.query.filter((func.lower(User.username) == username) | (func.lower(User.email) == email)).first()
        if existing:
            raise ValueError('Username or email is already registered.')
        user = User(username=username, email=email, role='user')
        user.set_password(password)
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            raise ValueError('Username or email is already registered.') from exc
        return user
    @staticmethod
    def _record_failure_reason(key):
        g._easyoj_login_failure = key
    @staticmethod
    def last_failure_message_key():
        return getattr(g, '_easyoj_login_failure', 'flash.invalid_credentials')
    @classmethod
    def authenticate(cls, username, password):
        cls._record_failure_reason('flash.invalid_credentials')
        try:
            normalized_username = validate_username(username)
        except ValueError:
            return None
        limiter = cls._limiter()
        if not limiter.allow(normalized_username):
            cls._record_failure_reason('flash.login_locked')
            return None
        with _auth_lock_for(normalized_username):
            user = User.query.filter(func.lower(User.username) == normalized_username).first()
            now = utc_now()
            if user and user.locked_until and (user.locked_until > now):
                cls._record_failure_reason('flash.login_locked')
                return None
            raw_password = password or ''
            oversized = len(raw_password) > MAX_PASSWORD_LENGTH
            if oversized:
                check_password_hash(_DUMMY_PASSWORD_HASH, 'oversized-password-sentinel')
                password_ok = False
            else:
                password_ok = user.check_password(raw_password) if user else check_password_hash(_DUMMY_PASSWORD_HASH, raw_password)
            if user and (not user.is_active):
                if password_ok:
                    cls._record_failure_reason('flash.account_disabled')
                valid = False
            else:
                valid = bool(user and password_ok)
            if valid:
                user.failed_login_count = 0
                user.last_failed_login_at = None
                user.locked_until = None
                user.last_login_at = now
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
                limiter.record_success(normalized_username)
                return user
            limiter.record_failure(normalized_username, now=now)
            if user:
                window_seconds = int(current_app.config.get('LOGIN_FAILURE_WINDOW_SECONDS', 300) or 300)
                window_cutoff = now - timedelta(seconds=max(1, window_seconds))
                max_failures = int(current_app.config.get('LOGIN_MAX_FAILURES', 5) or 5)
                lockout_seconds = int(current_app.config.get('LOGIN_LOCKOUT_SECONDS', 60) or 60)
                lock_until = now + timedelta(seconds=max(1, lockout_seconds))
                next_failures = db.case(
                    (
                        db.or_(
                            db.and_(User.locked_until.isnot(None), User.locked_until <= now),
                            db.and_(User.last_failed_login_at.isnot(None), User.last_failed_login_at < window_cutoff),
                        ),
                        1,
                    ),
                    else_=func.coalesce(User.failed_login_count, 0) + 1,
                )
                next_locked_until = db.case(
                    (next_failures >= max_failures, lock_until),
                    else_=None,
                )
                db.session.query(User).filter(User.id == user.id).update(
                    {
                        User.failed_login_count: next_failures,
                        User.last_failed_login_at: now,
                        User.locked_until: next_locked_until,
                    },
                    synchronize_session=False,
                )
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            return None
    @staticmethod
    def can_change_admin_state(target, actor, active=None, role=None):
        if not target or not actor or target.id == actor.id:
            return False
        if not getattr(actor, 'is_admin', False) or not getattr(actor, 'is_active', False):
            return False
        demoting = role is not None and target.is_admin and (role != 'admin')
        disabling = active is False and target.is_active
        if not target.is_admin or not (demoting or disabling):
            return True
        active_admins = User.query.filter_by(role='admin', is_active=True).count()
        return active_admins > 1
    @classmethod
    def toggle_active(cls, target, actor):
        target_id = getattr(target, 'id', None)
        actor_id = getattr(actor, 'id', None)
        if target_id is None or actor_id is None:
            return False
        with _ADMIN_MUTATION_LOCK:
            db.session.rollback()
            from app.utils.file_utils import begin_sqlite_immediate, session_in_transaction
            try:
                begin_sqlite_immediate(db.session)
                fresh_target = db.session.get(User, target_id)
                fresh_actor = db.session.get(User, actor_id)
                if fresh_target is None or fresh_actor is None:
                    return False
                next_active = not bool(fresh_target.is_active)
                if not cls.can_change_admin_state(fresh_target, fresh_actor, active=next_active):
                    return False
                fresh_target.is_active = next_active
                if not next_active:
                    fresh_target.rotate_session_token()
                db.session.flush()
                if User.query.filter_by(role='admin', is_active=True).count() < 1:
                    db.session.rollback()
                    return False
                db.session.commit()
                return True
            finally:
                if session_in_transaction(db.session):
                    db.session.rollback()
    @classmethod
    def toggle_role(cls, target, actor):
        target_id = getattr(target, 'id', None)
        actor_id = getattr(actor, 'id', None)
        if target_id is None or actor_id is None:
            return False
        with _ADMIN_MUTATION_LOCK:
            db.session.rollback()
            from app.utils.file_utils import begin_sqlite_immediate, session_in_transaction
            try:
                begin_sqlite_immediate(db.session)
                fresh_target = db.session.get(User, target_id)
                fresh_actor = db.session.get(User, actor_id)
                if fresh_target is None or fresh_actor is None:
                    return False
                next_role = 'admin' if fresh_target.role != 'admin' else 'user'
                if not cls.can_change_admin_state(fresh_target, fresh_actor, role=next_role):
                    return False
                fresh_target.role = next_role
                fresh_target.rotate_session_token()
                db.session.flush()
                if User.query.filter_by(role='admin', is_active=True).count() < 1:
                    db.session.rollback()
                    return False
                db.session.commit()
                return True
            finally:
                if session_in_transaction(db.session):
                    db.session.rollback()
    @classmethod
    def reset_password(cls, target):
        alphabet = string.ascii_letters + string.digits
        temporary_password = ''.join((secrets.choice(alphabet) for _ in range(14)))
        target.set_password(temporary_password)
        target.rotate_session_token()
        target.must_change_password = True
        target.failed_login_count = 0
        target.locked_until = None
        db.session.commit()
        cls._limiter().record_success(target.username)
        return temporary_password
    @classmethod
    def change_password(cls, user, new_password, confirmation, current_password=None):
        if current_password is not None:
            if len(current_password) > MAX_PASSWORD_LENGTH or not user.check_password(current_password):
                raise ValueError('Current password is incorrect.')
        if new_password != confirmation:
            raise ValueError('Passwords do not match.')
        validated = validate_password(new_password)
        if user.must_change_password and user.check_password(validated):
            raise ValueError('New password must differ from temporary password.')
        user.set_password(validated)
        user.rotate_session_token()
        user.must_change_password = False
        user.failed_login_count = 0
        user.locked_until = None
        db.session.commit()
        cls._limiter().record_success(user.username)
