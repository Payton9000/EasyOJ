"""Round 34 regression tests: sandbox ancestor-directory bypass prevention,
BatchSandboxPool release resilience, sequential fallback slot isolation,
admin poller JS hardening, contest read-only preview, and pagination a11y."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import db
from app.models.contest import Contest
from app.models.contest_problem import ContestProblem
from app.models.problem import Problem
from app.models.user import User
from app.utils.time_utils import utc_now


def test_linux_sandbox_rejects_base_dir_ancestors():
    from app.judge.sandbox_linux import _is_safe_tool_root

    base_dir = '/opt/apps/EasyOJ'
    assert _is_safe_tool_root('/opt/apps/EasyOJ', base_dir=base_dir) is False
    assert _is_safe_tool_root('/opt/apps', base_dir=base_dir) is False
    assert _is_safe_tool_root('/opt', base_dir=base_dir) is False
    assert _is_safe_tool_root('/opt/apps/EasyOJ/data/testcases', base_dir=base_dir) is False
    assert _is_safe_tool_root('/opt/toolchains/gcc', base_dir=base_dir) is True


def test_windows_sandbox_rejects_base_dir_ancestors():
    from app.judge.sandbox import _is_safe_win_allow_root

    base_dir = r'D:\apps\EasyOJ'
    assert _is_safe_win_allow_root(r'D:\apps\EasyOJ', base_dir=base_dir) is False
    assert _is_safe_win_allow_root(r'D:\apps', base_dir=base_dir) is False
    assert _is_safe_win_allow_root(r'D:\apps\EasyOJ\data', base_dir=base_dir) is False
    assert _is_safe_win_allow_root(r'D:\toolchains\mingw64', base_dir=base_dir) is True


def test_batch_sandbox_pool_release_decrements_in_use_on_wipe_error(tmp_path):
    from app.judge.sandbox_linux import BatchSandboxPool

    pool = BatchSandboxPool()
    key = ('cpp', 128, 8, ())
    pool._in_use[key] = 1
    sess = MagicMock()
    sess.proc.poll.return_value = None
    sess._pool_slot_dir = str(tmp_path / 'missing_slot_dir')
    sess._pool_served = 1

    with patch.object(pool, '_wipe_dir', side_effect=OSError('permission denied')):
        pool.release(key, sess, tainted=False)
    assert pool._in_use[key] == 0
    sess.close.assert_called_once()


def test_admin_judge_status_js_hardening_guards():
    js_path = Path(__file__).resolve().parents[2] / 'app' / 'static' / 'js' / 'admin_judge_status.js'
    src = js_path.read_text(encoding='utf-8')
    # consecutiveErrors reset must occur inside the payload .then, not before resp.json()
    json_idx = src.index('return resp.json();')
    reset_idx = src.rindex('consecutiveErrors = 0;')
    assert reset_idx > json_idx
    # pagehide guard prevents timer re-arm
    assert 'pageHidden = true;' in src
    assert 'if (!stopped && !paused && !pageHidden)' in src
    # Retry-After enforces baseInterval floor and strict digits
    assert '/^\\d+$/.test(retryAfterHeader)' in src
    assert 'Math.max(baseInterval, Math.min(MAX_BACKOFF_MS' in src


def test_admin_preview_pending_or_unregistered_contest_renders_readonly(app, client):
    with app.app_context():
        admin = User(username='r34_adm', email='r34_adm@example.com', role='admin')
        admin.set_password('Password123!')
        prob = Problem(title='R34 Pending P', description='desc', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([admin, prob])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title='R34 Pending Contest',
            description='d',
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=3),
            is_public=True,
            created_by=admin.id,
        )
        db.session.add(contest)
        db.session.commit()
        cp = ContestProblem(contest_id=contest.id, problem_id=prob.id, alias='A')
        db.session.add(cp)
        db.session.commit()
        cid = contest.id

    client.post('/login', data={'username': 'r34_adm', 'password': 'Password123!'})
    resp = client.get(f'/contest/{cid}/problem/A')
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'data-contest-read-only' in body
    assert 'submit-code-form' not in body


def test_pagination_label_key_and_templates():
    root = Path(__file__).resolve().parents[2]
    cat = json.loads((root / 'app' / 'i18n' / 'catalogs.json').read_text(encoding='utf-8'))
    assert set(cat['en'].keys()) == set(cat['zh-CN'].keys())
    assert cat['en']['pagination.label'] == 'Pagination'
    assert cat['zh-CN']['pagination.label'] == '分页导航'
    for rel in (
        'app/templates/problems/list.html',
        'app/templates/submissions/list.html',
        'app/templates/contests/submissions.html',
    ):
        text = (root / rel).read_text(encoding='utf-8')
        assert "t('pagination.label')" in text


def test_contest_ranklist_cache_invalidates_on_ce_to_failed_transition(app):
    from app.models.contest_participant import ContestParticipant
    from app.models.submission import Submission

    with app.app_context():
        u = User(username='r34_ce_u', email='r34_ce_u@example.com', role='user')
        u.set_password('Password123!')
        prob = Problem(title='R34 CE P', description='d', is_public=True, time_limit=1000, memory_limit=128)
        db.session.add_all([u, prob])
        db.session.commit()

        now = utc_now()
        contest = Contest(
            title='R34 CE Contest',
            description='d',
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=True,
            created_by=u.id,
        )
        db.session.add(contest)
        db.session.commit()
        cp = ContestProblem(contest_id=contest.id, problem_id=prob.id, alias='A')
        db.session.add(cp)
        db.session.add(ContestParticipant(contest_id=contest.id, user_id=u.id))
        sub = Submission(
            user_id=u.id,
            problem_id=prob.id,
            contest_id=contest.id,
            code='bad',
            language='cpp',
            status='CE',
        )
        db.session.add(sub)
        db.session.commit()

        rl1 = contest.get_ranklist()
        assert rl1[0]['problems'][cp.id]['status'] == 'CE'

        sub.status = 'Failed'
        db.session.commit()

        rl2 = contest.get_ranklist()
        assert rl2[0]['problems'][cp.id]['status'] == 'Failed'


def test_configure_logging_explicit_none_suppresses_file_handler(tmp_path):
    import logging
    from flask import Flask
    from app.utils.logging_utils import configure_logging

    fake_app = Flask('r34_log_test')
    fake_app.config['BASE_DIR'] = str(tmp_path)
    root_logger = logging.getLogger()
    orig_handlers = list(root_logger.handlers)
    try:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
        configure_logging(fake_app, log_dir=None)
        assert not (tmp_path / 'data' / 'logs' / 'easyoj.log').exists()
        assert not any(isinstance(h, logging.FileHandler) for h in root_logger.handlers)
    finally:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in orig_handlers:
                h.close()
        for h in orig_handlers:
            root_logger.addHandler(h)
