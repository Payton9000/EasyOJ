from app.utils.time_utils import utc_now
from datetime import datetime
from datetime import timedelta

from app import db
from app.i18n import translate as t
from app.models.contest import Contest
from app.models.problem import Problem
from app.models.submission import Submission
from tests.utils import create_problem
from tests.utils import create_user
from tests.utils import login_admin
from tests.utils import make_contest
from tests.utils import make_submission


def test_problem_with_submission_cannot_be_deleted(client, app):
    with app.app_context():
        admin = create_user(
            'delete_problem_admin', 'delete-problem-admin@example.com', role='admin'
        )
        student = create_user('delete_problem_student', 'delete-problem-student@example.com')
        problem = create_problem('Problem With History')
        submission = make_submission(student.id, problem.id, code='print(3)', status='AC')
        db.session.add(submission)
        db.session.commit()
        admin_username = admin.username
        problem_id = problem.id
        submission_id = submission.id

    login_admin(client, admin_username, follow_redirects=False, expected_status=302)
    response = client.post(
        f'/admin/problem/{problem_id}/delete',
        data={'confirmation': 'Problem With History'},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert t('admin.problem_has_submissions', locale='en') in response.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Problem, problem_id) is not None
        assert db.session.get(Submission, submission_id) is not None


def test_contest_with_submission_cannot_be_deleted(client, app):
    with app.app_context():
        admin = create_user(
            'delete_contest_admin', 'delete-contest-admin@example.com', role='admin'
        )
        student = create_user('delete_contest_student', 'delete-contest-student@example.com')
        problem = create_problem('Contest History Problem')
        now = utc_now()
        contest = make_contest(
            'Contest With History',
            admin.id,
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
        )
        db.session.add(contest)
        db.session.flush()
        submission = Submission(
            user_id=student.id,
            problem_id=problem.id,
            contest_id=contest.id,
            language='python',
            code='print(3)',
            status='AC',
        )
        db.session.add(submission)
        db.session.commit()
        admin_username = admin.username
        contest_id = contest.id
        submission_id = submission.id

    login_admin(client, admin_username, follow_redirects=False, expected_status=302)
    response = client.post(
        f'/admin/contest/{contest_id}/delete',
        data={'confirmation': 'Contest With History'},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert t('admin.contest_has_submissions', locale='en') in response.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Contest, contest_id) is not None
        assert db.session.get(Submission, submission_id) is not None


def test_unused_problem_can_still_be_deleted(client, app):
    with app.app_context():
        admin = create_user('delete_unused_admin', 'delete-unused-admin@example.com', role='admin')
        problem = create_problem('Unused Deletion Problem')
        admin_username = admin.username
        problem_id = problem.id

    login_admin(client, admin_username, follow_redirects=False, expected_status=302)
    response = client.post(
        f'/admin/problem/{problem_id}/delete',
        data={'confirmation': 'Unused Deletion Problem'},
    )

    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(Problem, problem_id) is None
