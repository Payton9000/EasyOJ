from functools import wraps
from flask import abort, jsonify, redirect, request, url_for
from flask_login import current_user
def admin_required(view_func):
    @wraps(view_func)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            wants_json = (
                request.path.startswith('/api')
                or request.path.startswith('/judge')
                or request.path.endswith('.json')
                or request.accept_mimetypes.best == 'application/json'
            )
            if wants_json:
                return (jsonify({'code': 401, 'message': 'Authentication required'}), 401)
            return redirect(url_for('web.login'))
        if not current_user.is_admin:
            abort(403)
        return view_func(*args, **kwargs)
    return decorated_function
