"""Measure per-testcase sandbox overhead. Scratch benchmark, not part of the repo build."""

import os
import statistics
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from app import create_app  # noqa: E402
from app.judge.sandbox_backend import create_runner  # noqa: E402
from app.utils.file_utils import create_judge_workspace  # noqa: E402

app = create_app(
    'development',
    start_judge_engine=False,
    config_overrides={'SANDBOX_ENABLED': True, 'JUDGE_REQUIRE_SANDBOX': True},
)
cfg = app.config
work_dir = create_judge_workspace(999999)
exe = os.path.join(work_dir, 'main.exe')
src = os.path.join(work_dir, 'main.cpp')
with open(src, 'w', encoding='utf-8') as fh:
    fh.write('#include <cstdio>\nint main(){int a,b;scanf("%d %d",&a,&b);printf("%d\\n",a+b);}\n')
import subprocess  # noqa: E402

subprocess.run([cfg['COMPILER_PATHS']['g++'], src, '-o', exe, '-O2'], check=True)

runner = create_runner(cfg)
cmd = [exe]
for _ in range(3):
    runner.run(cmd, work_dir, '1 2\n', 2000, 256, cfg['COMPILER_PATHS'], 'cpp')

samples = []
for _ in range(30):
    start = time.perf_counter()
    result = runner.run(cmd, work_dir, '1 2\n', 2000, 256, cfg['COMPILER_PATHS'], 'cpp')
    samples.append((time.perf_counter() - start) * 1000)
    assert result['status'] == 'OK', result

print(
    f'cases=30 median={statistics.median(samples):.2f}ms '
    f'mean={statistics.mean(samples):.2f}ms min={min(samples):.2f}ms max={max(samples):.2f}ms'
)
print('per-case overhead x20 cases =', round(statistics.median(samples) * 20, 1), 'ms')
