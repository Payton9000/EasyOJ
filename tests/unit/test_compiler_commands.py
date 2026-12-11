from pathlib import Path

import pytest

from app.judge.compiler import Compiler


def test_cpp_compile_command_uses_absolute_toolchain_and_no_shell(tmp_path):
    compiler = Compiler()
    source = str(tmp_path / 'main.cpp')
    work_dir = str(tmp_path)
    gpp = str(tmp_path / 'toolchain' / 'g++.exe')

    command, output = compiler.build_compile_command(
        source,
        'cpp',
        work_dir,
        {'g++': gpp},
    )

    assert command[0] == str(Path(gpp).resolve())
    assert command[-1] == '-std=c++17'
    assert Path(output).parent == Path(work_dir).resolve()
    assert compiler.compile_uses_shell is False


def test_unknown_language_has_no_command():
    compiler = Compiler()

    with pytest.raises(ValueError, match='Unsupported language'):
        compiler.build_compile_command('main.txt', 'ruby', '.', {})


def test_python_syntax_error_is_a_compile_error(app, tmp_path):
    from app.judge.compiler import Compiler

    source = tmp_path / 'main.py'
    source.write_text('def bad()\n    print(1)\n', encoding='utf-8')

    result = Compiler(app).compile(str(source), 'python', str(tmp_path))

    assert result['success'] is False
    assert 'SyntaxError' in result['error']


def test_python_valid_source_passes_syntax_check(app, tmp_path):
    from app.judge.compiler import Compiler

    source = tmp_path / 'main.py'
    source.write_text('print(1)\n', encoding='utf-8')

    result = Compiler(app).compile(str(source), 'python', str(tmp_path))

    assert result['success'] is True
