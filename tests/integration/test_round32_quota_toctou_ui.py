"""Round 32 regression tests: workspace quota bypass, cgroup v2, TOCTOU, idempotency, ranklist & UI."""
import os
from datetime import timedelta
from types import SimpleNamespace

from app import db
from app.judge.host_guard import _cgroup_v2_available_memory_mb
from app.judge.sandbox_common import STDIN_FILENAME, workspace_usage
from app.models import Contest, ContestParticipant, ContestProblem, Problem, Submission, User
from app.utils.logging_utils import RedactingFormatter, redact_sensitive_text
from app.utils.time_utils import utc_now, utc_to_local_datetime


def test_workspace_usage_blocks_prefix_and_subdir_quota_bypass(tmp_path):
    # Exact root stdin file is ignored when explicitly passed
    real_stdin = tmp_path / f'{STDIN_FILENAME}_1234_abcd'
    real_stdin.write_bytes(b'x' * 500)
    size, files, exceeded = workspace_usage(
        str(tmp_path), max_bytes=100, max_files=5, ignore_names=(real_stdin.name,)
    )
    assert (size, files, exceeded) == (0, 0, False)

    # Untrusted file mimicking sandbox prefix in root MUST be counted
    spoof = tmp_path / '__eoj_out_fake_bomb'
    spoof.write_bytes(b'y' * 200)
    size, files, exceeded = workspace_usage(
        str(tmp_path), max_bytes=100, max_files=5, ignore_names=(real_stdin.name,)
    )
    assert exceeded is True
    assert size >= 200 and files >= 1
    spoof.unlink()

    # Nested file with exact same basename as root ignore_names MUST be counted
    sub = tmp_path / 'nested'
    sub.mkdir()
    nested_spoof = sub / real_stdin.name
    nested_spoof.write_bytes(b'z' * 200)
    size, files, exceeded = workspace_usage(
        str(tmp_path), max_bytes=100, max_files=5, ignore_names=(real_stdin.name,)
    )
    assert exceeded is True
    assert size >= 200


def test_cgroup_v2_nested_limit_and_inactive_file_reclaim(tmp_path, monkeypatch):
    parent = tmp_path / 'cgroup'
    child = parent / 'pod'
    child.mkdir(parents=True)
    # Parent has tighter limit (512MB), child has 1024MB
    (parent / 'memory.max').write_text(str(512 * 1024 * 1024), encoding='utf-8')
    (parent / 'memory.current').write_text(str(300 * 1024 * 1024), encoding='utf-8')
    (parent / 'memory.stat').write_text('anon 200000000\ninactive_file 104857600\n', encoding='utf-8')
    (child / 'memory.max').write_text(str(1024 * 1024 * 1024), encoding='utf-8')
    (child / 'memory.current').write_text(str(200 * 1024 * 1024), encoding='utf-8')
    (child / 'memory.stat').write_text('inactive_file 0\n', encoding='utf-8')

    monkeypatch.setattr('app.judge.host_guard._cgroup_v2_dirs', lambda: [str(child), str(parent)])
    avail_mb = _cgroup_v2_available_memory_mb()
    # Parent: 512 - (300 - 100) = 312 MB; child: 1024 - 200 = 824 MB -> tightest is 312 MB
    assert avail_mb == 312


def test_engine_compute_timeout_and_zero_worker_dispatch_gate(app, monkeypatch):
    with app.app_context():
        user = User(username='r32enguser', email='r32eng@example.com')
        user.set_password('Password123!')
        prob = Problem(title='R32 Prob', description='d', time_limit=1000, memory_limit=256, is_public=True)
        db.session.add_all([user, prob])
        db.session.commit()
        sub = Submission(user_id=user.id, problem_id=prob.id, language='python', code='print(1)', status='Running')
        db.session.add(sub)
        db.session.commit()

        engine = app.judge_engine
        from app.utils.file_utils import TestcaseDataError

        def _boom(_pid):
            raise TestcaseDataError('corrupt testcases')

        monkeypatch.setattr('app.utils.file_utils.count_test_cases', _boom)
        timeout = engine._compute_task_timeout(sub.id)
        assert timeout == engine.task_timeout_ms

        # Zero live workers while running must not dispatch
        orig_running = engine.is_running
        try:
            engine.is_running = True
            monkeypatch.setattr(engine, '_live_worker_processes', lambda: [])
            assert engine._dispatch_queued_tasks(limit=2) == 0
        finally:
            engine.is_running = orig_running


def test_practice_api_idempotency_and_active_user_ranking(client, app):
    with app.app_context():
        active = User(username='r32active', email='r32active@example.com', is_active=True)
        active.set_password('Password123!')
        disabled = User(username='r32disabled', email='r32disabled@example.com', is_active=False)
        disabled.set_password('Password123!')
        prob = Problem(title='R32 Public', description='d', is_public=True)
        db.session.add_all([active, disabled, prob])
        db.session.commit()
        # Give disabled user an AC so they would otherwise top the ranking
        db.session.add(Submission(user_id=disabled.id, problem_id=prob.id, language='python', code='print(1)', status='AC'))
        db.session.commit()
        prob_id = prob.id

    resp = client.get('/api/ranking')
    assert resp.status_code == 200
    usernames = [row['username'] for row in resp.get_json()['data']]
    assert 'r32active' in usernames
    assert 'r32disabled' not in usernames

    # Login as active user and submit twice with identical Idempotency-Key
    login = client.post('/login', data={'username': 'r32active', 'password': 'Password123!'}, follow_redirects=False)
    assert login.status_code == 302
    r1 = client.post(
        f'/api/submit/{prob_id}',
        json={'language': 'python', 'code': 'print(42)'},
        headers={'Idempotency-Key': 'r32-key-001'},
    )
    assert r1.status_code in (200, 503)
    sid1 = r1.get_json()['data']['submission_id']

    r2 = client.post(
        f'/api/submit/{prob_id}',
        json={'language': 'python', 'code': 'print(42)'},
        headers={'Idempotency-Key': 'r32-key-001'},
    )
    assert r2.status_code == 200
    body2 = r2.get_json()['data']
    assert body2['submission_id'] == sid1
    assert body2.get('duplicate') is True


def test_ranklist_distinguishes_pending_ce_from_wa_and_dq_ui(client, app):
    with app.app_context():
        u1 = User(username='r32cuser1', email='r32c1@example.com')
        u1.set_password('Password123!')
        u2 = User(username='r32cuser2', email='r32c2@example.com')
        u2.set_password('Password123!')
        p_priv = Problem(title='R32 Secret Prob', description='d', is_public=False)
        db.session.add_all([u1, u2, p_priv])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title='R32 Contest',
            description='desc',
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            is_public=True,
            is_sealed=False,
            created_by=u1.id,
        )
        db.session.add(contest)
        db.session.commit()
        cp = ContestProblem(contest_id=contest.id, problem_id=p_priv.id, display_order=0, alias='A')
        part1 = ContestParticipant(contest_id=contest.id, user_id=u1.id, is_disqualified=False)
        part2 = ContestParticipant(contest_id=contest.id, user_id=u2.id, is_disqualified=True)
        db.session.add_all([cp, part1, part2])
        db.session.commit()

        # u1 submits Pending only -> must NOT be classified as WA
        sub_pending = Submission(
            user_id=u1.id, problem_id=p_priv.id, contest_id=contest.id,
            language='python', code='print(1)', status='Pending', submitted_at=now,
        )
        db.session.add(sub_pending)
        db.session.commit()

        rl = contest.get_ranklist()
        assert len(rl) == 1
        assert rl[0]['problems'][cp.id]['status'] == 'Pending'
        ps = contest.get_problem_status(u1.id)
        assert ps[cp.id]['status'] == 'Pending'

        # Change to CE -> must be CE, not WA
        sub_pending.status = 'CE'
        db.session.commit()
        rl2 = contest.get_ranklist()
        assert rl2[0]['problems'][cp.id]['status'] == 'CE'
        cid, pid = contest.id, p_priv.id

    # Login as disqualified user u2: contest detail must NOT show 403 action links
    client.post('/login', data={'username': 'r32cuser2', 'password': 'Password123!'})
    det = client.get(f'/contest/{cid}')
    assert det.status_code == 200
    html = det.get_data(as_text=True)
    assert f'/contest/{cid}/submissions' not in html
    assert f'/contest/{cid}/problem/A' not in html

    # Ranklist for DQ user shows disqualified reason, not sealed
    rl_resp = client.get(f'/contest/{cid}/ranklist')
    assert rl_resp.status_code == 200
    rl_html = rl_resp.get_data(as_text=True)
    assert 'disqualified' in rl_html.lower() or '取消' in rl_html

    # Login as u1 and check /submissions does NOT link to private problem
    client.post('/logout')
    client.post('/login', data={'username': 'r32cuser1', 'password': 'Password123!'})
    sub_list = client.get('/submissions')
    assert sub_list.status_code == 200
    assert f'/problem/{pid}' not in sub_list.get_data(as_text=True)


def test_time_utils_zoneinfo_and_logging_traceback_redaction():
    dt = utc_now()
    tokyo = utc_to_local_datetime(dt, local_timezone='Asia/Tokyo')
    assert tokyo is not None
    assert round((tokyo - dt).total_seconds() / 3600) == 9

    import logging
    fmt = RedactingFormatter('%(levelname)s %(message)s')
    try:
        raise ValueError('failed with secret_key=TOPSECRET123')
    except ValueError:
        import sys
        rec = logging.LogRecord('test', logging.ERROR, __file__, 1, 'err', (), sys.exc_info())
        out = fmt.format(rec)
    assert 'TOPSECRET123' not in out
    assert '[REDACTED]' in out
    assert '[REDACTED]' in redact_sensitive_text('token=abc123')
