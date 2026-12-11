from app.utils.pagination import parse_pagination
from contextlib import suppress
import glob, os, re, shutil, stat, tempfile
from datetime import datetime
from threading import Lock
from flask import Blueprint, abort, current_app, flash as flask_flash, has_app_context, redirect, render_template, request, url_for
from werkzeug.exceptions import HTTPException
from flask_login import current_user
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer, joinedload
from app import db
from app.i18n import translate as t
from app.models import Contest, ContestParticipant, ContestProblem, JudgeTask, Problem, Submission, User
from app.services.account_service import AccountService
from app.utils.decorators import admin_required
from app.utils.file_utils import TESTCASE_MUTATION_LOCK as _TESTCASE_UPLOAD_LOCK, TestcaseUploadError, _is_reparse_or_symlink, available_disk_bytes, begin_sqlite_immediate, ensure_dir, testcase_limits, validate_testcase_directory, validate_testcase_storage, validate_testcase_upload, validate_upload_filename
from app.utils.http import safe_referrer as _safe_referrer
from app.utils.time_utils import format_local_datetime_input, parse_local_datetime_to_utc, utc_from_timestamp, utc_now
def _flash_redirect(msg, target, cat='message'):
    flash(msg, cat)
    return redirect(target)
admin_bp = Blueprint('admin', __name__, url_prefix='/admin')
def flash(message, category=None):
    return flask_flash(message, category)
def _problem_has_active_judge_tasks(problem_id):
    from app.models.judge_task import JudgeTask
    from app.models.submission import Submission
    if db.session.query(JudgeTask.id).join(Submission, Submission.id == JudgeTask.submission_id).filter(Submission.problem_id == problem_id, JudgeTask.status.in_(['Queued', 'Dispatched', 'Running'])).first() is not None:
        return True
    return db.session.query(Submission.id).filter(Submission.problem_id == problem_id, Submission.status.in_(['Pending', 'Queued', 'Judging'])).first() is not None
def _save_upload_stream(upload, target_path, max_bytes, chunk_bytes):
    total = 0
    try:
        with open(target_path, 'wb') as target:
            while True:
                chunk = upload.stream.read(chunk_bytes)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise TestcaseUploadError('uploaded testcase file exceeds limit')
                target.write(chunk)
    except TestcaseUploadError:
        raise
    except (OSError, AttributeError) as exc:
        raise TestcaseUploadError('cannot store uploaded testcase file') from exc
    return total
def _parse_local_datetime_to_utc(value):
    local_timezone = current_app.config.get('LOCAL_TIMEZONE') if has_app_context() else None
    return parse_local_datetime_to_utc(value, local_timezone=local_timezone)
def _local_datetime_input_value(value):
    local_timezone = current_app.config.get('LOCAL_TIMEZONE') if has_app_context() else None
    return format_local_datetime_input(value, local_timezone=local_timezone)
def _group_counts(group_col, count_col, ids, *extra_filters):
    if not ids:
        return {}
    rows = db.session.query(group_col, db.func.count(count_col)).filter(group_col.in_(ids), *extra_filters).group_by(group_col).all()
    return {k: int(v or 0) for k, v in rows}
def _apply_fields(obj, values, fields):
    for field in fields:
        setattr(obj, field, values[field])
def _delete_guarded(obj, list_endpoint, has_subs, blocked_msg, cleanup_fn, success_msg):
    if request.form.get('confirmation', '').strip() != obj.title:
        return _flash_redirect(t('admin.delete_confirmation_failed'), url_for(list_endpoint), 'error')
    if has_subs:
        return _flash_redirect(blocked_msg, url_for(list_endpoint), 'error')
    cleanup_fn()
    db.session.delete(obj)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash(blocked_msg, 'error')
        return redirect(url_for(list_endpoint))
    return _flash_redirect(success_msg, url_for(list_endpoint), 'success')
@admin_bp.route('/', methods=['GET'])
@admin_required
def dashboard_index():
    return redirect(url_for('admin.dashboard'))
@admin_bp.route('/dashboard', methods=['GET'])
@admin_required
def dashboard():
    user_count = User.query.count()
    problem_count = Problem.query.count()
    submission_count = Submission.query.count()
    ac_count = Submission.query.filter_by(status='AC').count()
    contest_count = Contest.query.count()
    today_start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_submission_count = Submission.query.filter(Submission.submitted_at >= today_start).count()
    active_judge_count = JudgeTask.query.filter(JudgeTask.status.in_(['Queued', 'Running', 'Dispatched'])).count()
    recent_submissions = Submission.query.options(joinedload(Submission.author), joinedload(Submission.problem), defer(Submission.code)).order_by(Submission.submitted_at.desc()).limit(20).all()
    return render_template('admin/dashboard.html', user_count=user_count, problem_count=problem_count, submission_count=submission_count, ac_count=ac_count, contest_count=contest_count, today_submission_count=today_submission_count, active_judge_count=active_judge_count, recent_submissions=recent_submissions)
@admin_bp.route('/problems', methods=['GET'])
@admin_required
def problems_list():
    page, _ = parse_pagination(request.args)
    q = request.args.get('q', '', type=str)
    difficulty = request.args.get('difficulty', '', type=str)
    query = Problem.query
    if q:
        from app.utils.validation import escape_like
        query = query.filter(Problem.title.ilike(f'%{escape_like(q)}%', escape='\\'))
    if difficulty:
        query = query.filter(Problem.difficulty == difficulty)
    sort_dir = request.args.get('sort', 'desc', type=str).lower()
    if sort_dir not in ('asc', 'desc'):
        sort_dir = 'desc'
    order_col = Problem.id.asc() if sort_dir == 'asc' else Problem.id.desc()
    paginated = query.order_by(order_col).paginate(page=page, per_page=20, error_out=False)
    return render_template('admin/problems.html', problems=paginated.items, paginated=paginated, q=q, difficulty=difficulty, sort=sort_dir)
TIME_LIMIT_RANGE_MS = (100, 30000)
MEMORY_LIMIT_RANGE_MB = (16, 1024)
DIFFICULTIES = ('easy', 'medium', 'hard')
SUBMISSION_STATUS_CODES = ('Pending', 'Queued', 'Judging', 'AC', 'WA', 'TLE', 'MLE', 'OLE', 'RE', 'CE', 'Failed', 'SystemError')
def _parse_problem_form(form):
    values = {'title': form.get('title', '').strip(), 'description': form.get('description', '').strip(), 'input_description': form.get('input_description', '').strip(), 'output_description': form.get('output_description', '').strip(), 'sample_input': form.get('sample_input', '').strip(), 'sample_output': form.get('sample_output', '').strip(), 'source': form.get('source', '').strip(), 'difficulty': form.get('difficulty', 'medium').strip().lower(), 'is_public': 'is_public' in form, 'time_limit': form.get('time_limit', '').strip(), 'memory_limit': form.get('memory_limit', '').strip()}
    errors = []
    if not values['title'] or not values['description']:
        errors.append(t('admin.title_required'))
    if values['difficulty'] not in DIFFICULTIES:
        values['difficulty'] = 'medium'
    low_t, high_t = (TIME_LIMIT_RANGE_MS[0], int(current_app.config.get('MAX_TIME_LIMIT_MS', TIME_LIMIT_RANGE_MS[1])))
    low_m, high_m = (MEMORY_LIMIT_RANGE_MB[0], int(current_app.config.get('MAX_MEMORY_LIMIT_MB', MEMORY_LIMIT_RANGE_MB[1])))
    try:
        time_limit = int(values['time_limit'] or 1000)
        memory_limit = int(values['memory_limit'] or 256)
    except ValueError:
        errors.append(t('admin.limits_integer'))
        return (values, errors)
    if not low_t <= time_limit <= high_t:
        errors.append(t('admin.time_limit_range', low=low_t, high=high_t))
    if not low_m <= memory_limit <= high_m:
        errors.append(t('admin.memory_limit_range', low=low_m, high=high_m))
    values['time_limit'] = time_limit
    values['memory_limit'] = memory_limit
    return (values, errors)
_PROBLEM_FIELDS = ('title', 'description', 'input_description', 'output_description', 'sample_input', 'sample_output', 'time_limit', 'memory_limit', 'difficulty', 'source', 'is_public')
@admin_bp.route('/problem/create', methods=['GET', 'POST'])
@admin_required
def create_problem():
    if request.method == 'GET':
        return render_template('admin/problem_form.html', problem=None, form=None)
    values, errors = _parse_problem_form(request.form)
    if errors:
        for msg in errors:
            flask_flash(msg, 'error')
        return render_template('admin/problem_form.html', problem=None, form=values)
    problem = Problem(created_by=current_user.id, **{k: values[k] for k in _PROBLEM_FIELDS})
    db.session.add(problem)
    db.session.commit()
    ensure_dir(os.path.join(current_app.config['BASE_DIR'], 'data', 'problems', str(problem.id), 'testcases'))
    return _flash_redirect(t('admin.create_success'), url_for('admin.edit_problem', problem_id=problem.id), 'success')
@admin_bp.route('/problem/<int:problem_id>/edit', methods=['GET', 'POST'])
@admin_required
def edit_problem(problem_id):
    problem = db.get_or_404(Problem, problem_id)
    if request.method == 'GET':
        return render_template('admin/problem_form.html', problem=problem, form=None)
    values, errors = _parse_problem_form(request.form)
    if errors:
        for msg in errors:
            flask_flash(msg, 'error')
        return render_template('admin/problem_form.html', problem=problem, form=values)
    _apply_fields(problem, values, _PROBLEM_FIELDS)
    db.session.commit()
    return _flash_redirect(t('admin.update_success'), url_for('admin.problems_list'), 'success')
@admin_bp.route('/problem/<int:problem_id>/delete', methods=['POST'])
@admin_required
def delete_problem(problem_id):
    with _TESTCASE_UPLOAD_LOCK:
        db.session.rollback()
        begin_sqlite_immediate(db.session)
        problem = db.get_or_404(Problem, problem_id)
        pid = problem.id
        if _problem_has_active_judge_tasks(pid):
            return _flash_redirect(t('admin.problem_judging_locked'), url_for('admin.problems_list'), 'error')
        resp = _delete_guarded(problem, 'admin.problems_list', bool(Submission.query.filter_by(problem_id=pid).first()), t('admin.problem_has_submissions'), lambda: ContestProblem.query.filter_by(problem_id=pid).delete(), t('admin.delete_success'))
        if not db.session.get(Problem, pid):
            problems_root = os.path.realpath(os.path.join(current_app.config['BASE_DIR'], 'data', 'problems'))
            problem_dir = os.path.join(current_app.config['BASE_DIR'], 'data', 'problems', str(pid))
            try:
                st = os.lstat(problem_dir)
                is_link = stat.S_ISLNK(st.st_mode) or bool(getattr(st, 'st_file_attributes', 0) & 1024)
            except OSError:
                is_link = True
            if not is_link:
                real_problem_dir = os.path.realpath(problem_dir)
                try:
                    if os.path.commonpath([problems_root, real_problem_dir]) == problems_root and real_problem_dir != problems_root:
                        shutil.rmtree(problem_dir)
                except Exception as e:
                    current_app.logger.error('Failed to remove problem directory: %s', e)
        return resp
@admin_bp.route('/problem/<int:problem_id>/toggle_public', methods=['POST'])
@admin_required
def toggle_problem_public(problem_id):
    problem = db.get_or_404(Problem, problem_id)
    problem.is_public = not problem.is_public
    db.session.commit()
    msg = t('admin.problem_shown') if problem.is_public else t('admin.problem_hidden')
    return _flash_redirect(msg, _safe_referrer(url_for('admin.problems_list')), 'success')
@admin_bp.route('/problem/<int:problem_id>/upload_testcase', methods=['POST'])
@admin_required
def upload_testcase(problem_id):
    db.get_or_404(Problem, problem_id)
    input_file = request.files.get('input_file')
    output_file = request.files.get('output_file')
    if not input_file or not output_file:
        return _flash_redirect(t('admin.upload_both_files'), url_for('admin.problem_testcases', problem_id=problem_id), 'error')
    if not (input_file.filename or '').lower().endswith('.in'):
        return _flash_redirect(t('admin.input_ext_required'), url_for('admin.problem_testcases', problem_id=problem_id), 'error')
    if not (output_file.filename or '').lower().endswith('.out'):
        return _flash_redirect(t('admin.output_ext_required'), url_for('admin.problem_testcases', problem_id=problem_id), 'error')
    testcase_dir = os.path.join(current_app.config['BASE_DIR'], 'data', 'problems', str(problem_id), 'testcases')
    try:
        validate_upload_filename(input_file.filename, '.in')
        validate_upload_filename(output_file.filename, '.out')
    except TestcaseUploadError:
        flash(t('admin.testcase_upload_rejected'), 'error')
        return redirect(url_for('admin.problem_testcases', problem_id=problem_id))
    temporary_paths, published_paths = ([], [])
    limits = testcase_limits(current_app.config)
    problems_root = os.path.join(current_app.config['BASE_DIR'], 'data', 'problems')
    staging_dir = os.path.join(problems_root, '.upload_staging')
    try:
        if _problem_has_active_judge_tasks(problem_id):
            return _flash_redirect(t('admin.problem_judging_locked'), url_for('admin.problem_testcases', problem_id=problem_id), 'error')
        validate_testcase_directory(testcase_dir)
        from app.utils.file_utils import _is_reparse_or_symlink
        for ancestor in (os.path.join(current_app.config['BASE_DIR'], 'data'), problems_root, staging_dir):
            if os.path.lexists(ancestor) and _is_reparse_or_symlink(ancestor):
                raise TestcaseUploadError('symlink upload staging path rejected')
        ensure_dir(staging_dir)
        request_bytes = max(0, int(request.content_length or 0))
        if available_disk_bytes(staging_dir) < limits['TESTCASE_MIN_FREE_SPACE_BYTES'] + request_bytes:
            raise TestcaseUploadError('insufficient free disk space')
        input_temp = tempfile.NamedTemporaryFile(dir=staging_dir, prefix='.upload-', suffix='.in.tmp', delete=False)
        input_temp.close()
        temporary_paths = [input_temp.name]
        output_temp = tempfile.NamedTemporaryFile(dir=staging_dir, prefix='.upload-', suffix='.out.tmp', delete=False)
        output_temp.close()
        temporary_paths.append(output_temp.name)
        input_size = _save_upload_stream(input_file, input_temp.name, limits['TESTCASE_MAX_INPUT_BYTES'], limits['TESTCASE_UPLOAD_CHUNK_BYTES'])
        output_size = _save_upload_stream(output_file, output_temp.name, limits['TESTCASE_MAX_OUTPUT_BYTES'], limits['TESTCASE_UPLOAD_CHUNK_BYTES'])
        with _TESTCASE_UPLOAD_LOCK:
            db.session.rollback()
            begin_sqlite_immediate(db.session)
            if db.session.get(Problem, problem_id) is None:
                abort(404)
            if _problem_has_active_judge_tasks(problem_id):
                return _flash_redirect(t('admin.problem_judging_locked'), url_for('admin.problem_testcases', problem_id=problem_id), 'error')
            validate_testcase_directory(testcase_dir)
            if not os.path.lexists(testcase_dir):
                ensure_dir(testcase_dir)
            validate_testcase_upload(problem_id, input_size, output_size, limits)
            used_numbers = {int(os.path.splitext(name)[0]) for name in os.listdir(testcase_dir) if name.rsplit('.', 1)[-1].lower() in {'in', 'out'} and os.path.splitext(name)[0].isascii() and os.path.splitext(name)[0].isdigit()}
            next_num = 1
            while next_num in used_numbers:
                next_num += 1
            input_path = os.path.join(testcase_dir, f'{next_num}.in')
            output_path = os.path.join(testcase_dir, f'{next_num}.out')
            os.replace(input_temp.name, input_path)
            published_paths.append(input_path)
            os.replace(output_temp.name, output_path)
            published_paths.append(output_path)
            temporary_paths = []
            validate_testcase_storage(problem_id, limits)
            flash(t('admin.upload_success'), 'success')
    except HTTPException:
        raise
    except Exception:
        current_app.logger.exception('Test case upload failed for problem %s', problem_id)
        for path in published_paths:
            with suppress(OSError):
                os.remove(path)
        flash(t('admin.upload_failed'), 'error')
    finally:
        for path in temporary_paths:
            with suppress(OSError):
                os.remove(path)
    return redirect(url_for('admin.problem_testcases', problem_id=problem_id))
@admin_bp.route('/problem/<int:problem_id>/delete_testcase/<int:tc_num>', methods=['POST'])
@admin_required
def delete_testcase(problem_id, tc_num):
    db.get_or_404(Problem, problem_id)
    testcase_dir = os.path.join(current_app.config['BASE_DIR'], 'data', 'problems', str(problem_id), 'testcases')
    in_path = os.path.join(testcase_dir, f'{tc_num}.in')
    out_path = os.path.join(testcase_dir, f'{tc_num}.out')
    with _TESTCASE_UPLOAD_LOCK:
        db.session.rollback()
        begin_sqlite_immediate(db.session)
        if db.session.get(Problem, problem_id) is None:
            abort(404)
        if _problem_has_active_judge_tasks(problem_id):
            return _flash_redirect(t('admin.problem_judging_locked'), url_for('admin.problem_testcases', problem_id=problem_id), 'error')
        try:
            validate_testcase_directory(testcase_dir)
            for path in (in_path, out_path):
                if os.path.lexists(path) and _is_reparse_or_symlink(path):
                    raise TestcaseUploadError('symlink testcase path rejected')
            staged = []
            try:
                import secrets
                suffix = f'.del-{secrets.token_hex(4)}'
                for path in (in_path, out_path):
                    if os.path.exists(path):
                        tmp_del = path + suffix
                        os.replace(path, tmp_del)
                        staged.append((path, tmp_del))
            except OSError:
                for orig, tmp_del in staged:
                    with suppress(OSError):
                        os.replace(tmp_del, orig)
                raise
            for _, tmp_del in staged:
                with suppress(OSError):
                    os.remove(tmp_del)
            flash(t('admin.testcase_deleted'), 'success')
        except Exception:
            current_app.logger.exception('Failed to delete testcase %s for problem %s', tc_num, problem_id)
            flash(t('admin.delete_failed', error=t('admin.unavailable')), 'error')
    return redirect(url_for('admin.problem_testcases', problem_id=problem_id))
@admin_bp.route('/problem/<int:problem_id>/testcases', methods=['GET'])
@admin_required
def problem_testcases(problem_id):
    problem = db.get_or_404(Problem, problem_id)
    testcase_dir = os.path.join(current_app.config['BASE_DIR'], 'data', 'problems', str(problem_id), 'testcases')
    testcases = []
    if os.path.isdir(testcase_dir):
        sizes = {}
        try:
            with os.scandir(testcase_dir) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stem, dot, extension = entry.name.rpartition('.')
                        extension = extension.lower()
                        if not dot or not stem.isdigit() or extension not in {'in', 'out'}:
                            continue
                        sizes[int(stem), extension] = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            sizes = {}
        for num in sorted({number for number, extension in sizes if extension == 'in'}):
            if (num, 'out') in sizes:
                testcases.append({'num': num, 'in_size': sizes[num, 'in'], 'out_size': sizes[num, 'out']})
    return render_template('admin/problem_testcases.html', problem=problem, testcases=testcases)
@admin_bp.route('/contests', methods=['GET'])
@admin_required
def contests_list():
    page, _ = parse_pagination(request.args)
    q = request.args.get('q', '', type=str)
    if q:
        from app.utils.validation import escape_like
        query = Contest.query.filter(Contest.title.ilike(f'%{escape_like(q)}%', escape='\\'))
    else:
        query = Contest.query
    paginated = query.order_by(Contest.start_time.desc()).paginate(page=page, per_page=20, error_out=False)
    ids = [c.id for c in paginated.items]
    return render_template('admin/contests.html', contests=paginated.items, paginated=paginated, q=q, participant_counts=_group_counts(ContestParticipant.contest_id, ContestParticipant.id, ids, ContestParticipant.is_disqualified.is_(False)), problem_counts=_group_counts(ContestProblem.contest_id, ContestProblem.id, ids))
MAX_PARTICIPANTS_RANGE = (0, 100000)
def _parse_contest_form(form, existing=None):
    values = {'title': form.get('title', '').strip(), 'description': form.get('description', '').strip(), 'is_public': 'is_public' in form, 'is_sealed': 'is_sealed' in form, 'clear_password': 'clear_password' in form, 'password': form.get('password', '').strip(), 'start_time_raw': form.get('start_time', ''), 'end_time_raw': form.get('end_time', ''), 'max_participants': form.get('max_participants', '').strip(), 'close_registration_at_start': 'close_registration_at_start' in form, 'start_now': str(form.get('start_now', '')).strip() in {'1', 'on', 'true', 'yes'}, 'start_time': None, 'end_time': None}
    errors = []
    if not values['title']:
        errors.append(t('admin.contest_title_required'))
    if values['password']:
        from app.utils.validation import MAX_PASSWORD_LENGTH
        if len(values['password']) > MAX_PASSWORD_LENGTH:
            errors.append(t('admin.password_too_long', max=MAX_PASSWORD_LENGTH))
    started = existing is not None and existing.status in ('Running', 'Ended')
    start_now = values['start_now'] and (not started)
    start_time = None
    if start_now:
        start_time = utc_now().replace(second=0, microsecond=0)
        values['start_time_raw'] = _local_datetime_input_value(start_time)
    try:
        end_time = _parse_local_datetime_to_utc(values['end_time_raw'])
        if started:
            start_time = existing.start_time
            stored_start = _local_datetime_input_value(existing.start_time)
            if values['start_time_raw'] and values['start_time_raw'] != stored_start:
                flask_flash(t('admin.start_started'), 'warning')
            values['start_time_raw'] = stored_start
        elif start_now:
            pass
        else:
            start_time = _parse_local_datetime_to_utc(values['start_time_raw'])
    except (ValueError, TypeError):
        errors.append(t('admin.datetime_invalid'))
        return (values, errors)
    if start_time >= end_time:
        errors.append(t('admin.end_time_not_before_start') if started else t('admin.start_before_end'))
    if existing is None and (not start_now) and (start_time < utc_now()):
        errors.append(t('admin.start_not_past'))
    low, high = MAX_PARTICIPANTS_RANGE
    try:
        max_participants = int(values['max_participants'] or 0)
    except ValueError:
        errors.append(t('admin.participants_range', low=low, high=high))
        return (values, errors)
    if not low <= max_participants <= high:
        errors.append(t('admin.participants_range', low=low, high=high))
    values['start_time'] = start_time
    values['end_time'] = end_time
    values['max_participants'] = max_participants
    return (values, errors)
_CONTEST_FIELDS = ('title', 'description', 'start_time', 'end_time', 'is_public', 'is_sealed', 'max_participants', 'close_registration_at_start')
@admin_bp.route('/contest/create', methods=['GET', 'POST'])
@admin_required
def create_contest():
    if request.method == 'GET':
        return render_template('admin/contest_form.html', contest=None, form=None)
    values, errors = _parse_contest_form(request.form)
    if errors:
        for msg in errors:
            flask_flash(msg, 'error')
        return render_template('admin/contest_form.html', contest=None, form=values)
    contest = Contest(created_by=current_user.id, password=values['password'], **{k: values[k] for k in _CONTEST_FIELDS})
    db.session.add(contest)
    db.session.commit()
    return _flash_redirect(t('admin.create_success'), url_for('admin.edit_contest', contest_id=contest.id), 'success')
@admin_bp.route('/contest/<int:contest_id>/edit', methods=['GET', 'POST'])
@admin_required
def edit_contest(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    if request.method == 'GET':
        return render_template('admin/contest_form.html', contest=contest, form=None)
    values, errors = _parse_contest_form(request.form, existing=contest)
    if errors:
        for msg in errors:
            flask_flash(msg, 'error')
        return render_template('admin/contest_form.html', contest=contest, form=values)
    was_running = contest.status == 'Running'
    _apply_fields(contest, values, _CONTEST_FIELDS)
    if values['clear_password']:
        contest.password = None
    elif values['password']:
        contest.password = values['password']
    db.session.commit()
    if was_running and contest.status == 'Ended':
        flask_flash(t('admin.end_time_shortened'), 'warning')
    return _flash_redirect(t('admin.update_success'), url_for('admin.contests_list'), 'success')
@admin_bp.route('/contest/<int:contest_id>/delete', methods=['POST'])
@admin_required
def delete_contest(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    return _delete_guarded(contest, 'admin.contests_list', bool(Submission.query.filter_by(contest_id=contest_id).first()), t('admin.contest_has_submissions'), lambda: (ContestProblem.query.filter_by(contest_id=contest_id).delete(), ContestParticipant.query.filter_by(contest_id=contest_id).delete()), t('admin.delete_success'))
_CONTEST_ALIAS_RE = re.compile(r'^[A-Za-z0-9_-]{1,5}$')
def _next_contest_alias(contest_id):
    taken = {(row.alias or '').strip().upper() for row in ContestProblem.query.filter_by(contest_id=contest_id).all()}
    for offset in range(26):
        candidate = chr(ord('A') + offset)
        if candidate not in taken:
            return candidate
    for offset in range(1, 1000):
        candidate = f'P{offset}'
        if candidate not in taken:
            return candidate
    return None
@admin_bp.route('/contest/<int:contest_id>/problems', methods=['GET', 'POST'])
@admin_required
def contest_problems(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    if request.method == 'POST':
        problem_id = request.form.get('problem_id', type=int)
        alias = request.form.get('alias', '').strip().upper()
        if not problem_id:
            return _flash_redirect(t('admin.select_problem'), url_for('admin.contest_problems', contest_id=contest_id), 'error')
        db.get_or_404(Problem, problem_id)
        if ContestProblem.query.filter_by(contest_id=contest_id, problem_id=problem_id).first():
            return _flash_redirect(t('admin.problem_in_contest'), url_for('admin.contest_problems', contest_id=contest_id), 'error')
        raw_max_order = db.session.query(db.func.max(ContestProblem.display_order)).filter(ContestProblem.contest_id == contest_id).scalar()
        max_order = -1 if raw_max_order is None else raw_max_order
        if not alias:
            alias = _next_contest_alias(contest_id)
            if not alias:
                return _flash_redirect(t('admin.problem_in_contest'), url_for('admin.contest_problems', contest_id=contest_id), 'error')
        elif not _CONTEST_ALIAS_RE.match(alias):
            return _flash_redirect(t('admin.invalid_problem_alias'), url_for('admin.contest_problems', contest_id=contest_id), 'error')
        existing_aliases = {(row.alias or '').strip().upper() for row in ContestProblem.query.filter_by(contest_id=contest_id).all()}
        if alias in existing_aliases:
            return _flash_redirect(t('admin.alias_already_used', alias=alias), url_for('admin.contest_problems', contest_id=contest_id), 'error')
        cp = ContestProblem(contest_id=contest_id, problem_id=problem_id, display_order=max_order + 1, alias=alias)
        db.session.add(cp)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return _flash_redirect(t('admin.problem_in_contest'), url_for('admin.contest_problems', contest_id=contest_id), 'error')
        return _flash_redirect(t('admin.problem_added'), url_for('admin.contest_problems', contest_id=contest_id), 'success')
    contest_problems = ContestProblem.query.filter_by(contest_id=contest_id).options(joinedload(ContestProblem.problem).defer(Problem.description)).order_by(ContestProblem.display_order).all()
    problem_ids = [cp.problem_id for cp in contest_problems]
    q = request.args.get('q', '', type=str).strip()
    avail_query = Problem.query.options(defer(Problem.description)).filter(~Problem.id.in_(problem_ids) if problem_ids else True)
    if q:
        from app.utils.validation import escape_like
        escaped_q = escape_like(q)
        if q.isdigit():
            avail_query = avail_query.filter(db.or_(Problem.id == int(q), Problem.title.ilike(f'%{escaped_q}%', escape='\\')))
        else:
            avail_query = avail_query.filter(Problem.title.ilike(f'%{escaped_q}%', escape='\\'))
    available_problems = avail_query.order_by(Problem.id.desc()).limit(200).all()
    return render_template('admin/contest_problems.html', contest=contest, contest_problems=contest_problems, available_problems=available_problems, q=q)
@admin_bp.route('/contest/<int:contest_id>/problem/<int:problem_id>/remove', methods=['POST'])
@admin_required
def remove_contest_problem(contest_id, problem_id):
    cp = ContestProblem.query.filter_by(contest_id=contest_id, problem_id=problem_id).first_or_404()
    if Submission.query.filter_by(contest_id=contest_id, problem_id=problem_id).first() is not None:
        return _flash_redirect(t('admin.cannot_remove_problem_with_submissions'), url_for('admin.contest_problems', contest_id=contest_id), 'error')
    db.session.delete(cp)
    db.session.commit()
    return _flash_redirect(t('admin.problem_removed'), url_for('admin.contest_problems', contest_id=contest_id), 'success')
@admin_bp.route('/contest/<int:contest_id>/participants', methods=['GET'])
@admin_required
def contest_participants(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    page, _ = parse_pagination(request.args)
    paginated = ContestParticipant.query.filter_by(contest_id=contest_id).options(joinedload(ContestParticipant.user)).order_by(ContestParticipant.joined_at.asc(), ContestParticipant.id.asc()).paginate(page=page, per_page=50, error_out=False)
    return render_template('admin/contest_participants.html', contest=contest, participants=paginated.items, paginated=paginated)
@admin_bp.route('/contest/<int:contest_id>/participant/add', methods=['POST'])
@admin_required
def add_participant(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    user_id = request.form.get('user_id', type=int)
    user = None
    username = request.form.get('username', '').strip()
    if user_id:
        user = db.session.get(User, user_id)
    elif username:
        from app.utils.validation import normalize_username
        normalized_username = normalize_username(username)
        user = User.query.filter(db.func.lower(User.username) == normalized_username).first()
    else:
        flask_flash(t('admin.username_required'), 'error')
        return redirect(url_for('admin.contest_participants', contest_id=contest_id))
    if not user:
        return _flash_redirect(t('admin.user_not_found'), url_for('admin.contest_participants', contest_id=contest_id), 'error')
    target_user_id = user.id
    from app.web.contests import _CONTEST_CAPACITY_LOCK
    with _CONTEST_CAPACITY_LOCK:
        db.session.rollback()
        begin_sqlite_immediate(db.session)
        contest = db.get_or_404(Contest, contest_id)
        if ContestParticipant.query.filter_by(contest_id=contest_id, user_id=target_user_id).first():
            return _flash_redirect(t('admin.user_already_participant'), url_for('admin.contest_participants', contest_id=contest_id), 'error')
        if contest.max_participants > 0:
            active_count = db.session.query(db.func.count(ContestParticipant.id)).filter(ContestParticipant.contest_id == contest_id, ContestParticipant.is_disqualified.is_(False)).scalar() or 0
            if active_count >= contest.max_participants:
                return _flash_redirect(t('admin.participant_limit'), url_for('admin.contest_participants', contest_id=contest_id), 'error')
        cp = ContestParticipant(contest_id=contest_id, user_id=target_user_id)
        db.session.add(cp)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash(t('admin.user_already_participant'), 'error')
            return redirect(url_for('admin.contest_participants', contest_id=contest_id))
    return _flash_redirect(t('admin.participant_added'), url_for('admin.contest_participants', contest_id=contest_id), 'success')
@admin_bp.route('/contest/<int:contest_id>/participant/<int:user_id>/disqualify', methods=['POST'])
@admin_required
def disqualify_participant(contest_id, user_id):
    from app.web.contests import _CONTEST_CAPACITY_LOCK
    with _CONTEST_CAPACITY_LOCK:
        db.session.rollback()
        begin_sqlite_immediate(db.session)
        contest = db.get_or_404(Contest, contest_id)
        cp = ContestParticipant.query.filter_by(contest_id=contest_id, user_id=user_id).first_or_404()
        if cp.is_disqualified and contest.max_participants > 0:
            active_count = db.session.query(db.func.count(ContestParticipant.id)).filter(ContestParticipant.contest_id == contest_id, ContestParticipant.is_disqualified.is_(False)).scalar() or 0
            if active_count >= contest.max_participants:
                return _flash_redirect(t('admin.participant_limit'), url_for('admin.contest_participants', contest_id=contest_id), 'error')
        cp.is_disqualified = not cp.is_disqualified
        is_disqualified = cp.is_disqualified
        db.session.commit()
    msg = t('admin.participant_disqualified') if is_disqualified else t('admin.participant_restored')
    return _flash_redirect(msg, url_for('admin.contest_participants', contest_id=contest_id), 'success')
@admin_bp.route('/contest/<int:contest_id>/participant/<int:user_id>/remove', methods=['POST'])
@admin_required
def remove_participant(contest_id, user_id):
    cp = ContestParticipant.query.filter_by(contest_id=contest_id, user_id=user_id).first_or_404()
    if Submission.query.filter_by(contest_id=contest_id, user_id=user_id).first() is not None:
        return _flash_redirect(t('admin.cannot_remove_participant_with_submissions'), url_for('admin.contest_participants', contest_id=contest_id), 'error')
    db.session.delete(cp)
    db.session.commit()
    return _flash_redirect(t('admin.participant_removed'), url_for('admin.contest_participants', contest_id=contest_id), 'success')
@admin_bp.route('/contest/<int:contest_id>/submissions', methods=['GET'])
@admin_required
def contest_submissions(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    page, _ = parse_pagination(request.args)
    query = Submission.query.filter_by(contest_id=contest_id).options(joinedload(Submission.author), joinedload(Submission.problem), defer(Submission.code))
    paginated = query.order_by(Submission.submitted_at.desc()).paginate(page=page, per_page=30, error_out=False)
    return render_template('admin/contest_submissions.html', contest=contest, submissions=paginated.items, paginated=paginated)
@admin_bp.route('/contest/<int:contest_id>/ranklist', methods=['GET'])
@admin_required
def contest_ranklist(contest_id):
    contest = db.get_or_404(Contest, contest_id)
    ranklist = contest.get_ranklist()
    return render_template('admin/contest_ranklist.html', contest=contest, contest_problems=contest.problem_list, ranklist=ranklist)
@admin_bp.route('/users', methods=['GET'])
@admin_required
def users_list():
    page, _ = parse_pagination(request.args)
    q = request.args.get('q', '', type=str)
    role = request.args.get('role', '', type=str)
    query = User.query
    if q:
        from app.utils.validation import escape_like
        escaped_q = escape_like(q)
        query = query.filter(db.or_(User.username.ilike(f'%{escaped_q}%', escape='\\'), User.email.ilike(f'%{escaped_q}%', escape='\\')))
    if role:
        query = query.filter(User.role == role)
    paginated = query.order_by(User.id.asc()).paginate(page=page, per_page=20, error_out=False)
    ids = [u.id for u in paginated.items]
    return render_template('admin/users.html', users=paginated.items, paginated=paginated, q=q, role=role, submission_counts=_group_counts(Submission.user_id, Submission.id, ids), accepted_counts=_group_counts(Submission.user_id, Submission.id, ids, Submission.status == 'AC'))
@admin_bp.route('/user/<int:user_id>/detail', methods=['GET'])
@admin_required
def user_detail(user_id):
    user = db.get_or_404(User, user_id)
    total_submissions = Submission.query.filter_by(user_id=user_id).count()
    ac_submissions = Submission.query.filter_by(user_id=user_id, status='AC').count()
    ac_rate = ac_submissions / total_submissions * 100 if total_submissions > 0 else 0
    language_dist = db.session.query(Submission.language, db.func.count(Submission.id)).filter_by(user_id=user_id).group_by(Submission.language).all()
    recent_submissions = Submission.query.filter_by(user_id=user_id).options(joinedload(Submission.problem), defer(Submission.code)).order_by(Submission.submitted_at.desc()).limit(20).all()
    participated_contests = db.session.query(Contest).join(ContestParticipant).filter(ContestParticipant.user_id == user_id).order_by(Contest.start_time.desc()).limit(50).all()
    return render_template('admin/user_detail.html', user=user, total_submissions=total_submissions, ac_submissions=ac_submissions, ac_rate=ac_rate, language_dist=language_dist, recent_submissions=recent_submissions, participated_contests=participated_contests)
@admin_bp.route('/user/<int:user_id>/toggle_active', methods=['POST'])
@admin_required
def toggle_user_active(user_id):
    user = db.get_or_404(User, user_id)
    if not AccountService.toggle_active(user, current_user):
        return _flash_redirect(t('admin.account_state_blocked'), _safe_referrer(url_for('admin.users_list')), 'error')
    msg = t('admin.user_enabled') if user.is_active else t('admin.user_disabled')
    return _flash_redirect(msg, _safe_referrer(url_for('admin.users_list')), 'success')
@admin_bp.route('/user/<int:user_id>/toggle_role', methods=['POST'])
@admin_required
def toggle_user_role(user_id):
    if user_id == current_user.id:
        return _flash_redirect(t('admin.cannot_change_self_role'), _safe_referrer(url_for('admin.users_list')), 'error')
    user = db.get_or_404(User, user_id)
    if not AccountService.toggle_role(user, current_user):
        return _flash_redirect(t('admin.account_state_blocked'), _safe_referrer(url_for('admin.users_list')), 'error')
    msg = t('admin.user_role_admin') if user.role == 'admin' else t('admin.user_role_user')
    return _flash_redirect(msg, _safe_referrer(url_for('admin.users_list')), 'success')
@admin_bp.route('/user/<int:user_id>/reset_password', methods=['POST'])
@admin_required
def reset_user_password(user_id):
    if user_id == current_user.id:
        return _flash_redirect(t('admin.cannot_reset_self_password'), _safe_referrer(url_for('admin.users_list')), 'error')
    user = db.get_or_404(User, user_id)
    temporary_password = AccountService.reset_password(user)
    response = current_app.make_response(render_template('admin/password_reset.html', user=user, temporary_password=temporary_password))
    response.headers['Cache-Control'] = 'no-store'
    return response
@admin_bp.route('/submissions', methods=['GET'])
@admin_required
def submissions_list():
    page, _ = parse_pagination(request.args)
    user_id = request.args.get('user_id', type=int)
    problem_id = request.args.get('problem_id', type=int)
    status = request.args.get('status', type=str)
    query = Submission.query.options(joinedload(Submission.author), joinedload(Submission.problem), joinedload(Submission.contest), defer(Submission.code))
    if user_id:
        query = query.filter_by(user_id=user_id)
    if problem_id:
        query = query.filter_by(problem_id=problem_id)
    if status:
        query = query.filter_by(status=status)
    paginated = query.order_by(Submission.submitted_at.desc()).paginate(page=page, per_page=30, error_out=False)
    return render_template('admin/submissions.html', submissions=paginated.items, paginated=paginated, user_id=user_id, problem_id=problem_id, status=status, status_codes=SUBMISSION_STATUS_CODES)
@admin_bp.route('/submission/<int:submission_id>/rejudge', methods=['POST'])
@admin_required
def rejudge_submission(submission_id):
    from app.services.submission_service import rejudge_submission_atomic
    db.get_or_404(Submission, submission_id)
    ok, reason = rejudge_submission_atomic(submission_id)
    if not ok:
        msg_key = 'admin.rejudge_active' if reason == 'in_progress' else 'admin.rejudge_failed'
        flask_flash(t(msg_key), 'error')
        return redirect(_safe_referrer(url_for('admin.submissions_list')))
    return _flash_redirect(t('admin.rejudge_success'), _safe_referrer(url_for('admin.submissions_list')), 'success')
_JUDGE_UNAVAILABLE = object()
def _unavailable_text():
    return t('admin.unavailable')
def _safe_get(value, name, call=False, default=_JUDGE_UNAVAILABLE):
    try:
        attr = getattr(value, name)
        return attr() if call else attr
    except Exception:
        return default
def _policy_value(engine, policy_name, config_name):
    val = _safe_get(_safe_get(engine, 'policy', default=None), policy_name)
    return current_app.config.get(config_name, _JUDGE_UNAVAILABLE) if val is _JUDGE_UNAVAILABLE else val
def _format_limit(value, suffix=''):
    if value is _JUDGE_UNAVAILABLE:
        return _unavailable_text()
    try:
        rendered = f'{value:.1f}' if isinstance(value, float) and (not value.is_integer()) else str(int(value))
    except (TypeError, ValueError):
        return _unavailable_text()
    return f'{rendered}{suffix}'
def _format_cpu(value):
    if value is _JUDGE_UNAVAILABLE:
        return _unavailable_text()
    try:
        return f'{float(value):.1f}%'
    except (TypeError, ValueError):
        return _unavailable_text()
def _judge_observability(engine):
    unavail = _unavailable_text()
    queue = _safe_get(engine, 'task_queue', default=None)
    queue_depth = _safe_get(queue, 'qsize', call=True)
    queue_capacity = _policy_value(engine, 'queue_maxsize', 'JUDGE_QUEUE_MAXSIZE')
    queue_display = unavail if queue_depth is _JUDGE_UNAVAILABLE or queue_capacity is _JUDGE_UNAVAILABLE else f'{queue_depth} / {_format_limit(queue_capacity)}'
    guard = _safe_get(engine, 'host_guard', default=None)
    snap = _safe_get(guard, 'snapshot', call=True)
    snap_get = (lambda k: snap.get(k, _JUDGE_UNAVAILABLE)) if isinstance(snap, dict) else lambda k: _safe_get(snap, k)
    pause_reason = _safe_get(engine, 'dispatch_pause_reason')
    worker_count = _JUDGE_UNAVAILABLE if engine is None else _safe_get(engine, 'max_workers')
    if engine is not None and worker_count is _JUDGE_UNAVAILABLE:
        worker_count = _policy_value(engine, 'max_workers', 'MAX_JUDGE_WORKERS')
    max_cpu = _safe_get(guard, 'max_cpu_percent')
    if max_cpu is _JUDGE_UNAVAILABLE:
        max_cpu = current_app.config.get('JUDGE_HOST_MAX_CPU_PERCENT', _JUDGE_UNAVAILABLE)
    min_mem = _safe_get(guard, 'min_available_memory_mb')
    if min_mem is _JUDGE_UNAVAILABLE:
        min_mem = current_app.config.get('JUDGE_HOST_MIN_AVAILABLE_MEMORY_MB', _JUDGE_UNAVAILABLE)
    limit_specs = ((t('admin.worker_threads'), worker_count, _format_limit, ''), (t('admin.queue_tasks'), queue_capacity, _format_limit, ''), (t('admin.active_tasks'), current_app.config.get('JUDGE_TOTAL_ACTIVE_MAX'), _format_limit, ''), (t('admin.limit_user_active_cap'), current_app.config.get('JUDGE_USER_ACTIVE_MAX'), _format_limit, ''), (t('admin.limit_cpu_cap'), max_cpu, _format_cpu, ''), (t('admin.limit_min_memory'), min_mem, _format_limit, ' MiB'), (t('admin.time'), _policy_value(engine, 'max_time_limit_ms', 'MAX_TIME_LIMIT_MS'), _format_limit, ' ms'), (t('admin.memory'), _policy_value(engine, 'max_memory_limit_mb', 'MAX_MEMORY_LIMIT_MB'), _format_limit, ' MiB'), (t('admin.limit_sandbox_procs'), _policy_value(engine, 'max_processes', 'SANDBOX_MAX_PROCESSES'), _format_limit, ''), (t('admin.limit_output_bytes'), _policy_value(engine, 'max_output_size', 'MAX_OUTPUT_SIZE'), _format_limit, ''), (t('admin.limit_workspace_bytes'), _policy_value(engine, 'max_workspace_bytes', 'SANDBOX_MAX_WORKSPACE_BYTES'), _format_limit, ''), (t('admin.limit_workspace_files'), _policy_value(engine, 'max_workspace_files', 'SANDBOX_MAX_WORKSPACE_FILES'), _format_limit, ''))
    return {'engine_available': engine is not None, 'running': bool(_safe_get(engine, 'is_running', default=False)), 'worker_count': unavail if worker_count is _JUDGE_UNAVAILABLE else worker_count, 'queue_display': queue_display, 'host_cpu': _format_cpu(snap_get('cpu_percent')), 'available_memory': _format_limit(snap_get('available_memory_mb'), ' MiB'), 'dispatch_pause_reason': '-' if pause_reason == '' else (unavail if pause_reason is _JUDGE_UNAVAILABLE else pause_reason), 'config_limits': [{'label': lbl, 'value': fmt(val, sfx) if sfx else fmt(val)} for lbl, val, fmt, sfx in limit_specs]}
def _format_age(moment):
    if moment is None:
        return None
    from app.utils.time_utils import utc_now
    seconds = max(0, (utc_now() - moment).total_seconds())
    if seconds < 90:
        return t('admin.age_just_now')
    minutes = seconds / 60
    if minutes < 60:
        return t('admin.age_minutes', value=int(minutes))
    hours = minutes / 60
    if hours < 48:
        return t('admin.age_hours', value=round(hours, 1))
    return t('admin.age_days', value=int(hours / 24))
def _service_health():
    from app.utils.backup import latest_backup, list_backups
    from app.utils.time_utils import utc_from_timestamp, utc_now
    engine = getattr(current_app, 'judge_engine', None)
    try:
        workers_alive = len([w for w in getattr(engine, 'worker_processes', []) if w.is_alive()]) if engine else 0
    except Exception:
        workers_alive = 0
    backup_dir = current_app.config.get('BACKUP_DIR') or ''
    newest = latest_backup(backup_dir) if backup_dir else None
    backup_time, backup_size = (None, 0)
    if newest is not None:
        try:
            st = newest.stat()
            backup_time, backup_size = (utc_from_timestamp(st.st_mtime), st.st_size)
        except OSError:
            newest = None
    backups_enabled = bool(current_app.config.get('BACKUP_ENABLED', True))
    interval = max(600, int(current_app.config.get('BACKUP_INTERVAL_SECONDS', 24 * 3600)))
    now_utc = utc_now()
    return {'judging_ok': bool(engine and getattr(engine, 'is_running', False) and workers_alive), 'workers_alive': workers_alive, 'uptime': _format_age(current_app.config.get('SERVICE_STARTED_AT')), 'pending_count': Submission.query.filter(Submission.status.in_(['Pending', 'Queued', 'Judging'])).count(), 'today_count': Submission.query.filter(Submission.submitted_at >= now_utc.replace(hour=0, minute=0, second=0, microsecond=0)).count(), 'backups_enabled': backups_enabled, 'backup_name': newest.name if newest else None, 'backup_age': _format_age(backup_time), 'backup_size': backup_size, 'backup_count': len(list_backups(backup_dir)) if backup_dir else 0, 'backup_keep': current_app.config.get('BACKUP_KEEP', 14), 'backup_stale': backups_enabled and (backup_time is None or (now_utc - backup_time).total_seconds() > interval * 3), 'backup_dir': backup_dir}
def _judge_status_context():
    running, worker_count = (False, 0)
    engine = getattr(current_app, 'judge_engine', None)
    observability = _judge_observability(engine)
    if observability['engine_available']:
        running = observability['running']
        worker_count = observability['worker_count']
    queue_size = JudgeTask.query.filter_by(status='Queued').count()
    active_tasks = JudgeTask.query.filter(JudgeTask.status.in_(['Dispatched', 'Running'])).count()
    task_options = (joinedload(JudgeTask.submission).joinedload(Submission.author), joinedload(JudgeTask.submission).joinedload(Submission.problem), joinedload(JudgeTask.submission).defer(Submission.code))
    active_task_list = JudgeTask.query.filter(JudgeTask.status.in_(['Dispatched', 'Running'])).options(*task_options).order_by(JudgeTask.started_at.desc()).limit(10).all()
    queued_task_list = JudgeTask.query.filter_by(status='Queued').options(*task_options).order_by(JudgeTask.created_at).limit(10).all()
    recent_tasks = JudgeTask.query.filter_by(status='Completed').options(*task_options).order_by(JudgeTask.completed_at.desc()).limit(10).all()
    return {
        'running': running,
        'worker_count': worker_count,
        'queue_size': queue_size,
        'active_tasks': active_tasks,
        'active_task_list': active_task_list,
        'queued_task_list': queued_task_list,
        'recent_tasks': recent_tasks,
        'judge_observability': observability,
        'service_health': _service_health(),
    }
def _serialize_judge_task(task):
    from app.utils.time_utils import format_local_datetime
    tz = current_app.config.get('LOCAL_TIMEZONE')
    sub = task.submission
    return {
        'id': task.id,
        'submission_id': task.submission_id,
        'status': task.status,
        'status_label': t(f'admin.task_status.{task.status}'),
        'worker_id': task.worker_id or '-',
        'retry_count': task.retry_count,
        'username': sub.author.username if sub and sub.author else '-',
        'problem_title': sub.problem.title if sub and sub.problem else '-',
        'submission_status': sub.status if sub else '-',
        'submission_status_label': t(f'submission.status.{sub.status}') if sub and sub.status else '-',
        'created_at': format_local_datetime(task.created_at, '%Y-%m-%d %H:%M:%S', local_timezone=tz) if task.created_at else '-',
        'started_at': format_local_datetime(task.started_at, '%Y-%m-%d %H:%M:%S', local_timezone=tz) if task.started_at else '-',
        'completed_at': format_local_datetime(task.completed_at, '%Y-%m-%d %H:%M:%S', local_timezone=tz) if task.completed_at else '-',
    }
@admin_bp.route('/judge_status', methods=['GET'])
@admin_required
def judge_status():
    return render_template('admin/judge_status.html', **_judge_status_context())
@admin_bp.route('/judge_status.json', methods=['GET'])
@admin_required
def judge_status_json():
    from flask import jsonify
    ctx = _judge_status_context()
    resp = jsonify({
        'running': ctx['running'],
        'worker_count': ctx['worker_count'],
        'queue_size': ctx['queue_size'],
        'active_tasks': ctx['active_tasks'],
        'judge_observability': ctx['judge_observability'],
        'service_health': ctx['service_health'],
        'active_task_list': [_serialize_judge_task(task) for task in ctx['active_task_list']],
        'queued_task_list': [_serialize_judge_task(task) for task in ctx['queued_task_list']],
        'recent_tasks': [_serialize_judge_task(task) for task in ctx['recent_tasks']],
    })
    resp.headers['Cache-Control'] = 'no-store'
    return resp
