"""Round 35 regression tests: SysV IPC cleanup in shim, RLIMIT_CPU soft/hard
separation, compiler infrastructure SystemError classification, single-transaction
rejudge atomicity, Windows autostart least-privilege & toolchain repair,
practice idempotency & contest lock UI, canonical case log status, Failed
contest status rendering, and submission_detail.js pageHidden guard."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from app import db
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.time_utils import utc_now

ROOT = Path(__file__).resolve().parents[2]


def test_shim_and_linux_sandbox_rlimit_cpu_and_sysvipc_guards():
    shim_src = (ROOT / 'app' / 'judge' / 'easyoj_shim.c').read_text(encoding='utf-8')
    assert 'wipe_sysvipc(void)' in shim_src
    assert 'shmctl(id, IPC_RMID, NULL)' in shim_src
    assert 'msgctl(id, IPC_RMID, NULL)' in shim_src
    assert 'semctl(id, 0, IPC_RMID)' in shim_src
    assert '{ cpu_s, cpu_s + 1 }' in shim_src
    assert 'cpu_ms > (uint64_t)wall_ms' in shim_src

    sl_src = (ROOT / 'app' / 'judge' / 'sandbox_linux.py').read_text(encoding='utf-8')
    assert '--cpu={cpu_seconds}:{cpu_seconds + 1}' in sl_src


def test_compiler_infra_error_sets_system_error_flag(tmp_path):
    from app.judge.compiler import Compiler

    src_file = tmp_path / 'main.cpp'
    src_file.write_text('int main(){return 0;}\n', encoding='utf-8')
    comp = Compiler({'SUPPORTED_LANGUAGES': {'cpp': {'name': 'C++', 'compiler': 'g++', 'source_file': 'main.cpp', 'compile_cmd': ['{compiler}', '{source}', '-o', '{output}']}}, 'COMPILER_PATHS': {'cpp': '/nonexistent/g++'}, 'JUDGE_SANDBOX_ENABLED': False})
    with patch('subprocess.Popen', side_effect=FileNotFoundError('missing compiler')):
        res = comp.compile(str(src_file), 'cpp', str(tmp_path))
    assert res['success'] is False
    assert res.get('system_error') is True


def test_rejudge_failed_enqueue_leaves_no_pending_orphan(app):
    from app.services.submission_service import rejudge_submission_atomic

    with app.app_context():
        u = User(username='r35_rej_u', email='r35_rej_u@example.com', role='user')
        u.set_password('Password123!')
        p = Problem(title='R35 Rejudge P', description='d', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([u, p])
        db.session.commit()
        sub = Submission(user_id=u.id, problem_id=p.id, code='int main(){}', language='cpp', status='WA', time_used=12, memory_used=256)
        db.session.add(sub)
        db.session.commit()
        task = JudgeTask(submission_id=sub.id, status='Completed')
        db.session.add(task)
        db.session.commit()

        class FailingEngine:
            def submit_judge_task(self, _sid):
                return False

        orig_engine = getattr(app, 'judge_engine', None)
        app.judge_engine = FailingEngine()
        try:
            ok, reason = rejudge_submission_atomic(sub.id)
        finally:
            app.judge_engine = orig_engine

        assert ok is False
        assert reason == 'engine_unavailable'
        fresh_sub = db.session.get(Submission, sub.id)
        fresh_task = JudgeTask.query.filter_by(submission_id=sub.id).first()
        assert fresh_sub.status == 'WA'
        assert fresh_task is not None and fresh_task.status == 'Completed'


def test_normalize_case_logs_canonical_statuses():
    from app.web.problems import _normalize_case_logs

    cases = _normalize_case_logs([
        {'case': 1, 'status': 'OK', 'time_ms': 10, 'memory_kb': 100},
        {'case': 2, 'status': 'SystemError', 'time_ms': 0, 'memory_kb': 0},
        {'case': 3, 'status': 'Failed', 'time_ms': 0, 'memory_kb': 0},
        {'case': 4, 'status': '', 'time_ms': 0, 'memory_kb': 0},
    ])
    assert [c['status'] for c in cases] == ['AC', 'SystemError', 'Failed', 'Failed']


def test_practice_detail_idempotency_key_and_contest_lock(app, client):
    with app.app_context():
        u = User(username='r35_prac_u', email='r35_prac_u@example.com', role='user')
        u.set_password('Password123!')
        p_free = Problem(title='R35 Free P', description='d', is_public=True, time_limit=1000, memory_limit=128)
        p_lock = Problem(title='R35 Lock P', description='d', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([u, p_free, p_lock])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title='R35 Active Contest',
            description='d',
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=1),
            is_public=True,
            created_by=u.id,
        )
        db.session.add(contest)
        db.session.commit()
        db.session.add(ContestProblem(contest_id=contest.id, problem_id=p_lock.id, alias='A'))
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=u.id))
        db.session.commit()
        free_id, lock_id = p_free.id, p_lock.id

    client.post('/login', data={'username': 'r35_prac_u', 'password': 'Password123!'})
    r_free = client.get(f'/problem/{free_id}')
    assert r_free.status_code == 200
    assert 'name="idempotency_key"' in r_free.get_data(as_text=True)

    r_lock = client.get(f'/problem/{lock_id}')
    assert r_lock.status_code == 200
    body_lock = r_lock.get_data(as_text=True)
    assert 'data-problem-locked-by-contest="true"' in body_lock
    assert 'submit-code-form' not in body_lock


def test_windows_ops_and_frontend_guards():
    autostart_src = (ROOT / 'scripts' / 'deploy' / 'windows' / 'autostart.py').read_text(encoding='utf-8')
    assert "'/rl', 'limited'" in autostart_src
    assert "'/rl', 'highest'" not in autostart_src

    ps_src = (ROOT / 'scripts' / 'deploy' / 'windows' / 'setup_toolchain.ps1').read_text(encoding='utf-8')
    assert 'Installed toolchain binaries changed after verification.' in ps_src

    sub_js = (ROOT / 'app' / 'static' / 'js' / 'submission_detail.js').read_text(encoding='utf-8')
    assert 'var pageHidden = false;' in sub_js
    assert 'pageHidden = true;' in sub_js
    assert 'if (stopped || pageHidden || !payload)' in sub_js

    for rel in ('app/templates/contests/detail.html', 'app/templates/contests/ranklist.html'):
        tpl = (ROOT / rel).read_text(encoding='utf-8')
        assert "status == 'Failed'" in tpl or "user_status == 'Failed'" in tpl
