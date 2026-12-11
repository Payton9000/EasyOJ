from app.utils.time_utils import utc_now
import shutil
import time
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from app import db
from app.models.contest import Contest
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User
from app.utils.file_utils import ensure_dir


def create_user(username='tester', email='tester@example.com', password='password123', role='user'):
    user = User(username=username, email=email, role=role)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user


def create_problem(title='A+B Problem', time_limit=1000, memory_limit=256):
    problem = Problem(
        title=title,
        description='Sum two integers.',
        input_description='Two integers A and B.',
        output_description='Print A+B.',
        sample_input='1 2',
        sample_output='3',
        time_limit=time_limit,
        memory_limit=memory_limit,
        difficulty='easy',
        is_public=True,
    )
    db.session.add(problem)
    db.session.commit()
    return problem


_UNSET = object()


def make_submission(
    user_id,
    problem_id,
    *,
    language='python',
    code='print(1)',
    status='Pending',
    submitted_at=_UNSET,
    **fields,
):
    """Construct, but do not add/commit, a submission with the suite defaults."""
    values = {
        'user_id': user_id,
        'problem_id': problem_id,
        'language': language,
        'code': code,
        'status': status,
        **fields,
    }
    if submitted_at is not _UNSET:
        values['submitted_at'] = submitted_at
    return Submission(**values)


def make_contest(
    title,
    created_by,
    *,
    description='',
    start_time=None,
    end_time=None,
    is_public=True,
    **fields,
):
    """Construct, but do not add/commit, a contest with an explicit or running window."""
    now = utc_now()
    return Contest(
        title=title,
        description=description,
        start_time=start_time if start_time is not None else now - timedelta(hours=1),
        end_time=end_time if end_time is not None else now + timedelta(hours=1),
        is_public=is_public,
        created_by=created_by,
        **fields,
    )


def write_testcases(base_dir, problem_id, cases):
    tc_dir = Path(base_dir) / 'data' / 'problems' / str(problem_id) / 'testcases'
    if tc_dir.exists():
        shutil.rmtree(tc_dir, ignore_errors=True)
    ensure_dir(str(tc_dir))
    for idx, (inp, out) in enumerate(cases, 1):
        (tc_dir / f'{idx}.in').write_text(inp + '\n', encoding='utf-8')
        (tc_dir / f'{idx}.out').write_text(out + '\n', encoding='utf-8')
    return tc_dir


def login(client, username, password='password123', follow_redirects=True):
    """Log in through the form, mirroring what the browser posts."""
    return client.post(
        '/login',
        data={'username': username, 'password': password},
        follow_redirects=follow_redirects,
    )


def poll_submission(client, submission_id, timeout_s=10, interval_s=0.2):
    """Poll the JSON submission endpoint until the status is terminal."""
    deadline = time.time() + timeout_s
    data = None
    while time.time() < deadline:
        data = client.get(f'/api/submission/{submission_id}').get_json()
        status = data['data']['status']
        if status not in ('Pending', 'Queued', 'Judging'):
            return data['data']
        time.sleep(interval_s)
    return data['data'] if data else None


def login_admin(
    client,
    username,
    *,
    password='password123',
    email=None,
    create=False,
    follow_redirects=True,
    expected_status=200,
):
    """Log in an administrator, optionally creating the account first."""
    if create:
        with client.application.app_context():
            if User.query.filter_by(username=username).first() is None:
                create_user(
                    username,
                    email or f'{username.replace("_", "-")}@example.com',
                    password=password,
                    role='admin',
                )
    response = login(client, username, password, follow_redirects=follow_redirects)
    assert response.status_code == expected_status
    return response


def set_locale(client, locale):
    with client.session_transaction() as session:
        session['locale'] = locale
