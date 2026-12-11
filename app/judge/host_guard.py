from contextlib import suppress
import os, threading, time
from dataclasses import dataclass
try:
    import psutil
except ImportError:
    psutil = None
def _read_cgroup_v2_inactive_file(cg_dir):
    try:
        with open(os.path.join(cg_dir, 'memory.stat'), 'r', encoding='utf-8') as fh:
            for line in fh.read().splitlines():
                if line.startswith('inactive_file '):
                    return max(0, int(line.split()[1]))
    except (OSError, ValueError, IndexError, TypeError, AttributeError):
        pass
    return 0
def _cgroup_v2_dirs():
    root = '/sys/fs/cgroup'
    rel = ''
    try:
        with open('/proc/self/cgroup', 'r', encoding='utf-8') as fh:
            for line in fh.read().splitlines():
                if line.startswith('0::'):
                    rel = line[3:].strip().lstrip('/')
                    break
    except (OSError, TypeError, AttributeError):
        pass
    dirs = []
    cur = os.path.normpath(os.path.join(root, rel)) if rel else root
    while True:
        dirs.append(cur)
        if cur == root or not cur.startswith(root + os.sep):
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return dirs
def _cgroup_v2_available_memory_mb():
    tightest = None
    for cg_dir in _cgroup_v2_dirs():
        try:
            with open(os.path.join(cg_dir, 'memory.max'), 'r', encoding='utf-8') as fh:
                raw_max = fh.read().strip()
            if not raw_max or raw_max == 'max':
                continue
            limit_bytes = int(raw_max)
            if limit_bytes <= 0:
                continue
            with open(os.path.join(cg_dir, 'memory.current'), 'r', encoding='utf-8') as fh:
                cur_bytes = int(fh.read().strip())
            reclaimable = _read_cgroup_v2_inactive_file(cg_dir)
            effective_used = max(0, cur_bytes - reclaimable)
            avail_mb = max(0, int((limit_bytes - effective_used) / (1024 * 1024)))
            tightest = avail_mb if tightest is None else min(tightest, avail_mb)
        except (OSError, ValueError):
            continue
    return tightest
@dataclass(frozen=True)
class HostSnapshot:
    cpu_percent: float
    available_memory_mb: int
@dataclass(frozen=True)
class ResourceReservation:
    memory_mb: int
    processes: int
class _PsutilMetricProvider:
    def __init__(self):
        self._lock = threading.Lock()
        self._prev_cpu_times = None
        if psutil is not None:
            with suppress(Exception):
                self._prev_cpu_times = psutil.cpu_times()
    def _sample_cpu_percent(self):
        cur = psutil.cpu_times()
        with self._lock:
            prev = self._prev_cpu_times
            self._prev_cpu_times = cur
        if prev is None:
            return 0.0
        deltas = [max(0.0, getattr(cur, f, 0.0) - getattr(prev, f, 0.0)) for f in cur._fields]
        total = sum(deltas)
        if total <= 0.0:
            return 0.0
        idle_fields = ('idle', 'iowait')
        idle = sum(max(0.0, getattr(cur, f, 0.0) - getattr(prev, f, 0.0)) for f in idle_fields if f in cur._fields)
        busy = max(0.0, total - idle)
        return min(100.0, max(0.0, (busy / total) * 100.0))
    def sample(self):
        if psutil is None:
            raise RuntimeError('psutil is not installed')
        cpu_percent = float(self._sample_cpu_percent())
        available_memory_mb = int(psutil.virtual_memory().available / (1024 * 1024))
        cg_avail = _cgroup_v2_available_memory_mb()
        if cg_avail is not None:
            available_memory_mb = min(available_memory_mb, cg_avail)
        return (cpu_percent, available_memory_mb)
class HostCapacityGuard:
    def __init__(self, max_cpu_percent, min_available_memory_mb, *, metric_provider=None, sample_ttl_seconds=1.0, clock=None, reserved_memory_budget_mb=None, reserved_process_budget=None):
        self.max_cpu_percent, self.min_available_memory_mb, self.metric_provider, self.sample_ttl_seconds = (float(max_cpu_percent), int(min_available_memory_mb), metric_provider or _PsutilMetricProvider(), max(0.0, float(sample_ttl_seconds)))
        self.clock, self.latest_snapshot, self._sampled_at, self.reserved_memory_budget_mb = (clock or time.monotonic, None, None, None if reserved_memory_budget_mb is None else max(0, int(reserved_memory_budget_mb)))
        self.reserved_process_budget, self.reserved_memory_mb, self.reserved_processes, self._reservations = (None if reserved_process_budget is None else max(0, int(reserved_process_budget)), 0, 0, [])
        self._reservation_lock = threading.RLock()
        self._sample_lock = threading.Lock()
    def snapshot(self):
        with self._reservation_lock:
            now = self.clock()
            if self.latest_snapshot is not None and self._sampled_at is not None and (now - self._sampled_at <= self.sample_ttl_seconds):
                return self.latest_snapshot
        with self._sample_lock:
            with self._reservation_lock:
                if self.latest_snapshot is not None and self._sampled_at is not None and (now - self._sampled_at <= self.sample_ttl_seconds):
                    return self.latest_snapshot
            cpu_percent, available_memory_mb = self.metric_provider.sample()
            snap = HostSnapshot(float(cpu_percent), int(available_memory_mb))
            with self._reservation_lock:
                self.latest_snapshot = snap
                self._sampled_at = now
                return self.latest_snapshot
    def can_dispatch(self, memory_mb=0, processes=0):
        requested_memory_mb = max(0, int(memory_mb or 0))
        requested_processes = max(0, int(processes or 0))
        try:
            snapshot = self.snapshot()
        except Exception:
            with self._reservation_lock:
                self.latest_snapshot = None
                self._sampled_at = None
            return (False, 'host metrics unavailable')
        if self.max_cpu_percent < 100 and snapshot.cpu_percent > self.max_cpu_percent:
            return (False, f'host CPU usage is {snapshot.cpu_percent:.1f}% (limit {self.max_cpu_percent:.0f}%)')
        if snapshot.available_memory_mb < self.min_available_memory_mb:
            return (False, f'host available memory is {snapshot.available_memory_mb} MiB (minimum {self.min_available_memory_mb} MiB)')
        with self._reservation_lock:
            projected_memory_mb = self.reserved_memory_mb + requested_memory_mb
            if self.reserved_memory_budget_mb is not None and projected_memory_mb > self.reserved_memory_budget_mb:
                return (False, 'reserved judge memory budget is exhausted')
            if self.reserved_process_budget is not None and self.reserved_processes + requested_processes > self.reserved_process_budget:
                return (False, 'reserved judge process budget is exhausted')
            if requested_memory_mb and snapshot.available_memory_mb - projected_memory_mb < self.min_available_memory_mb:
                return (False, 'host memory reserve would be exhausted')
        return (True, '')
    def try_reserve(self, memory_mb, processes=1):
        requested_memory_mb = max(0, int(memory_mb or 0))
        requested_processes = max(0, int(processes or 0))
        try:
            snapshot = self.snapshot()
        except Exception:
            with self._reservation_lock:
                self.latest_snapshot = None
                self._sampled_at = None
            return (None, 'host metrics unavailable')
        with self._reservation_lock:
            if self.max_cpu_percent < 100 and snapshot.cpu_percent > self.max_cpu_percent:
                return (None, f'host CPU usage is {snapshot.cpu_percent:.1f}% (limit {self.max_cpu_percent:.0f}%)')
            if snapshot.available_memory_mb < self.min_available_memory_mb:
                return (None, f'host available memory is {snapshot.available_memory_mb} MiB (minimum {self.min_available_memory_mb} MiB)')
            projected_memory_mb = self.reserved_memory_mb + requested_memory_mb
            if self.reserved_memory_budget_mb is not None and projected_memory_mb > self.reserved_memory_budget_mb:
                return (None, 'reserved judge memory budget is exhausted')
            if self.reserved_process_budget is not None and self.reserved_processes + requested_processes > self.reserved_process_budget:
                return (None, 'reserved judge process budget is exhausted')
            if requested_memory_mb > 0 and snapshot.available_memory_mb - projected_memory_mb < self.min_available_memory_mb:
                return (None, 'host memory reserve would be exhausted')
            token = ResourceReservation(requested_memory_mb, requested_processes)
            self._reservations.append(token)
            self.reserved_memory_mb += requested_memory_mb
            self.reserved_processes += requested_processes
            return (token, '')
    def reserve(self, memory_mb, processes=1):
        token, _reason = self.try_reserve(memory_mb, processes=processes)
        return token
    def release(self, reservation):
        if not isinstance(reservation, ResourceReservation):
            return
        with self._reservation_lock:
            for index, active in enumerate(self._reservations):
                if active is reservation:
                    del self._reservations[index]
                    break
            else:
                return
            self.reserved_memory_mb = max(0, self.reserved_memory_mb - reservation.memory_mb)
            self.reserved_processes = max(0, self.reserved_processes - reservation.processes)
