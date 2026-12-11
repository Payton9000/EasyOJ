"""Windowless entry point used by automatic startup.

Launched by ``pythonw.exe`` from a Startup-folder shortcut or a Scheduled Task, so
there is no console to print to and no operator watching. Everything therefore
goes to a log file, and a sign-in-time start is retried: at that moment the disk
and profile may still be settling, and a single failed attempt would leave the
classroom without a judge for the rest of the day.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

LOG_RELATIVE = Path('data') / 'logs' / 'service.log'
STARTUP_ATTEMPTS = 5
RETRY_DELAY_SECONDS = 10


def _configure_logging() -> logging.Logger:
    log_path = PROJECT_ROOT / LOG_RELATIVE
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8'
    )
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    return logging.getLogger('easyoj.service')


def _configured_host() -> str:
    raw = os.environ.get('EASYOJ_HOST', '').strip().strip('\'"')
    env_file = PROJECT_ROOT / '.env'
    if not raw and env_file.is_file():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            if line.strip().startswith('EASYOJ_HOST='):
                raw = line.split('=', 1)[1].strip().strip('\'"')
                break
    return raw or '127.0.0.1'


def _probe_hosts() -> tuple[str, ...]:
    configured = _configured_host()
    hosts = ['127.0.0.1']
    if configured and configured not in ('0.0.0.0', '::', '*', '127.0.0.1'):
        hosts.append(configured)
    return tuple(hosts)


def _port_in_use(port: int) -> bool:
    for host in _probe_hosts():
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            continue
    return False


def _configured_port() -> int:
    raw = os.environ.get('EASYOJ_PORT', '').strip().strip('\'"')
    env_file = PROJECT_ROOT / '.env'
    if not raw and env_file.is_file():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            if line.strip().startswith('EASYOJ_PORT='):
                raw = line.split('=', 1)[1].strip().strip('\'"')
                break
    try:
        return max(1, min(65535, int(raw or 5000)))
    except ValueError:
        return 5000


def _easyoj_healthy(port: int) -> bool:
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for host in _probe_hosts():
        url_host = f'[{host}]' if ':' in host and not host.startswith('[') else host
        try:
            with opener.open(f'http://{url_host}:{port}/healthz', timeout=1.0) as resp:
                body = resp.read(2048).decode('utf-8', 'replace')
                if resp.status in (200, 503) and ('"status"' in body or 'easyoj' in body.lower()):
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                try:
                    body = exc.read(2048).decode('utf-8', 'replace')
                except Exception:
                    body = ''
                if '"status"' in body or 'easyoj' in body.lower():
                    return True
        except Exception:
            continue
    return False


def main() -> int:
    logger = _configure_logging()
    os.chdir(PROJECT_ROOT)

    port = _configured_port()
    if _port_in_use(port):
        if _easyoj_healthy(port):
            logger.info('Port %s already serving EasyOJ; not starting a second instance.', port)
            return 0
        logger.error('Port %s is occupied by another service (not EasyOJ /healthz).', port)
        return 1

    # First-run writes .env from the loopback setup page; production refuses
    # to start without it.
    if not (PROJECT_ROOT / '.env').is_file():
        logger.error(
            '.env is missing. Double-click 启动 EasyOJ.bat and finish setup in the browser.'
        )
        return 1

    if not (PROJECT_ROOT / 'data' / 'database.db').is_file():
        logger.error(
            'The database is missing. Double-click 启动 EasyOJ.bat and finish setup in the browser.'
        )
        return 1

    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / '.env', override=False, interpolate=False)

    import signal
    last_error: Exception | None = None
    app = None
    active_server = {'server': None}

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

    def _handle_signal(_signum, _frame):
        srv = active_server.get('server')
        if srv is not None:
            _close_waitress(srv)
            return
        raise SystemExit(0)

    for _sig_name in ('SIGTERM', 'SIGINT'):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            try:
                signal.signal(_sig, _handle_signal)
            except (OSError, ValueError):
                pass

    for attempt in range(1, STARTUP_ATTEMPTS + 1):
        app = None
        server = None
        try:
            from waitress import create_server

            from app import create_app, stop_background_schedulers

            app = create_app('production', start_judge_engine=True)
            host = os.environ.get('EASYOJ_HOST', '0.0.0.0')
            threads = max(2, min(16, os.cpu_count() or 2))
            logger.info(
                'EasyOJ starting on http://%s:%s (attempt %s, %s threads)',
                host,
                port,
                attempt,
                threads,
            )
            server = create_server(app, host=host, port=port, threads=threads, connection_limit=256)
            active_server['server'] = server
            server.run()
            return 0
        except Exception as exc:  # noqa: BLE001 - unattended launcher boundary
            last_error = exc
        finally:
            active_server['server'] = None
            _close_waitress(server)
            if app is not None:
                try:
                    from app import stop_background_schedulers
                    stop_background_schedulers(app)
                except Exception:
                    pass
                try:
                    eng = getattr(app, 'judge_engine', None)
                    if eng is not None:
                        eng.stop()
                except Exception:
                    logger.exception('Could not stop judge engine during shutdown')
        if last_error is not None:
            if app is not None:
                pass
                # The previous attempt's engine still owns workers and the lease;
                # leaving it alive makes every retry fail closed.
                try:
                    if not app.judge_engine.stop():
                        logger.error(
                            'Previous judge engine kept its lease; exiting instead of '
                            'serving without a working judge'
                        )
                        return 1
                except Exception:
                    logger.exception('Could not stop the previous judge engine')
            logger.exception('Start attempt %s/%s failed', attempt, STARTUP_ATTEMPTS)
            if attempt < STARTUP_ATTEMPTS:
                time.sleep(RETRY_DELAY_SECONDS)

    logger.error('Giving up after %s attempts: %s', STARTUP_ATTEMPTS, last_error)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
