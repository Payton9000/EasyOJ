from app.utils.pagination import parse_pagination
from app.utils.time_utils import utc_now
import hashlib, hmac, secrets, threading
from datetime import datetime
from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer, joinedload
from werkzeug.security import check_password_hash, generate_password_hash
from app import db
from app.i18n import translate as t
from app.models.contest import Contest
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.problem import Problem
from app.models.submission import Submission
from app.services.submission_service import enqueue_submission
from app.utils.rate_limit import submission_allowed
from app.utils.security import check_submission_code
from app.utils.validation import MAX_PASSWORD_LENGTH
from app.web import web_bp

_CONTEST_CAPACITY_LOCK = threading.Lock()
def _contest_pw_token(contest):
    secret = str(current_app.config.get('SECRET_KEY') or 'easyoj-contest-pw').encode('utf-8')
    payload = f'{contest.id}:{contest.password or ""}'.encode('utf-8')
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()
def _session_contest_pw_valid(contest):
    stored = session.get(f'contest_pw_{contest.id}')
    if not isinstance(stored, str) or not stored:
        return False
    return hmac.compare_digest(stored, _contest_pw_token(contest))
def _flash_redirect(msg, target, cat='message'):
    flash(msg, cat)
    return redirect(target)
def _resolve_contest_problem(contest, alias):
    wanted = (alias or '').strip().upper()
    if not wanted:
        return None
    exact = ContestProblem.query.filter_by(contest_id=contest.id, alias=wanted).first()
    if exact:
        return exact
    for candidate in ContestProblem.query.filter_by(contest_id=contest.id).all():
        if candidate.display_alias.upper() == wanted:
            return candidate
    return None
def _format_remaining(delta):
    total_seconds = int(delta.total_seconds())
    if total_seconds < 0:
        return ''
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    if days > 0:
        return f'{days}d {hours}h'
    if hours > 0:
        return f'{hours}h {minutes}m'
    if minutes > 0:
        return f'{minutes}m'
    return f'{seconds}s'
def _contest_password_matches(contest, candidate):
    stored = contest.password or ''
    if not stored:
        return True
    if not isinstance(candidate, str) or len(candidate) > MAX_PASSWORD_LENGTH:
        return False
    is_hash = stored.startswith(('scrypt:', 'pbkdf2:', 'argon2:'))
    if is_hash:
        try:
            return check_password_hash(stored, candidate)
        except (TypeError, ValueError):
            return False
    matches = hmac.compare_digest(stored, candidate)
    if matches:
        contest.password = generate_password_hash(candidate)
        db.session.commit()
    return matches
def _submission_client_token():
    token = request.headers.get('Idempotency-Key') or request.form.get('idempotency_key')
    if token is None:
        token = request.args.get('idempotency_key')
    token = token.strip() if token else ''
    return token or None
def _scoped_client_token(token, language, code):
    if not token:
        return None
    digest = hashlib.sha256(f'{language}\x00{code}'.encode()).hexdigest()[:24]
    return f'{token[:96]}:{digest}'
@web_bp.route('/contests')
def contest_list():
    page, _ = parse_pagination(request.args)
    q = request.args.get('q', '', type=str)
    query = Contest.query.filter(Contest.is_public.is_(True))
    if q:
        from app.utils.validation import escape_like
        query = query.filter(Contest.title.ilike(f'%{escape_like(q)}%', escape='\\'))
    query = query.order_by(Contest.start_time.desc())
    paginated = query.paginate(page=page, per_page=20, error_out=False)
    contest_ids = [contest.id for contest in paginated.items]
    participant_counts = {}
    if contest_ids:
        rows = db.session.query(ContestParticipant.contest_id, db.func.count(ContestParticipant.id)).filter(ContestParticipant.contest_id.in_(contest_ids), ContestParticipant.is_disqualified.is_(False)).group_by(ContestParticipant.contest_id).all()
        participant_counts = {contest_id: int(count or 0) for contest_id, count in rows}
    return render_template('contests/list.html', contests=paginated.items, paginated=paginated, q=q, participant_counts=participant_counts)
@web_bp.route('/contest/<int:contest_id>')
def contest_detail(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    admin_view = current_user.is_authenticated and current_user.is_admin
    if not contest.is_public and not admin_view:
        abort(403)
    participant = None
    if current_user.is_authenticated:
        participant = ContestParticipant.query.filter_by(contest_id=contest.id, user_id=current_user.id).first()
    active_participant = participant if (participant and not participant.is_disqualified) else None
    has_password = bool(contest.password)
    password_ok = (not has_password) or bool(active_participant)
    problem_stats, problem_status = ([], {})
    if active_participant:
        problem_status = contest.get_problem_status(current_user.id)
    can_view_problems = admin_view or (contest.status != 'Pending' and (not participant or not participant.is_disqualified) and (not has_password or password_ok))
    contest_problem_list = (
        ContestProblem.query.filter_by(contest_id=contest.id)
        .options(joinedload(ContestProblem.problem).load_only(Problem.id, Problem.title, Problem.difficulty))
        .order_by(ContestProblem.display_order.asc(), ContestProblem.id.asc())
        .all()
        if can_view_problems
        else []
    )
    problem_ids = [cp.problem_id for cp in contest_problem_list]
    problem_aggregate = {}
    stats_sealed = bool(contest.is_sealed and contest.status != 'Ended' and (not admin_view))
    if problem_ids and (not stats_sealed):
        aggregate_rows = (
            db.session.query(
                Submission.problem_id.label('problem_id'),
                db.func.count(db.distinct(Submission.user_id)).label('submitted_count'),
                db.func.count(db.distinct(case((Submission.status == 'AC', Submission.user_id), else_=None))).label('accepted_count'),
            )
            .join(
                ContestParticipant,
                (ContestParticipant.contest_id == contest.id)
                & (ContestParticipant.user_id == Submission.user_id)
                & (ContestParticipant.is_disqualified.is_(False)),
            )
            .filter(
                Submission.contest_id == contest.id,
                Submission.problem_id.in_(problem_ids),
                Submission.submitted_at >= contest.start_time,
                Submission.submitted_at <= contest.end_time,
            )
            .group_by(Submission.problem_id)
            .all()
        )
        problem_aggregate = {row.problem_id: {'submitted_count': int(row.submitted_count or 0), 'accepted_count': int(row.accepted_count or 0)} for row in aggregate_rows}
    for cp in contest_problem_list:
        counts = problem_aggregate.get(cp.problem_id, {})
        user_state = problem_status.get(cp.id, {})
        problem_stats.append({'contest_problem': cp, 'submitted_count': None if stats_sealed else counts.get('submitted_count', 0), 'accepted_count': None if stats_sealed else counts.get('accepted_count', 0), 'user_status': user_state.get('status'), 'user_attempts': user_state.get('attempts', 0)})
    now = utc_now()
    remaining = ''
    if contest.status == 'Running':
        remaining = _format_remaining(contest.end_time - now)
    elif contest.status == 'Pending':
        remaining = _format_remaining(contest.start_time - now)
    registration_closed_reason = ''
    if not contest.is_registration_open:
        if now >= contest.end_time:
            registration_closed_reason = 'ended'
        elif contest.close_registration_at_start and now >= contest.start_time:
            registration_closed_reason = 'closed_at_start'
        elif contest.max_participants > 0 and contest.participant_count >= contest.max_participants:
            registration_closed_reason = 'full'
        else:
            registration_closed_reason = 'closed'
    return render_template('contests/detail.html', contest=contest, participant=participant, has_password=has_password, password_ok=password_ok, admin_view=admin_view, problem_stats=problem_stats, remaining=remaining, registration_closed_reason=registration_closed_reason)
@web_bp.route('/contest/<int:contest_id>/register', methods=['POST'])
@login_required
def contest_register(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    if not contest.is_public:
        abort(403)
    existing = ContestParticipant.query.filter_by(contest_id=contest.id, user_id=current_user.id).first()
    if existing:
        return _flash_redirect(t('flash.already_registered'), url_for('web.contest_detail', contest_id=contest.id), 'error')
    if not contest.is_registration_open:
        now = utc_now()
        is_full = (
            contest.max_participants > 0
            and now < contest.end_time
            and not (contest.close_registration_at_start and now >= contest.start_time)
            and contest.participant_count >= contest.max_participants
        )
        msg = t('flash.contest_full') if is_full else t('flash.registration_closed')
        return _flash_redirect(msg, url_for('web.contest_detail', contest_id=contest.id), 'error')
    if contest.password:
        from app.services.account_service import AccountService
        max_attempts = int(current_app.config.get('CONTEST_PASSWORD_MAX_ATTEMPTS', 10))
        window_seconds = int(current_app.config.get('CONTEST_PASSWORD_WINDOW_SECONDS', 300))
        client_ip = request.remote_addr or 'unknown'
        if not AccountService.allow_ip_action('contest_reg', f'{contest.id}:{current_user.id}', max_attempts, window_seconds) or not AccountService.allow_ip_action('contest_reg_ip', f'{contest.id}:{client_ip}', max_attempts * 2, window_seconds):
            return _flash_redirect(t('flash.login_locked'), url_for('web.contest_detail', contest_id=contest.id), 'error')
        pwd = request.form.get('password', '').strip()
        if not _contest_password_matches(contest, pwd):
            return _flash_redirect(t('flash.invalid_contest_password'), url_for('web.contest_detail', contest_id=contest.id), 'error')
    verified_password_hash = contest.password
    contest_id = contest.id
    user_id = current_user.id
    with _CONTEST_CAPACITY_LOCK:
        db.session.rollback()
        from app.utils.file_utils import begin_sqlite_immediate, session_in_transaction
        try:
            begin_sqlite_immediate(db.session)
            contest = db.session.get(Contest, contest_id)
            if contest is None:
                abort(404)
            if not contest.is_public:
                abort(403)
            now = utc_now()
            if now >= contest.end_time or (contest.close_registration_at_start and now >= contest.start_time):
                return _flash_redirect(t('flash.registration_closed'), url_for('web.contest_detail', contest_id=contest.id), 'error')
            if contest.password != verified_password_hash:
                return _flash_redirect(t('flash.invalid_contest_password'), url_for('web.contest_detail', contest_id=contest.id), 'error')
            if ContestParticipant.query.filter_by(contest_id=contest.id, user_id=user_id).first():
                return _flash_redirect(t('flash.already_registered'), url_for('web.contest_detail', contest_id=contest.id), 'error')
            if contest.max_participants:
                active_count = db.session.query(db.func.count(ContestParticipant.id)).filter(ContestParticipant.contest_id == contest.id, ContestParticipant.is_disqualified.is_(False)).scalar() or 0
                if active_count >= contest.max_participants:
                    return _flash_redirect(t('flash.contest_full'), url_for('web.contest_detail', contest_id=contest.id), 'error')
            participant = ContestParticipant(contest_id=contest.id, user_id=user_id)
            db.session.add(participant)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash(t('flash.already_registered'), 'error')
                return redirect(url_for('web.contest_detail', contest_id=contest.id))
        finally:
            if session_in_transaction(db.session):
                db.session.rollback()
    if contest.password:
        session[f'contest_pw_{contest.id}'] = _contest_pw_token(contest)
    return _flash_redirect(t('flash.registration_success_short'), url_for('web.contest_detail', contest_id=contest.id), 'success')
@web_bp.route('/contest/<int:contest_id>/problem/<alias>')
@login_required
def contest_problem_detail(contest_id, alias):
    contest = db.get_or_404(Contest, contest_id)
    is_admin = bool(getattr(current_user, 'is_admin', False))
    if not contest.is_public and not is_admin:
        abort(403)
    participant = ContestParticipant.query.filter_by(contest_id=contest.id, user_id=current_user.id).first()
    if participant and participant.is_disqualified and not is_admin:
        abort(403)
    if not participant and not is_admin:
        return _flash_redirect(t('flash.register_required'), url_for('web.contest_detail', contest_id=contest.id), 'warning')
    if contest.status == 'Pending' and not is_admin:
        return _flash_redirect(t('flash.contest_not_started'), url_for('web.contest_detail', contest_id=contest.id), 'error')
    cp = _resolve_contest_problem(contest, alias)
    if not cp:
        abort(404)
    problem = db.get_or_404(Problem, cp.problem_id)
    supported_languages = current_app.config['SUPPORTED_LANGUAGES']
    submission_idempotency_key = secrets.token_urlsafe(32)
    can_submit_contest = bool(contest.is_public and participant and not participant.is_disqualified and contest.status == 'Running')
    req_lang = request.args.get('language', '').strip()
    initial_lang = req_lang if req_lang in supported_languages else None
    return render_template('contests/problem_detail.html', contest=contest, contest_problem=cp, problem=problem, supported_languages=supported_languages, language=initial_lang, submission_idempotency_key=submission_idempotency_key, can_submit_contest=can_submit_contest)
@web_bp.route('/contest/<int:contest_id>/submit/<alias>', methods=['POST'])
@login_required
def contest_submit(contest_id, alias):
    contest = db.get_or_404(Contest, contest_id)
    if not contest.is_public:
        abort(403)
    participant = ContestParticipant.query.filter_by(contest_id=contest.id, user_id=current_user.id).first()
    if not participant or participant.is_disqualified:
        abort(403)
    if contest.status != 'Running':
        return _flash_redirect(t('flash.contest_not_running'), url_for('web.contest_detail', contest_id=contest.id), 'error')
    cp = _resolve_contest_problem(contest, alias)
    if not cp:
        abort(404)
    supported_languages = current_app.config['SUPPORTED_LANGUAGES']
    language = request.form.get('language', '')
    code = request.form.get('code', '')
    def _render_submit_error(msg):
        flash(msg, 'error')
        problem = db.get_or_404(Problem, cp.problem_id)
        return render_template('contests/problem_detail.html', contest=contest, contest_problem=cp, problem=problem, supported_languages=supported_languages, submission_idempotency_key=secrets.token_urlsafe(32), code=code, language=language, can_submit_contest=True)
    reason, feature = check_submission_code(language, code, supported_languages)
    if reason:
        return _render_submit_error(t(f'flash.{reason}', feature=feature))
    raw_token = _submission_client_token()
    if raw_token and len(raw_token) > 512:
        return _render_submit_error(t('flash.invalid_request'))
    client_token = _scoped_client_token(raw_token, language, code)
    from app.services.submission_service import create_and_enqueue_submission
    if client_token:
        existing = Submission.query.filter_by(user_id=current_user.id, problem_id=cp.problem_id, contest_id=contest.id, client_token=client_token).first()
        if existing:
            return _flash_redirect(t('flash.duplicate_submission'), url_for('web.submission_detail', submission_id=existing.id), 'warning')
    if not submission_allowed():
        return _render_submit_error(t('flash.too_many_submissions'))
    submission, is_dup, enqueued = create_and_enqueue_submission(current_user.id, cp.problem_id, language, code, contest_id=contest.id, client_token=client_token, ensure_dir_flag=False)
    if is_dup:
        flash(t('flash.duplicate_submission'), 'warning')
    else:
        flash(t('flash.submission_received' if enqueued else 'flash.judge_unavailable'), 'success' if enqueued else 'error')
    return redirect(url_for('web.submission_detail', submission_id=submission.id))
@web_bp.route('/contest/<int:contest_id>/submissions')
@login_required
def contest_submissions(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    admin_view = current_user.is_admin
    if not contest.is_public and not admin_view:
        abort(403)
    if not admin_view:
        participant = ContestParticipant.query.filter_by(contest_id=contest.id, user_id=current_user.id).first()
        if not participant or participant.is_disqualified:
            abort(403)
    page, _ = parse_pagination(request.args)
    query = Submission.query.filter_by(contest_id=contest.id, user_id=current_user.id).options(defer(Submission.code)).order_by(Submission.submitted_at.desc())
    paginated = query.paginate(page=page, per_page=20, error_out=False)
    alias_map = {cp.problem_id: cp.display_alias for cp in contest.problem_list}
    return render_template('contests/submissions.html', contest=contest, submissions=paginated.items, pagination=paginated, alias_map=alias_map)
@web_bp.route('/contest/<int:contest_id>/ranklist')
def contest_ranklist(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    admin_view = current_user.is_authenticated and current_user.is_admin
    if not contest.is_public and not admin_view:
        abort(403)
    participant = None
    if current_user.is_authenticated:
        participant = ContestParticipant.query.filter_by(contest_id=contest.id, user_id=current_user.id).first()
    active_participant = participant if (participant and not participant.is_disqualified) else None
    pw_authorized = (not contest.password) or bool(active_participant)
    ranklist_hidden_reason = ''
    if not admin_view:
        if participant is not None and participant.is_disqualified:
            ranklist_hidden_reason = 'disqualified'
        elif not pw_authorized:
            ranklist_hidden_reason = 'password_required'
        elif contest.status == 'Pending':
            ranklist_hidden_reason = 'pending'
        elif contest.is_sealed and contest.status != 'Ended':
            ranklist_hidden_reason = 'sealed'
    ranklist_hidden = bool(ranklist_hidden_reason)
    if ranklist_hidden:
        contest_problems = []
        ranklist = []
    else:
        contest_problems = (
            ContestProblem.query.filter_by(contest_id=contest.id)
            .options(joinedload(ContestProblem.problem).load_only(Problem.id, Problem.title))
            .order_by(ContestProblem.display_order.asc(), ContestProblem.id.asc())
            .all()
        )
        ranklist = contest.get_ranklist()
    return render_template('contests/ranklist.html', contest=contest, contest_problems=contest_problems, ranklist=ranklist, ranklist_hidden=ranklist_hidden, ranklist_hidden_reason=ranklist_hidden_reason)
