from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from app.i18n import SUPPORTED_LOCALES, translate as t
from app.services.account_service import AccountService
from app.utils.http import is_safe_relative_target
from app.web import web_bp
def _flash_redirect(msg, target, cat='message'):
    flash(msg, cat)
    return redirect(target)
def _account_error(error):
    messages = {
        'Username or email is already registered.': 'flash.account_exists',
        'Current password is incorrect.': 'flash.current_password_invalid',
        'Passwords do not match.': 'flash.password_mismatch',
        'Password must be at least 8 characters.': 'flash.password_too_short',
        'Password must be at most 128 characters.': 'flash.password_too_long',
        'New password must differ from temporary password.': 'flash.password_same_as_temp',
        'Enter a valid email address.': 'flash.invalid_email',
        'Username must be 3-32 characters using lowercase letters, numbers, _, ., or -.': 'flash.invalid_username',
    }
    message = str(error)
    key = messages.get(message)
    return t(key) if key else message
def _safe_next():
    next_url = request.args.get('next') or ''
    return next_url if is_safe_relative_target(next_url) else None
@web_bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('web.index'))
    if request.method == 'POST':
        username = request.form.get('username', '')
        password = request.form.get('password', '')
        next_url = _safe_next()
        if not username or not password:
            flash(t('flash.login_required'), 'error')
            return render_template('auth/login.html', username=username, next=next_url)
        ip_limit = int(current_app.config.get('LOGIN_IP_MAX_ATTEMPTS', 60))
        ip_window = int(current_app.config.get('LOGIN_IP_WINDOW_SECONDS', 60))
        if not AccountService.allow_ip_action('login_ip', request.remote_addr, ip_limit, ip_window):
            flash(t('flash.login_locked'), 'error')
            return (render_template('auth/login.html', username=username, next=next_url), 429)
        user = AccountService.authenticate(username, password)
        if user:
            flashed_messages = session.get('_flashes', [])
            selected_locale = session.get('locale')
            session.clear()
            session['_flashes'] = flashed_messages
            if selected_locale in SUPPORTED_LOCALES:
                session['locale'] = selected_locale
            login_user(user, remember=False)
            session.permanent = True
            if user.must_change_password:
                return _flash_redirect(t('flash.temp_password'), url_for('web.change_password'), 'info')
            return _flash_redirect(t('flash.welcome', username=user.username), next_url or url_for('web.index'), 'success')
        flash(t(AccountService.last_failure_message_key()), 'error')
        return render_template('auth/login.html', username=username, next=next_url)
    return render_template('auth/login.html', next=_safe_next())
@web_bp.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('web.index'))
    if request.method == 'POST':
        reg_limit = int(current_app.config.get('REGISTER_IP_MAX_ATTEMPTS', 20))
        reg_window = int(current_app.config.get('REGISTER_IP_WINDOW_SECONDS', 600))
        if not AccountService.allow_ip_action('register_ip', request.remote_addr, reg_limit, reg_window):
            flash(t('flash.login_locked'), 'error')
            return (render_template('auth/register.html', username=request.form.get('username', ''), email=request.form.get('email', '')), 429)
        username = request.form.get('username', '')
        email = request.form.get('email', '')
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        if not all([username, email, password, confirm_password]):
            flash(t('flash.all_fields_required'), 'error')
            return render_template('auth/register.html', username=username, email=email)
        if password != confirm_password:
            flash(t('flash.password_mismatch'), 'error')
            return render_template('auth/register.html', username=username, email=email)
        try:
            AccountService.register(username, email, password)
        except ValueError as exc:
            flash(_account_error(exc), 'error')
            return render_template('auth/register.html', username=username, email=email)
        return _flash_redirect(t('flash.registration_success'), url_for('web.login'), 'success')
    return render_template('auth/register.html')
@web_bp.route('/logout', methods=['POST'])
@login_required
def logout():
    from app import db
    user_obj = current_user._get_current_object()
    if hasattr(user_obj, 'rotate_session_token'):
        user_obj.rotate_session_token()
        db.session.commit()
    selected_locale = session.get('locale')
    logout_user()
    session.clear()
    if selected_locale in SUPPORTED_LOCALES:
        session['locale'] = selected_locale
    return _flash_redirect(t('flash.logged_out'), url_for('web.index'), 'success')
@web_bp.route('/change-password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        cp_limit = int(current_app.config.get('CHANGE_PASSWORD_MAX_ATTEMPTS', 10))
        cp_window = int(current_app.config.get('CHANGE_PASSWORD_WINDOW_SECONDS', 300))
        if not AccountService.allow_ip_action('change_pw', str(current_user.id), cp_limit, cp_window):
            flash(t('flash.login_locked'), 'error')
            return (render_template('auth/change_password.html'), 429)
        try:
            current_password = request.form.get('current_password', '') if not current_user.must_change_password else None
            AccountService.change_password(current_user, request.form.get('password', ''), request.form.get('confirm_password', ''), current_password=current_password)
        except ValueError as exc:
            flash(_account_error(exc), 'error')
            return render_template('auth/change_password.html')
        selected_locale = session.get('locale')
        session.clear()
        if selected_locale in SUPPORTED_LOCALES:
            session['locale'] = selected_locale
        login_user(current_user._get_current_object(), remember=False)
        session.permanent = True
        return _flash_redirect(t('flash.password_changed'), url_for('web.index'), 'success')
    return render_template('auth/change_password.html')
