"""Round 33 regression tests: template thead integrity, sandbox hardening,
idempotency token release on failure, logging redaction, contest status/UI, and ops guards."""
from __future__ import annotations

import glob
import json
import logging
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from app import db
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.time_utils import utc_now


def test_all_templates_have_valid_balanced_thead_tags():
    """P0 regression guard: no corrupted `<th scope="col"ead` and balanced <thead>/</thead>."""
    tpl_root = Path(__file__).resolve().parents[2] / 'app' / 'templates'
    html_files = sorted(glob.glob(str(tpl_root / '**' / '*.html'), recursive=True))
    assert len(html_files) >= 20
    for path in html_files:
        text = Path(path).read_text(encoding='utf-8')
        assert '<th scope="col"ead' not in text, f'Corrupted thead in {path}'
        assert text.count('<thead') == text.count('</thead>'), f'Unbalanced thead in {path}'


def test_linux_sandbox_build_command_sets_core_zero_and_nofile():
    from app.judge import sandbox_linux

    with patch.object(sandbox_linux, '_bwrap_binary', return_value='/usr/bin/bwrap'), \
         patch.object(sandbox_linux, '_prlimit_binary', return_value='/usr/bin/prlimit'), \
         patch.object(sandbox_linux, '_system_binds', return_value=[]), \
         patch.object(sandbox_linux, '_tool_binds', return_value=[]), \
         patch.object(sandbox_linux, '_userns_hardening_flags', return_value=[]):
        cpp_cmd = sandbox_linux._build_command(
            ['./main'], '/tmp/w', {}, 'cpp', 1000, 128, max_file_bytes=64 * 1024 * 1024, max_processes=8
        )
        java_cmd = sandbox_linux._build_command(
            ['java', 'Main'], '/tmp/w', {}, 'java', 1000, 256, max_file_bytes=64 * 1024 * 1024, max_processes=8
        )
    assert '--core=0:0' in cpp_cmd
    assert '--nofile=256:256' in cpp_cmd
    assert '--core=0:0' in java_cmd
    assert '--nofile=512:512' in java_cmd


def test_windows_host_stdio_dir_moves_outside_workdir(tmp_path):
    from app.judge.sandbox import _host_stdio_dir

    work_dir = tmp_path / 'judge_slot_1'
    work_dir.mkdir()
    stdio_dir = _host_stdio_dir(str(work_dir))
    assert os.path.normcase(os.path.abspath(stdio_dir)) == os.path.normcase(os.path.abspath(str(tmp_path)))


def test_cleanup_dir_removes_non_empty_chmod_000_subdir(app, tmp_path):
    from app.utils.file_utils import _judge_temp_dir, cleanup_dir

    with app.app_context():
        temp_root = Path(_judge_temp_dir())
    temp_root.mkdir(parents=True, exist_ok=True)
    slot = temp_root / 'r33_locked_tree'
    locked_dir = slot / 'locked'
    locked_dir.mkdir(parents=True, exist_ok=True)
    secret_file = locked_dir / 'nested.txt'
    secret_file.write_text('hello', encoding='utf-8')
    try:
        os.chmod(locked_dir, 0o000)
        with app.app_context():
            cleanup_dir(str(slot))
        assert not slot.exists()
    finally:
        if locked_dir.exists():
            os.chmod(locked_dir, 0o700)
        if slot.exists():
            with app.app_context():
                cleanup_dir(str(slot))


def test_compiler_enforces_sandbox_policy_before_cpp_cache(app, tmp_path):
    from app.judge import compiler as comp_mod

    src = tmp_path / 'main.cpp'
    src.write_text('int main(){return 0;}', encoding='utf-8')
    with app.app_context():
        app.config['SANDBOX_ENABLED'] = True
        compiler = comp_mod.Compiler(app)
        with patch.object(comp_mod, '_compile_cache_get', return_value=b'FAKEELF') as mock_cache, \
             patch('app.judge.sandbox_backend.is_supported', return_value=False):
            res = compiler.compile(str(src), 'cpp', str(tmp_path))
        assert res['success'] is False
        assert res.get('system_error') is True
        mock_cache.assert_not_called()


def test_compute_parallel_workers_respects_min_available_memory_reserve():
    from app.judge.engine import _compute_parallel_workers

    # 512MB free - 256MB reserve = 256MB budget -> only 1 worker for 256MB limit
    assert _compute_parallel_workers(4, 512, 256, 8, min_available_mb=256) == 1
    # 1024MB free - 256MB reserve = 768MB budget -> 3 workers for 256MB limit
    assert _compute_parallel_workers(4, 1024, 256, 8, min_available_mb=256) == 3


def test_failed_enqueue_clears_client_token_allowing_retry(app):
    from app.services.submission_service import create_and_enqueue_submission

    with app.app_context():
        user = User(username='r33_idem_user', email='r33_idem@example.com')
        user.set_password('Password123!')
        prob = Problem(title='R33 Idem', description='d', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([user, prob])
        db.session.commit()

        old_engine = getattr(app, 'judge_engine', None)
        app.judge_engine = None
        try:
            sub1, dup1, enq1 = create_and_enqueue_submission(
                user.id, prob.id, 'python', 'print(1)', client_token='tok-r33-retry'
            )
            assert dup1 is False
            assert enq1 is False
            assert sub1.status == 'Failed'
            assert sub1.client_token is None

            # Retrying with the same Idempotency-Key must create a fresh attempt rather than pinning to Failed
            sub2, dup2, enq2 = create_and_enqueue_submission(
                user.id, prob.id, 'python', 'print(1)', client_token='tok-r33-retry'
            )
            assert dup2 is False
            assert sub2.id != sub1.id
        finally:
            app.judge_engine = old_engine


def test_logging_redacts_quoted_secrets_and_wraps_existing_handlers():
    from app.utils.logging_utils import RedactingFormatter, configure_logging, redact_sensitive_text

    assert '[REDACTED]' in redact_sensitive_text('password="my_secret_pw"')
    assert 'my_secret_pw' not in redact_sensitive_text('password="my_secret_pw"')
    assert 'tok_xyz' not in redact_sensitive_text('{"api_key": "tok_xyz"}')

    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_cfg = getattr(root, '_easyoj_logging_configured', False)
    custom_handler = logging.StreamHandler()
    custom_handler.setFormatter(logging.Formatter('%(levelname)s %(message)s'))
    try:
        root.handlers = [custom_handler]
        root._easyoj_logging_configured = False
        configure_logging(level='INFO')
        assert isinstance(custom_handler.formatter, RedactingFormatter)
    finally:
        root.handlers = orig_handlers
        root._easyoj_logging_configured = orig_cfg


def test_contest_ranklist_distinguishes_failed_from_ce(app):
    with app.app_context():
        user = User(username='r33_rank_u', email='r33_rank@example.com')
        user.set_password('Password123!')
        prob = Problem(title='R33 Rank P', description='d', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([user, prob])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title='R33 Contest',
            description='d',
            start_time=now - timedelta(minutes=30),
            end_time=now + timedelta(minutes=30),
            is_public=True,
            created_by=user.id,
        )
        db.session.add(contest)
        db.session.commit()

        cp = ContestProblem(contest_id=contest.id, problem_id=prob.id, alias='A')
        part = ContestParticipant(contest_id=contest.id, user_id=user.id)
        sub = Submission(
            user_id=user.id,
            problem_id=prob.id,
            contest_id=contest.id,
            language='python',
            code='print(1)',
            status='Failed',
            submitted_at=now - timedelta(minutes=10),
        )
        db.session.add_all([cp, part, sub])
        db.session.commit()

        rl = contest.get_ranklist()
        assert rl[0]['problems'][cp.id]['status'] == 'Failed'
        ps = contest.get_problem_status(user.id)
        assert ps[cp.id]['status'] == 'Failed'


def test_must_change_password_allows_set_language_and_health_endpoints(app, client):
    with app.app_context():
        user = User(username='r33_mcp', email='r33_mcp@example.com', must_change_password=True)
        user.set_password('Password123!')
        db.session.add(user)
        db.session.commit()

    resp = client.post('/login', data={'username': 'r33_mcp', 'password': 'Password123!'}, follow_redirects=False)
    assert resp.status_code in (302, 303)
    assert client.get('/livez').status_code == 200
    assert client.post('/set-language', data={'lang': 'en'}, follow_redirects=False).status_code in (302, 303)


def test_admin_can_preview_contest_problem_and_ended_sealed_banner_hidden(app, client):
    with app.app_context():
        admin = User(username='r33_adm', email='r33_adm@example.com', role='admin')
        admin.set_password('Password123!')
        prob = Problem(title='R33 Preview P', description='d', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, prob])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title='R33 Ended Sealed',
            description='d',
            start_time=now - timedelta(hours=3),
            end_time=now - timedelta(hours=1),
            is_sealed=True,
            is_public=True,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.commit()
        cp = ContestProblem(contest_id=contest.id, problem_id=prob.id, alias='A')
        db.session.add(cp)
        db.session.commit()
        cid = contest.id

    # Anonymous user on ended contest sees registration closed + public ranklist link
    anon_detail = client.get(f'/contest/{cid}')
    assert anon_detail.status_code == 200
    body = anon_detail.get_data(as_text=True)
    assert f'/contest/{cid}/ranklist' in body

    # Admin can preview contest problem without registering
    client.post('/login', data={'username': 'r33_adm', 'password': 'Password123!'})
    prev = client.get(f'/contest/{cid}/problem/A')
    assert prev.status_code == 200

    # Admin ranklist on ended sealed contest does not show active sealed warning banner
    adm_rl = client.get(f'/admin/contest/{cid}/ranklist')
    assert adm_rl.status_code == 200
    assert 'flash warning' not in adm_rl.get_data(as_text=True)


def test_i18n_catalog_symmetry_and_no_dead_keys():
    cat_path = Path(__file__).resolve().parents[2] / 'app' / 'i18n' / 'catalogs.json'
    cat = json.loads(cat_path.read_text(encoding='utf-8'))
    assert set(cat['en'].keys()) == set(cat['zh-CN'].keys())
    assert 'admin.item_status' not in cat['en']
    assert 'admin.user_status' not in cat['en']
