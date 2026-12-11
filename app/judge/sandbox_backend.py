import os
def is_supported():
    if os.name == 'nt':
        from app.judge.sandbox import is_supported as windows_supported
        return windows_supported()
    from app.judge.sandbox_linux import is_supported as linux_supported
    return linux_supported()
def create_runner(config, hardened_paths=None):
    if os.name == 'nt':
        from app.judge.sandbox import SandboxRunner
        return SandboxRunner(config, hardened_paths=hardened_paths)
    from app.judge.sandbox_linux import LinuxSandboxRunner
    return LinuxSandboxRunner(config, hardened_paths=hardened_paths)
