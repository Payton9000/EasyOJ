"""Linux sandbox behaviour; runs on the Ubuntu/Debian CI VM, skips elsewhere."""

import pytest

from app.judge import sandbox_linux

pytestmark = pytest.mark.skipif(
    not sandbox_linux.is_supported(), reason='bubblewrap (bwrap) is not available'
)

CONFIG = {
    'MAX_OUTPUT_SIZE': 4096,
    'SANDBOX_MAX_PROCESSES': 8,
    'SANDBOX_MAX_WORKSPACE_BYTES': 1024 * 1024,
    'SANDBOX_MAX_WORKSPACE_FILES': 64,
}


def _run(work_dir, command, input_data='', timeout_ms=5000, memory_mb=256, language='python'):
    runner = sandbox_linux.LinuxSandboxRunner(CONFIG)
    return runner.run(command, str(work_dir), input_data, timeout_ms, memory_mb, {}, language)


def test_runs_in_a_private_root_and_writes_only_the_workspace(tmp_path):
    result = _run(
        tmp_path,
        ['/bin/sh', '-c', 'cat; echo made > made.txt; echo err >&2'],
        input_data='hello\n',
    )

    assert result['status'] == 'OK'
    assert 'hello' in result['output']
    assert 'err' in result['error']
    assert (tmp_path / 'made.txt').read_text(encoding='utf-8') == 'made\n'


def test_cannot_read_a_sibling_outside_the_workspace(tmp_path):
    secret = tmp_path.parent / 'outside-secret.txt'
    secret.write_text('do-not-leak', encoding='utf-8')

    result = _run(tmp_path, ['/bin/sh', '-c', f'cat {secret}'])

    assert result['status'] == 'RE'
    assert 'do-not-leak' not in result['output']


def test_wall_timeout_is_tle(tmp_path):
    result = _run(tmp_path, ['/bin/sh', '-c', 'sleep 3'], timeout_ms=300)

    assert result['status'] == 'TLE'


def test_network_is_not_reachable(tmp_path):
    code = (
        'import socket\n'
        'try:\n'
        '    socket.create_connection(("1.1.1.1", 80), 1)\n'
        '    print("connected")\n'
        'except OSError as exc:\n'
        '    print(type(exc).__name__)\n'
    )
    result = _run(tmp_path, ['/usr/bin/python3', '-c', code], timeout_ms=3000)

    assert result['status'] == 'OK'
    assert 'connected' not in result['output']


def test_command_contains_network_and_root_isolation(tmp_path):
    command = sandbox_linux._build_command(['/bin/true'], str(tmp_path), {}, 'python', 1000, 128)

    assert '--unshare-all' in command
    assert '--bind' in command
    assert '--ro-bind' in command
    assert str(tmp_path) in command
    assert '/opt' not in command
    assert '--size' in command
    assert '/dev/shm' in command
    assert any(arg.startswith('--cpu=') and ':' in arg for arg in command)
    assert any(arg.startswith('--as=') and ':' in arg for arg in command)


def test_support_requires_psutil_and_prlimit(monkeypatch):
    monkeypatch.setattr(sandbox_linux, 'PSUTIL_AVAILABLE', False)

    assert sandbox_linux.is_supported() is False


def test_aggregate_cpu_limit_kills_a_process_tree_before_the_wall_clock(tmp_path):
    # Eight busy loops reach the 3 s aggregate CPU budget long before a 3 s wall
    # deadline only if the monitor (not just the per-process RLIMIT_CPU) acts.
    command = [
        '/bin/sh',
        '-c',
        'for i in 1 2 3 4 5 6 7 8; do while :; do :; done & done; wait',
    ]
    config = {**CONFIG, 'SANDBOX_MAX_PROCESSES': 16}
    result = sandbox_linux.LinuxSandboxRunner(config).run(
        command, str(tmp_path), '', 3000, 256, {}, 'python'
    )

    assert result['status'] == 'TLE'
    assert result['time_used'] < 2000


def test_output_limit_is_ole_not_tle(tmp_path):
    result = _run(
        tmp_path,
        ['/bin/sh', '-c', 'while :; do printf "xxxxxxxx"; done'],
        timeout_ms=3000,
    )

    assert result['status'] == 'OLE'
    assert result['time_used'] < 2000


def test_dev_shm_is_size_limited(tmp_path):
    result = _run(
        tmp_path,
        [
            '/bin/sh',
            '-c',
            'set -e; dd if=/dev/zero of=/dev/shm/x bs=1M count=80 2>/dev/null; echo done',
        ],
        timeout_ms=5000,
        memory_mb=64,
    )

    assert result['status'] in ('OLE', 'RE')
    assert 'done' not in result['output']


def test_nested_user_namespaces_are_disabled_when_supported(tmp_path):
    flags = sandbox_linux._userns_hardening_flags()
    if not flags:
        pytest.skip('bwrap does not support --disable-userns')

    result = _run(tmp_path, ['/usr/bin/unshare', '-U', 'true'], timeout_ms=2000)

    assert result['status'] == 'RE'
