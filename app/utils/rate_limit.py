from app.utils.time_utils import utc_now
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock


@dataclass
class _AttemptState:
    failures: int = 0
    first_failure_at: datetime | None = None
    locked_until: datetime | None = None


@dataclass
class _WindowState:
    window_started_at: datetime
    events: int = 0


class LoginRateLimiter:
    def __init__(self, max_failures=5, lockout_seconds=60, window_seconds=300, max_entries=10000):
        self.max_failures = max(1, int(max_failures))
        self.lockout_seconds = max(1, int(lockout_seconds))
        self.window_seconds = max(self.lockout_seconds, int(window_seconds))
        self.max_entries = max(1, int(max_entries))
        self._unlocked: OrderedDict[str, _AttemptState] = OrderedDict()
        self._locked: OrderedDict[str, _AttemptState] = OrderedDict()
        self._lock = Lock()
        self._ops = 0

    @property
    def _states(self):
        return {**self._unlocked, **self._locked}

    def _total_entries(self):
        return len(self._unlocked) + len(self._locked)

    def _prune_expired(self, now):
        expiry = timedelta(seconds=self.window_seconds)
        while self._unlocked:
            k, st = next(iter(self._unlocked.items()))
            if st.first_failure_at and now - st.first_failure_at >= expiry:
                self._unlocked.popitem(last=False)
            else:
                break
        while self._locked:
            k, st = next(iter(self._locked.items()))
            if not st.locked_until or now >= st.locked_until:
                self._locked.popitem(last=False)
            else:
                break

    def _evict_overflow(self, now):
        if self._total_entries() < self.max_entries:
            return True
        self._prune_expired(now)
        if self._total_entries() < self.max_entries:
            return True
        while self._unlocked and self._total_entries() >= self.max_entries:
            self._unlocked.popitem(last=False)
        return self._total_entries() < self.max_entries

    def allow(self, key, now=None):
        now = now or utc_now()
        normalized_key = str(key or '').strip().lower()
        if not normalized_key:
            return False
        with self._lock:
            self._ops += 1
            if self._ops % 256 == 0:
                self._prune_expired(now)
            locked = self._locked.get(normalized_key)
            if locked is not None:
                if locked.locked_until and now < locked.locked_until:
                    return False
                self._locked.pop(normalized_key, None)
                return True
            state = self._unlocked.get(normalized_key)
            if state is None:
                if self._total_entries() >= self.max_entries and not self._evict_overflow(now):
                    return False
                return True
            if state.first_failure_at and now - state.first_failure_at >= timedelta(seconds=self.window_seconds):
                self._unlocked.pop(normalized_key, None)
            else:
                self._unlocked.move_to_end(normalized_key)
            return True

    def record_failure(self, key, now=None):
        now = now or utc_now()
        normalized_key = str(key or '').strip().lower()
        if not normalized_key:
            return
        with self._lock:
            self._ops += 1
            if self._ops % 256 == 0:
                self._prune_expired(now)
            locked = self._locked.get(normalized_key)
            if locked is not None:
                if locked.locked_until and now < locked.locked_until:
                    locked.failures += 1
                    locked.locked_until = now + timedelta(seconds=self.lockout_seconds)
                    self._locked.move_to_end(normalized_key)
                    return
                self._locked.pop(normalized_key, None)
            state = self._unlocked.get(normalized_key)
            if state is None:
                if not self._evict_overflow(now):
                    return
                state = _AttemptState(first_failure_at=now)
                self._unlocked[normalized_key] = state
            else:
                if state.first_failure_at and now - state.first_failure_at >= timedelta(seconds=self.window_seconds):
                    state = _AttemptState(first_failure_at=now)
                    self._unlocked[normalized_key] = state
                self._unlocked.move_to_end(normalized_key)
            state.failures += 1
            if state.failures >= self.max_failures:
                state.locked_until = now + timedelta(seconds=self.lockout_seconds)
                self._unlocked.pop(normalized_key, None)
                self._locked[normalized_key] = state

    def record_success(self, key):
        normalized_key = str(key or '').strip().lower()
        if normalized_key:
            with self._lock:
                self._unlocked.pop(normalized_key, None)
                self._locked.pop(normalized_key, None)


class BoundedWindowLimiter:
    def __init__(self, max_events=30, window_seconds=60, max_entries=10000):
        self.max_events = max(1, int(max_events))
        self.window_seconds = max(1, int(window_seconds))
        self.max_entries = max(1, int(max_entries))
        self._states: OrderedDict[str, _WindowState] = OrderedDict()
        self._normal: OrderedDict[str, None] = OrderedDict()
        self._saturated: OrderedDict[str, None] = OrderedDict()
        self._lock = Lock()
        self._ops = 0

    def _drop_key(self, key):
        self._states.pop(key, None)
        self._normal.pop(key, None)
        self._saturated.pop(key, None)

    def _prune_expired(self, now):
        expiry = timedelta(seconds=self.window_seconds)
        expired = [key for key, state in self._states.items() if now - state.window_started_at >= expiry]
        for key in expired:
            self._drop_key(key)

    def _evict_overflow(self, now):
        expiry = timedelta(seconds=self.window_seconds)
        while len(self._states) >= self.max_entries:
            if self._normal:
                old_key, _ = self._normal.popitem(last=False)
                self._states.pop(old_key, None)
                continue
            if self.max_events <= 1:
                old_key, _ = self._states.popitem(last=False)
                self._saturated.pop(old_key, None)
                continue
            if self._saturated:
                oldest_sat = next(iter(self._saturated))
                st = self._states.get(oldest_sat)
                if st is None or now - st.window_started_at >= expiry:
                    self._drop_key(oldest_sat)
                    continue
            self._prune_expired(now)
            if len(self._states) < self.max_entries:
                return True
            return False
        return True

    def allow(self, key, now=None):
        now = now or utc_now()
        normalized_key = str(key or '').strip().lower()
        if not normalized_key:
            return False
        expiry = timedelta(seconds=self.window_seconds)
        with self._lock:
            self._ops += 1
            if self._ops % 256 == 0:
                self._prune_expired(now)
            state = self._states.get(normalized_key)
            if state is not None and now - state.window_started_at >= expiry:
                self._drop_key(normalized_key)
                state = None
            if state is None:
                if not self._evict_overflow(now):
                    return False
                state = _WindowState(window_started_at=now)
                self._states[normalized_key] = state
                self._normal[normalized_key] = None
            else:
                self._states.move_to_end(normalized_key)
                if normalized_key in self._normal:
                    self._normal.move_to_end(normalized_key)
            if state.events >= self.max_events:
                return False
            state.events += 1
            if state.events >= self.max_events:
                self._normal.pop(normalized_key, None)
                self._saturated[normalized_key] = None
            return True


def submission_allowed():
    from flask import current_app
    from flask_login import current_user
    if current_user.is_admin:
        return True
    limiter = current_app.extensions.get('submission_rate_limiter')
    if limiter is None:
        candidate = BoundedWindowLimiter(
            max_events=current_app.config.get('SUBMISSION_RATE_MAX', 30),
            window_seconds=current_app.config.get('SUBMISSION_RATE_WINDOW_SECONDS', 60),
            max_entries=current_app.config.get('SUBMISSION_RATE_MAX_ENTRIES', 10000),
        )
        limiter = current_app.extensions.setdefault('submission_rate_limiter', candidate)
    return limiter.allow(str(current_user.id))
