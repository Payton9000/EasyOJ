from contextlib import suppress
import os, threading
READER_CHUNK = 64 * 1024
STDIN_FILENAME = '__easyoj_stdin__'
class SandboxError(RuntimeError):
    pass
_DEFAULT_IGNORE_PREFIXES = ()
def workspace_usage(work_dir, max_bytes, max_files, ignore_names=(STDIN_FILENAME,), ignore_prefixes=()):
    transient = (FileNotFoundError, NotADirectoryError)
    total_bytes, total_files = (0, 0)
    root_dir = os.path.abspath(work_dir)
    stack = [root_dir]
    ignore_set = set(ignore_names or ())
    max_bytes = max(1, int(max_bytes))
    max_files = max(1, int(max_files))
    while stack:
        current = stack.pop()
        is_root = current == root_dir
        try:
            entries = os.scandir(current)
        except transient:
            continue
        except OSError:
            return (total_bytes, total_files, True)
        try:
            for entry in entries:
                try:
                    if is_root and (entry.name in ignore_set or (ignore_prefixes and entry.name.startswith(ignore_prefixes))):
                        continue
                    if entry.is_symlink():
                        total_files += 1
                        if total_files > max_files:
                            return (total_bytes, total_files, True)
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total_files += 1
                        if total_files > max_files:
                            return (total_bytes, total_files, True)
                        stack.append(entry.path)
                        continue
                    size = max(0, entry.stat(follow_symlinks=False).st_size)
                    total_files += 1
                    total_bytes += size
                    if total_bytes > max_bytes or total_files > max_files:
                        return (total_bytes, total_files, True)
                except transient:
                    continue
                except OSError:
                    return (total_bytes, total_files, True)
        finally:
            entries.close()
    return (total_bytes, total_files, False)
class BoundedOutputReader(threading.Thread):
    def __init__(self, stream, max_bytes, limit_event=None, on_limit=None):
        super().__init__(daemon=True)
        self.stream, self.limit_event, self.on_limit, self.max_bytes = (stream, limit_event, on_limit, max_bytes)
        self.chunks, self.total, self.truncated = ([], 0, False)
    def run(self):
        while True:
            try:
                data = self.stream.read(READER_CHUNK)
            except (OSError, ValueError):
                break
            if not data:
                break
            remaining = self.max_bytes - self.total
            if remaining <= 0:
                if not self.truncated:
                    self.truncated = True
                    if self.limit_event is not None:
                        self.limit_event.set()
                    if self.on_limit is not None:
                        with suppress(Exception):
                            self.on_limit()
                break
            if len(data) > remaining:
                self.chunks.append(data[:remaining])
                self.total += remaining
                if not self.truncated:
                    self.truncated = True
                    if self.limit_event is not None:
                        self.limit_event.set()
                    if self.on_limit is not None:
                        with suppress(Exception):
                            self.on_limit()
                break
            self.chunks.append(data)
            self.total += len(data)
    def text(self):
        return b''.join(self.chunks).decode('utf-8', errors='replace')
def build_sandbox_result(status, output, error, time_used, memory_used, workspace_bytes=0, workspace_files=0):
    return {'status': status, 'output': output, 'error': error, 'time_used': int(time_used), 'memory_used': int(memory_used), 'workspace_bytes': int(workspace_bytes), 'workspace_files': int(workspace_files)}
def classify_verdict(*, timed_out=False, cpu_limit_hit=False, memory_limit_hit=False, output_limit_hit=False, file_size_limit_hit=False, workspace_limit_hit=False, process_limit_hit=False, exit_code=0, error_text=''):
    err = error_text or ''
    if timed_out or cpu_limit_hit:
        return ('TLE', err)
    if memory_limit_hit:
        return ('MLE', err)
    if output_limit_hit:
        return ('OLE', err + ' [Output limit exceeded]')
    if file_size_limit_hit:
        return ('OLE', err + ' [File size limit exceeded]')
    if workspace_limit_hit:
        return ('OLE', err + ' [Workspace limit exceeded]')
    if process_limit_hit:
        return ('RE', err + ' [Process limit exceeded]')
    if exit_code != 0:
        return ('RE', err + f' [Exit Code: {exit_code}]')
    return ('OK', err)
