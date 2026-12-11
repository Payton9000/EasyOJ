from __future__ import annotations
from functools import lru_cache
import os, shutil, sys
from app.config import DEFAULT_LANGUAGE_SPECS, _CPP_PORTABILITY_FLAGS, _CPP_SAFETY_FLAGS
def _specs(config=None):
    if config:
        configured = config.get('SUPPORTED_LANGUAGES')
        if configured:
            return configured
    return DEFAULT_LANGUAGE_SPECS
def get_language_spec(config, language):
    spec = _specs(config).get(language)
    if not isinstance(spec, dict):
        raise ValueError(f'Unsupported language: {language}')
    return spec
def _render_args(args, values):
    if args is None:
        return []
    return [str(argument).format(**values) for argument in args]
@lru_cache(maxsize=32)
def _absolute_tool(path):
    text = str(path or '')
    if not text:
        return ''
    if os.sep not in text and (os.altsep is None or os.altsep not in text):
        resolved = shutil.which(text)
        return os.path.abspath(resolved) if resolved else text
    return os.path.abspath(text)
def _java_memory_budget(memory_limit_mb):
    try:
        limit = max(1, int(memory_limit_mb))
    except (TypeError, ValueError):
        limit = 256
    if limit >= 40:
        metaspace = min(64, max(16, limit // 4))
        codecache = min(32, max(8, limit // 8))
        native = min(24, max(8, limit // 8))
        heap = max(8, limit - metaspace - codecache - native)
    else:
        metaspace = max(4, min(16, limit // 3))
        codecache = max(2, min(8, limit // 5))
        native = max(2, min(8, limit // 5))
        heap = max(4, limit - metaspace - codecache - native)
    return (heap, metaspace, codecache)
def _java_heap_mb(memory_limit_mb):
    return _java_memory_budget(memory_limit_mb)[0]
def _java_runtime_options(memory_limit_mb):
    heap_mb, metaspace_mb, codecache_mb = _java_memory_budget(memory_limit_mb)
    initial_heap_mb = min(16, max(4, heap_mb // 2)) if heap_mb >= 8 else heap_mb
    direct_mb = min(16, max(4, codecache_mb))
    return [f'-Xms{initial_heap_mb}m', f'-Xmx{heap_mb}m', '-Xss256k', f'-XX:MaxMetaspaceSize={metaspace_mb}m', f'-XX:ReservedCodeCacheSize={codecache_mb}m', f'-XX:MaxDirectMemorySize={direct_mb}m', '-XX:+ExitOnOutOfMemoryError', '-Dfile.encoding=UTF-8', '-XX:ActiveProcessorCount=1', '-XX:+UseSerialGC']
def build_compile_command(config, source_path, language, work_dir, compiler_paths=None):
    spec = get_language_spec(config, language)
    compiler_paths = compiler_paths or (config or {}).get('COMPILER_PATHS', {})
    source_path = os.path.abspath(source_path)
    work_dir = os.path.abspath(work_dir)
    compile_args = spec.get('compile_args')
    if not compile_args:
        return ([], source_path)
    compiler_key = spec.get('compiler_key', language)
    compiler = compiler_paths.get(compiler_key, compiler_key)
    output_name = spec.get('output_name')
    output = os.path.join(work_dir, output_name) if output_name else work_dir
    values = {'source': source_path, 'output': output, 'executable': output, 'work_dir': work_dir, 'classpath': work_dir, 'compiler': _absolute_tool(compiler)}
    return ([_absolute_tool(compiler), *_render_args(compile_args, values)], output)
def build_run_command(config, work_dir, language, compiler_paths=None, memory_limit_mb=256):
    spec = get_language_spec(config, language)
    compiler_paths = compiler_paths or (config or {}).get('COMPILER_PATHS', {})
    work_dir = os.path.abspath(work_dir)
    source = os.path.join(work_dir, spec.get('source_file', f'{language}.txt'))
    output_name = spec.get('output_name')
    executable = os.path.join(work_dir, output_name) if output_name else source
    runtime_key = spec.get('run_tool_key')
    runtime = _absolute_tool(compiler_paths.get(runtime_key, runtime_key)) if runtime_key else ''
    interpreter_key = spec.get('interpreter_key')
    interpreter = _absolute_tool(compiler_paths.get(interpreter_key, interpreter_key)) if interpreter_key else ''
    values = {'source': source, 'output': executable, 'executable': executable, 'work_dir': work_dir, 'classpath': work_dir, 'runtime': runtime, 'interpreter': interpreter, 'memory_limit_mb': max(1, int(memory_limit_mb or 256))}
    command = _render_args(spec.get('run_args'), values)
    if language == 'java' and command:
        command[1:1] = _java_runtime_options(memory_limit_mb)
    return command
def source_filename(config, language):
    spec = get_language_spec(config, language)
    filename = spec.get('source_file')
    if not filename:
        extension = spec.get('file_ext', '.txt')
        filename = f"main{(extension if str(extension).startswith('.') else '.' + str(extension))}"
    if os.path.basename(filename) != filename or filename in ('.', '..'):
        raise ValueError(f'Invalid source filename for language: {language}')
    return filename
