"""Round 31 regression tests: symlink-safe chmod, Java thread cap & OOM precision,
Windows allow-root data denial, dispatcher backpressure, SQLite WAL lock refresh,
unique contest alias v8 migration, numeric backup ordering, and frontend/a11y fixes.
"""
from datetime import timedelta
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from app import create_app, db
from app.judge.compiler import _compile_cache_key
from app.judge.sandbox import _is_safe_win_allow_root
from app.judge.sandbox_linux import BatchSandboxPool, _Monitor
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.services.account_service import AccountService
from app.utils.backup import list_backups
from app.utils.file_utils import cleanup_dir, create_judge_workspace
from app.utils.startup_maintenance import (
    cleanup_expired_directories,
    run_app_schema_migrations,
)
from app.utils.time_utils import utc_now


def _make_app(tmp_path):
    db_file = tmp_path / 'r31.db'
    app = create_app('testing')
    app.config.update(
        SQLALCHEMY_DATABASE_URI=f'sqlite:///{db_file}',
        WTF_CSRF_ENABLED=False,
        JUDGE_TEMP_DIR=str(tmp_path / 'custom_temp'),
        BASE_DIR=str(tmp_path),
    )
    with app.app_context():
        db.create_all()
    return app, db_file


def test_cleanup_dir_respects_judge_temp_dir_and_blocks_symlink_chmod(tmp_path):
    app, _ = _make_app(tmp_path)
    outside = tmp_path / 'outside_secret.txt'
    outside.write_text('keep', encoding='utf-8')
    os.chmod(outside, 0o400)
    try:
        with app.app_context():
            ws = Path(create_judge_workspace(999))
            assert ws.parent.resolve() == (tmp_path / 'custom_temp').resolve()
            ro_dir = ws / 'ro'
            ro_dir.mkdir()
            link = ro_dir / 'escape'
            link.symlink_to(outside)
            os.chmod(ro_dir, 0o500)
            cleanup_dir(str(ws))
            assert not ws.exists()
            assert (os.stat(outside).st_mode & 0o777) == 0o400
    finally:
        os.chmod(outside, 0o600)


def test_batch_pool_wipe_dir_and_expired_cleanup_do_not_chmod_symlink_targets(tmp_path):
    outside = tmp_path / 'outside_target.txt'
    outside.write_text('secret', encoding='utf-8')
    os.chmod(outside, 0o400)
    try:
        slot = tmp_path / 'slot'
        sub = slot / 'ro_sub'
        sub.mkdir(parents=True)
        (sub / 'sym').symlink_to(outside)
        os.chmod(sub, 0o500)
        assert BatchSandboxPool._wipe_dir(str(slot)) is True
        assert (os.stat(outside).st_mode & 0o777) == 0o400

        exp_root = tmp_path / 'exp_root'
        old_dir = exp_root / 'old_ws'
        ro2 = old_dir / 'ro2'
        ro2.mkdir(parents=True)
        (ro2 / 'sym2').symlink_to(outside)
        os.chmod(ro2, 0o500)
        res = cleanup_expired_directories(exp_root, max_age_seconds=0, max_dirs=10)
        assert res.removed_directories == 1
        assert (os.stat(outside).st_mode & 0o777) == 0o400
    finally:
        os.chmod(outside, 0o600)


def test_win_allow_root_normalizes_traversal_and_denies_data_dir():
    base = r'C:\EasyOJ'
    assert _is_safe_win_allow_root(r'C:\MinGW\bin', base_dir=base) is True
    assert _is_safe_win_allow_root(r'C:\MinGW\..\Windows', base_dir=base) is False
    assert _is_safe_win_allow_root(r'C:\EasyOJ\data', base_dir=base) is False
    assert _is_safe_win_allow_root(r'C:\EasyOJ\data\testcases', base_dir=base) is False
    assert _is_safe_win_allow_root(r'C:\EasyOJ\sub\..\data\temp', base_dir=base) is False


def test_linux_monitor_java_thread_cap_kills_excess_threads():
    class _FakeProc:
        pid = 999999

        def __init__(self):
            self.killed = False

        def poll(self):
            return None if not self.killed else -9

        def kill(self):
            self.killed = True

    proc = _FakeProc()
    mon = _Monitor(
        pid=proc.pid,
        process=proc,
        work_dir='/tmp',
        memory_limit_mb=256,
        max_processes=8,
        max_bytes=64 * 1024 * 1024,
        max_files=1024,
        cpu_limit_seconds=5.0,
        language='java',
    )
    with patch('app.judge.sandbox_linux._process_tree_usage', return_value=(1024, 1, 40, 0.1)):
        with patch.object(mon, '_kill', side_effect=proc.kill) as mock_kill:
            mon.run()
    assert mon.killed_due_to_process_limit is True
    assert mock_kill.called


def test_compile_cache_key_preserves_distinct_flag_paths(tmp_path):
    src = tmp_path / 'main.cpp'
    src.write_text('int main(){return 0;}\n', encoding='utf-8')
    k1 = _compile_cache_key('cpp', str(src), ['g++', '-I/opt/libA/include', str(src), '-o', str(tmp_path / 'a.out')])
    k2 = _compile_cache_key('cpp', str(src), ['g++', '-I/opt/libB/include', str(src), '-o', str(tmp_path / 'a.out')])
    assert k1 is not None and k2 is not None
    assert k1 != k2


def test_list_backups_sorts_numeric_collision_suffixes_descending(tmp_path):
    names = [
        'easyoj-20261210-120000.db',
        'easyoj-20261210-120000-01.db',
        'easyoj-20261210-120000-09.db',
        'easyoj-20261210-120000-99.db',
        'easyoj-20261210-120000-100.db',
    ]
    for name in names:
        (tmp_path / name).write_bytes(b'sqlite')
    ordered = [p.name for p in list_backups(tmp_path)]
    assert ordered == [
        'easyoj-20261210-120000-100.db',
        'easyoj-20261210-120000-99.db',
        'easyoj-20261210-120000-09.db',
        'easyoj-20261210-120000-01.db',
        'easyoj-20261210-120000.db',
    ]


def test_v8_migration_deduplicates_contest_problem_alias_and_creates_unique_index(tmp_path):
    db_file = tmp_path / 'legacy_alias.db'
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(
            """
            CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, email TEXT, role TEXT, is_active BOOLEAN);
            CREATE TABLE problem (id INTEGER PRIMARY KEY, is_public BOOLEAN, difficulty TEXT);
            CREATE TABLE contest (id INTEGER PRIMARY KEY, is_public BOOLEAN, is_sealed BOOLEAN, start_time DATETIME, end_time DATETIME);
            CREATE TABLE contest_participant (id INTEGER PRIMARY KEY, contest_id INTEGER, user_id INTEGER, is_disqualified BOOLEAN, joined_at DATETIME);
            CREATE TABLE contest_problem (id INTEGER PRIMARY KEY, contest_id INTEGER, problem_id INTEGER, display_order INTEGER, alias VARCHAR(5));
            CREATE TABLE submission (id INTEGER PRIMARY KEY, user_id INTEGER, problem_id INTEGER, contest_id INTEGER, status TEXT, submitted_at DATETIME, judged_at DATETIME);
            CREATE TABLE judge_task (id INTEGER PRIMARY KEY, submission_id INTEGER, status TEXT, created_at DATETIME, started_at DATETIME, completed_at DATETIME);
            INSERT INTO contest_problem (id, contest_id, problem_id, display_order, alias) VALUES (1, 10, 101, 0, 'A');
            INSERT INTO contest_problem (id, contest_id, problem_id, display_order, alias) VALUES (2, 10, 102, 1, 'A');
            """
        )
        conn.commit()
    finally:
        conn.close()

    run_app_schema_migrations(f'sqlite:///{db_file}')
    conn = sqlite3.connect(db_file)
    try:
        aliases = [row[0] for row in conn.execute('SELECT alias FROM contest_problem ORDER BY id').fetchall()]
        assert aliases == ['A', 'B']
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO contest_problem (id, contest_id, problem_id, display_order, alias) VALUES (3, 10, 103, 2, 'A')")
    finally:
        conn.close()


def test_account_service_toggle_refreshes_inside_lock(tmp_path):
    app, _ = _make_app(tmp_path)
    with app.app_context():
        admin1 = User(username='admin1', email='a1@example.com', role='admin', is_active=True)
        admin1.set_password('Password123!')
        admin2 = User(username='admin2', email='a2@example.com', role='admin', is_active=True)
        admin2.set_password('Password123!')
        db.session.add_all([admin1, admin2])
        db.session.commit()
        assert AccountService.toggle_active(admin2, admin1) is True
        assert db.session.get(User, admin2.id).is_active is False
        # Re-enabling works cleanly after fresh snapshot read
        assert AccountService.toggle_active(admin2, admin1) is True
        assert db.session.get(User, admin2.id).is_active is True


def test_templates_sealed_none_pending_contest_and_private_problem_links(tmp_path):
    app, _ = _make_app(tmp_path)
    with app.app_context():
        user = User(username='student1', email='s1@example.com', role='user', is_active=True)
        user.set_password('Password123!')
        priv_prob = Problem(title='Private Secret Problem', description='desc', is_public=False)
        db.session.add_all([user, priv_prob])
        db.session.flush()
        now = utc_now()
        sealed_running = Contest(
            title='Sealed Running',
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            is_public=True,
            is_sealed=True,
            created_by=user.id,
        )
        pending_contest = Contest(
            title='Pending Contest',
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=True,
            created_by=user.id,
        )
        ended_contest = Contest(
            title='Ended Contest',
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            is_public=True,
            created_by=user.id,
        )
        db.session.add_all([sealed_running, pending_contest, ended_contest])
        db.session.commit()
        db.session.add_all([
            ContestProblem(contest_id=sealed_running.id, problem_id=priv_prob.id, display_order=0, alias='A'),
            ContestProblem(contest_id=pending_contest.id, problem_id=priv_prob.id, display_order=0, alias='A'),
            ContestProblem(contest_id=ended_contest.id, problem_id=priv_prob.id, display_order=0, alias='A'),
            ContestParticipant(contest_id=sealed_running.id, user_id=user.id),
            ContestParticipant(contest_id=pending_contest.id, user_id=user.id),
            ContestParticipant(contest_id=ended_contest.id, user_id=user.id),
        ])
        sub = Submission(user_id=user.id, problem_id=priv_prob.id, contest_id=ended_contest.id, language='python', code='print(1)', status='AC')
        db.session.add(sub)
        db.session.commit()
        sr_id, pc_id, ec_id, sub_id, pid = sealed_running.id, pending_contest.id, ended_contest.id, sub.id, priv_prob.id

    client = app.test_client()
    resp = client.post('/login', data={'username': 'student1', 'password': 'Password123!'}, follow_redirects=True)
    assert resp.status_code == 200

    # 1. Sealed contest detail renders '-' instead of literal 'None'
    r_sealed = client.get(f'/contest/{sr_id}')
    assert r_sealed.status_code == 200
    assert b'<td>None</td>' not in r_sealed.data

    # 2. Pending contest detail shows submit_after_start instead of no_assigned
    r_pending = client.get(f'/contest/{pc_id}')
    assert r_pending.status_code == 200
    assert 'No problems have been assigned'.encode('utf-8') not in r_pending.data
    assert '还没有分配题目'.encode('utf-8') not in r_pending.data

    # 3. Ended contest problem page omits private problem practice link, includes back-to-contest link
    r_ended_prob = client.get(f'/contest/{ec_id}/problem/A')
    assert r_ended_prob.status_code == 200
    assert f'/problem/{pid}'.encode('utf-8') not in r_ended_prob.data
    assert f'/contest/{ec_id}'.encode('utf-8') in r_ended_prob.data

    # 4. Submission detail omits private problem detail/submit links for non-admin
    r_sub = client.get(f'/submission/{sub_id}')
    assert r_sub.status_code == 200
    assert f'/problem/{pid}'.encode('utf-8') not in r_sub.data
    assert f'/problem/{pid}/submit'.encode('utf-8') not in r_sub.data


def test_admin_contest_form_rejects_overlong_password(tmp_path):
    app, _ = _make_app(tmp_path)
    with app.app_context():
        admin = User(username='adm', email='adm@example.com', role='admin', is_active=True)
        admin.set_password('Password123!')
        db.session.add(admin)
        db.session.commit()
    client = app.test_client()
    client.post('/login', data={'username': 'adm', 'password': 'Password123!'}, follow_redirects=True)
    now = utc_now()
    r = client.post('/admin/contest/create', data={
        'title': 'Overlong Pwd Contest',
        'start_time': (now + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M'),
        'end_time': (now + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M'),
        'password': 'x' * 500,
        'max_participants': '0',
    })
    assert r.status_code == 200
    with app.app_context():
        assert Contest.query.filter_by(title='Overlong Pwd Contest').first() is None
