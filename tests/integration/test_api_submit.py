import json

from app import db
from tests.utils import create_problem
from tests.utils import create_user
from tests.utils import login
from tests.utils import poll_submission
from tests.utils import write_testcases


def test_submit_ac_and_wa(client, app):
    with app.app_context():
        create_user('tester1', 'tester1@example.com')
        problem_id = create_problem('Sum Test').id
        write_testcases(app.config['BASE_DIR'], problem_id, [('1 2', '3'), ('10 20', '30')])

    login(client, 'tester1', 'password123')

    code_ac = """
import sys
nums = list(map(int, sys.stdin.read().strip().split()))
if nums:
    print(sum(nums))
""".strip()

    res = client.post(
        f'/api/submit/{problem_id}',
        data=json.dumps({'language': 'python', 'code': code_ac}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']

    result = poll_submission(client, submission_id)
    assert result['status'] == 'AC'

    code_wa = """
print(0)
""".strip()

    res = client.post(
        f'/api/submit/{problem_id}',
        data=json.dumps({'language': 'python', 'code': code_wa}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']

    result = poll_submission(client, submission_id)
    assert result['status'] == 'WA'


def test_submit_tle(client, app):
    with app.app_context():
        create_user('tester_tle', 'tester_tle@example.com')
        problem = create_problem('TLE Test')
        problem.time_limit = 1000  # 1 second limit
        db.session.commit()
        problem_id = problem.id
        write_testcases(app.config['BASE_DIR'], problem_id, [('1 2', '3')])

    login(client, 'tester_tle', 'password123')

    code_tle = """
import time
while True:
    pass
"""

    res = client.post(
        f'/api/submit/{problem_id}',
        data=json.dumps({'language': 'python', 'code': code_tle}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']

    result = poll_submission(client, submission_id, timeout_s=15)
    assert result['status'] == 'TLE'


def test_python_syntax_error_is_ce(client, app):
    with app.app_context():
        create_user('tester_re', 'tester_re@example.com')
        problem_id = create_problem('RE Test').id
        write_testcases(app.config['BASE_DIR'], problem_id, [('1 2', '3')])

    login(client, 'tester_re', 'password123')

    code_re = """
def bad_func()
    print("missing colon")
"""
    res = client.post(
        f'/api/submit/{problem_id}',
        data=json.dumps({'language': 'python', 'code': code_re}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']

    result = poll_submission(client, submission_id)
    assert result['status'] == 'CE'
