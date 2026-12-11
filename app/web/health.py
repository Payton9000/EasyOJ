import threading
from flask import Blueprint, current_app, jsonify
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from app import db
HEALTH_MARKER = {'service': 'easyoj', 'status': 'ok', 'version': 1}
NOT_READY_MARKER = {'service': 'easyoj', 'status': 'not_ready', 'version': 1}
health_bp = Blueprint('health', __name__)
def _check_readiness():
    try:
        db.session.execute(text('SELECT 1'))
        database_ready = True
    except SQLAlchemyError:
        database_ready = False
    engine = getattr(current_app, 'judge_engine', None)
    judge_ready = bool(engine and getattr(engine, 'is_running', False))
    if judge_ready:
        live_workers = getattr(engine, '_live_worker_count', None)
        if callable(live_workers):
            workers_ok = live_workers() > 0
        else:
            processes = getattr(engine, 'worker_processes', None)
            if processes is None:
                processes = [worker for worker in getattr(engine, 'workers', ()) if not isinstance(worker, threading.Thread)]
            workers_ok = any((getattr(worker, 'is_alive', lambda: False)() for worker in processes))
        dispatchers = [w for w in getattr(engine, 'workers', ()) if isinstance(w, threading.Thread) and getattr(w, 'name', '') == 'JudgeDispatcher']
        dispatcher_ok = (not dispatchers) or any(d.is_alive() for d in dispatchers)
        judge_ready = workers_ok and dispatcher_ok
    sandbox_ready = True
    if current_app.config.get('SANDBOX_ENABLED'):
        from app.judge.sandbox_backend import is_supported as sandbox_supported
        sandbox_ready = sandbox_supported()
    return database_ready and judge_ready and sandbox_ready
@health_bp.get('/livez')
def livez():
    return (jsonify(HEALTH_MARKER), 200)
@health_bp.get('/healthz')
def healthz():
    if _check_readiness():
        return (jsonify(HEALTH_MARKER), 200)
    return (jsonify(NOT_READY_MARKER), 503)
@health_bp.get('/readyz')
def readyz():
    if _check_readiness():
        return (jsonify(HEALTH_MARKER), 200)
    return (jsonify(NOT_READY_MARKER), 503)
