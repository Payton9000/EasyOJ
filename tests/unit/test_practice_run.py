from app.judge.practice import PracticeRunResult
from app.judge.practice import PracticeRunService


def test_practice_run_rejects_input_over_32_kib(app):
    service = PracticeRunService(app)

    result = service.validate_request('python', 'print(1)', 'x' * (32 * 1024 + 1))

    assert result == PracticeRunResult('Invalid', '', 'Custom input exceeds 32KB limit', 0, 0)


def test_practice_run_returns_busy_without_waiting_for_another_run(app):
    service = PracticeRunService(app)
    service._semaphore.acquire()
    try:
        result = service.try_acquire()
    finally:
        service._semaphore.release()

    assert result == PracticeRunResult('Busy', '', 'A custom run is already in progress', 0, 0)


def test_practice_run_validation_accepts_supported_code(app):
    service = PracticeRunService(app)

    result = service.validate_request('python', 'print(1)', '1\n')

    assert result is None


def test_practice_run_pauses_before_execution_when_host_is_under_pressure(app):
    service = PracticeRunService(app)
    service.host_guard = type(
        'BusyGuard',
        (),
        {'can_dispatch': lambda self: (False, 'host available memory is low')},
    )()

    result = service.run(
        type('Problem', (), {'time_limit': 1000, 'memory_limit': 64})(),
        'python',
        'print(1)',
        '',
    )

    assert result.status == 'Busy'
    assert result.error == 'Judge host is currently busy, please retry shortly'
    assert 'available memory' not in result.error


def test_practice_run_reuses_compiled_artifacts_for_identical_source(app, monkeypatch):
    import os
    import stat
    import sys

    from app.judge import practice

    calls = []

    class FakeCompiler:
        def __init__(self, _app):
            pass

        def compile(self, _source_path, _language, work_dir):
            calls.append(1)
            target = os.path.join(work_dir, 'main.exe')
            with open(target, 'wb') as handle:
                handle.write(b'FAKE-BINARY')
            os.chmod(target, 0o755)
            return {'success': True, 'error': '', 'executable': ''}

    class FakeExecutor:
        def __init__(self, _app):
            pass

        def execute(self, work_dir, _language, _input_data, _time_limit, _memory_limit):
            target = os.path.join(work_dir, 'main.exe')
            assert os.path.exists(target)
            if sys.platform != 'win32':
                assert os.stat(target).st_mode & stat.S_IXUSR
            return {
                'status': 'OK',
                'output': '3',
                'error': '',
                'time_used': 1,
                'memory_used': 1,
            }

    monkeypatch.setattr(practice, 'Compiler', FakeCompiler)
    monkeypatch.setattr(practice, 'Executor', FakeExecutor)
    service = PracticeRunService(app)
    problem = type('Problem', (), {'time_limit': 1000, 'memory_limit': 256})()

    first = service.run(problem, 'cpp', 'int main(){}', '1 2')
    second = service.run(problem, 'cpp', 'int main(){}', '1 2')
    third = service.run(problem, 'cpp', 'int main(){return 0;}', '1 2')

    assert first.status == second.status == third.status == 'OK'
    assert len(calls) == 2
