import os
import shutil
import sys
import tempfile

import pytest

from app import create_app, db
from app.judge.engine import _JudgeExecutionService
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.models.user import User

FIXTURES = {
    'cpp': {
        'AC': '#include <iostream>\nint main(){int a,b;if(std::cin>>a>>b)std::cout<<a+b<<"\\n";return 0;}\n',
        'WA': '#include <iostream>\nint main(){int a,b;if(std::cin>>a>>b)std::cout<<a+b+1<<"\\n";return 0;}\n',
        'TLE': 'int main(){volatile int x=0; while(1){x++;} return x;}\n',
        'RE': 'int main(){return 7;}\n',
        'OLE': '#include <iostream>\n#include <string>\nint main(){std::string s(4096,\'A\');for(int i=0;i<32;i++)std::cout<<s<<std::flush;return 0;}\n',
        'CE': 'int main() { broken_syntax\n',
    },
    'python': {
        'AC': 'a, b = map(int, input().split())\nprint(a + b)\n',
        'WA': 'a, b = map(int, input().split())\nprint(a + b + 1)\n',
        'TLE': 'while True:\n    pass\n',
        'RE': 'raise RuntimeError("boom")\n',
        'OLE': 'import sys\nsys.stdout.write("A" * 131072)\nsys.stdout.flush()\n',
        'CE': 'def broken(:\n    pass\n',
    },
    'java': {
        'AC': 'import java.util.*;\npublic class Main { public static void main(String[] args) { Scanner sc = new Scanner(System.in); System.out.println(sc.nextInt() + sc.nextInt()); } }\n',
        'WA': 'import java.util.*;\npublic class Main { public static void main(String[] args) { Scanner sc = new Scanner(System.in); System.out.println(sc.nextInt() + sc.nextInt() + 1); } }\n',
        'TLE': 'public class Main { public static void main(String[] args) { long x = 0; while (true) { x++; } } }\n',
        'RE': 'public class Main { public static void main(String[] args) { throw new RuntimeException("boom"); } }\n',
        'OLE': 'public class Main { public static void main(String[] args) { StringBuilder sb = new StringBuilder(); for (int i = 0; i < 131072; i++) sb.append(\'A\'); System.out.print(sb.toString()); System.out.flush(); } }\n',
        'CE': 'public class Main { public static void main(String[] args) { broken_syntax } }\n',
    },
}


@pytest.mark.parametrize('lang', ['cpp', 'python', 'java'])
@pytest.mark.parametrize('expected', ['AC', 'WA', 'TLE', 'RE', 'OLE', 'CE'])
def test_verdict_parity_smoke(lang, expected, tmp_path):
    if lang == 'cpp' and shutil.which('g++') is None:
        pytest.skip('g++ not installed')
    if lang == 'java' and (shutil.which('javac') is None or shutil.which('java') is None):
        pytest.skip('jdk not installed')

    tc_dir = tmp_path / 'tc'
    tmp_dir = tmp_path / 'tmp'
    tc_dir.mkdir()
    tmp_dir.mkdir()

    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "parity.db"}',
            'TESTCASE_DIR': str(tc_dir),
            'JUDGE_TEMP_DIR': str(tmp_dir),
            'MAX_OUTPUT_SIZE': 4096,
            'SANDBOX_ENABLED': True,
        },
    )
    with app.app_context():
        u = User(username='parity', email='parity@example.com')
        u.set_password('pw')
        db.session.add(u)
        db.session.flush()
        p = Problem(title='A+B', description='d', time_limit=500, memory_limit=128)
        db.session.add(p)
        db.session.flush()
        pdir = tc_dir / str(p.id)
        pdir.mkdir()
        (pdir / '1.in').write_text('2 3\n', encoding='utf-8')
        (pdir / '1.out').write_text('5\n', encoding='utf-8')

        s = Submission(user_id=u.id, problem_id=p.id, code=FIXTURES[lang][expected], language=lang, status='Pending')
        db.session.add(s)
        db.session.flush()
        t = JudgeTask(submission_id=s.id, status='Running', worker_id='w1', retry_count=0)
        db.session.add(t)
        db.session.commit()

        svc = _JudgeExecutionService(app, 0, None)
        res = svc.execute_judge(s, t)
        assert res['status'] == expected, f'{sys.platform}/{lang}: expected {expected}, got {res}'
        db.session.remove()
        db.engine.dispose()
