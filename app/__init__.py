import atexit, logging, os, re, secrets, threading, uuid
from datetime import datetime
from flask import Flask, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import LoginManager, current_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy import event
from app.config import config
from app.i18n import init_i18n, translate as t
from app.utils.startup_maintenance import cleanup_expired_directories, cleanup_expired_files, run_app_schema_migrations
from app.utils.time_utils import utc_now
db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()
def _is_api_request():
    return request.path.startswith('/api') or request.path.startswith('/judge')
def _safe_data_subdir(base_dir, raw_dir, *, excluded_dirs=()):
    if not base_dir or not raw_dir:
        return ''
    data_root = os.path.normcase(os.path.realpath(os.path.join(base_dir, 'data')))
    cand = os.path.normcase(os.path.realpath(raw_dir))
    try:
        if os.path.commonpath([data_root, cand]) != data_root:
            return ''
    except ValueError:
        return ''
    if cand == data_root:
        return ''
    for ex in excluded_dirs:
        if not ex:
            continue
        ex_real = os.path.normcase(os.path.realpath(ex))
        try:
            if cand == ex_real or os.path.commonpath([ex_real, cand]) == ex_real:
                return ''
        except ValueError:
            continue
    return os.path.realpath(raw_dir)
def create_app(config_name='default', start_judge_engine=True, config_overrides=None, initialize_database=True):
    app = Flask(__name__)
    config_cls = config[config_name]
    app.config.from_object(config_cls)
    if not (config_overrides and 'SECRET_KEY' in config_overrides):
        env_secret = os.environ.get('SECRET_KEY')
        if env_secret:
            app.config['SECRET_KEY'] = env_secret
        elif config_name in ('production', 'default'):
            app.config['SECRET_KEY'] = ''
    if config_overrides:
        app.config.update(config_overrides)
        if 'SESSION_COOKIE_SECURE' in config_overrides and 'REMEMBER_COOKIE_SECURE' not in config_overrides:
            app.config['REMEMBER_COOKIE_SECURE'] = bool(app.config['SESSION_COOKIE_SECURE'])
    if hasattr(config_cls, 'init_app'):
        config_cls.init_app(app)
    from app.utils.logging_utils import configure_logging, request_id_var, sanitize_request_id
    configure_logging(
        app,
        log_dir=None if app.config.get('TESTING') else app.config.get('LOG_DIR'),
        level=app.config.get('LOG_LEVEL', 'INFO'),
    )
    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    init_i18n(app)
    login_manager.login_view = 'web.login'
    login_manager.login_message_category = 'error'
    login_manager.session_protection = 'strong'
    from app.utils.static_assets import register_static_assets
    from app.utils.time_utils import utc_now, format_local_datetime, format_local_datetime_input
    register_static_assets(app)
    @app.template_filter('local_datetime')
    def local_datetime_filter(value, fmt='%Y-%m-%d %H:%M'):
        return format_local_datetime(value, fmt, local_timezone=app.config.get('LOCAL_TIMEZONE'))
    @app.template_filter('local_datetime_input')
    def local_datetime_input_filter(value):
        return format_local_datetime_input(value, local_timezone=app.config.get('LOCAL_TIMEZONE'))
    @app.template_filter('file_size')
    def file_size_filter(num_bytes):
        try:
            value = float(num_bytes)
        except (TypeError, ValueError):
            return '-'
        if value < 1024:
            return f'{int(value)} B'
        if value < 1024 * 1024:
            return f'{value / 1024:.1f} KB'
        return f'{value / (1024 * 1024):.1f} MB'
    @app.template_filter('memory_size')
    def memory_size_filter(kilobytes):
        if kilobytes is None or kilobytes == '':
            return '-'
        try:
            value = float(kilobytes)
        except (TypeError, ValueError):
            return '-'
        if value <= 0:
            return '-'
        mb = value / 1024
        return '< 0.1 MB' if mb < 0.1 else f'{mb:.1f} MB'
    @login_manager.user_loader
    def load_user(user_id):
        import hmac
        from app.models.user import User
        if not user_id or not isinstance(user_id, str):
            return None
        parts = user_id.split(':', 1)
        try:
            uid = int(parts[0])
        except (TypeError, ValueError):
            return None
        user = db.session.get(User, uid)
        if user is None:
            return None
        expected = user.session_token or ''
        if len(parts) != 2 or not expected:
            return None
        if not hmac.compare_digest(parts[1], expected):
            return None
        return user
    @app.context_processor
    def inject_csp_nonce():
        return {'csp_nonce': getattr(g, 'csp_nonce', '')}
    @app.before_request
    def bind_request_context():
        req_id = sanitize_request_id(request.headers.get('X-Request-ID')) or uuid.uuid4().hex[:16]
        g._request_id = req_id
        g._request_id_token = request_id_var.set(req_id)
        if request.endpoint != 'static':
            g.csp_nonce = secrets.token_urlsafe(16)
    @app.teardown_request
    def reset_request_context(_exc=None):
        token = g.pop('_request_id_token', None)
        if token is not None:
            request_id_var.reset(token)
    @app.before_request
    def revoke_inactive_sessions():
        if request.endpoint == 'static':
            return None
        if current_user.is_authenticated and (not current_user.is_active):
            logout_user()
            if _is_api_request():
                return (jsonify({'code': 401, 'message': 'Account is disabled'}), 401)
            flash(t('flash.account_disabled'), 'error')
            return redirect(url_for('web.login'))
        if current_user.is_authenticated and current_user.must_change_password and (request.endpoint not in {'static', 'web.change_password', 'web.logout', 'web.set_language', 'health.livez', 'health.healthz', 'health.readyz'}):
            if _is_api_request():
                return (jsonify({'code': 403, 'message': 'Password change required'}), 403)
            return redirect(url_for('web.change_password'))
        return None
    from app.api import api_bp
    from app.judge import judge_bp
    from app.web import admin_bp, web_bp
    from app.web.health import health_bp
    for bp, prefix in ((web_bp, None), (admin_bp, None), (health_bp, None), (api_bp, '/api'), (judge_bp, '/judge')):
        app.register_blueprint(bp, url_prefix=prefix)
    _register_json_error_handlers(app)
    @app.after_request
    def apply_security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        csp = app.config.get('SECURITY_CSP')
        if csp:
            nonce = getattr(g, 'csp_nonce', '')
            if nonce and 'style-src ' in csp and "'nonce-" not in csp:
                csp = re.sub(r'(style-src\s+[^;]*)', rf"\1 'nonce-{nonce}'", csp, count=1)
            response.headers.setdefault('Content-Security-Policy', csp)
        req_id = getattr(g, '_request_id', None) or request_id_var.get('-')
        if req_id and req_id != '-':
            response.headers.setdefault('X-Request-ID', req_id)
        if request.endpoint != 'static':
            try:
                is_auth = bool(current_user.is_authenticated)
            except Exception:
                is_auth = True
            is_sensitive = (
                _is_api_request()
                or request.path.startswith('/admin')
                or is_auth
                or request.path in ('/login', '/register', '/change-password')
            )
            if is_sensitive:
                response.headers['Cache-Control'] = 'no-store'
                response.headers.setdefault('Pragma', 'no-cache')
        return response
    with app.app_context():
        _configure_sqlite_pragmas(app)
        if initialize_database:
            from app.utils.startup_maintenance import sqlite_migration_lock
            db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
            mig_timeout = app.config.get('SQLITE_BUSY_TIMEOUT_MS', 30000) / 1000
            with sqlite_migration_lock(db_uri, timeout_seconds=mig_timeout) as lock_held:
                db.create_all()
                run_app_schema_migrations(db_uri, timeout_seconds=mig_timeout, _lock_held=lock_held)
            base_dir = app.config.get('BASE_DIR')
            backup_dir = app.config.get('BACKUP_DIR') or ''
            safe_log_dir = _safe_data_subdir(base_dir, app.config.get('JUDGE_LOG_DIR', ''), excluded_dirs=(backup_dir,))
            if safe_log_dir:
                cleanup_expired_files(safe_log_dir, max_age_seconds=app.config.get('JUDGE_LOG_RETENTION_SECONDS', 14 * 24 * 3600), max_files=app.config.get('JUDGE_LOG_CLEANUP_MAX_FILES', 100))
            raw_temp_dir = app.config.get('JUDGE_TEMP_DIR') or (os.path.join(base_dir, 'data', 'temp') if base_dir else '')
            safe_temp_dir = _safe_data_subdir(base_dir, raw_temp_dir, excluded_dirs=(backup_dir,))
            if safe_temp_dir:
                cleanup_expired_directories(safe_temp_dir, max_age_seconds=app.config.get('JUDGE_TEMP_RETENTION_SECONDS', 2 * 24 * 3600), max_dirs=app.config.get('JUDGE_TEMP_CLEANUP_MAX_DIRS', 20))
    from app.judge.engine import JudgeEngine
    judge_engine = JudgeEngine(app, config_name=config_name)
    app.judge_engine = judge_engine
    if start_judge_engine and (not app.config.get('TESTING')):
        if judge_engine.start():
            app.config['SERVICE_STARTED_AT'] = utc_now()
            atexit.register(_shutdown_judge_engine, judge_engine)
            _start_background_schedulers(app)
        else:
            app.logger.error('Judge engine failed to start; submissions are queued and /healthz reports not_ready')
    return app
def _shutdown_judge_engine(engine):
    try:
        engine.stop()
    except Exception:
        logging.getLogger(__name__).exception('Judge engine shutdown failed')
def _start_daemon_loop(name, interval, fn, run_immediately=False):
    stop_event = threading.Event()
    logger = logging.getLogger(__name__)
    def loop():
        first = True
        while not stop_event.is_set():
            if run_immediately or not first:
                try:
                    fn(first)
                except Exception:
                    logger.exception('%s failed', name)
            first = False
            if stop_event.wait(interval):
                break
    threading.Thread(target=loop, name=name, daemon=True).start()
    atexit.register(stop_event.set)
    return stop_event
def stop_background_schedulers(app):
    for ev in list(app.extensions.get('easyoj_scheduler_stops', ())):
        try:
            ev.set()
        except Exception:
            pass
def _start_background_schedulers(app):
    logger = logging.getLogger(__name__)
    stops = app.extensions.setdefault('easyoj_scheduler_stops', [])
    db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    backup_dir = app.config.get('BACKUP_DIR')
    if app.config.get('BACKUP_ENABLED', True) and db_uri.startswith('sqlite:///') and backup_dir:
        from app.utils.backup import create_backup
        keep = app.config.get('BACKUP_KEEP', 14)
        interval = max(600, int(app.config.get('BACKUP_INTERVAL_SECONDS', 24 * 3600)))
        min_interval = int(app.config.get('BACKUP_MIN_INTERVAL_SECONDS', interval * 5 // 6))
        def run_backup(_first):
            res = create_backup(db_uri, backup_dir, keep=keep, min_interval_seconds=min_interval, min_free_bytes=app.config.get('BACKUP_MIN_FREE_BYTES', 64 * 1024 * 1024))
            if not res.created and res.reason:
                logger.info('Backup skipped: %s', res.reason)
        stops.append(_start_daemon_loop('EasyOJBackup', interval, run_backup, run_immediately=True))
    if not app.config.get('TESTING'):
        ret_interval = max(600, int(app.config.get('RETENTION_INTERVAL_SECONDS', 24 * 3600)))
        base_dir = app.config.get('BASE_DIR') or os.getcwd()
        raw_log_dir = app.config.get('JUDGE_LOG_DIR') or ''
        log_dir = _safe_data_subdir(base_dir, raw_log_dir, excluded_dirs=(backup_dir or '',))
        if raw_log_dir and not log_dir:
            logger.warning('Skipping judge-log retention outside data subdirectory: %s', raw_log_dir)
        raw_temp_dir = app.config.get('JUDGE_TEMP_DIR') or os.path.join(base_dir, 'data', 'temp')
        temp_dir = _safe_data_subdir(base_dir, raw_temp_dir, excluded_dirs=(backup_dir or '',))
        def run_retention(_first):
            with app.app_context():
                if log_dir:
                    cleanup_expired_files(log_dir, max_age_seconds=app.config.get('JUDGE_LOG_RETENTION_SECONDS', 14 * 24 * 3600), max_files=app.config.get('JUDGE_LOG_CLEANUP_MAX_FILES', 100))
                if temp_dir:
                    cleanup_expired_directories(temp_dir, max_age_seconds=app.config.get('JUDGE_TEMP_RETENTION_SECONDS', 2 * 24 * 3600), max_dirs=app.config.get('JUDGE_TEMP_CLEANUP_MAX_DIRS', 20))
        stops.append(_start_daemon_loop('EasyOJRetention', ret_interval, run_retention, run_immediately=False))
def _register_json_error_handlers(app):
    error_specs = ((400, 'Bad request', 'error.bad_request'), (403, 'Forbidden', 'error.forbidden'), (CSRFError, 'CSRF token missing or invalid', 'error.csrf'), (404, 'Resource not found', 'error.not_found'), (405, 'Method not allowed', 'error.method_not_allowed'), (413, 'Request payload too large', 'error.too_large'), (429, 'Too many requests', 'error.too_many_requests'), (500, 'Internal server error', 'error.server'))
    for exc_or_code, json_msg, i18n_key in error_specs:
        http_code = 400 if exc_or_code is CSRFError else exc_or_code
        def _make_handler(code=http_code, msg=json_msg, key=i18n_key):
            def handler(_err):
                if code == 500:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass
                if _is_api_request():
                    return (jsonify({'code': code, 'message': msg}), code)
                try:
                    return (render_template('error.html', error_code=code, error_message=t(key)), code)
                except Exception:
                    return (f'<h1>{code}</h1><p>{t(key)}</p>', code)
            return handler
        app.register_error_handler(exc_or_code, _make_handler())
def _configure_sqlite_pragmas(app):
    extension_key = 'easyoj_sqlite_pragmas_registered'
    if app.extensions.get(extension_key):
        return
    db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    if not db_uri.startswith('sqlite:///'):
        return
    busy_timeout_ms = max(5000, app.config.get('SQLITE_BUSY_TIMEOUT_MS', 30000))
    @event.listens_for(db.engine, 'connect')
    def _set_sqlite_pragmas(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        for pragma in (f'PRAGMA busy_timeout={busy_timeout_ms}', 'PRAGMA journal_mode=WAL', 'PRAGMA foreign_keys=ON', 'PRAGMA synchronous=NORMAL', 'PRAGMA cache_size=-64000', 'PRAGMA temp_store=MEMORY', 'PRAGMA mmap_size=268435456'):
            cursor.execute(pragma)
        cursor.close()
    app.extensions[extension_key] = True
