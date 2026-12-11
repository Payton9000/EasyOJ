"""Startup reconciliation cost: 2000 queued tasks, query count and wall time."""

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from sqlalchemy import event  # noqa: E402

from app import create_app  # noqa: E402
from app import db  # noqa: E402
from app.models.judge_task import JudgeTask  # noqa: E402
from app.models.problem import Problem  # noqa: E402
from app.models.submission import Submission  # noqa: E402
from app.models.user import User  # noqa: E402


def main():
    tmp = tempfile.mkdtemp()
    database = os.path.join(tmp, 'bench.db').replace(os.sep, '/')
    app = create_app(
        'testing',
        start_judge_engine=False,
        config_overrides={
            'BASE_DIR': tmp,
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + database,
        },
    )
    with app.app_context():
        db.drop_all()
        db.create_all()
        user = User(username='u', email='u@e.st')
        user.set_password('password123')
        db.session.add(user)
        problem = Problem(title='p', description='d')
        db.session.add(problem)
        db.session.commit()

        submissions = [
            Submission(
                user_id=user.id,
                problem_id=problem.id,
                language='python',
                code='print(1)',
                status='Queued',
            )
            for _ in range(2000)
        ]
        db.session.add_all(submissions)
        db.session.flush()
        db.session.add_all(
            [JudgeTask(submission_id=submission.id, status='Queued') for submission in submissions]
        )
        db.session.commit()

        statements = []

        def count_statement(*_args, **_kwargs):
            statements.append(1)

        engine = app.judge_engine
        event.listen(db.engine, 'before_cursor_execute', count_statement)
        started = time.perf_counter()
        engine._reconcile_persisted_tasks()
        elapsed = (time.perf_counter() - started) * 1000
        event.remove(db.engine, 'before_cursor_execute', count_statement)
        print(f'2000 queued: {elapsed:.0f}ms statements={len(statements)}')

        started = time.perf_counter()
        engine._reconcile_persisted_tasks()
        print(f'second run (idempotent): {(time.perf_counter() - started) * 1000:.0f}ms')


if __name__ == '__main__':
    main()
