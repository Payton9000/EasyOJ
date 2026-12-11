import multiprocessing
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app

# FLASK_ENV was documented in .env.example but never read, so an operator who set
# it to "production" silently got the development profile with DEBUG on.
config_name = os.environ.get('FLASK_ENV', 'development')
if len(sys.argv) > 1:
    config_name = sys.argv[1]

if __name__ == '__main__':
    multiprocessing.freeze_support()
    app = create_app(config_name, start_judge_engine=True)
    import atexit, signal
    _stopped = {'done': False, 'server': None}
    def _close_waitress(srv):
        if srv is None:
            return
        try:
            srv.close()
        except Exception:
            pass
        for channel in list(getattr(srv, '_map', {}).values()):
            if channel is srv:
                continue
            try:
                channel.close()
            except Exception:
                pass
        dispatcher = getattr(srv, 'task_dispatcher', None)
        if dispatcher is not None:
            try:
                dispatcher.shutdown(cancel_pending=True, timeout=2)
            except Exception:
                pass

    def _shutdown_all(*_args):
        if _stopped['done']:
            return
        _stopped['done'] = True
        _close_waitress(_stopped.get('server'))
        try:
            from app import stop_background_schedulers
            stop_background_schedulers(app)
        except Exception:
            pass
        eng = getattr(app, 'judge_engine', None)
        if eng is not None:
            try:
                eng.stop()
            except Exception:
                pass
    atexit.register(_shutdown_all)
    def _handle_term(signum, _frame):
        srv = _stopped.get('server')
        if srv is not None:
            _close_waitress(srv)
            return
        raise SystemExit(0)
    for _sig_name in ('SIGTERM', 'SIGINT'):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            try:
                signal.signal(_sig, _handle_term)
            except (OSError, ValueError):
                pass
    threaded = os.environ.get('FLASK_THREADED', '1') != '0'
    use_reloader = os.environ.get('FLASK_RELOADER', '0') == '1'
    if use_reloader:
        # The reloader parent and child each build an app. The second engine
        # cannot acquire the judge lease and the serving process would reject
        # every submission, so refuse the reloader instead of failing silently.
        print('FLASK_RELOADER is ignored: it would start a second judge engine.')
        use_reloader = False
    default_host = '0.0.0.0' if config_name == 'production' else '127.0.0.1'
    host = os.environ.get('EASYOJ_HOST', default_host)
    debug_mode = app.config.get('DEBUG', False)
    if debug_mode and host not in ('127.0.0.1', 'localhost', '::1'):
        print(
            'Refusing to start in DEBUG mode on non-loopback address '
            f'({host}). Werkzeug debugger would allow remote code execution.',
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        port = max(1, min(65535, int(os.environ.get('EASYOJ_PORT', '5000'))))
    except ValueError:
        port = 5000
    print(f'Starting OJ System on http://{host}:{port} (config: {config_name})')
    print(f'Judge engine status: {"running" if app.judge_engine.is_running else "stopped"}')
    print(f'Flask threaded mode: {"on" if threaded else "off"}')
    print(f'Flask reloader: {"on" if use_reloader else "off"}')
    if config_name == 'production':
        from waitress import create_server

        web_threads = max(2, min(16, os.cpu_count() or 2))
        print(f'Waitress threads: {web_threads}')
        server = create_server(app, host=host, port=port, threads=web_threads, connection_limit=256)
        _stopped['server'] = server
        try:
            server.run()
        finally:
            _shutdown_all()
    else:
        app.run(
            debug=app.config.get('DEBUG', False),
            host=host,
            port=port,
            threaded=threaded,
            use_reloader=use_reloader,
        )
else:
    # WSGI servers (gunicorn/uwsgi) import `run:app` without executing __main__.
    app = create_app(config_name, start_judge_engine=False, initialize_database=False)
