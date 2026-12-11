import hashlib
import hmac
import os
import pathlib
import struct
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from werkzeug.security import generate_password_hash

from app import db
from app.judge.languages import build_compile_command, build_run_command
from app.judge.sandbox_linux import BatchSandboxSession, SandboxError, _is_safe_tool_root, _tool_binds
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.account_service import AccountService
from app.services.submission_service import _cleanup_submission_judge_logs, rejudge_submission_atomic
from app.utils.backup import create_backup
from app.utils.rate_limit import BoundedWindowLimiter
from app.utils.time_utils import utc_now


def test_tool_binds_rejects_forbidden_and_redundant_roots(tmp_path):
    assert not _is_safe_tool_root('/')
    assert not _is_safe_tool_root('/home/ubuntu')
    assert not _is_safe_tool_root('/usr/bin')
    assert not _is_safe_tool_root('/usr')
    assert not _is_safe_tool_root('/bin')
    assert _is_safe_tool_root('/opt/easyoj/toolchain/jdk')

    # Even if a fake compiler is under /usr/bin or /home/fakeuser/bin, _tool_binds never emits / or /home/fakeuser
    binds = _tool_binds({'gcc': '/usr/bin/gcc', 'custom': '/bin/sh'}, 'c')
    assert '/' not in binds
    assert '/usr' not in binds
    assert '/usr/bin' not in binds
    assert '/bin' not in binds


def test_shim_source_hardening_and_java_caps():
    root = pathlib.Path(__file__).resolve().parents[2]
    shim_c = (root / 'app/judge/easyoj_shim.c').read_text(encoding='utf-8')
    assert 'c_argc == 0 || c_argc > 63' in shim_c
    assert 'unlink("/tmp/__eoj_in")' in shim_c
    assert 'pfds[i].revents == 0' in shim_c

    sandbox_linux = (root / 'app/judge/sandbox_linux.py').read_text(encoding='utf-8')
    assert "'/.easyoj_shim'" in sandbox_linux
    assert "'--ro-bind', shim_dir, shim_dir" not in sandbox_linux

    sandbox_win = (root / 'app/judge/sandbox.py').read_text(encoding='utf-8')
    assert 'win32process.STARTUPINFO()' not in sandbox_win

    compile_cmd, _ = build_compile_command({}, '/tmp/Main.java', 'java', '/tmp')
    assert '-J-Xmx256m' in compile_cmd
    assert '-J-XX:+UseSerialGC' in compile_cmd
    run_cmd = build_run_command({}, '/tmp', 'java', memory_limit_mb=256)
    assert '-XX:+ExitOnOutOfMemoryError' in run_cmd
    assert any(arg.startswith('-XX:MaxDirectMemorySize=') for arg in run_cmd)


def test_unpack_case_resp_rejects_truncated_and_overflow_frames():
    sess = object.__new__(BatchSandboxSession)
    sess._struct = struct
    killed = []
    sess._kill_and_reap = lambda: killed.append(True)

    with pytest.raises(SandboxError, match='Truncated'):
        sess._unpack_case_resp(b'\x00' * 10)
    assert len(killed) == 1

    # Header claims out_len=100, err_len=100, but payload only has 25 bytes total
    bad_hdr = struct.pack('<IBiIIII', 1, 0, 0, 1, 1024, 100, 100)
    with pytest.raises(SandboxError, match='Malformed'):
        sess._unpack_case_resp(bad_hdr)
    assert len(killed) == 2


def test_rejudge_exact_log_cleanup_does_not_delete_prefix_siblings(app, tmp_path):
    with app.app_context():
        app.config['JUDGE_LOG_DIR'] = str(tmp_path)
        target = tmp_path / 'submission_1.json'
        target_part = tmp_path / 'submission_1_case2.json'
        sibling = tmp_path / 'submission_10.json'
        for f in (target, target_part, sibling):
            f.write_text('{}', encoding='utf-8')

        _cleanup_submission_judge_logs(1)

        assert not target.exists()
        assert not target_part.exists()
        assert sibling.exists()


def test_rejudge_rollback_does_not_overwrite_non_pending_or_active_task(app):
    with app.app_context():
        user = User(username='r24_rejudge_u', email='r24_rejudge@example.com')
        user.set_password('Password123!')
        prob = Problem(title='R24 Rejudge Prob', description='desc', time_limit=1000, memory_limit=128)
        db.session.add_all([user, prob])
        db.session.commit()
        sub = Submission(
            user_id=user.id,
            problem_id=prob.id,
            language='python',
            code='print(1)',
            status='WA',
        )
        db.session.add(sub)
        db.session.commit()
        sub_id = sub.id

        class _FailingEngine:
            def submit_judge_task(self, sid):
                return False

        orig_engine = getattr(app, 'judge_engine', None)
        app.judge_engine = _FailingEngine()
        try:
            ok, reason = rejudge_submission_atomic(sub_id)
            assert not ok and reason == 'engine_unavailable'
            db.session.expire_all()
            assert db.session.get(Submission, sub_id).status == 'WA'
        finally:
            app.judge_engine = orig_engine


def test_contest_password_hmac_rotation_and_no_pre_capacity_session_leak(app, client):
    with app.app_context():
        now = utc_now()
        student = User(username='r24_student', email='r24_student@example.com')
        student.set_password('Password123!')
        other = User(username='filler_user', email='filler@example.com')
        other.set_password('Password123!')
        db.session.add_all([student, other])
        db.session.commit()
        contest = Contest(
            title='HMAC Password Contest',
            description='test',
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            is_public=True,
            max_participants=1,
            password=generate_password_hash('secret123'),
            created_by=other.id,
        )
        db.session.add(contest)
        db.session.commit()
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=other.id))
        db.session.commit()
        cid = contest.id
        student_id = student.id

    # Login as student and attempt registration on full contest with valid password
    client.post('/login', data={'username': 'r24_student', 'password': 'Password123!'}, follow_redirects=False)
    resp = client.post(f'/contest/{cid}/register', data={'password': 'secret123'}, follow_redirects=False)
    assert resp.status_code == 302
    with client.session_transaction() as sess:
        assert f'contest_pw_{cid}' not in sess

    # Now expand capacity, register successfully, then rotate password and confirm old session token is rejected
    with app.app_context():
        c = db.session.get(Contest, cid)
        c.max_participants = 5
        db.session.commit()
    resp = client.post(f'/contest/{cid}/register', data={'password': 'secret123'}, follow_redirects=False)
    assert resp.status_code == 302
    with client.session_transaction() as sess:
        token = sess.get(f'contest_pw_{cid}')
        assert isinstance(token, str) and len(token) == 64

    # Remove participant and rotate password; stale token must no longer grant access
    with app.app_context():
        ContestParticipant.query.filter_by(contest_id=cid, user_id=student_id).delete()
        c = db.session.get(Contest, cid)
        c.password = generate_password_hash('rotated456')
        db.session.commit()
    detail = client.get(f'/contest/{cid}')
    assert detail.status_code == 200
    assert b'name="password"' in detail.data


def test_rate_limiter_saturated_fifo_and_overflow_expiry():
    limiter = BoundedWindowLimiter(max_events=2, window_seconds=10, max_entries=2)
    t0 = utc_now()
    # Saturate key 'a' at t0, key 'b' at t0 + 5s
    assert limiter.allow('a', now=t0)
    assert limiter.allow('a', now=t0)
    assert limiter.allow('b', now=t0 + timedelta(seconds=5))
    assert limiter.allow('b', now=t0 + timedelta(seconds=5))
    # Repeated rejected hits on 'a' at t0 + 9s must NOT move 'a' behind 'b' in _saturated
    assert not limiter.allow('a', now=t0 + timedelta(seconds=9))
    assert list(limiter._saturated.keys())[0] == 'a'
    # At t0 + 11s, 'a' is expired so new key 'c' must be admitted via overflow pruning
    assert limiter.allow('c', now=t0 + timedelta(seconds=11))


def test_backup_rejects_symlink_lock_and_uses_additive_disk_headroom(tmp_path):
    import sqlite3

    db_file = tmp_path / 'test.db'
    conn = sqlite3.connect(str(db_file))
    conn.execute('CREATE TABLE t (x INT)')
    conn.commit()
    conn.close()

    backup_dir = tmp_path / 'backups'
    backup_dir.mkdir()
    decoy = tmp_path / 'decoy.txt'
    decoy.write_text('keep', encoding='utf-8')
    lock_link = backup_dir / '.backup.lock'
    if os.name == 'posix':
        os.symlink(decoy, lock_link)
        res = create_backup(f'sqlite:///{db_file}', backup_dir)
        assert not res.created
        assert decoy.read_text(encoding='utf-8') == 'keep'
        lock_link.unlink()

    # Additive disk check: if free == min_free_bytes + 1, must fail because db*1.2 > 1
    fake_usage = SimpleNamespace(total=10**9, used=10**9 - 1001, free=1001)
    with patch('app.utils.backup.shutil.disk_usage', return_value=fake_usage):
        res = create_backup(f'sqlite:///{db_file}', backup_dir, min_free_bytes=1000)
        assert not res.created
        assert 'insufficient free disk space' in res.reason


def test_atomic_login_failure_and_frontend_a11y_i18n_hardening(app, client):
    # Atomic SQL increment on failed login
    with app.app_context():
        orig_max = app.config.get('LOGIN_MAX_FAILURES')
        orig_limiter = app.extensions.pop('login_rate_limiter', None)
        app.config['LOGIN_MAX_FAILURES'] = 3
        try:
            u = User(username='r24_lock_u', email='r24_lock@example.com')
            u.set_password('Password123!')
            db.session.add(u)
            db.session.commit()
            uid = u.id
            assert AccountService.authenticate('r24_lock_u', 'wrong1') is None
            assert AccountService.authenticate('r24_lock_u', 'wrong2') is None
            assert AccountService.authenticate('r24_lock_u', 'wrong3') is None
            db.session.expire_all()
            u = db.session.get(User, uid)
            assert u.failed_login_count == 3
            assert u.locked_until is not None
        finally:
            if orig_max is not None:
                app.config['LOGIN_MAX_FAILURES'] = orig_max
            app.extensions.pop('login_rate_limiter', None)
            if orig_limiter is not None:
                app.extensions['login_rate_limiter'] = orig_limiter

    # Admin JSON poll returns 401 JSON when unauthenticated (never HTML redirect)
    resp = client.get('/admin/judge_status.json', headers={'Accept': 'application/json'})
    assert resp.status_code == 401
    assert resp.get_json()['code'] == 401

    # Accept-Language: zh / zh-Hans normalizes to zh-CN
    zh_resp = client.get('/problems?q=__r24_single_page__', headers={'Accept-Language': 'zh-Hans,zh;q=0.9'})
    assert zh_resp.status_code == 200
    assert b'lang="zh-CN"' in zh_resp.data
    assert b'aria-current="page"' in zh_resp.data
    # Single-page problem list hides empty pagination nav
    assert b'class="pagination"' not in zh_resp.data
