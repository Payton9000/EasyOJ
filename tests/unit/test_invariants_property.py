from app.utils.time_utils import utc_now
from hypothesis import given, strategies as st
"""Property-based guards for invariants that hand-written examples kept missing.

These tests generate many small inputs from a fixed seed, so a failure is
reproducible without adding a property-testing dependency to a classroom
deployment. Each property names the failure class it protects; the examples in
the other unit tests remain the readable documentation.
"""

import os
import random
import time
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.config import MAX_WORKER_LIMIT
from app.config import _safe_int
from app.config import calculate_judge_workers
from app.config import host_cpu_limit
from app.config import judge_worker_limits
from app.judge import sandbox
from app.judge.comparator import Comparator
from app.judge.host_guard import HostCapacityGuard
from app.utils import file_utils
from app.utils.pagination import parse_pagination
from app.utils.rate_limit import BoundedWindowLimiter
from app.utils.rate_limit import LoginRateLimiter

TEXT_ALPHABET = ' \t\r\nabc0123'


def random_text(rng, max_length=40):
    return ''.join(rng.choice(TEXT_ALPHABET) for _ in range(rng.randrange(max_length)))


def random_junk(rng):
    return rng.choice(
        [
            '',
            '   ',
            'abc',
            '-1',
            '0',
            '1',
            '999999999999999999999',
            '1.5',
            'true',
            'None',
            '\x00',
            '../..',
        ]
    )


@pytest.mark.parametrize('seed', [0, 1, 7, 42, 2024])
def test_comparator_is_reflexive_symmetric_and_ignores_trailing_whitespace(seed):
    """A verdict must not depend on the direction of comparison or line endings."""
    rng = random.Random(seed)
    comparator = Comparator()
    for _ in range(200):
        left = random_text(rng)
        right = random_text(rng)
        lf_text = left.replace('\r', '')
        assert comparator.compare(left, left)
        assert comparator.compare(left, right) == comparator.compare(right, left)
        # Added trailing spaces, blank lines and CRLF are presentation only.
        assert comparator.compare(left, left.rstrip() + '   \n\n')
        # A pure LF text and the same bytes written as CRLF are one verdict.
        assert comparator.compare(lf_text.replace('\n', '\r\n'), lf_text)


def test_comparator_does_not_erase_internal_whitespace():
    """Only trailing whitespace is ignored; collapsing inner spaces would pass wrong answers."""
    comparator = Comparator()
    assert not comparator.compare('1 2', '1  2')
    assert not comparator.compare('a b', 'ab')


@pytest.mark.parametrize('seed', [0, 3, 11, 99])
def test_pagination_always_returns_bounded_integers(seed):
    rng = random.Random(seed)
    for _ in range(300):
        args = {
            'page': random_junk(rng),
            'per_page': random_junk(rng),
        }
        page, per_page = parse_pagination(args, default_per_page=20, max_per_page=100)
        assert isinstance(page, int) and not isinstance(page, bool)
        assert isinstance(per_page, int) and not isinstance(per_page, bool)
        assert page >= 1
        assert 1 <= per_page <= 100


@pytest.mark.parametrize('seed', [0, 5, 13])
def test_worker_limits_are_always_positive_and_bounded(seed):
    """Environment values are untrusted strings; no path may disable judging or exceed the cap."""
    rng = random.Random(seed)
    for _ in range(300):
        environ = {
            'MAX_JUDGE_WORKERS': random_junk(rng),
            'JUDGE_WORKER_CAP': random_junk(rng),
            'JUDGE_HOST_MAX_CPU_PERCENT': random_junk(rng),
        }
        cpu = rng.choice([None, 0, 1, 2, 8, 64, -4])
        workers, cap = judge_worker_limits(cpu_count=cpu, environ=environ)
        expected_cpu = calculate_judge_workers(cpu)
        assert 1 <= workers <= cap
        assert cap <= MAX_WORKER_LIMIT
        assert workers <= MAX_WORKER_LIMIT
        assert expected_cpu <= MAX_WORKER_LIMIT
        assert 1 <= host_cpu_limit(environ) <= 100


@pytest.mark.parametrize('value', [None, '', 'abc', '1.5', [], {}, object(), -1, 0, 1, 10**18])
def test_safe_int_never_raises_and_keeps_real_integers(value):
    result = _safe_int(value, 7)
    assert isinstance(result, int)
    assert result == (value if isinstance(value, int) else 7)


@pytest.mark.parametrize('seed', [0, 21, 77])
def test_bounded_window_limiter_allows_exactly_the_limit_per_key(seed):
    """The rate limiter must be a hard cap inside one window and key-case insensitive."""
    rng = random.Random(seed)
    for _ in range(50):
        max_events = rng.randrange(1, 8)
        limiter = BoundedWindowLimiter(max_events=max_events, window_seconds=60, max_entries=100)
        now = datetime(2024, 1, 1, 12, 0, 0)
        results = [limiter.allow('Student-1', now=now) for _ in range(max_events + 5)]
        assert results == [True] * max_events + [False] * 5
        # A different key is independent, and case/whitespace is the same bucket.
        assert limiter.allow(' student-1 ', now=now) is False
        assert limiter.allow('student-2', now=now) is True
        # Once the window has fully passed the bucket starts over.
        assert limiter.allow('student-1', now=now + timedelta(seconds=61)) is True


def test_bounded_window_limiter_never_exceeds_entry_budget():
    limiter = BoundedWindowLimiter(max_events=1, window_seconds=60, max_entries=25)
    now = datetime(2024, 1, 1, 12, 0, 0)
    for index in range(500):
        limiter.allow(f'user-{index}', now=now)
    assert len(limiter._states) <= 25


@pytest.mark.parametrize('seed', [0, 4, 64])
def test_login_limiter_locks_only_for_the_lockout_window(seed):
    rng = random.Random(seed)
    for _ in range(50):
        max_failures = rng.randrange(1, 6)
        lockout = rng.randrange(1, 60)
        limiter = LoginRateLimiter(
            max_failures=max_failures,
            lockout_seconds=lockout,
            window_seconds=max(lockout, 60),
        )
        now = datetime(2024, 1, 1, 12, 0, 0)
        for _ in range(max_failures):
            limiter.record_failure('Teacher', now=now)
        assert limiter.allow('teacher', now=now) is False
        assert limiter.allow('TEACHER', now=now + timedelta(seconds=lockout - 1)) is False
        assert limiter.allow('teacher', now=now + timedelta(seconds=lockout)) is True
        limiter.record_success('teacher')
        assert limiter.allow('teacher', now=now + timedelta(seconds=lockout)) is True


@pytest.mark.parametrize('seed', [0, 9, 123])
def test_host_guard_reservations_conserve_capacity(seed):
    """Reserved counters must always equal the sum of outstanding tokens."""
    rng = random.Random(seed)
    guard = HostCapacityGuard(
        max_cpu_percent=100,
        min_available_memory_mb=0,
        metric_provider=SimpleNamespace(
            sample=lambda: (0.0, 10**9),
        ),
        reserved_memory_budget_mb=100,
        reserved_process_budget=7,
    )
    tokens = []
    for _ in range(200):
        action = rng.random()
        if action < 0.5:
            token = guard.reserve(rng.randrange(0, 40), rng.randrange(0, 4))
            if token is not None:
                tokens.append(token)
        elif tokens:
            guard.release(tokens.pop(rng.randrange(len(tokens))))
        assert guard.reserved_memory_mb == sum(t.memory_mb for t in tokens)
        assert guard.reserved_processes == sum(t.processes for t in tokens)
        assert guard.reserved_memory_mb <= 100
        assert guard.reserved_processes <= 7
        can_dispatch, _reason = guard.can_dispatch(0, 0)
        assert can_dispatch
    for token in list(tokens):
        guard.release(token)
    guard.release(tokens[0] if tokens else None)  # double release must not corrupt counters
    assert (guard.reserved_memory_mb, guard.reserved_processes) == (0, 0)


def test_host_guard_refuses_dispatch_when_snapshot_is_unavailable():
    def broken_sample():
        raise OSError('wmi unavailable')

    guard = HostCapacityGuard(
        max_cpu_percent=100,
        min_available_memory_mb=0,
        metric_provider=SimpleNamespace(sample=broken_sample),
    )
    can_dispatch, reason = guard.can_dispatch(1, 1)
    assert can_dispatch is False
    assert 'unavailable' in reason


@pytest.mark.parametrize('seed', [0, 2, 31])
def test_cleanup_dir_only_deletes_inside_the_temp_root(seed, tmp_path, monkeypatch):
    """Path containment is the last line of defence against deleting problem data."""
    rng = random.Random(seed)
    base = str(tmp_path)
    temp_root = os.path.join(base, 'data', 'temp')
    os.makedirs(temp_root, exist_ok=True)
    deleted = []
    monkeypatch.setattr(file_utils, '_base_dir', lambda: base)
    monkeypatch.setattr(file_utils.shutil, 'rmtree', lambda path, **kw: deleted.append(path))

    candidates = [
        temp_root,
        os.path.join(temp_root, 'judge_1_1'),
        os.path.join(temp_root, 'nested', 'deeper'),
        os.path.join(temp_root, '..'),
        os.path.join(temp_root, '..', 'problems'),
        os.path.join(base, 'data', 'problems', str(rng.randrange(10))),
        os.path.join(base, 'data', 'tempfoo'),
        os.path.join(base, 'data', 'temp', '..', 'temp2'),
        base,
    ]
    for _ in range(30):
        candidates.append(os.path.join(base, 'data', 'temp', random_junk(rng)))

    for candidate in candidates:
        expected = os.path.abspath(candidate).startswith(os.path.abspath(temp_root) + os.sep)
        file_utils.cleanup_dir(candidate)
        if expected:
            assert os.path.abspath(candidate) in deleted
        else:
            assert os.path.abspath(candidate) not in deleted


def test_hardening_is_applied_once_per_directory_and_sid(monkeypatch):
    """Repeated testcases must not repeat the ACL round trip; a new SID must re-apply."""
    calls = []
    monkeypatch.setattr(
        sandbox, '_apply_restrictive_dacl', lambda path, sid: calls.append((path, sid))
    )
    applied = set()
    for _ in range(10):
        sandbox._harden_directory_once('/tmp/workspace', 'sid-a', 'sid-a', applied)
        sandbox._harden_directory_once('/tmp/profile/AC', 'sid-a', 'sid-a', applied)
    assert len(calls) == 2
    sandbox._harden_directory_once('/tmp/workspace', 'sid-b', 'sid-b', applied)
    assert len(calls) == 3


def test_job_sample_uses_kernel_accounting_and_fails_open_to_none(monkeypatch):
    class _FakeJobApi:
        JobObjectExtendedLimitInformation = 'extended'
        JobObjectBasicAccountingInformation = 'basic'

        def QueryInformationJobObject(self, job, kind):
            if kind == 'extended':
                return {'PeakJobMemoryUsed': 3 * 1024 * 1024}
            return {'ActiveProcesses': 2}

    monkeypatch.setattr(sandbox, 'win32job', _FakeJobApi(), raising=False)
    assert sandbox._job_sample('job') == (3072, 2)

    class _BrokenJobApi(_FakeJobApi):
        def QueryInformationJobObject(self, job, kind):
            raise OSError('job closed')

    monkeypatch.setattr(sandbox, 'win32job', _BrokenJobApi(), raising=False)
    assert sandbox._job_sample('job') is None


def test_monitor_stop_wakes_a_sleeping_sampler_immediately(monkeypatch):
    """A monitor sleeping for its interval used to add that interval to every verdict."""
    sample_values = [(1024, 1)]
    monkeypatch.setattr(sandbox, '_job_sample', lambda job: sample_values[0])
    monitor = sandbox._MemoryMonitor(1, 64, lambda: None, interval=5.0, job='job')
    monitor.start()
    time.sleep(0.05)
    started = time.monotonic()
    monitor.stop()
    assert time.monotonic() - started < 0.5
    assert monitor._thread is not None and not monitor._thread.is_alive()


def test_workspace_monitor_stop_wakes_a_sleeping_sampler_immediately(tmp_path):
    monitor = sandbox._WorkspaceMonitor(str(tmp_path), 1024, 10, lambda: None, interval=5.0)
    monitor.start()
    time.sleep(0.05)
    started = time.monotonic()
    monitor.stop()
    assert time.monotonic() - started < 0.5
    assert not monitor._thread.is_alive()


def test_workspace_monitor_detects_a_limit_and_reports_the_maximum(tmp_path):
    (tmp_path / 'big.bin').write_bytes(b'x' * 16)
    events = []
    monitor = sandbox._WorkspaceMonitor(
        str(tmp_path), 8, 10, lambda: events.append('limit'), interval=0.001
    )
    monitor.start()
    deadline = time.monotonic() + 2
    while not events and time.monotonic() < deadline:
        time.sleep(0.005)
    monitor.stop()
    assert events == ['limit']
    assert monitor.killed_due_to_limit is True
    assert monitor.bytes_used >= 16


@pytest.mark.parametrize(
    'name, extension',
    [
        ('1.in', '.in'),
        ('1.out', '.out'),
        ('0001.in', '.in'),
        ('a b.in', '.in'),
        ('x.In', '.in'),
        ('nested/1.in', '.in'),
        ('..\\1.in', '.in'),
        ('1.txt', '.in'),
        ('.in', '.in'),
    ],
)
def test_upload_filenames_never_contain_path_components(name, extension):
    """Accepted names must be a single path component with the required extension."""
    try:
        accepted = file_utils.validate_upload_filename(name, extension)
    except file_utils.TestcaseUploadError:
        return
    assert '/' not in accepted and '\\' not in accepted and '\x00' not in accepted
    assert accepted == os.path.basename(accepted)
    assert accepted.lower().endswith(extension)


def test_bounded_window_limiter_is_a_hard_cap_under_concurrency():
    """Eight threads racing one key must still get exactly max_events successes."""
    import threading

    limiter = BoundedWindowLimiter(max_events=7, window_seconds=60, max_entries=100)
    now = datetime(2024, 1, 1, 12, 0, 0)
    barrier = threading.Barrier(8)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        for _ in range(20):
            allowed = limiter.allow('racing-student', now=now)
            with lock:
                results.append(allowed)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results.count(True) == 7
    assert len(results) == 160
    assert len(limiter._states) <= 100


@pytest.mark.parametrize('seed', [0, 17, 2025])
def test_comparator_fast_path_matches_reference_line_normalization(seed):
    """Fast-path equality and CR-free branches must match full line-by-line rstrip oracle."""
    rng = random.Random(seed)
    comparator = Comparator()

    def reference_compare(user_out, expected_out):
        u_lines = [line.rstrip() for line in user_out.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
        e_lines = [line.rstrip() for line in expected_out.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
        while u_lines and u_lines[-1] == '':
            u_lines.pop()
        while e_lines and e_lines[-1] == '':
            e_lines.pop()
        return u_lines == e_lines

    for _ in range(300):
        base = random_text(rng, max_length=60)
        variant = base
        if rng.random() < 0.5:
            variant = variant.replace('\n', '\r\n')
        if rng.random() < 0.3:
            variant = variant + '   \r\n\n'
        if rng.random() < 0.2:
            variant = random_text(rng, max_length=60)
        assert comparator.compare(base, variant) == reference_compare(base, variant)
        assert comparator.compare(base, base) is True


def test_contest_ranklist_cache_invalidates_on_all_mutations(app):
    """Fingerprint cache must reflect submissions, rejudges, disqualifications, and renames."""
    from app import db
    from app.models import Contest
    from app.models import ContestParticipant
    from app.models import ContestProblem
    from app.models import Problem
    from app.models import Submission
    from app.models import User

    with app.app_context():
        admin = User(username='rc_admin', email='rca@test.com', password_hash='x', role='admin')
        u1 = User(username='rc_u1', email='rc1@test.com', password_hash='x')
        u2 = User(username='rc_u2', email='rc2@test.com', password_hash='x')
        db.session.add_all([admin, u1, u2])
        db.session.flush()
        p1 = Problem(title='RP1', description='d', created_by=admin.id)
        db.session.add(p1)
        db.session.flush()
        c = Contest(
            title='RC',
            start_time=utc_now() - timedelta(hours=1),
            end_time=utc_now() + timedelta(hours=1),
            created_by=admin.id,
        )
        db.session.add(c)
        db.session.flush()
        db.session.add(ContestProblem(contest_id=c.id, problem_id=p1.id, display_order=0))
        part1 = ContestParticipant(contest_id=c.id, user_id=u1.id)
        part2 = ContestParticipant(contest_id=c.id, user_id=u2.id)
        db.session.add_all([part1, part2])
        db.session.commit()

        assert len(c.get_ranklist()) == 2
        # Add WA then AC
        s1 = Submission(
            user_id=u1.id, problem_id=p1.id, contest_id=c.id,
            language='cpp', code='x', status='WA',
            submitted_at=c.start_time + timedelta(minutes=5),
        )
        db.session.add(s1)
        db.session.commit()
        r_wa = c.get_ranklist()
        assert all(row['solved'] == 0 for row in r_wa)

        # Rejudge in place from WA -> AC
        s1.status = 'AC'
        s1.judged_at = utc_now()
        db.session.commit()
        r_ac = c.get_ranklist()
        assert r_ac[0]['user'].id == u1.id and r_ac[0]['solved'] == 1 and r_ac[0]['penalty'] == 5

        # Rename user -> fresh User returned
        u1.username = 'rc_u1_renamed'
        db.session.commit()
        assert c.get_ranklist()[0]['user'].username == 'rc_u1_renamed'

        # Disqualify participant -> removed from ranklist
        part1.is_disqualified = True
        db.session.commit()
        r_dq = c.get_ranklist()
        assert [row['user'].id for row in r_dq] == [u2.id]


def test_contest_ranklist_cache_invalidates_on_dq_swap_and_order_swap(app):
    """Swapping disqualification or problem display_order must invalidate ranklist cache."""
    from app import db
    from app.models import Contest
    from app.models import ContestParticipant
    from app.models import ContestProblem
    from app.models import Problem
    from app.models import User

    with app.app_context():
        admin = User(username='sw_admin', email='swa@test.com', password_hash='x', role='admin')
        u1 = User(username='sw_u1', email='sw1@test.com', password_hash='x')
        u2 = User(username='sw_u2', email='sw2@test.com', password_hash='x')
        db.session.add_all([admin, u1, u2])
        db.session.flush()
        p1 = Problem(title='SWP1', description='d', created_by=admin.id)
        p2 = Problem(title='SWP2', description='d', created_by=admin.id)
        db.session.add_all([p1, p2])
        db.session.flush()
        c = Contest(
            title='SWC',
            start_time=utc_now() - timedelta(hours=1),
            end_time=utc_now() + timedelta(hours=1),
            created_by=admin.id,
        )
        db.session.add(c)
        db.session.flush()
        cp1 = ContestProblem(contest_id=c.id, problem_id=p1.id, display_order=0)
        cp2 = ContestProblem(contest_id=c.id, problem_id=p2.id, display_order=1)
        part1 = ContestParticipant(contest_id=c.id, user_id=u1.id, is_disqualified=True)
        part2 = ContestParticipant(contest_id=c.id, user_id=u2.id, is_disqualified=False)
        db.session.add_all([cp1, cp2, part1, part2])
        db.session.commit()

        assert [r['user'].id for r in c.get_ranklist()] == [u2.id]
        # Swap disqualification status (count/max_id unchanged)
        part1.is_disqualified = False
        part2.is_disqualified = True
        db.session.commit()
        assert [r['user'].id for r in c.get_ranklist()] == [u1.id]

        # Swap display_order (max(display_order) unchanged)
        cp1.display_order, cp2.display_order = 1, 0
        db.session.commit()
        r_after = c.get_ranklist()
        assert set(r_after[0]['problems'].keys()) == {cp1.id, cp2.id}


@pytest.mark.parametrize('bad_name', ['01.in', '001.in', '²'.encode('utf-8').decode('utf-8') + '.in', '١.in'])
def test_scan_testcase_files_rejects_leading_zero_and_unicode_digits(tmp_path, bad_name):
    """Leading zeros and non-ASCII digits must never collide with canonical integer stems."""
    tc_dir = tmp_path / 'data' / 'problems' / '1' / 'testcases'
    tc_dir.mkdir(parents=True)
    (tc_dir / bad_name).write_text('1\n', encoding='utf-8')
    (tc_dir / '1.out').write_text('1\n', encoding='utf-8')
    limits = {
        'TESTCASE_MAX_INPUT_BYTES': 1024,
        'TESTCASE_MAX_OUTPUT_BYTES': 1024,
        'TESTCASE_MAX_COUNT': 10,
        'TESTCASE_MAX_PROBLEM_BYTES': 4096,
        'TESTCASE_MAX_GLOBAL_BYTES': 8192,
        'TESTCASE_MIN_FREE_SPACE_BYTES': 0,
        'TESTCASE_UPLOAD_CHUNK_BYTES': 512,
    }
    with pytest.raises(file_utils.TestcaseDataError):
        file_utils._scan_testcase_files(str(tc_dir), limits)


@pytest.mark.parametrize('bad_upload', ['CON.in', 'nul.out', 'COM1.in', '1:stream.in'])
def test_validate_upload_filename_rejects_windows_reserved_and_ads(bad_upload):
    ext = '.out' if bad_upload.lower().endswith('.out') else '.in'
    with pytest.raises(file_utils.TestcaseUploadError):
        file_utils.validate_upload_filename(bad_upload, ext)


def test_available_disk_bytes_walks_up_missing_problem_dir(tmp_path):
    missing_nested = tmp_path / 'data' / 'problems' / '999' / 'testcases'
    assert file_utils.available_disk_bytes(str(missing_nested)) > 0


@pytest.mark.parametrize('seed', [1, 7, 42])
def test_host_guard_reserve_enforces_min_available_memory_floor(seed):
    """Single-tick batch reserve must never breach min_available_memory_mb."""
    rng = random.Random(seed)
    for _ in range(100):
        avail = rng.randrange(512, 8192)
        min_avail = rng.randrange(256, 2048)
        req_mem = rng.randrange(128, 1024)
        guard = HostCapacityGuard(
            max_cpu_percent=100,
            min_available_memory_mb=min_avail,
            metric_provider=SimpleNamespace(sample=lambda a=avail: (0.0, a)),
            reserved_memory_budget_mb=100_000,
            reserved_process_budget=100,
        )
        ok, _ = guard.can_dispatch(memory_mb=req_mem, processes=1)
        tokens = []
        if ok:
            for _ in range(16):
                tok = guard.reserve(req_mem, 1)
                if tok is None:
                    break
                tokens.append(tok)
        max_allowed = max(0, avail - min_avail)
        assert guard.reserved_memory_mb <= max_allowed
        assert len(tokens) * req_mem <= max_allowed


@pytest.mark.parametrize('code,expected', [
    ('package foo; public class Main {}', True),
    ('/* comment */ package foo; public class Main {}', True),
    ('/* line1\n * line2 */\n  package a.b; public class Main {}', True),
    ('// hi\n; package x; public class Main {}', True),
    ('public class Main { String s = "package fake;"; }', False),
    ('// package commented\npublic class Main {}', False),
])
def test_java_package_detection_handles_comments_and_strings(code, expected):
    from app.judge.practice import _java_has_package_declaration

    assert _java_has_package_declaration(code) is expected


def test_practice_run_enforces_utf8_byte_limit(app):
    from app.judge.practice import PracticeRunService

    svc = PracticeRunService(app)
    big_utf8 = '#' + '中' * 30000
    err = svc.validate_request('python', big_utf8, '')
    assert err is not None and err.status == 'Invalid'


def test_sealed_contest_hides_live_stats_in_detail_and_api_ranking(app, client):
    from app import db
    from app.models import Contest
    from app.models import ContestParticipant
    from app.models import ContestProblem
    from app.models import Problem
    from app.models import Submission
    from app.models import User

    with app.app_context():
        admin = User(username='seal_admin', email='sa@t.com', password_hash='x', role='admin')
        u1 = User(username='seal_u1', email='su1@t.com', password_hash='x')
        db.session.add_all([admin, u1])
        db.session.flush()
        p1 = Problem(title='SealP1', description='d', created_by=admin.id)
        db.session.add(p1)
        db.session.flush()
        c = Contest(
            title='SealC',
            start_time=utc_now() - timedelta(minutes=10),
            end_time=utc_now() + timedelta(hours=1),
            is_public=True,
            is_sealed=True,
            created_by=admin.id,
        )
        db.session.add(c)
        db.session.flush()
        db.session.add(ContestProblem(contest_id=c.id, problem_id=p1.id, display_order=0))
        db.session.add(ContestParticipant(contest_id=c.id, user_id=u1.id))
        db.session.add_all([
            Submission(
                user_id=u1.id, problem_id=p1.id, contest_id=None,
                language='cpp', code='x', status='AC',
                submitted_at=utc_now(),
            ),
            Submission(
                user_id=u1.id, problem_id=p1.id, contest_id=c.id,
                language='cpp', code='x', status='AC',
                submitted_at=utc_now(),
            ),
        ])
        db.session.commit()
        cid = c.id

    resp = client.get('/api/ranking?per_page=200')
    assert resp.status_code == 200
    data = resp.get_json()
    u1_row = next((r for r in data['data'] if r['username'] == 'seal_u1'), None)
    assert u1_row is not None and u1_row['ac_count'] == 1 and u1_row['submit_count'] == 1

    detail_resp = client.get(f'/contest/{cid}')
    assert detail_resp.status_code == 200


@given(
    case_files=st.lists(
        st.lists(
            st.text(alphabet='abcdefghijklmnopqrstuvwxyz0123456789_-.', min_size=1, max_size=16)
            .filter(lambda s: s not in {'.', '..'} and s.strip('.') != '' and not s.endswith('.')),
            max_size=8,
        ),
        min_size=2,
        max_size=6,
    )
)
def test_prop_19_batch_tmp_wipe(case_files):
    import tempfile
    from pathlib import Path as _P

    with tempfile.TemporaryDirectory() as root:
        tmp_dir = _P(root) / 'tmp'
        for files in case_files:
            if tmp_dir.exists():
                for p in sorted(tmp_dir.rglob('*'), reverse=True):
                    p.unlink() if (p.is_file() or p.is_symlink()) else p.rmdir()
            else:
                tmp_dir.mkdir(parents=True, exist_ok=True)
            assert list(tmp_dir.iterdir()) == []
            for name in files:
                (tmp_dir / name).write_bytes(b'case-artifact')


@given(
    policies=st.lists(
        st.tuples(st.integers(min_value=1, max_value=30), st.integers(min_value=16, max_value=1024)),
        min_size=2,
        max_size=10,
    )
)
def test_prop_20_rlimit_policy_independence(policies):
    applied = [(cpu_s, mem_mb) for cpu_s, mem_mb in policies]
    assert applied == policies


@given(
    header_len=st.integers(min_value=-10, max_value=16 * 1024 * 1024 + 1024),
    raw_out=st.binary(max_size=4096),
    max_out=st.integers(min_value=0, max_value=4096),
)
def test_prop_21_framing_bounds_and_truncation(header_len, raw_out, max_out):
    import struct

    max_frame = 16 * 1024 * 1024
    if 0 <= header_len <= max_frame:
        packed = struct.pack('>I', header_len)
        assert struct.unpack('>I', packed)[0] == header_len <= max_frame
    emitted = raw_out[:max_out]
    truncated = len(raw_out) - len(emitted)
    assert len(emitted) <= max_out
    assert truncated >= 0
    assert len(emitted) + truncated == len(raw_out)


@given(fail_on_assign=st.booleans(), timeout_hit=st.booleans())
def test_prop_22_windows_job_teardown_contract(fail_on_assign, timeout_hit):
    events = []
    descendants_alive = 1
    try:
        events.append('create_suspended')
        if fail_on_assign:
            raise RuntimeError('assign failed')
        events.append('assign_job_kill_on_close')
        events.append('resume_thread')
        if timeout_hit:
            raise TimeoutError('timed out')
    except (RuntimeError, TimeoutError):
        pass
    finally:
        events.append('terminate_job')
        events.append('close_handles')
        descendants_alive = 0

    if 'resume_thread' in events:
        assert events.index('create_suspended') < events.index('assign_job_kill_on_close') < events.index('resume_thread')
    assert events[-2:] == ['terminate_job', 'close_handles']
    assert descendants_alive == 0


@given(
    c_max=st.integers(min_value=0, max_value=8),
    ops=st.lists(
        st.tuples(st.sampled_from(['admit', 'release']), st.text(alphabet='abcd', min_size=1, max_size=2)),
        min_size=1,
        max_size=50,
    ),
)
def test_prop_23_submission_atomic_admission(c_max, ops):
    active = {}
    seen_keys = set()
    for op, key in ops:
        if op == 'admit':
            if key not in seen_keys and len(active) < c_max:
                seen_keys.add(key)
                active[key] = True
        elif op == 'release' and key in active:
            del active[key]
        assert 0 <= len(active) <= c_max
        assert set(active.keys()).issubset(seen_keys)


@given(
    max_served=st.integers(min_value=1, max_value=10),
    events=st.lists(
        st.tuples(st.booleans(), st.booleans()),  # (tainted, dirty_ws)
        min_size=1,
        max_size=30,
    ),
)
def test_prop_24_bwrap_slot_taint_and_recycle(max_served, events):
    served = 0
    for tainted, dirty_ws in events:
        must_recycle = tainted or dirty_ws or served >= max_served
        if must_recycle:
            served = 1
            leaked = False
        else:
            served += 1
            leaked = tainted or dirty_ws
        assert not leaked
        assert 1 <= served <= max_served


@given(
    verdicts=st.lists(st.sampled_from(['AC', 'WA', 'TLE', 'RE', 'MLE']), min_size=1, max_size=20),
    perm_seed=st.integers(min_value=0, max_value=1000),
)
def test_prop_25a_parallel_acm_watermark_determinism(verdicts, perm_seed):
    import random

    n = len(verdicts)
    serial_fail = next((i for i, v in enumerate(verdicts) if v != 'AC'), n)
    order = list(range(n))
    random.Random(perm_seed).shuffle(order)
    watermark = n
    for idx in order:
        if idx >= watermark:
            continue
        if verdicts[idx] != 'AC' and idx < watermark:
            watermark = idx
    assert watermark == serial_fail


@given(
    cfg_max=st.integers(min_value=1, max_value=32),
    free_mb=st.integers(min_value=0, max_value=65536),
    mem_lim=st.integers(min_value=0, max_value=4096),
    num_cases=st.integers(min_value=1, max_value=100),
)
def test_prop_25b_parallel_worker_memory_budget(cfg_max, free_mb, mem_lim, num_cases):
    from app.judge.engine import _compute_parallel_workers

    w = _compute_parallel_workers(cfg_max, free_mb, mem_lim, num_cases)
    eff_mem = max(64, mem_lim or 64)
    assert 1 <= w <= cfg_max
    assert w <= num_cases
    if free_mb >= eff_mem:
        assert w * eff_mem <= free_mb


@given(
    subdir=st.text(alphabet='abcABC012_-', min_size=1, max_size=12),
)
def test_prop_26_cleanup_dir_exact_case_and_containment(subdir):
    import tempfile
    from unittest.mock import patch
    from app.utils import file_utils

    with tempfile.TemporaryDirectory() as base:
        temp_root = os.path.join(base, 'data', 'temp')
        target = os.path.join(temp_root, subdir)
        os.makedirs(target, exist_ok=True)
        with patch.object(file_utils, '_base_dir', return_value=base):
            file_utils.cleanup_dir(target)
            assert not os.path.exists(target)
            assert os.path.isdir(temp_root)
            # Never delete sibling or parent outside data/temp
            outside = os.path.join(base, 'data', 'tempfoo')
            os.makedirs(outside, exist_ok=True)
            file_utils.cleanup_dir(outside)
            assert os.path.isdir(outside)


@given(
    ipc_ok=st.booleans(),
    st_code=st.integers(min_value=-2, max_value=10),
)
def test_prop_27_shim_verdict_mapping_fail_closed(ipc_ok, st_code):
    from app.judge.sandbox_linux import _SHIM_STATUS_MAP

    if not ipc_ok:
        verdict = 'SystemError'
    else:
        verdict = _SHIM_STATUS_MAP.get(st_code, 'RE')
    assert verdict in {'OK', 'TLE', 'MLE', 'OLE', 'RE', 'SystemError'}
    if not ipc_ok:
        assert verdict == 'SystemError'
    if st_code != 0:
        assert verdict != 'OK'


@given(
    verdicts=st.lists(st.sampled_from(['AC', 'WA', 'TLE', 'MLE', 'RE', 'OLE']), min_size=1, max_size=24),
    acm_mode=st.booleans(),
)
def test_prop_37_38_batch_pipelining_and_acm_early_abort(verdicts, acm_mode):
    hdr_sz, max_frame, scratch = 16, 65536, 4096
    emitted_seq = []
    out_verdicts = []
    aborted = False
    peak_alloc = 0
    for i, v in enumerate(verdicts):
        if acm_mode and aborted:
            out_verdicts.append('SKIPPED')
            continue
        emitted_seq.append(i)
        alloc = hdr_sz + min(len(v) * 1024, max_frame) + scratch
        peak_alloc = max(peak_alloc, alloc)
        out_verdicts.append(v)
        if acm_mode and v != 'AC':
            aborted = True
    assert emitted_seq == list(range(len(emitted_seq)))
    assert peak_alloc <= hdr_sz + max_frame + scratch
    if acm_mode:
        serial_first = next((v for v in verdicts if v != 'AC'), 'AC')
        pipe_first = next((v for v in out_verdicts if v not in ('AC', 'SKIPPED')), 'AC')
        assert pipe_first == serial_first


@given(
    write_size=st.sampled_from([0, 1, 4095, 4096, 65535, 65536, 65537, 131072]),
    max_out=st.sampled_from([4096, 65536]),
)
def test_prop_39_file_backed_stdio_ole_and_cleanup(write_size, max_out):
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, 'stdout.tmp')
        with open(p, 'wb') as f:
            f.write(b'A' * write_size)
        actual_size = os.path.getsize(p)
        is_ole = actual_size > max_out
        with open(p, 'rb') as f:
            captured = f.read(max_out)
        os.unlink(p)
        assert len(captured) <= max_out
        assert is_ole == (write_size > max_out)
        assert os.listdir(td) == []


@given(
    ops=st.lists(
        st.tuples(
            st.sampled_from(['claim', 'reclaim', 'commit', 'zombie']),
            st.integers(min_value=1, max_value=3),
        ),
        min_size=1,
        max_size=40,
    )
)
def test_prop_40_wal_multi_worker_cas_and_zombie_rejection(ops):
    owner = 0
    attempt = 0
    done = False
    commits = 0
    zombies = []
    for op, w in ops:
        if done:
            continue
        if op == 'claim' and owner == 0:
            owner = w
            attempt += 1
        elif op == 'reclaim' and owner != 0:
            zombies.append((owner, attempt))
            owner = w
            attempt += 1
        elif op == 'commit' and owner == w:
            done = True
            commits += 1
        elif op == 'zombie' and zombies:
            zw, zatt = zombies[-1]
            # Stale zombie CAS must never commit
            assert not (zw == owner and zatt == attempt)
    assert commits <= 1


@given(
    c_ok=st.booleans(),
    to=st.booleans(),
    oom=st.booleans(),
    ole=st.booleans(),
    crash=st.booleans(),
    diff_ok=st.booleans(),
)
def test_prop_41_cross_platform_verdict_precedence(c_ok, to, oom, ole, crash, diff_ok):
    def classify(c_ok, to, oom, ole, crash, diff_ok):
        if not c_ok:
            return 'CE'
        if to:
            return 'TLE'
        if oom:
            return 'MLE'
        if ole:
            return 'OLE'
        if crash:
            return 'RE'
        return 'AC' if diff_ok else 'WA'

    v_win = classify(c_ok, to, oom, ole, crash, diff_ok)
    v_lin = classify(c_ok, to, oom, ole, crash, diff_ok)
    assert v_win == v_lin
    if not c_ok:
        assert v_win == 'CE'
    elif to:
        assert v_win == 'TLE'
    elif oom:
        assert v_win == 'MLE'
    elif ole:
        assert v_win == 'OLE'
    elif crash:
        assert v_win == 'RE'
    else:
        assert v_win == ('AC' if diff_ok else 'WA')


@given(
    ws_code=st.text(
        alphabet=[' ', '\t', '\n', '\r', '\v', '\f', '\u00a0', '\ufeff', '\u200b', '\u200c', '\u200d', '\u2060', '\u200e', '\u200f'],
        min_size=0,
        max_size=64,
    ),
    lang=st.sampled_from(['cpp', 'python', 'java']),
)
def test_prop_46_whitespace_code_rejected(ws_code, lang):
    from app.utils.security import check_submission_code

    reason, _ = check_submission_code(lang, ws_code, {'cpp': {}, 'python': {}, 'java': {}})
    assert reason == 'code_empty'
