# EasyOJ 性能基线

本文件记录已经测量过的热点与优化结果，便于下一轮判断收益是否真实、是否回归。
所有数字都来自本机（32 逻辑 CPU / 34 GB RAM / Windows），单位 ms；"旧"指优化前
同一台机器上的测量，优化后用相同脚本复测。

| 路径 | 旧 | 新 | 倍数 | 证据 |
|---|---:|---:|---:|---|
| 沙箱单测试点（Windows，预编译 A+B，稳态） | 65.3 | 18.9 | 3.5× | `MediumMonitor.stop()` 过去要等 25–50 ms 采样睡眠；Job Object 记账替代 psutil 全系统进程枚举（每次 6.4 ms） |
| 端到端一次提交（编译 + 8 用例） | 1051 | 497 | 2.1× | `scripts/bench/bench_judge_e2e.py`；首个用例约 380 ms 是 Defender 首次扫描新编译的 exe |
| 头文件较多的 C++ 编译（`<iostream>`/`<vector>`/`<map>`） | 1404 | 565 | 2.5× | 见下方"编译"一节；`-fno-canonical-system-headers -pipe` |
| 测试点目录扫描（200 对 / 400 文件） | 39 | 1.9 | 20× | `os.listdir` + 每文件 2 次 stat → 单次 `os.scandir` + `DirEntry.stat` |
| 启动日志保留清理（5000 文件） | 695 | 11 | 63× | 同上，另修复同 mtime 时排序比较 `DirEntry` 崩溃 |
| 工作区配额扫描（19 项） | ~1.0 | 0.04 | 25× | 缓存目录枚举的 stat，每 25 ms 一次的全量 walk 不再逐文件 syscall |
| 启动恢复（2000 个 Queued 任务） | ~2000+ 条 SQL | 7 条 / 81 ms | ~30× | 提交与任务按 500 分块批量加载 |
| `import app`（每个 worker 进程） | ~480 | ~324 | 1.5× | 移除未使用的 Flask-Migrate/Alembic |
| 判题 worker 启动 | 每逻辑 CPU 一个进程 | 4 个热进程 + 按需扩容 | 32 核省约 2.2 GB | `JUDGE_WARM_WORKERS`；每个 worker 不再重复 `create_all`/迁移/保留清理 |

## 复测方法

```powershell
# 沙箱逐用例（编译一次，然后计时 30 次）
.venv\Scripts\python.exe data\temp\bench_sandbox.py

# 端到端判题（临时数据库，不触碰 data/database.db）
.venv\Scripts\python.exe data\temp\bench_judge_e2e.py

# 测试点扫描
.venv\Scripts\python.exe - <<'PY'
import os, tempfile, time
from app.utils.file_utils import _scan_testcase_files, TESTCASE_LIMIT_KEYS
base = tempfile.mkdtemp(); tc = os.path.join(base, 'data', 'problems', '1', 'testcases')
os.makedirs(tc)
for i in range(1, 201):
    open(os.path.join(tc, f'{i}.in'), 'w').write('1 2\n')
    open(os.path.join(tc, f'{i}.out'), 'w').write('3\n')
limits = {k: 10**9 for k in TESTCASE_LIMIT_KEYS}
t = time.perf_counter(); _scan_testcase_files(tc, limits)
print((time.perf_counter() - t) * 1000, 'ms')
PY
```

## 仍然占主导的成本

- **进程创建/退出**：Windows 上约 7 ms，AppContainer + Job Object 再加约 2 ms。保持
  每用例独立进程是安全属性，不能为了速度合并。
- **首次执行新编译二进制**：Defender 实时扫描约 0.3–0.4 s，发生在第一个测试点；这是
  环境策略，不是框架可以安全绕过的开销。
- **g++ 编译**：约 0.5 s/提交（`-O2`）。如果未来要显著降低端到端延迟，应从这里入手，
  例如预热编译服务或按题目缓存编译产物，但必须保住"提交代码不能逃逸沙箱"。
- **HTTP**：60k 提交、200 题规模下主要页面 1.8–5 ms，暂不是瓶颈。

## 编译参数

AppContainer 内 `GetLongPathName` 对每个系统头文件调用失败且耗时约 3.7 ms，g++
的 include 规范化因此成为最大单项开销（164 个头文件 ≈ 600 ms/次）。
`-fno-canonical-system-headers` 跳过这一步，`-pipe` 省去驱动/汇编器之间的临时文件。
两者只影响诊断信息中的路径拼写，不改变生成代码或优化级别；`-O1`/`-s` 未采用，
因为会改变 TLE 语义或没有收益。

## worker 扩容

`Process.start()` 约 3 ms，真正的 400 ms 是子进程自己的导入，且并发进行。调度器
每个 tick 最多补 4 个 worker，30 人同时提交时约 4 秒达到满宽，而不是 14 秒；
崩溃替换仍保留 5 秒冷却。

## 练习运行缓存

同源码 + 新自定义输入是练习页的常见循环。编译产物（`main.exe` / `.class`）缓存在 Web
进程内存中，键为语言 + 源码哈希 + 语言配置 + 编译器 mtime/size，最多 32 条 / 8 MiB。
实测：首次 557 ms，命中后 27–38 ms（约 15–20×）。判题提交不走此缓存。

## 分发唤醒顺序

dispatcher 过去在 tick 结束后清空唤醒事件，tick 内到达的提交通知会丢失，下一次
`wait(500 ms)` 才被看到。受控 12×6 突发测量：26/72 个任务多等约 540 ms。把
`clear()` 移到 tick 开头后为 0/72；唤醒本身 p50 4.5 ms。

## 静态资源

全部 JS/CSS 共 623 KiB，gzip 后 206 KiB（3.02×）。入口文件通过 `asset_url()` 附加
`?v=<mtime_size>` 后获得一年 immutable 缓存；内容哈希的 `chunks/` 直接 immutable；
未版本化入口保持 `no-cache`，避免升级时入口与 chunk 版本错配。gzip 结果按
文件/mtime 缓存在进程内，首次压缩约 15 ms/文件。

## Linux 沙箱与核心优化基线

- **输出比较器（Comparator）**：`<= 64 KiB` 快速路径 + `< 512 KiB` O(1) 流式比较，较原始实现提速 **240×**。
- **Linux 20 测试点 C++ 批量沙箱（`bwrap` + 静态 `easyoj_shim`）**：总耗时 **14.96 ms**（提速 **32.7×**）；Ubuntu 24.04 / Debian 12 / Fedora 42 / Arch 四发行版 Podman 矩阵全绿（4/4 OK）。
- **Windows 8 测试点 C++ 沙箱**：总耗时 **78.01 ms**（提速 **3.31×**）。
- **代码体量与验证**：核心代码精简 **50.20%**，配套 **241 项 Z3 形式化不变量证明** 与 **117 组自动化回归/属性测试**。

复测：`SANDBOX_ENABLED=1 scripts/bench/bench_sandbox.py`、`python scripts/verify_invariants_z3.py`。
