"""One-double-click launcher: set up if needed, start the service, open a browser.

The teacher who runs this should not have to know what a virtual environment or a
SECRET_KEY is. Everything the service needs is created on first run; later runs go
straight to serving.

Called by ``启动 EasyOJ.bat`` at the project root. Kept in Python rather than
batch because the setup steps need real error handling, and the same logic then
works for the tray GUI and the auto-start launcher.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

VENV_PYTHON = PROJECT_ROOT / '.venv' / 'Scripts' / 'python.exe'
VENV_PYTHONW = PROJECT_ROOT / '.venv' / 'Scripts' / 'pythonw.exe'
SERVICE_SCRIPT = PROJECT_ROOT / 'scripts' / 'start_service.py'
BOOTSTRAP = PROJECT_ROOT / 'scripts' / 'deploy' / 'windows' / 'bootstrap.ps1'
# MinGW+JDK+embed Python is ~400MB. A 40KB/s classroom link needs more than 1 hour.
TOOLCHAIN_BOOTSTRAP_TIMEOUT_SECONDS = 10800


def say(message: str = '') -> None:
    print(message, flush=True)


def _port_in_use(port: int) -> bool:
    configured_host = _env_setting('EASYOJ_HOST').strip()
    hosts = []
    if configured_host and configured_host not in ('0.0.0.0', '::', '*'):
        hosts.append(configured_host)
    if '127.0.0.1' not in hosts:
        hosts.append('127.0.0.1')
    for host in hosts:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            continue
    return False


def _env_setting(name: str) -> str:
    raw = os.environ.get(name, '')
    if raw:
        return raw
    env_file = PROJECT_ROOT / '.env'
    if env_file.is_file():
        prefix = f'{name}='
        for line in env_file.read_text(encoding='utf-8').splitlines():
            stripped = line.strip()
            if stripped.startswith(prefix):
                return stripped.split('=', 1)[1].strip().strip('"').strip("'")
    return ''


def _configured_port() -> int:
    raw = _env_setting('EASYOJ_PORT')
    try:
        return max(1, min(65535, int(raw or 5000)))
    except ValueError:
        return 5000


def _configured_host() -> str:
    return _env_setting('EASYOJ_HOST') or '0.0.0.0'


def _system_python() -> list[str] | None:
    """Find an interpreter able to create the project virtual environment."""
    for candidate in (['py', '-3'], ['python'], ['python3']):
        try:
            result = subprocess.run(
                [*candidate, '--version'],
                capture_output=True,
                text=True,
                timeout=15,
                shell=False,
            )
            if result.returncode == 0:
                return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _compilers_ready() -> bool:
    """True when the judge compilers sit inside this project tree."""
    mingw = PROJECT_ROOT / 'toolchain' / 'mingw64' / 'bin' / 'g++.exe'
    runtime = PROJECT_ROOT / 'runtime' / 'python' / 'python.exe'
    jdk_root = PROJECT_ROOT / 'toolchain' / 'jdk'
    javac = jdk_root / 'bin' / 'javac.exe'
    if not javac.is_file() and jdk_root.is_dir():
        javac = next(jdk_root.rglob('javac.exe'), javac)
    return mingw.is_file() and runtime.is_file() and javac.is_file()


def _path_is_within_root(candidate: str, root_path: Path) -> bool:
    if not candidate:
        return False
    try:
        resolved = Path(candidate).resolve()
    except (OSError, ValueError):
        return False
    if os.name == 'nt':
        root_norm = os.path.normcase(str(root_path))
        cand_norm = os.path.normcase(str(resolved))
        return cand_norm == root_norm or cand_norm.startswith(root_norm + os.sep)
    try:
        return resolved.is_relative_to(root_path)
    except AttributeError:
        root_s = str(root_path)
        cand_s = str(resolved)
        return cand_s == root_s or cand_s.startswith(root_s + os.sep)


def _find_checkout_listener_pids(port: int, *, include_setup_server: bool = False) -> list[int]:
    try:
        import psutil
    except ImportError:
        return []
    root_path = PROJECT_ROOT.resolve()
    matched: list[int] = []
    seen: set[int] = set()
    try:
        connections = psutil.net_connections(kind='inet')
    except (OSError, psutil.Error):
        return []
    for connection in connections:
        if connection.status != psutil.CONN_LISTEN:
            continue
        if not (connection.laddr and connection.laddr.port == port and connection.pid):
            continue
        if connection.pid in seen:
            continue
        try:
            process = psutil.Process(connection.pid)
            parts = [process.exe() or '', *process.cmdline()]
            try:
                parts.append(process.cwd() or '')
            except (OSError, psutil.Error):
                pass
        except (OSError, psutil.Error):
            continue
        blob = ' '.join(parts).casefold().replace('/', '\\')
        if not include_setup_server and _cmdline_is_setup_server(blob):
            continue
        if any(_path_is_within_root(part, root_path) for part in parts if part):
            seen.add(connection.pid)
            matched.append(connection.pid)
    return matched


def _is_this_checkout_listening(port: int) -> bool:
    if not _port_in_use(port):
        return False
    return bool(_find_checkout_listener_pids(port, include_setup_server=False))


def _cmdline_is_setup_server(blob: str) -> bool:
    """The loopback setup page must not look like the classroom service."""
    return 'setup_server.py' in blob.casefold().replace('/', '\\')


def _run(command: list[str], *, timeout: int = 3600, env: dict[str, str] | None = None) -> int:
    say('> ' + subprocess.list2cmdline(command))
    try:
        return subprocess.run(
            command, cwd=str(PROJECT_ROOT), shell=False, timeout=timeout, env=env
        ).returncode
    except subprocess.TimeoutExpired:
        say(f'This step took longer than {timeout}s and was stopped.')
        return 1
    except OSError as exc:
        say(f'Could not run the command: {exc}')
        return 1


def ensure_environment() -> bool:
    """Create .venv, install dependencies, and prepare data/.env on first run."""
    if VENV_PYTHON.is_file() and _compilers_ready():
        return True

    say('First run: preparing EasyOJ. This downloads the compilers and may take')
    say('a while on a slow connection. You only need to do this once.')
    say()
    if not BOOTSTRAP.is_file():
        say(f'Setup script is missing: {BOOTSTRAP}')
        return False
    if not VENV_PYTHON.is_file():
        python = _system_python()
        if python is None:
            say('Python 3.10 or newer is required and was not found.')
            say('Install it from https://www.python.org/downloads/ and tick')
            say('"Add python.exe to PATH", then run this file again.')
            return False

    code = _run(
        [
            'powershell.exe',
            '-NoProfile',
            '-ExecutionPolicy',
            'Bypass',
            '-File',
            str(BOOTSTRAP),
            '-ProjectRoot',
            str(PROJECT_ROOT),
        ],
        timeout=TOOLCHAIN_BOOTSTRAP_TIMEOUT_SECONDS,
    )
    if code != 0 or not VENV_PYTHON.is_file():
        say()
        say('Setup did not finish. Scroll up for the first error message.')
        return False
    return True


def _needs_venv_reexec() -> bool:
    """First double-click uses system Python; the wizard needs the project .venv."""
    if not VENV_PYTHON.is_file():
        return False
    try:
        return Path(sys.executable).resolve() != VENV_PYTHON.resolve()
    except OSError:
        return True


def _reexec_under_venv(argv: list[str]) -> int:
    command = [str(VENV_PYTHON), str(Path(__file__).resolve()), *argv]
    say('Continuing with the project Python environment...')
    return subprocess.call(command)


def _publish_listen_settings(port: int, site_name: str) -> None:
    """Wizard-written .env must win over values load_dotenv cached earlier."""
    os.environ['EASYOJ_PORT'] = str(port)
    os.environ['EASYOJ_SITE_NAME'] = site_name


def ensure_configuration(*, open_browser: bool = True) -> bool:
    """Create data directories, .env (with a generated SECRET_KEY), and the database.

    A brand-new installation opens a loopback setup page so the operator chooses
    the administrator account and port. Without it the password was generated,
    printed among thirty lines of problem-import output, and lost when the window
    closed - leaving no way to sign in.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'deploy' / 'windows'))
    try:
        from deploy_core import ensure_project_layout
        from deploy_core import generate_env_file
    except ImportError as exc:
        say(f'Could not load the deployment helpers: {exc}')
        return False

    ensure_project_layout(PROJECT_ROOT)
    first_run = not (PROJECT_ROOT / 'data' / 'database.db').is_file()

    if not first_run:
        generate_env_file(PROJECT_ROOT)
        return True

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from setup_server import run_setup_server
        from setup_wizard import SetupCancelled
        from setup_wizard import apply_choices
    except ImportError as exc:
        say(f'Could not load the setup page: {exc}')
        return False

    try:
        say('Opening the first-time setup page in your browser...')
        choices = run_setup_server(open_browser=open_browser)
    except SetupCancelled:
        say('Setup was cancelled. Nothing has been changed.')
        return False

    apply_choices(choices)
    _publish_listen_settings(choices.port, choices.site_name)
    environment = dict(os.environ)
    # Credentials travel through the environment; argv is visible to other
    # processes on the machine.
    environment['EASYOJ_INITIAL_ADMIN_USERNAME'] = choices.admin_username
    environment['EASYOJ_INITIAL_ADMIN_EMAIL'] = choices.admin_email
    environment['EASYOJ_INITIAL_ADMIN_PASSWORD'] = choices.admin_password
    # Typed and confirmed on the setup page just now, so no forced change is needed.
    environment['EASYOJ_INITIAL_ADMIN_PASSWORD_CONFIRMED'] = '1'
    say()
    say(f'Setting up "{choices.site_name}" on port {choices.port}...')
    say('Creating the database and importing the built-in problems...')
    code = _run(
        [str(VENV_PYTHON), str(PROJECT_ROOT / 'init_db.py')],
        timeout=900,
        env=environment,
    )
    if code != 0:
        db_file = PROJECT_ROOT / 'data' / 'database.db'
        for sidecar in (db_file, Path(f'{db_file}-wal'), Path(f'{db_file}-shm')):
            try:
                if sidecar.exists():
                    sidecar.unlink()
            except OSError:
                pass
        say('Database initialization failed.')
        return False
    say()
    say(f'Setup finished. Sign in as "{choices.admin_username}" with the password you chose.')
    return True


def _browser_url(port: int) -> str:
    host = _configured_host().strip()
    if host and host not in ('0.0.0.0', '::', '127.0.0.1', 'localhost'):
        return f'http://{host}:{port}'
    return f'http://localhost:{port}'


def start_service(port: int, *, open_browser: bool = True) -> bool:
    """Start the service detached so closing this window leaves it running."""
    interpreter = VENV_PYTHONW if VENV_PYTHONW.is_file() else VENV_PYTHON
    flags = 0
    if os.name == 'nt':
        flags = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(
        [str(interpreter), str(SERVICE_SCRIPT)],
        cwd=str(PROJECT_ROOT),
        creationflags=flags,
        close_fds=True,
    )

    say('Starting EasyOJ...')
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if _port_in_use(port):
            break
        if proc.poll() is not None:
            say()
            say(f'EasyOJ exited early with status {proc.returncode}.')
            say(f'See {PROJECT_ROOT / "data" / "logs" / "service.log"} for the reason.')
            return False
        time.sleep(0.5)
    else:
        say()
        say('EasyOJ did not answer within 90 seconds.')
        say(f'See {PROJECT_ROOT / "data" / "logs" / "service.log"} for the reason.')
        return False

    url = _browser_url(port)
    host = _configured_host()
    say()
    say('=' * 58)
    say('  EasyOJ is running.')
    say(f'  Listening:              http://{host}:{port}')
    say(f'  On this computer:      {url}')
    for address in _lan_addresses():
        say(f'  From the classroom:    http://{address}:{port}')
    say('=' * 58)
    say()
    say('The service keeps running after this window closes.')
    say('To stop it, double-click 停止 EasyOJ.bat in this folder.')
    if open_browser:
        webbrowser.open(url)
    return True


_WARP_BENCHMARK = ipaddress.ip_network('198.18.0.0/15')
_CGNAT = ipaddress.ip_network('100.64.0.0/10')
_RFC1918 = (
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),
)


def _is_classroom_ipv4(address: str) -> bool:
    """Keep addresses students can actually open; drop loopback, tunnels, CGNAT."""
    try:
        packed = ipaddress.IPv4Address(address)
    except (ValueError, ipaddress.AddressValueError):
        return False
    if packed.is_loopback or packed.is_link_local or packed.is_unspecified or packed.is_multicast:
        return False
    if packed in _WARP_BENCHMARK or packed in _CGNAT:
        return False
    return True


def _is_rfc1918(address: str) -> bool:
    packed = ipaddress.IPv4Address(address)
    return any(packed in network for network in _RFC1918)


def _is_virtual_adapter(name: str) -> bool:
    lowered = (name or '').lower()
    return any(
        token in lowered
        for token in (
            'vethernet',
            'virtual',
            'docker',
            'wsl',
            'vbox',
            'vmware',
            'hyper-v',
            'loopback',
        )
    )


def _default_route_ipv4() -> str | None:
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(('10.255.255.255', 1))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return None


def _interface_ipv4_records() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        for name, addresses in psutil.net_if_addrs().items():
            for item in addresses:
                family = getattr(item, 'family', None)
                try:
                    is_ipv4 = int(family) == int(socket.AF_INET)
                except (TypeError, ValueError):
                    is_ipv4 = family == socket.AF_INET
                if not is_ipv4:
                    continue
                address = (item.address or '').split('%')[0]
                if address:
                    found.append((address, name or ''))
    if found:
        return found
    probe = _default_route_ipv4()
    if probe:
        found.append((probe, ''))
    return found


def _interface_ipv4_addresses() -> list[str]:
    return [address for address, _name in _interface_ipv4_records()]


def _virtual_adapter_ipv4_addresses() -> list[str]:
    return [address for address, name in _interface_ipv4_records() if _is_virtual_adapter(name)]


def _lan_addresses() -> list[str]:
    """Classroom IPv4, default-route first; skip Hyper-V/Docker/WSL when a real NIC exists."""
    classroom: list[str] = []
    for address in _interface_ipv4_addresses():
        if _is_classroom_ipv4(address) and address not in classroom:
            classroom.append(address)
    virtual = set(_virtual_adapter_ipv4_addresses())
    chosen = [address for address in classroom if address not in virtual] or classroom
    unique: list[str] = []
    probe = _default_route_ipv4()
    if probe in chosen:
        unique.append(probe)
    for address in sorted(chosen, key=lambda item: (0 if _is_rfc1918(item) else 1, item)):
        if address not in unique:
            unique.append(address)
    return unique


def stop_service(port: int) -> bool:
    """Stop whatever is serving on the configured port for this checkout."""
    if not _port_in_use(port):
        say('EasyOJ is not running.')
        return True
    stopped = False
    try:
        import psutil
    except ImportError:
        psutil = None

    if psutil is not None:
        pids = _find_checkout_listener_pids(port, include_setup_server=True)
        if not pids:
            say(f'Port {port} is in use by another application outside this EasyOJ checkout; refusing to stop it.')
            return False
        for pid in pids:
            try:
                process = psutil.Process(pid)
                children = process.children(recursive=True)
                say(f'Stopping process {pid} ({process.name()})...')
                process.terminate()
                process.wait(timeout=15)
                for child in children:
                    try:
                        if child.is_running():
                            child.terminate()
                    except Exception:
                        pass
                gone, alive = psutil.wait_procs(children, timeout=5)
                for child in alive:
                    try:
                        child.kill()
                    except Exception:
                        pass
                stopped = True
            except Exception:
                try:
                    proc = psutil.Process(pid)
                    for child in proc.children(recursive=True):
                        try:
                            child.kill()
                        except Exception:
                            pass
                    proc.kill()
                    stopped = True
                except Exception:
                    pass

    if not _port_in_use(port):
        say('EasyOJ stopped.')
        return True
    say('Could not stop EasyOJ automatically. Restarting the computer will clear it.')
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Start or stop EasyOJ')
    parser.add_argument('action', nargs='?', default='start', choices=('start', 'stop'))
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args(argv)

    port = _configured_port()

    if args.action == 'stop':
        if _needs_venv_reexec() and VENV_PYTHON.is_file():
            return _reexec_under_venv(list(argv) if argv is not None else sys.argv[1:])
        return 0 if stop_service(port) else 1

    if _is_this_checkout_listening(port):
        url = _browser_url(port)
        say(f'EasyOJ is already running at {url}')
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    if not ensure_environment():
        return 1
    if _needs_venv_reexec():
        return _reexec_under_venv(list(argv) if argv is not None else sys.argv[1:])
    if not ensure_configuration(open_browser=not args.no_browser):
        return 1
    port = _configured_port()
    if _port_in_use(port) and not _is_this_checkout_listening(port):
        say(f'Port {port} is already in use by another program.')
        say('Pick a different EASYOJ_PORT in .env, then start again.')
        return 1
    return 0 if start_service(port, open_browser=not args.no_browser) else 1


if __name__ == '__main__':
    raise SystemExit(main())
