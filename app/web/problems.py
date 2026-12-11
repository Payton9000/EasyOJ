from app.utils.pagination import parse_pagination
import hashlib, json, os, re
from difflib import SequenceMatcher
from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.orm import defer, joinedload, load_only
from app import db
from app.i18n import translate as t
from app.models.contest import Contest, ContestProblem
from app.models.judge_task import JudgeTask
from app.models.problem import Problem
from app.models.submission import Submission
from app.services.submission_service import enqueue_submission, find_active_contest_problem, problem_in_running_contest, submission_is_in_active_contest
from app.utils.file_utils import ensure_dir, get_submission_dir
from app.utils.rate_limit import submission_allowed
from app.utils.security import check_submission_code
from app.web import web_bp
def _flash_redirect(msg, target, cat='message'):
    flash(msg, cat)
    return redirect(target)
def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
def _load_submission_judge_log(submission_id):
    log_dir = current_app.config.get('JUDGE_LOG_DIR')
    real_log_dir = os.path.realpath(log_dir) if log_dir else None
    task = JudgeTask.query.filter_by(submission_id=submission_id).first()
    log_path = None
    if task and task.debug_log_path and os.path.isfile(task.debug_log_path):
        log_path = task.debug_log_path
    elif log_dir:
        fallback = os.path.join(log_dir, f'submission_{submission_id}.json')
        if os.path.isfile(fallback):
            log_path = fallback
    if not log_path:
        return None
    from app.utils.file_utils import _is_reparse_or_symlink
    try:
        if _is_reparse_or_symlink(log_path):
            return None
        if real_log_dir:
            real_log_path = os.path.realpath(log_path)
            if os.path.commonpath([real_log_dir, real_log_path]) != real_log_dir:
                return None
        with open(log_path, encoding='utf-8') as handle:
            payload = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
_CANONICAL_CASE_STATUS = {
    'OK': 'AC',
    'AC': 'AC',
    'WA': 'WA',
    'TLE': 'TLE',
    'MLE': 'MLE',
    'RE': 'RE',
    'CE': 'CE',
    'OLE': 'OLE',
    'SYSTEMERROR': 'SystemError',
    'FAILED': 'Failed',
    'PENDING': 'Pending',
    'QUEUED': 'Queued',
    'JUDGING': 'Judging',
}
def _normalize_case_logs(case_logs):
    normalized, max_time, max_memory = ([], 0, 0)
    for idx, item in enumerate(case_logs or [], start=1):
        if not isinstance(item, dict):
            continue
        time_ms = max(0, _safe_int(item.get('time_ms'), 0))
        memory_kb = max(0, _safe_int(item.get('memory_kb'), 0))
        max_time = max(max_time, time_ms)
        max_memory = max(max_memory, memory_kb)
        raw_status = str(item.get('status') or 'UNKNOWN').strip().upper()
        canonical_status = _CANONICAL_CASE_STATUS.get(raw_status, 'Failed')
        normalized.append({'case': _safe_int(item.get('case'), idx), 'raw_status': raw_status, 'status': canonical_status, 'time_ms': time_ms, 'memory_kb': memory_kb, 'memory_mb': round(memory_kb / 1024, 2) if memory_kb else 0, 'error': (item.get('error') or '').strip(), 'output_sample': item.get('output_sample') or '', 'expected_sample': item.get('expected_sample') or ''})
    for item in normalized:
        item['time_pct'] = int(item['time_ms'] / max_time * 100) if max_time else 0
        item['memory_pct'] = int(item['memory_kb'] / max_memory * 100) if max_memory else 0
    return normalized
def _parse_compile_errors(error_message):
    if not error_message:
        return []
    patterns = [re.compile('^(?P<file>[^:\\s][^:]*):(?P<line>\\d+):(?P<column>\\d+):\\s*(?P<level>fatal error|error|warning|note):\\s*(?P<message>.+)$', re.IGNORECASE), re.compile('^(?P<file>[^:\\s][^:]*):(?P<line>\\d+):\\s*(?P<level>error|warning):\\s*(?P<message>.+)$', re.IGNORECASE)]
    entries = []
    for raw_line in error_message.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = None
        for pattern in patterns:
            matched = pattern.match(line)
            if matched:
                match = matched
                break
        if match:
            groups = match.groupdict()
            entries.append({'file': groups.get('file') or '', 'line': _safe_int(groups.get('line'), 0), 'column': _safe_int(groups.get('column'), 0), 'level': (groups.get('level') or 'error').lower(), 'message': (groups.get('message') or '').strip(), 'raw': line})
    return entries[:100]
def _build_diff_rows(expected_sample, output_sample, max_rows=40):
    expected_lines = (expected_sample or '').splitlines()
    output_lines = (output_sample or '').splitlines()
    matcher = SequenceMatcher(None, expected_lines, output_lines)
    rows = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if len(rows) >= max_rows:
            break
        if tag == 'equal':
            if i2 - i1 > 1:
                rows.append({'kind': 'same', 'expected': '...', 'actual': '...'})
            elif i2 > i1:
                rows.append({'kind': 'same', 'expected': expected_lines[i1], 'actual': output_lines[j1]})
            continue
        width = max(i2 - i1, j2 - j1)
        for offset in range(width):
            if len(rows) >= max_rows:
                break
            expected_line = expected_lines[i1 + offset] if i1 + offset < i2 else ''
            output_line = output_lines[j1 + offset] if j1 + offset < j2 else ''
            rows.append({'kind': tag, 'expected': expected_line, 'actual': output_line})
    if not rows:
        rows.append({'kind': 'same', 'expected': '(empty)', 'actual': '(empty)'})
    elif len(rows) >= max_rows:
        rows.append({'kind': 'truncated', 'expected': '...', 'actual': '...'})
    return rows
@web_bp.route('/')
def index():
    return redirect(url_for('web.problem_list'))
@web_bp.route('/problems')
def problem_list():
    page, _ = parse_pagination(request.args)
    difficulty = request.args.get('difficulty', '')
    q = request.args.get('q', '')
    query = Problem.query.filter_by(is_public=True)
    if difficulty in ('easy', 'medium', 'hard'):
        query = query.filter_by(difficulty=difficulty)
    if q:
        from app.utils.validation import escape_like
        query = query.filter(Problem.title.ilike(f'%{escape_like(q)}%', escape='\\'))
    pagination = query.order_by(Problem.id.asc()).paginate(page=page, per_page=20, error_out=False)
    return render_template('problems/list.html', problems=pagination.items, pagination=pagination, difficulty=difficulty, q=q)
@web_bp.route('/problem/<int:problem_id>')
def problem_detail(problem_id):
    import secrets
    problem = db.get_or_404(Problem, problem_id)
    if not problem.is_public and (not current_user.is_authenticated or not current_user.is_admin):
        abort(404)
    active_contest_problem = find_active_contest_problem(problem_id, current_user.id) if (problem.is_public and current_user.is_authenticated) else None
    locked_by_contest = bool(problem.is_public and (active_contest_problem is not None or problem_in_running_contest(problem_id)))
    return render_template(
        'problems/detail.html',
        problem=problem,
        submission_idempotency_key=secrets.token_urlsafe(32),
        active_contest_problem=active_contest_problem,
        locked_by_contest=locked_by_contest,
    )
@web_bp.route('/problem/<int:problem_id>/submit', methods=['GET', 'POST'])
@login_required
def problem_submit(problem_id):
    import secrets
    problem = db.get_or_404(Problem, problem_id)
    if not problem.is_public and (not current_user.is_admin):
        abort(404)
    if problem.is_public:
        active_contest_problem = find_active_contest_problem(problem_id, current_user.id)
        if active_contest_problem:
            return _flash_redirect(t('flash.active_contest_problem'), url_for('web.contest_problem_detail', contest_id=active_contest_problem.contest_id, alias=active_contest_problem.alias), 'warning')
        if problem_in_running_contest(problem_id):
            return _flash_redirect(t('flash.problem_locked_by_contest'), url_for('web.problem_detail', problem_id=problem_id), 'warning')
    supported_languages = current_app.config['SUPPORTED_LANGUAGES']
    if request.method == 'POST':
        language = request.form.get('language', '')
        code = request.form.get('code', '')
        reason, feature = check_submission_code(language, code, supported_languages)
        if reason:
            flash(t(f'flash.{reason}', feature=feature), 'error')
            return render_template('problems/submit.html', problem=problem, supported_languages=supported_languages, code=code, language=language, submission_idempotency_key=secrets.token_urlsafe(32))
        raw_token = request.headers.get('Idempotency-Key') or request.form.get('idempotency_key')
        raw_token = raw_token.strip() if isinstance(raw_token, str) and raw_token.strip() else None
        if raw_token and len(raw_token) > 512:
            flash(t('flash.invalid_request'), 'error')
            return render_template('problems/submit.html', problem=problem, supported_languages=supported_languages, code=code, language=language, submission_idempotency_key=secrets.token_urlsafe(32))
        client_token = None
        if raw_token:
            digest = hashlib.sha256(f'{language}\x00{code}'.encode()).hexdigest()[:24]
            client_token = f'{raw_token[:96]}:{digest}'
            existing = Submission.query.filter_by(user_id=current_user.id, problem_id=problem_id, contest_id=None, client_token=client_token).first()
            if existing:
                return _flash_redirect(t('flash.duplicate_submission'), url_for('web.submission_detail', submission_id=existing.id), 'warning')
        if not submission_allowed():
            flash(t('flash.too_many_submissions'), 'error')
            return render_template('problems/submit.html', problem=problem, supported_languages=supported_languages, code=code, language=language, submission_idempotency_key=secrets.token_urlsafe(32))
        from app.services.submission_service import create_and_enqueue_submission
        submission, is_dup, enqueued = create_and_enqueue_submission(current_user.id, problem_id, language, code, client_token=client_token)
        if is_dup:
            return _flash_redirect(t('flash.duplicate_submission'), url_for('web.submission_detail', submission_id=submission.id), 'warning')
        return _flash_redirect(t('flash.submission_received' if enqueued else 'flash.judge_unavailable'), url_for('web.submission_detail', submission_id=submission.id), 'success' if enqueued else 'error')
    req_lang = request.args.get('language', '').strip()
    initial_lang = req_lang if req_lang in supported_languages else None
    return render_template('problems/submit.html', problem=problem, supported_languages=supported_languages, language=initial_lang, submission_idempotency_key=secrets.token_urlsafe(32))
@web_bp.route('/submission/<int:submission_id>')
@login_required
def submission_detail(submission_id):
    submission = db.get_or_404(Submission, submission_id)
    if submission.user_id != current_user.id and (not current_user.is_admin):
        abort(403)
    judge_log = _load_submission_judge_log(submission.id)
    case_details = _normalize_case_logs((judge_log or {}).get('cases', []))
    failed_case = next((item for item in case_details if item.get('raw_status') not in ('OK', 'AC')), None)
    problem = db.session.get(Problem, submission.problem_id)
    contest = db.session.get(Contest, submission.contest_id) if submission.contest_id else None
    contest_problem = (
        ContestProblem.query.filter_by(contest_id=contest.id, problem_id=submission.problem_id).first()
        if contest is not None
        else None
    )
    contest_is_running = submission_is_in_active_contest(submission)
    hide_expected = (not current_user.is_admin) and (
        contest_is_running
        or (problem is not None and not problem.is_public)
        or (contest is not None and not contest.is_public)
    )
    diff_rows = []
    if hide_expected:
        for item in case_details:
            item['expected_sample'] = ''
    elif failed_case:
        expected = failed_case.get('expected_sample', '')
        output = failed_case.get('output_sample', '')
        if expected or output:
            diff_rows = _build_diff_rows(expected, output)
        failed_case['expected_sample'] = expected
    compile_error_entries = []
    if submission.status == 'CE':
        compile_error_entries = _parse_compile_errors(submission.error_message)
    return render_template('submissions/detail.html', submission=submission, problem=problem, contest=contest, contest_problem=contest_problem, case_details=case_details, failed_case=failed_case, diff_rows=diff_rows, compile_error_entries=compile_error_entries)
@web_bp.route('/submissions')
@login_required
def submission_list():
    page, _ = parse_pagination(request.args)
    query = Submission.query.filter_by(user_id=current_user.id).options(defer(Submission.code), joinedload(Submission.problem).load_only(Problem.id, Problem.title, Problem.is_public)).order_by(Submission.submitted_at.desc())
    pagination = query.paginate(page=page, per_page=20, error_out=False)
    return render_template('submissions/list.html', submissions=pagination.items, pagination=pagination)
