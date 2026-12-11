"""Linux readiness check: toolchain, sandbox, and the test suite.

Windows uses scripts/verify_windows.py (AppContainer + Job Object). This is the
Linux counterpart; it fails closed when the judge sandbox is missing unless
--allow-unsandboxed is passed for a development machine.
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _resolve(value):
    if not value:
        return None
    if os.path.isfile(value):
        return value
    return shutil.which(value)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--allow-unsandboxed', action='store_true')
    parser.add_argument('--skip-tests', action='store_true')
    parser.add_argument('--dev', action='store_true', help='Require pytest and run the full test suite')
    args = parser.parse_args()

    if not sys.platform.startswith('linux'):
        print('This check targets Linux. On Windows use scripts/verify_windows.py.')
        return 2

    from app.config import Config
    from app.judge.sandbox_linux import is_supported as sandbox_supported

    results = {}

    def check(name, ok, detail=''):
        results[name] = ok
        print(f'[{"ok" if ok else "FAIL"}] {name}{": " + detail if detail else ""}')
        return ok

    check('Python >= 3.10', sys.version_info >= (3, 10), sys.version.split()[0])
    check('git', shutil.which('git') is not None)

    gpp = _resolve(Config.COMPILER_PATHS.get('g++')) or shutil.which('g++')
    check('g++', gpp is not None)
    javac = _resolve(Config.COMPILER_PATHS.get('javac')) or shutil.which('javac')
    check('javac', javac is not None)
    if gpp:
        check(
            'g++ runs',
            subprocess.run([gpp, '--version'], capture_output=True, check=False).returncode == 0,
        )
    if javac:
        check(
            'javac runs',
            subprocess.run([javac, '-version'], capture_output=True, check=False).returncode == 0,
        )
    check('bubblewrap + user namespaces', sandbox_supported())
    check('prlimit', shutil.which('prlimit') is not None)
    check('.venv', (ROOT / '.venv' / 'bin' / 'python').exists())
    data_dir = ROOT / 'data'
    data_dir.mkdir(exist_ok=True)
    check('writable data/', os.access(data_dir, os.W_OK))

    required = ('g++', 'javac', '.venv', 'writable data/')
    if not all(results.get(name) for name in required):
        print('\nInstall the missing tools before running the suite.')
        return 1
    if not results.get('bubblewrap + user namespaces') and not args.allow_unsandboxed:
        print('\nJudge sandbox requires bubblewrap >= 0.7 with unprivileged user namespaces.')
        print('For a development-only run, pass --allow-unsandboxed.')
        return 1

    if args.skip_tests:
        return 0

    env = dict(os.environ)
    if not results.get('bubblewrap + user namespaces'):
        env['SANDBOX_ENABLED'] = '0'
        env['JUDGE_REQUIRE_SANDBOX'] = '0'
    venv_py = str(ROOT / '.venv' / 'bin' / 'python')
    has_pytest = subprocess.run([venv_py, '-c', 'import pytest'], capture_output=True, check=False).returncode == 0
    if not has_pytest:
        if args.dev:
            print('[FAIL] pytest is not installed in .venv (required with --dev).')
            return 1
        print('[skip] pytest not installed in .venv (production install OK; pass --dev in a dev venv to run tests).')
        return 0
    command = [venv_py, '-m', 'pytest', '-q']
    return subprocess.call(command, cwd=ROOT, env=env)


if __name__ == '__main__':
    raise SystemExit(main())
