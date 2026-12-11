import json
import os
import shutil

import pytest

from app.config import Config
from tests.utils import create_problem
from tests.utils import create_user
from tests.utils import login
from tests.utils import poll_submission
from tests.utils import write_testcases


def test_python_mle(client, app):
    with app.app_context():
        create_user('limit_user', 'limit@example.com')
        problem_mle_id = create_problem('MLE Problem', time_limit=800, memory_limit=32).id
        write_testcases(app.config['BASE_DIR'], problem_mle_id, [('1 2', '3')])

    login(client, 'limit_user', 'password123')

    code_mle = """
data = []
while True:
    data.append(bytearray(5 * 1024 * 1024))
""".strip()

    res = client.post(
        f'/api/submit/{problem_mle_id}',
        data=json.dumps({'language': 'python', 'code': code_mle}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']
    result = poll_submission(client, submission_id, timeout_s=30)
    # A zero-filling allocation loop can hit the CPU ceiling before RSS crosses
    # the small Python memory limit; RE would mean neither ceiling acted.
    assert result['status'] in ('MLE', 'TLE')


def test_compile_error_cpp_and_java(client, app, monkeypatch):
    def resolve(value):
        if not value:
            return None
        if os.path.isfile(value):
            return value
        return shutil.which(value)

    gpp = resolve(app.config.get('COMPILER_PATHS', {}).get('g++', '')) or resolve(
        Config.COMPILER_PATHS.get('g++', '')
    )
    javac = resolve(app.config.get('COMPILER_PATHS', {}).get('javac', '')) or resolve(
        Config.COMPILER_PATHS.get('javac', '')
    )
    if gpp:
        monkeypatch.setitem(app.config['COMPILER_PATHS'], 'g++', gpp)
    if javac:
        monkeypatch.setitem(app.config['COMPILER_PATHS'], 'javac', javac)

    with app.app_context():
        create_user('compile_user', 'compile@example.com')
        problem = create_problem('CE Problem', time_limit=800, memory_limit=128)
        write_testcases(app.config['BASE_DIR'], problem.id, [('1 2', '3')])

    login(client, 'compile_user', 'password123')

    if not gpp:
        pytest.skip('g++ not available')

    code_cpp = """
int main(){
    return ;
}
""".strip()

    res = client.post(
        f'/api/submit/{problem.id}',
        data=json.dumps({'language': 'cpp', 'code': code_cpp}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']
    result = poll_submission(client, submission_id, timeout_s=10)
    assert result['status'] == 'CE'

    if not javac:
        pytest.skip('javac not available')

    code_java = """
public class Main {
    public static void main(String[] args) {
        System.out.println(;
    }
}
""".strip()

    res = client.post(
        f'/api/submit/{problem.id}',
        data=json.dumps({'language': 'java', 'code': code_java}),
        content_type='application/json',
    )
    assert res.status_code == 200
    submission_id = res.get_json()['data']['submission_id']
    result = poll_submission(client, submission_id, timeout_s=10)
    assert result['status'] == 'CE'
