"""End-to-end judge latency: compile + every testcase of problem 1, in a temp DB."""

import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from app import create_app  # noqa: E402
from app import db  # noqa: E402
from app.judge.engine import _JudgeExecutionService  # noqa: E402
from app.models.judge_task import JudgeTask  # noqa: E402
from app.models.problem import Problem  # noqa: E402
from app.models.submission import Submission  # noqa: E402
from app.models.user import User  # noqa: E402

CODE = (
    '#include <cstdio>\n'
    'int main(){int a,b;if(scanf("%d %d",&a,&b)!=2)return 0;'
    'printf("%d",a+b);putchar(10);}\n'
)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    scratch = os.path.abspath(os.path.join(here, '..', '..', 'data', 'temp'))
    os.makedirs(scratch, exist_ok=True)
    db_path = os.path.join(scratch, 'bench_judge.db')
    for suffix in ('', '-wal', '-shm'):
        try:
            os.remove(db_path + suffix)
        except OSError:
            pass

    app = create_app(
        'development',
        start_judge_engine=False,
        config_overrides={
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + db_path.replace(os.sep, '/'),
            'JUDGE_LOG_DIR': os.path.join(scratch, 'bench_logs'),
            'BACKUP_ENABLED': False,
            'SANDBOX_ENABLED': True,
        },
    )
    cfg = app.config
    with app.app_context():
        user = User(username='bench', email='b@e.st', role='user')
        user.set_password('password123')
        db.session.add(user)
        db.session.add(Problem(id=1, title='A+B', description='add', time_limit=2000))
        db.session.commit()

        service = _JudgeExecutionService(app, 0, cfg['JUDGE_LOG_DIR'])
        timings = []
        for attempt in range(3):
            submission = Submission(
                user_id=user.id,
                problem_id=1,
                language='cpp',
                code=CODE,
                status='Judging',
            )
            db.session.add(submission)
            db.session.commit()
            task = JudgeTask(submission_id=submission.id, status='Running', worker_id='bench')
            db.session.add(task)
            db.session.commit()

            started = time.perf_counter()
            result = service.execute_judge(submission, task)
            elapsed = (time.perf_counter() - started) * 1000
            timings.append(elapsed)
            print(
                f'attempt {attempt}: {elapsed:.0f}ms status={result["status"]} '
                f'passed={result.get("passed")}/{result.get("total")}'
            )
            db.session.delete(task)
            db.session.delete(submission)
            db.session.commit()
        print('median ms', round(sorted(timings)[1], 1))


if __name__ == '__main__':
    main()
