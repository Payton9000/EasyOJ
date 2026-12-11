from app.judge.executor import Executor


def test_sandbox_enabled_host_without_support_fails_closed(app, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, 'SANDBOX_ENABLED', True)
    monkeypatch.setitem(app.config, 'JUDGE_REQUIRE_SANDBOX', True)
    monkeypatch.setitem(app.config, 'COMPILER_PATHS', {'python': 'python'})
    monkeypatch.setattr('app.judge.sandbox_backend.is_supported', lambda: False)

    result = Executor(app).execute(str(tmp_path), 'python', '', 100, 16)

    assert result['status'] == 'SystemError'
    # "required and cannot be disabled" would also contain "sandbox"; this
    # assertion must prove the unsupported-host branch.
    assert 'not supported' in result['error'].lower()
