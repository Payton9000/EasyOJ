from flask import current_app, jsonify, request
from flask_login import current_user
from flask_wtf.csrf import generate_csrf
from werkzeug.exceptions import RequestEntityTooLarge
from app import db
from app.api import api_bp, api_login_required
from app.models.problem import Problem
from app.models.submission import Submission
from app.services.submission_service import enqueue_submission, find_active_contest_problem, problem_in_running_contest
from app.utils.file_utils import ensure_dir, get_submission_dir
from app.utils.pagination import parse_pagination
from app.utils.rate_limit import submission_allowed
from app.utils.security import check_submission_code
from threading import Lock
_PRACTICE_SERVICE_LOCK = Lock()
_SUBMIT_MESSAGES = {'unsupported_language': 'Unsupported language', 'code_empty': 'Code is required', 'code_limit': 'Code exceeds 64KB limit', 'code_feature_blocked': 'Code uses a feature that is not allowed here: {}'}
def _practice_service():
    from app.judge.practice import PracticeRunService
    service = current_app.extensions.get('easyoj_practice_service')
    if service is None:
        with _PRACTICE_SERVICE_LOCK:
            service = current_app.extensions.get('easyoj_practice_service')
            if service is None:
                service = PracticeRunService(current_app._get_current_object())
                current_app.extensions['easyoj_practice_service'] = service
    return service
def _fmt(dt):
    return dt.isoformat() if dt else None
def _api_internal_error(operation, exc):
    try:
        db.session.rollback()
    except Exception:
        pass
    current_app.logger.exception('API operation failed: %s', operation, exc_info=exc)
    return (jsonify({'code': 500, 'message': 'Internal server error'}), 500)
@api_bp.route('/csrf-token')
@api_login_required
def api_csrf_token():
    return jsonify({'code': 0, 'data': {'csrf_token': generate_csrf()}})
@api_bp.route('/problems')
def api_problems():
    try:
        page, per_page = parse_pagination(request.args)
        difficulty = request.args.get('difficulty', '')
        q = request.args.get('q', '')
        query = Problem.query.filter_by(is_public=True)
        if difficulty in ('easy', 'medium', 'hard'):
            query = query.filter_by(difficulty=difficulty)
        if q:
            from app.utils.validation import escape_like
            query = query.filter(Problem.title.ilike(f'%{escape_like(q)}%', escape='\\'))
        pagination = query.order_by(Problem.id.asc()).paginate(page=page, per_page=per_page, error_out=False)
        data = [{'id': p.id, 'title': p.title, 'difficulty': p.difficulty, 'time_limit': p.time_limit, 'memory_limit': p.memory_limit, 'source': p.source} for p in pagination.items]
        return jsonify({'code': 0, 'data': {'problems': data, 'total': pagination.total, 'page': page, 'per_page': per_page, 'pages': pagination.pages}})
    except Exception as exc:
        return _api_internal_error('list problems', exc)
@api_bp.route('/problems/<int:problem_id>')
def api_problem_detail(problem_id):
    try:
        problem = db.session.get(Problem, problem_id)
        if not problem or (not problem.is_public and (not current_user.is_authenticated or not current_user.is_admin)):
            return (jsonify({'code': 404, 'message': 'Problem not found'}), 404)
        return jsonify({'code': 0, 'data': {'id': problem.id, 'title': problem.title, 'description': problem.description, 'input_description': problem.input_description, 'output_description': problem.output_description, 'sample_input': problem.sample_input, 'sample_output': problem.sample_output, 'time_limit': problem.time_limit, 'memory_limit': problem.memory_limit, 'difficulty': problem.difficulty, 'source': problem.source}})
    except Exception as exc:
        return _api_internal_error('read problem', exc)
@api_bp.route('/submit/<int:problem_id>', methods=['POST'])
@api_login_required
def api_submit(problem_id):
    try:
        problem = db.session.get(Problem, problem_id)
        if not problem:
            return (jsonify({'code': 404, 'message': 'Problem not found'}), 404)
        if not problem.is_public and (not current_user.is_admin):
            return (jsonify({'code': 404, 'message': 'Problem not found'}), 404)
        active_contest_problem = find_active_contest_problem(problem_id, current_user.id)
        if active_contest_problem:
            return (jsonify({'code': 409, 'message': 'Submit this problem through its active contest', 'data': {'contest_id': active_contest_problem.contest_id, 'alias': active_contest_problem.alias}}), 409)
        if problem_in_running_contest(problem_id):
            return (jsonify({'code': 409, 'message': 'This problem is locked while a contest using it is running'}), 409)
        data = request.get_json(silent=True)
        if data is None:
            data = {}
        elif not isinstance(data, dict):
            return (jsonify({'code': 400, 'message': 'JSON body must be an object'}), 400)
        language = data.get('language', '')
        code = data.get('code', '')
        if not isinstance(language, str) or not isinstance(code, str):
            return (jsonify({'code': 400, 'message': 'Language and code must be strings'}), 400)
        supported = current_app.config['SUPPORTED_LANGUAGES']
        reason, feature = check_submission_code(language, code, supported)
        if reason:
            message = _SUBMIT_MESSAGES[reason].format(feature or '')
            return (jsonify({'code': 400, 'message': message}), 400)
        raw_token = request.headers.get('Idempotency-Key') or data.get('idempotency_key')
        if raw_token is not None and (not isinstance(raw_token, str) or len(raw_token.strip()) > 512):
            return (jsonify({'code': 400, 'message': 'Invalid Idempotency-Key'}), 400)
        raw_token = raw_token.strip() if isinstance(raw_token, str) and raw_token.strip() else None
        client_token = None
        if raw_token:
            import hashlib
            digest = hashlib.sha256(f'{language}\x00{code}'.encode()).hexdigest()[:24]
            client_token = f'{raw_token[:96]}:{digest}'
            existing = Submission.query.filter_by(user_id=current_user.id, problem_id=problem_id, contest_id=None, client_token=client_token).first()
            if existing:
                from app.services.submission_service import _ensure_duplicate_enqueued
                if not _ensure_duplicate_enqueued(existing):
                    return (jsonify({'code': 503, 'message': 'Judge queue is full or unavailable', 'data': {'submission_id': existing.id, 'duplicate': True}}), 503)
                return jsonify({'code': 0, 'data': {'submission_id': existing.id, 'duplicate': True}})
        if not submission_allowed():
            response = jsonify({'code': 429, 'message': 'Too many submissions. Please wait before trying again.'})
            response.headers['Retry-After'] = str(current_app.config.get('SUBMISSION_RATE_WINDOW_SECONDS', 60))
            return (response, 429)
        from app.services.submission_service import create_and_enqueue_submission
        submission, is_dup, success = create_and_enqueue_submission(current_user.id, problem_id, language, code, client_token=client_token)
        if not success and not is_dup:
            return (jsonify({'code': 503, 'message': 'Judge queue is full or unavailable', 'data': {'submission_id': submission.id}}), 503)
        payload = {'submission_id': submission.id}
        if is_dup:
            payload['duplicate'] = True
        return jsonify({'code': 0, 'data': payload})
    except RequestEntityTooLarge:
        return (jsonify({'code': 413, 'message': 'Request payload is too large'}), 413)
    except Exception as exc:
        return _api_internal_error('submit solution', exc)
def _can_practice_run_problem(problem):
    if not problem:
        return False
    if problem.is_public or current_user.is_admin:
        return True
    from app.models import Contest, ContestParticipant, ContestProblem
    from app.utils.time_utils import utc_now
    now = utc_now()
    row = (
        db.session.query(Contest.id)
        .join(ContestProblem, ContestProblem.contest_id == Contest.id)
        .join(ContestParticipant, ContestParticipant.contest_id == Contest.id)
        .filter(
            ContestProblem.problem_id == problem.id,
            Contest.is_public.is_(True),
            Contest.start_time <= now,
            ContestParticipant.user_id == current_user.id,
            ContestParticipant.is_disqualified.is_(False),
        )
        .first()
    )
    return row is not None
@api_bp.route('/run/<int:problem_id>', methods=['POST'])
@api_login_required
def api_practice_run(problem_id):
    try:
        problem = db.session.get(Problem, problem_id)
        if not _can_practice_run_problem(problem):
            return (jsonify({'code': 404, 'message': 'Problem not found'}), 404)
        from app.services.account_service import AccountService
        run_limit = int(current_app.config.get('PRACTICE_RUN_RATE_LIMIT', 15))
        run_window = int(current_app.config.get('PRACTICE_RUN_RATE_WINDOW_SECONDS', 60))
        if not AccountService.allow_ip_action('practice_run', str(current_user.id), run_limit, run_window):
            response = jsonify({'code': 429, 'message': 'Too many practice runs. Please wait before trying again.'})
            response.headers['Retry-After'] = str(run_window)
            return (response, 429)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return (jsonify({'code': 400, 'message': 'JSON body must be an object'}), 400)
        result = _practice_service().run(problem, data.get('language', ''), data.get('code', ''), data.get('input', ''))
        payload = {'status': result.status, 'output': result.output, 'error': result.error, 'time_used': result.time_used, 'memory_used': result.memory_used}
        if result.status == 'Invalid':
            return (jsonify({'code': 400, 'message': result.error, 'data': payload}), 400)
        if result.status == 'Busy':
            response = jsonify({'code': 429, 'message': result.error, 'data': payload})
            response.headers['Retry-After'] = '2'
            return (response, 429)
        return jsonify({'code': 0, 'data': payload})
    except RequestEntityTooLarge:
        return (jsonify({'code': 413, 'message': 'Request payload is too large'}), 413)
    except Exception as exc:
        return _api_internal_error('run custom input', exc)
@api_bp.route('/submission/<int:submission_id>')
@api_login_required
def api_submission_detail(submission_id):
    try:
        submission = db.session.get(Submission, submission_id)
        if not submission:
            return (jsonify({'code': 404, 'message': 'Submission not found'}), 404)
        if submission.user_id != current_user.id and (not current_user.is_admin):
            return (jsonify({'code': 403, 'message': 'Forbidden'}), 403)
        return jsonify({'code': 0, 'data': {'id': submission.id, 'problem_id': submission.problem_id, 'language': submission.language, 'status': submission.status, 'time_used': submission.time_used, 'memory_used': submission.memory_used, 'test_case_passed': submission.test_case_passed, 'test_case_total': submission.test_case_total, 'error_message': submission.error_message, 'submitted_at': _fmt(submission.submitted_at), 'judged_at': _fmt(submission.judged_at)}})
    except Exception as exc:
        return _api_internal_error('read submission', exc)
@api_bp.route('/submissions')
@api_login_required
def api_submissions():
    try:
        from sqlalchemy.orm import defer
        page, per_page = parse_pagination(request.args)
        problem_id = request.args.get('problem_id', type=int)
        status = request.args.get('status', '')
        user_id_param = request.args.get('user_id', type=int)
        if current_user.is_admin and user_id_param:
            query = Submission.query.options(defer(Submission.code)).filter_by(user_id=user_id_param)
        elif current_user.is_admin and (not user_id_param):
            query = Submission.query.options(defer(Submission.code))
        else:
            query = Submission.query.options(defer(Submission.code)).filter_by(user_id=current_user.id)
        if problem_id:
            query = query.filter_by(problem_id=problem_id)
        if status:
            query = query.filter_by(status=status)
        pagination = query.order_by(Submission.submitted_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
        data = [{'id': submission.id, 'problem_id': submission.problem_id, 'language': submission.language, 'status': submission.status, 'time_used': submission.time_used, 'memory_used': submission.memory_used, 'submitted_at': _fmt(submission.submitted_at)} for submission in pagination.items]
        return jsonify({'code': 0, 'data': {'submissions': data, 'total': pagination.total, 'page': page, 'per_page': per_page, 'pages': pagination.pages}})
    except Exception as exc:
        return _api_internal_error('list submissions', exc)
_RANKING_CACHE = {}
_RANKING_CACHE_LOCK = __import__('threading').Lock()
_RANKING_COMPUTE_LOCKS = {}

@api_bp.route('/ranking')
def api_ranking():
    try:
        import threading, time
        from sqlalchemy import and_, func, or_
        from app.models.contest import Contest
        from app.models.user import User
        from app.utils.time_utils import utc_now
        ttl = 0.0 if current_app.config.get('TESTING') else float(current_app.config.get('RANKING_CACHE_TTL_SECONDS', 5.0) or 0.0)
        cache_key = str(db.engine.url)
        if ttl > 0:
            now_mono = time.monotonic()
            with _RANKING_CACHE_LOCK:
                cached = _RANKING_CACHE.get(cache_key)
                if cached and cached[0] > now_mono:
                    return jsonify({'code': 0, 'data': cached[1]})
                compute_lock = _RANKING_COMPUTE_LOCKS.get(cache_key)
                if compute_lock is None:
                    if len(_RANKING_COMPUTE_LOCKS) > 32:
                        _RANKING_COMPUTE_LOCKS.clear()
                    compute_lock = threading.Lock()
                    _RANKING_COMPUTE_LOCKS[cache_key] = compute_lock
        else:
            compute_lock = None
        if compute_lock is not None:
            compute_lock.acquire()
        try:
            if ttl > 0:
                now_mono = time.monotonic()
                with _RANKING_CACHE_LOCK:
                    cached = _RANKING_CACHE.get(cache_key)
                    if cached and cached[0] > now_mono:
                        return jsonify({'code': 0, 'data': cached[1]})
            from app.models.contest_participant import ContestParticipant
            now = utc_now()
            hidden_contest_ids = db.session.query(Contest.id).filter(
                or_(
                    Contest.is_public.is_(False),
                    Contest.start_time > now,
                    Contest.password.isnot(None),
                    and_(Contest.is_sealed.is_(True), Contest.end_time > now),
                )
            ).subquery()
            stats_subq = (
                db.session.query(
                    Submission.user_id.label('user_id'),
                    func.count(Submission.id).label('submit_count'),
                    func.count(db.case((Submission.status == 'AC', Submission.problem_id), else_=None).distinct()).label('ac_count'),
                )
                .join(Problem, and_(Problem.id == Submission.problem_id, Problem.is_public.is_(True)))
                .outerjoin(
                    ContestParticipant,
                    and_(
                        ContestParticipant.contest_id == Submission.contest_id,
                        ContestParticipant.user_id == Submission.user_id,
                    ),
                )
                .filter(
                    or_(
                        Submission.contest_id.is_(None),
                        and_(
                            ~Submission.contest_id.in_(db.session.query(hidden_contest_ids.c.id)),
                            ContestParticipant.id.isnot(None),
                            ContestParticipant.is_disqualified.is_(False),
                        ),
                    )
                )
                .group_by(Submission.user_id)
                .subquery()
            )
            ac_col = func.coalesce(stats_subq.c.ac_count, 0).label('ac_count')
            submit_col = func.coalesce(stats_subq.c.submit_count, 0).label('submit_count')
            rows = (
                db.session.query(User.id, User.username, submit_col, ac_col)
                .filter(User.is_active.is_(True))
                .outerjoin(stats_subq, User.id == stats_subq.c.user_id)
                .order_by(ac_col.desc(), submit_col.asc(), User.id.asc())
                .limit(50)
                .all()
            )
            ranking = []
            for rank, row in enumerate(rows, 1):
                ranking.append({'rank': rank, 'username': row.username, 'ac_count': int(row.ac_count or 0), 'submit_count': int(row.submit_count or 0)})
            if ttl > 0:
                with _RANKING_CACHE_LOCK:
                    if len(_RANKING_CACHE) > 32:
                        _RANKING_CACHE.clear()
                    _RANKING_CACHE[cache_key] = (time.monotonic() + ttl, ranking)
            return jsonify({'code': 0, 'data': ranking})
        finally:
            if compute_lock is not None:
                compute_lock.release()
    except Exception as exc:
        return _api_internal_error('read ranking', exc)
