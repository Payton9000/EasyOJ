"""Round 23 regression & property tests covering:
- Workstream A: Linux compile_mode device masking, Python sandbox syntax check,
  orphan slot sweeping, lazy .out loading, executor stdin cleanup, scoped heartbeat.
- Workstream B: Schema v6 hot-path indexes, chunked recovery, reservation dedup,
  launcher path-boundary safety, setup_toolchain.sh hardening.
- Workstream C: judge_status empty-state live DOM, code_workspace bfcache/mount
  resilience, CSS responsive grids, A11y & i18n.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import db
from app.judge.compiler import Compiler
from app.judge.engine import JudgeEngine, _TaskHeartbeat
from app.judge.executor import Executor
from app.judge.sandbox_linux import _build_command, sweep_orphaned_slots
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.startup_maintenance import run_app_schema_migrations


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_linux_compile_mode_masks_zero_random_urandom(monkeypatch, tmp_path):
    monkeypatch.setattr('app.judge.sandbox_linux._bwrap_binary', lambda: '/usr/bin/bwrap')
    monkeypatch.setattr('app.judge.sandbox_linux._prlimit_binary', lambda: None)
    monkeypatch.setattr('app.judge.sandbox_linux._userns_hardening_flags', lambda: ())

    run_args = _build_command(['./main'], str(tmp_path), {}, 'cpp', 1000, 128, compile_mode=False)
    comp_args = _build_command(['g++', 'main.cpp'], str(tmp_path), {}, 'cpp', 5000, 512, compile_mode=True)

    for dev_path in ('/dev/zero', '/dev/random', '/dev/urandom'):
        assert dev_path not in run_args
        assert dev_path in comp_args
        idx = comp_args.index(dev_path)
        assert comp_args[idx - 2:idx] == ['--ro-bind', '/dev/null']


def test_sweep_orphaned_slots_removes_dead_pid_keeps_live(tmp_path):
    dead_pid = 999999
    live_pid = os.getpid()
    dead_dir = tmp_path / f'_eoj_slot_{dead_pid}_deadbeef'
    live_dir = tmp_path / f'_eoj_slot_{live_pid}_cafebabe'
    dead_dir.mkdir()
    live_dir.mkdir()
    locked_file = dead_dir / 'ro.txt'
    locked_file.write_text('x', encoding='utf-8')
    os.chmod(locked_file, 0o400)
    os.chmod(dead_dir, 0o500)

    removed = sweep_orphaned_slots([str(tmp_path)])
    assert removed == 1
    assert not dead_dir.exists()
    assert live_dir.exists()


def test_compiler_python_sandbox_and_require_sandbox_system_error(app, monkeypatch, tmp_path):
    src = tmp_path / 'main.py'
    src.write_text('print(1 + 2)\n', encoding='utf-8')
    seen_calls = []

    class DummyRunner:
        def run(self, cmd, work_dir, input_data, time_limit_ms, memory_limit_mb, compiler_paths, language, compile_mode=False):
            seen_calls.append((cmd, language, compile_mode))
            return {'status': 'OK', 'output': '', 'error': ''}

    monkeypatch.setitem(app.config, 'SANDBOX_ENABLED', True)
    monkeypatch.setattr('app.judge.sandbox_backend.is_supported', lambda: True)
    monkeypatch.setattr('app.judge.sandbox_backend.create_runner', lambda cfg: DummyRunner())

    res = Compiler(app).compile(str(src), 'python', str(tmp_path))
    assert res['success'] is True
    assert len(seen_calls) == 1
    assert seen_calls[0][1] == 'python'
    assert seen_calls[0][2] is True
    assert '-S' in seen_calls[0][0] and '-B' in seen_calls[0][0]

    monkeypatch.setitem(app.config, 'SANDBOX_ENABLED', False)
    monkeypatch.setitem(app.config, 'JUDGE_REQUIRE_SANDBOX', True)
    py_blocked = Compiler(app).compile(str(src), 'python', str(tmp_path))
    assert py_blocked['success'] is False
    assert py_blocked.get('system_error') is True

    cpp_src = tmp_path / 'main.cpp'
    cpp_src.write_text('int main(){return 0;}\n', encoding='utf-8')
    cpp_blocked = Compiler(app).compile(str(cpp_src), 'cpp', str(tmp_path))
    assert cpp_blocked['success'] is False
    assert cpp_blocked.get('system_error') is True


def test_executor_cleans_stdin_file_on_popen_failure(app, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, 'SANDBOX_ENABLED', False)
    monkeypatch.setitem(app.config, 'JUDGE_REQUIRE_SANDBOX', False)
    res = Executor(app).execute(str(tmp_path), 'cpp', '1 2\n', 1000, 128)
    assert res['status'] == 'RE'
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith('__eoj_exec_in_')]
    assert leftovers == []


def test_lazy_testcase_output_not_read_on_runtime_error(app, monkeypatch, tmp_path):
    in1 = tmp_path / '1.in'
    out1 = tmp_path / '1.out'
    in2 = tmp_path / '2.in'
    out2 = tmp_path / '2.out'
    in1.write_text('1\n', encoding='utf-8')
    out1.write_text('1\n', encoding='utf-8')
    in2.write_text('2\n', encoding='utf-8')
    out2.write_text('2\n', encoding='utf-8')

    fake_cases = [
        SimpleNamespace(number=1, input_path=str(in1), output_path=str(out1)),
        SimpleNamespace(number=2, input_path=str(in2), output_path=str(out2)),
    ]
    out_reads = []
    monkeypatch.setattr('app.utils.file_utils.iter_testcase_files', lambda pid: iter(fake_cases))
    monkeypatch.setattr('app.utils.file_utils.read_test_case_output', lambda case: out_reads.append(case.number) or '1\n')
    monkeypatch.setattr('app.judge.compiler.Compiler.compile', lambda self, s, l, w: {'success': True, 'error': '', 'executable': s})
    monkeypatch.setattr('app.judge.executor.Executor.open_batch_session', lambda *a, **kw: None)
    monkeypatch.setattr('app.judge.executor.Executor.execute', lambda *a, **kw: {'status': 'RE', 'output': '', 'error': 'boom', 'time_used': 5, 'memory_used': 128})

    with app.app_context():
        engine = JudgeEngine(app, 'testing')
        sub = SimpleNamespace(id=99901, code='print(1)', language='python', problem_id=99901, problem=SimpleNamespace(time_limit=1000, memory_limit=128))
        task = SimpleNamespace(id=None, worker_id=None, retry_count=0)
        res = engine.execution_service.execute_judge(sub, task)
        assert res['status'] == 'RE'
        assert out_reads == []


def test_task_heartbeat_detects_superseded_task(app):
    with app.app_context():
        user = User(username='r23_hb_user', email='r23_hb@example.com')
        user.set_password('StrongPass123!')
        problem = Problem(title='R23 HB', description='d', time_limit=1000, memory_limit=128)
        db.session.add_all([user, problem])
        db.session.flush()
        sub = Submission(user_id=user.id, problem_id=problem.id, language='python', code='print(1)', status='Judging')
        db.session.add(sub)
        db.session.flush()
        task = JudgeTask(submission_id=sub.id, status='Queued', worker_id='w-other', retry_count=1)
        db.session.add(task)
        db.session.commit()

        hb = _TaskHeartbeat(app, SimpleNamespace(id=task.id, worker_id='w-mine', retry_count=0), task_timeout_ms=100)
        hb.interval = 0.05
        try:
            with hb:
                assert hb.superseded_event.wait(timeout=2.0) is True
        finally:
            JudgeTask.query.filter_by(id=task.id).delete()
            db.session.commit()


def test_schema_v6_migration_creates_hot_indexes(tmp_path):
    db_file = tmp_path / 'r23_v6.db'
    conn = sqlite3.connect(str(db_file))
    conn.executescript("""
        CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, email TEXT, role TEXT, is_active INTEGER);
        CREATE TABLE problem (id INTEGER PRIMARY KEY, is_public INTEGER, difficulty TEXT);
        CREATE TABLE contest (id INTEGER PRIMARY KEY, is_public INTEGER, is_sealed INTEGER, start_time DATETIME, end_time DATETIME);
        CREATE TABLE contest_problem (id INTEGER PRIMARY KEY, contest_id INTEGER, problem_id INTEGER, display_order INTEGER, alias TEXT);
        CREATE TABLE contest_participant (id INTEGER PRIMARY KEY, contest_id INTEGER, user_id INTEGER, joined_at DATETIME, is_disqualified INTEGER);
        CREATE TABLE submission (id INTEGER PRIMARY KEY, user_id INTEGER, problem_id INTEGER, contest_id INTEGER, status TEXT, submitted_at DATETIME, judged_at DATETIME);
        CREATE TABLE judge_task (id INTEGER PRIMARY KEY, submission_id INTEGER, status TEXT, created_at DATETIME, started_at DATETIME, completed_at DATETIME);
    """)
    conn.commit()
    conn.close()

    run_app_schema_migrations(f'sqlite:///{db_file}')
    conn = sqlite3.connect(str(db_file))
    version = conn.execute("SELECT version FROM easyoj_schema_meta WHERE name = 'application'").fetchone()[0]
    idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'").fetchall()}
    conn.close()

    assert version >= 6
    expected_v6 = {
        'idx_contest_public_start_time',
        'idx_problem_public_id',
        'idx_contest_participant_cid_joined',
        'idx_submission_user_status_submitted_at',
        'idx_submission_user_problem_submitted_at',
        'idx_submission_cid_pid_sub_uid_status',
    }
    assert expected_v6.issubset(idx_names)


def test_reconcile_persisted_tasks_chunked_and_reservation_dedup(app):
    with app.app_context():
        user = User(username='r23_rec_user', email='r23_rec@example.com')
        user.set_password('StrongPass123!')
        problem = Problem(title='R23 Rec', description='d', time_limit=1000, memory_limit=128)
        db.session.add_all([user, problem])
        db.session.flush()

        subs = []
        for idx in range(5):
            st = 'Judging' if idx < 3 else 'Pending'
            s = Submission(user_id=user.id, problem_id=problem.id, language='python', code='print(1)', status=st)
            db.session.add(s)
            subs.append(s)
        db.session.flush()

        t0 = JudgeTask(submission_id=subs[0].id, status='Running', worker_id='dead-w')
        t1 = JudgeTask(submission_id=subs[1].id, status='Dispatched')
        db.session.add_all([t0, t1])
        db.session.commit()

        engine = JudgeEngine(app, 'testing')
        engine._reconcile_persisted_tasks(chunk_size=2)
        db.session.expire_all()

        assert db.session.get(JudgeTask, t0.id).status == 'Queued'
        assert db.session.get(JudgeTask, t1.id).status == 'Queued'
        assert db.session.get(Submission, subs[2].id).status == 'Failed'
        assert db.session.get(Submission, subs[3].id).status == 'Queued'
        assert db.session.get(Submission, subs[4].id).status == 'Queued'

        # Reservation dedup: keep Running, release Queued & Completed
        t_run = db.session.get(JudgeTask, t0.id)
        t_run.status = 'Running'
        t_done = db.session.get(JudgeTask, t1.id)
        t_done.status = 'Completed'
        t_q = JudgeTask.query.filter_by(submission_id=subs[3].id).first()
        db.session.commit()

        released = []
        engine.host_guard = SimpleNamespace(release=lambda r: released.append(r))
        engine._task_reservations = {t_run.id: 'res-run', t_done.id: 'res-done', t_q.id: 'res-q'}
        engine._release_inactive_task_reservations()
        assert t_run.id in engine._task_reservations
        assert t_done.id not in engine._task_reservations
        assert t_q.id not in engine._task_reservations
        assert set(released) == {'res-done', 'res-q'}
        JudgeTask.query.filter(JudgeTask.submission_id.in_([s.id for s in subs])).delete(synchronize_session=False)
        db.session.commit()


def test_launcher_path_boundary_and_toolchain_scripts():
    from scripts.launcher import _path_is_within_root

    root = Path('/home/ubuntu/EasyOJ')
    assert _path_is_within_root('/home/ubuntu/EasyOJ/run.py', root) is True
    assert _path_is_within_root('/home/ubuntu/EasyOJ', root) is True
    assert _path_is_within_root('/home/ubuntu/EasyOJ-backup/run.py', root) is False

    linux_sh = (PROJECT_ROOT / 'scripts/deploy/linux/setup_toolchain.sh').read_text(encoding='utf-8')
    macos_sh = (PROJECT_ROOT / 'scripts/deploy/macos/setup_toolchain.sh').read_text(encoding='utf-8')
    for text in (linux_sh, macos_sh):
        assert 'mktemp -d' in text
        assert ("trap 'rm -rf" in text or 'trap cleanup_toolchain' in text)
        assert 'rm -rf "$TMP_DIR"' in text
        assert 'FORCE_REINSTALL' in text
        assert 'STAGING_DIR=' in text
        assert 'OJ_System' not in text
    assert 'bwrap' in linux_sh
    assert 'uname -m' in macos_sh


def test_frontend_resilience_css_breakpoints_and_a11y():
    js_status = (PROJECT_ROOT / 'app/static/js/admin_judge_status.js').read_text(encoding='utf-8')
    tpl_status = (PROJECT_ROOT / 'app/templates/admin/judge_status.html').read_text(encoding='utf-8')
    js_ws = (PROJECT_ROOT / 'app/static/js/code_workspace.js').read_text(encoding='utf-8')
    js_sub = (PROJECT_ROOT / 'app/static/js/submission_detail.js').read_text(encoding='utf-8')
    js_admin = (PROJECT_ROOT / 'app/static/js/admin.js').read_text(encoding='utf-8')
    css = (PROJECT_ROOT / 'app/static/css/site.css').read_text(encoding='utf-8')

    assert 'data-js-active-empty' in tpl_status
    assert 'data-js-active-count' in tpl_status
    assert 'data-js-engine-status' in tpl_status
    assert 'data-js-judging-ok' in tpl_status
    assert 'btn-secondary btn-small' in tpl_status
    assert 'btn btn-sm"' not in tpl_status
    assert '<h3>' not in tpl_status
    assert 'data-js-engine-status' in js_status
    assert 'data-js-judging-ok' in js_status

    assert "window.addEventListener('pageshow'" in js_ws
    assert 'function setResultText(' in js_ws
    assert "credentials: 'same-origin'" in js_ws
    assert 'catch (_mountErr)' in js_ws
    assert "credentials: 'same-origin'" in js_sub
    assert 'requestSubmit' in js_admin

    assert '.action-cell' in css
    assert '.grid-4col, .grid-4col-tight' in css
    assert '.grid-2col, .kv-grid' in css

    rank_tpl = (PROJECT_ROOT / 'app/templates/contests/ranklist.html').read_text(encoding='utf-8')
    csub_tpl = (PROJECT_ROOT / 'app/templates/contests/submissions.html').read_text(encoding='utf-8')
    reg_tpl = (PROJECT_ROOT / 'app/templates/auth/register.html').read_text(encoding='utf-8')
    assert 'role="status"' in rank_tpl
    assert 'ranklist - ' not in rank_tpl
    assert 'submissions - ' not in csub_tpl
    assert 'aria-current="page"' in csub_tpl
    assert 'aria-describedby="username-help"' in reg_tpl
