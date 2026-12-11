# EasyOJ 隐式不变量清单

本文件把散落在代码和测试里的隐式假设写成可检查的命题，并注明它是如何被保证的：
构造性证明、代码审查、属性测试，还是已经找到的反例。新增安全性或判题逻辑时，
先在这里追加命题，再写实现。

标记：

- **证明**：由构造或封闭的取值域保证，不依赖抽样。
- **属性测试**：`tests/unit/test_invariants_property.py` 中的随机/穷举检查。
- **反例**：曾经不成立，已修复或明确记录为“不是缺陷”。

## INV-1 沙箱进程逐个用例隔离

**命题**：每个测试点都在新的进程、新的 Job Object、同一个 AppContainer 身份中运行；
上一个用例无法通过进程内存或句柄把状态留给下一个用例。工作区目录在一次提交内是
共享的，所以文件系统状态**不**隔离（这是有意的：编译产物要跨用例复用）。

**保证（证明）**：`SandboxRunner.run` 每次调用都执行 `_create_job_object` +
`_spawn_appcontainer_process`；进程在创建时通过 `PROC_THREAD_ATTRIBUTE_JOB_LIST`
加入 Job Object，随后 `_verify_process_in_job` 用 `IsProcessInJob` 复核。复核失败时
进程被立即终止并返回 `SystemError`，不会“无限制地继续跑”。

## INV-2 资源上限只由内核强制，采样器只负责记账

**命题**：内存、进程数、CPU 时间三个上限必须由 Job Object 强制；用户态采样器缺失、
延迟或卡住都不能让进程越过上限。CPU 上限是**每进程**的
（`JOB_OBJECT_LIMIT_PROCESS_TIME` + `PerProcessUserTimeLimit`），整棵进程树的硬边界
由父进程的墙钟超时兜底。

**保证（证明）**：`_create_job_object` 设置 `JOB_OBJECT_LIMIT_PROCESS_TIME`、
`JOB_OBJECT_LIMIT_PROCESS_MEMORY` / `JOB_OBJECT_LIMIT_JOB_MEMORY`、
`JOB_OBJECT_LIMIT_ACTIVE_PROCESS`。若 pywin32 不提供内存标志，函数关闭句柄并抛
`SandboxError`，判题失败关闭（fail-closed）。`_MemoryMonitor` 的峰值来自
`QueryInformationJobObject(PeakJobMemoryUsed)`，不再遍历系统进程。

**性质**：`test_sandbox_resource_limits.py` 断言 Job 设置；`test_job_sample_*`
断言读取的是内核记账且异常时返回 `None`（由 job_usage 兜底）。

## INV-3 输出与工作区配额

**命题**：单个测试点写出的 stdout/stderr 不会超过 `MAX_OUTPUT_SIZE`；工作区文件数
和字节数超过配额时判 `OLE`。

**保证**：`_read_handle` 在读取端截断并标记 `truncated`；`_workspace_usage` 每次
扫描都统计实际大小，`_WorkspaceMonitor` 触发 `on_limit` 终止进程。扫描失败按
“超限”处理（`return ..., True`）。

## INV-4 测试点必须成对

**命题**：判题循环看到的每个编号都有 `.in` 和 `.out`；缺一半是数据错误，不是 0 分。

**保证（证明）**：`_scan_testcase_files` 先聚合 `pairs[number][extension]`，循环中
`if '.in' not in pair or '.out' not in pair: raise TestcaseDataError`；`execute_judge`
只遍历这一次扫描的结果，不再做第二次独立扫描。

## INV-5 删除与读取路径的包含关系

**命题**：`cleanup_dir(path)` 只会删除 `data/temp` 本身或其严格子路径；测试点目录
及其所有祖先不得是符号链接/重解析点。

**保证（属性测试）**：`test_cleanup_dir_only_deletes_inside_the_temp_root` 用随机
路径验证 `rmtree` 只收到包含在 temp 根内的路径。`_require_regular_file` 与
`_is_reparse_or_symlink` 在**读取**测试点的路径上拒绝链接；`cleanup_dir` 本身不做
重解析点检查（它只删除 temp 下的工作区，不读取内容）。

## INV-6 限流器的两个边界

**命题**：

1. 同一 key（大小写、首尾空白归一化后）在固定窗口内最多允许 `max_events` 次。
2. `_states` 的条目数永远不超过 `max_entries`。

**保证（属性测试）**：`test_bounded_window_limiter_allows_exactly_the_limit_per_key`
验证第 1 条；`test_bounded_window_limiter_never_exceeds_entry_budget` 验证第 2 条。
注意第 2 条为了有界内存会淘汰最旧 key，因此“每 key 上限”只在未被淘汰的 key 上成立；
这是明确的时间/空间权衡，不是缺陷。

登录失败锁定：`test_login_limiter_locks_only_for_the_lockout_window` 验证锁定恰好持续
`lockout_seconds`，且成功登录清除状态。

## INV-7 资源预留守恒

**命题**：任意时刻 `reserved_memory_mb` / `reserved_processes` 等于未释放 token 之和；
释放两次或释放未知 token 不改变计数；预留永远不超过预算。

**保证（属性测试）**：`test_host_guard_reservations_conserve_capacity` 随机执行
预留/释放序列并在每一步核对等式与上界。

## INV-8 判题 worker 数量有界

**命题**：`1 <= JUDGE_WARM_WORKERS <= MAX_JUDGE_WORKERS <= JUDGE_WORKER_CAP <= 256`，且
`JudgePolicy.max_workers` 遵守同一上限。启动时只创建 `JUDGE_WARM_WORKERS` 个进程，其余按
`Queued + Dispatched` 队列深度由 `_ensure_live_workers` 逐个补充；空闲主机不再为每个
逻辑 CPU 常驻一个约 75 MB 的进程。

**反例（已修复）**：`judge_worker_limits(cpu_count=2, environ={'MAX_JUDGE_WORKERS':
'999999999999999999999', 'JUDGE_WORKER_CAP': <同样巨大>})` 曾返回
`10^21` 个 worker。`MAX_WORKER_LIMIT = 256` 现在同时钳制配置解析和 `JudgePolicy`，
属性测试 `test_worker_limits_are_always_positive_and_bounded` 覆盖该反例。

## INV-9 分页参数

**命题**：对任意查询字符串，`page >= 1` 且 `1 <= per_page <= max_per_page`，返回值是
真正的 `int`（不是 `bool`）。

**保证（属性测试）**：`test_pagination_always_returns_bounded_integers`。

## INV-10 比较器是等价关系的商映射

**命题**：`compare` 自反、对称；忽略行尾空白、多余空行和 CRLF/LF 差异；**不**忽略
行内空白。

**保证（属性测试）**：`test_comparator_is_reflexive_symmetric_and_ignores_trailing_whitespace`
与 `test_comparator_does_not_erase_internal_whitespace`。

**记录的反例（不是缺陷）**：`'\r\r\n'` 归一化后是两行，而 `'\r\n'` 是一行。属性测试
最初假设“把 `\n` 全部替换成 `\r\n` 不改变判定”，对已经含有 `\r` 的文本不成立；
`'\r\r\n'` 在语义上确实是两个换行（CR + CRLF），比较器行为正确，测试已收窄到纯 LF
文本。

## INV-11 目录加固在每个提交内只做一次

**命题**：同一 `(目录, AppContainer SID)` 在同一个提交的多个测试点之间只应用一次
限制性 DACL；缓存不跨提交共享，新的工作区必须重新加固。

**保证（属性测试）**：`test_hardening_is_applied_once_per_directory_and_sid`。
`Executor.hardened_paths` 的生命周期就是一次 `execute_judge`，因此不存在跨提交复用
旧 ACL 的窗口。

## INV-12 监控线程可以立即停止

**命题**：`_MemoryMonitor.stop()` / `_WorkspaceMonitor.stop()` 的返回时间与采样间隔
无关；停止不会被 `sleep(interval)` 拖延。

**反例（已修复）**：停止前每个用例最多等待一个 25–50 ms 的采样间隔，直接进入上报的
运行时间。`stop()` 现在设置 `Event`，采样使用 `Event.wait(interval)`。属性测试
`test_monitor_stop_wakes_a_sleeping_sampler_immediately` 使用 5 秒间隔并要求 0.5 秒内
返回。

## INV-13 资源令牌与活动任务一一对应

**命题**：`_task_reservations` 中的每个 token 都对应一个 `Queued/Dispatched/Running`
任务；同一个任务最多持有一个 token；任务回到 `Queued`（重试）时旧 token 必须先释放。

**反例（已修复）**：worker 侧失败重试把任务改回 `Queued`，但调度器为上一次尝试预留的
token 仍在计数。预留预算恰好等于 `required × max_workers`，因此每个 worker 重试一次就
会耗尽预算，`can_dispatch` 拒绝后续所有提交，直到队列超时把任务判失败。
`_release_requeued_task_reservations()` 在每次分发前回收状态为 `Queued` 的任务令牌，
写入新令牌前也先释放同 id 的旧令牌。

另外两条边界：预留后、令牌写入 `_task_reservations` 之前的任何异常（例如 SQLite
`database is locked`）必须立即 `release`；`stop()` 在分发中途生效时也不能留下令牌。
CAS 失败（rowcount 0）时**不**释放令牌——同一任务可能已被重新分发并持有新令牌，
释放会误伤新执行者。预留之后的每一步（CAS UPDATE、commit、入队、记账）都在
`try/finally` 中，任何异常或 `KeyboardInterrupt` 都会释放尚未记账的令牌；`stop()`
在分发中途生效时同样释放。

**回归测试**：`test_retried_task_reclaims_its_reservation_and_is_redispatched`、
`test_dispatch_releases_reservation_when_the_claim_commit_fails`。

## INV-14 启动恢复是全量的

**命题**：一次 `_reconcile_persisted_tasks()` 之后，不存在 `{Dispatched, Running}` 的
任务，也不存在没有活动任务的 `{Pending, Queued}` 提交；重复执行不再改变任何行。
`submit_judge_task` 在引擎停止或 worker 重启窗口内仍然写入持久 `Queued` 任务并返回
成功：数据库行才是队列真相，multiprocessing 队列只是唤醒信号。

**反例（已修复）**：`Pending` 提交（提交已 commit、但在入队前崩溃或 `ensure_dir` 失败）
不属于任何恢复分支，会永远停在 `Pending` 且没有任务。

**回归测试**：`test_startup_reconciles_pending_submission_that_never_reached_the_queue`
（并验证幂等）。

## INV-15 终态吸收

**命题**：`Completed` / `Failed` 是吸收态；看门狗、死 worker 清理和 worker 自身的完成
写入都只能在前置状态仍匹配时生效，不能把已经完成的任务改回 `Queued`。

**反例（已修复）**：`_cleanup_stale_tasks` 先 SELECT 一批超过阈值的任务，再逐个写回。若
worker 在这两步之间提交了 `Completed`（提交状态 `AC`），扫描器会把任务写回 `Queued`、
把提交改回 `Queued` 并清零指标，随后重复评测；第二次若环境抖动，正确的 `AC` 会变成
`Failed`。

**修复**：`handle_task_failure(..., expected_status=..., expected_worker_id=...)` 用一条
`UPDATE ... WHERE id=? AND status=? [AND worker_id=?]` 完成转换，rowcount 为 0 时回滚并
放弃；`_cleanup_stale_tasks` 的 `Queued`/`Dispatched` 分支和 worker 的 `Completed`
提升同样改为条件更新。CAS 失败时不释放资源令牌——行现在归另一个执行者所有。

**回归测试**：`test_watchdog_does_not_overwrite_a_task_completed_mid_sweep` 在扫描中途
提交 `Completed`+`AC`，断言扫描结束后仍是 `Completed`/`AC`。

## INV-16 目录扫描只做一次 stat

**命题**：扫描 N 个测试点文件的系统调用次数是 O(N)，且每个文件只 stat 一次；符号链接
/重解析点在读取前被拒绝。

**反例（已修复）**：`_scan_testcase_files` 先 `os.listdir`，再对每个名字 `lstat` +
`os.path.islink`（第二次 stat），`_is_reparse_or_symlink` 在已有 lstat 结果时仍重复
检查。200 对测试点扫描 39 ms → 1.9 ms（约 20×）；启动保留清理 5000 个日志文件
695 ms → 11 ms（约 62×）。同 mtime 批量文件曾因排序比较 `DirEntry` 抛 `TypeError`，
已改为按 `(mtime, name)` 排序并补回归测试。

## INV-17 空闲 worker 有界

**命题**：启动时进程数等于 `JUDGE_WARM_WORKERS`（≥1），运行中不超过
`min(MAX_JUDGE_WORKERS, max(JUDGE_WARM_WORKERS, Queued+Dispatched))`；每个调度 tick
最多补 4 个，全部 worker 都死亡时退避 5 秒，死亡进程在每个 tick 被清出列表。
worker 名字使用单调递增计数器，清理死进程后绝不复用仍存活进程的名字
（死 worker 清理按名字匹配）。`is_running` 为真时即使当前无存活 worker 也接受提交：
任务进入持久队列，由 dispatcher 按需补 worker；直接判 Failed 会因提交没有 task 行而
永远无法恢复。

**回归测试**：`test_worker_pool_is_warm_not_eager_and_grows_with_queue_depth`。
默认 32 核主机从 32×75 MB 常驻降为 4 个热进程；每个 tick 最多补 4 个，30 人突发
约 4 秒达到满宽。重试计数在 SQL 中自增并带 `retry_count < max_retries` 守卫，
避免陈旧快照绕过上限（`test_retry_count_is_monotone_and_capped`）。

## INV-18 管理页只列出可解析的测试点

**命题**：`/admin/problem/<id>/testcases` 对任意文件名都不返回 5xx；只列出
`<正整数>.in` + `<正整数>.out` 成对存在且为普通文件的条目。

**反例（已修复）**：手工放入 `sample.in` 时 `int(x.split('.')[0])` 抛 `ValueError`，
整个页面 500。回归测试 `test_testcase_page_ignores_non_numeric_files`。

## INV-19 练习编译缓存只命中等价输入

**命题**：练习运行缓存只保存成功编译的产物；键包含缓存 epoch、语言、源码 SHA-256、
完整语言配置和编译器可执行文件的路径/修改时间/大小；条目数和总字节数有上限；
Java 源码任一行以 `package` 开头时不缓存（产物在子目录，扁平快照不完整）。
快照在读取每个文件前先检查大小，单个超过 8 MiB 的文件不会整体读入内存。

**保证**：`PracticeRunService._compile_key/_snapshot_artifacts/_store_artifacts`；
`test_practice_run_reuses_compiled_artifacts_for_identical_source` 验证相同源码只编译
一次、不同源码重新编译。缓存仅在 Web 进程内存中，不进入判题路径，也不落盘。
实测同源码第二次运行 557 ms → 27–38 ms。

## INV-20 分发唤醒不丢失

**命题**：在 dispatcher tick 执行期间到达的 `notify_new_task()` 必须保留到下一次
`wait()`，不能让提交额外等待一个 500 ms 轮询周期。

**反例（已修复）**：`_dispatcher_loop` 在 tick 结束后才 `clear()` 事件。tick 内
（查询/提交/入队）到达的通知被清除，实测 12×6 突发中有 26/72 个任务因此等待约
540 ms；把 `clear()` 移到 tick 开头后为 0/72。

**回归测试**：`test_notify_during_a_dispatch_tick_survives_into_the_wait`。

## INV-21 Python 语法错误是编译错误

**命题**：Python 源码无法 `compile()` 时判 `CE`，而不是运行后判 `RE`；判题与练习
两条路径都执行这次不执行的语法检查。

**反例（已修复）**：`execute_judge` 只对 cpp/java 调用 `Compiler.compile`，Python
的 `def bad_func()` 直接进入执行，被记为 RE。`Compiler.compile` 现在对 Python 做
内置 `compile(source, path, 'exec')`（不执行代码），`execute_judge`/practice 均调用。

**回归测试**：`test_python_syntax_error_is_a_compile_error`、
`test_python_valid_source_passes_syntax_check`、
`test_python_syntax_error_is_ce`。

## INV-22 静态资源缓存只对版本化 URL 长期有效

**命题**：`/static/<path>` 的响应只在以下两种情况携带
`Cache-Control: public, max-age=31536000, immutable`：
1. 查询参数 `v` 等于文件当前的 `(st_mtime_ns, size)`；
2. 归一化（`posixpath.normpath` + 反斜杠替换）后的路径位于
   `vendor/codemirror/chunks/`。

其余入口文件（`site.css`、`easyoj-editor.js`、`code_workspace.js`）返回 `no-cache`，
升级后浏览器不会拿旧入口去加载新 chunk。带 gzip 的响应设置 `Vary: Accept-Encoding`、
`gzip;q=0` 时不下发压缩体、压缩 `mtime=0` 保证 ETag 与字节稳定；
`If-None-Match` 返回 304。文件在 stat 后消失/不可读时回退到明文响应，不返回 500。

**回归测试**：`tests/integration/test_static_assets.py`（6 项，含路径穿越 404）。
实测全部 JS/CSS 体积 623 KiB → 206 KiB（3.02×）。

## INV-23 Linux 判题沙箱与 Windows 对等

**命题**：Linux 上每个测试点在 bubblewrap 用户命名空间中运行：
1. `/usr`、`/lib`、`/lib64`、`/bin`、`/sbin` 和显式工具链目录只读；**不**绑定
   `/opt`（生产部署常位于 `/opt/easyoj`，整树绑定会泄露 `.env`、数据库和答案），
   仓库、数据库和用户主目录不可见；
2. 工作区是唯一可写绑定，`/tmp` 是每次运行新建的 tmpfs；
3. `--unshare-all` 移除网络、PID、IPC、UTS 命名空间，并在 bwrap >= 0.8 支持时加
   `--unshare-user --disable-userns --assert-userns-disabled` 禁止沙箱内再建用户
   命名空间；`--clearenv` 后只注入 `PATH/HOME/TMPDIR/LANG`（Python 另加
   `PYTHONNOUSERSITE`）；
4. `prlimit --cpu=N:N`、`--as=M:M`、`--fsize=S:S` 设置硬限制；CPU 是每进程的，
   监控器再按整棵进程树累计 CPU 并在超过时间限制时杀树；Java 依赖 `-Xmx` 与 RSS
   监控；墙钟由父进程强制；`/tmp` 和 `/dev/shm` 都是带 `--size` 的 tmpfs（未限额
   tmpfs 的 shmem 不计入 RSS）；输出超限会立即杀进程并返回 OLE，SIGXFSZ 也映射
   为 OLE；
5. 工作区字节/文件数、输出大小、进程数超过配额时终止并返回 OLE/RE；
6. 没有 `bwrap`、`prlimit`、`psutil`、`bwrap >= 0.7`（探测包含 `--size`），或
   一次性 `--unshare-all` 探测失败时，`is_supported()` 为假，判题返回
   `SystemError`（fail-closed），`/healthz` 返回 503。

平台选择在 `app/judge/sandbox_backend.py`：Windows → AppContainer/Job Object，
Linux → bubblewrap，其他平台 → 不支持。macOS 可运行 Web/练习，但没有判题沙箱。

**回归测试**：`tests/unit/test_sandbox_linux.py`（私有根、越界读取、墙钟 TLE、
网络不可达、命令包含 `--unshare-all/--bind/--ro-bind`）。实测 Ubuntu 24.04 上
C++、Java、Python 提交均 AC；读数据库被 `FileNotFoundError` 拒绝，外网连接
`OSError`。

## INV-24 重判只针对终态提交

**命题**：管理端和 `/judge/rejudge` 拒绝 `Queued/Dispatched/Running` 任务；重判终态
提交时清空 `time_used/memory_used/test_case_passed/test_case_total/judged_at/error_message`
并删除旧判题日志；入队失败时恢复原状态、指标和旧任务行（含 `debug_log_path`）。

**反例（已修复）**：重判删除活动任务会让旧沙箱继续运行、新任务丢失；入队失败只恢复
`status`/`judged_at`，页面显示 Queued 配旧指标；旧日志被当成新尝试的日志展示。
`/judge/rejudge` 在未提交的 DELETE 事务里调用 `submit_judge_task`，嵌套会话等待
SQLite 写锁 30 秒并把 AC 改成 Failed。

**回归测试**：`test_admin_rejudge_refuses_a_running_task`、
`test_admin_rejudge_clears_previous_metrics_and_log`、
`test_rejudge_enqueue_failure_never_leaves_pending_orphan`（503、恢复 AC 与旧任务）。

## INV-25 worker 身份在引擎实例内唯一

**命题**：worker 名称包含引擎进程 PID 和随机实例 id；上一进程被强杀留下的孤儿
worker 不能匹配新引擎的 `worker_id`，其完成 CAS 必须失败。worker 的领取/提交写入
在 try 内，任何异常都 rollback，不能留下 rollback-only 会话。

**反例（已修复）**：Windows `process.terminate()` 不触发 atexit，spawn worker 成为
孤儿；新引擎从 `JudgeWorker-0` 重新编号，孤儿完成 CAS 可匹配新 worker，提交旧判定。
领取失败（SQLite busy）在 try 外会让 worker 以 `PendingRollbackError` 永久空转。

**回归测试**：真实引擎冒烟（3 个并发 C++ 提交 AC，worker 名称含实例 id）；
`tests/unit/test_judge_engine_dispatch.py` 的领取/重试测试。

## INV-26 一个数据库只有一个判题引擎

**命题**：`JudgeEngine.start()` 先获取按数据库 URI 哈希命名的 OS 文件锁；同一数据库
（同一主机）上第二个引擎必须失败关闭，不能执行 `_reconcile_persisted_tasks` 或分发
任务。锁文件锚定在数据库文件旁（`<db>.engine.lock`），不同 `BASE_DIR` 的同一数据库
也共享租约。锁在 `stop()` 且**没有存活 worker** 时释放；有存活 worker 时先
terminate 并再次 join，仍存活则保留租约（宁可下次启动失败，也不让两个进程写同一批
任务）。启动恢复失败会重试 3 次（0.5s/1s 退避）；`start_service` 在 `stop()` 返回
False 时退出而不是继续重试；dispatcher 启动异常也释放租约。进程崩溃时由内核释放锁。

**反例（已修复）**：`start_service.py` 在 `serve()` 失败后重试并创建第二个 app，
`FLASK_RELOADER=1` 的父子进程也各有一个引擎；第二个引擎会把第一个引擎正在 Running
的任务改回 Queued（无 CAS），造成重复沙箱、旧结果覆盖和 2 倍资源预算。

**回归测试**：`tests/unit/test_engine_lease.py`（独占/可重入/释放）、
`test_second_engine_on_the_same_database_refuses_to_start`。Linux VM 上实测第二个
引擎返回 False。

## INV-27 判题日志按尝试隔离

**命题**：日志文件名为
`submission_<id>_<task_id>_<retry_count>_<time_ns>.json`（纳秒后缀保证崩溃重启后
同一 task/retry 也不会覆盖）；写入先写 `.tmp` 再 `os.replace`；任务行的
`debug_log_path` 只在 `id/status='Running'/worker_id/retry_count` 全部匹配时更新。
重判用精确前缀（`submission_<id>.json`、`submission_<id>_*.json`、`*.json.tmp`）
清理，不能误删 `submission_10_*`。

**反例（已修复）**：僵尸 worker 与重判后的新尝试共用 `submission_<id>.json`，旧结果
截断新日志；`debug_log_path` 按 submission_id 无条件写入，重判后仍指向旧尝试。

**回归测试**：`test_judge_log_is_attempt_scoped_and_only_linked_by_its_owner`；
`test_admin_rejudge_clears_previous_metrics_and_log`。

## INV-28 心跳只属于当前尝试

**命题**：每个测试点后的心跳是一次 CAS：
`WHERE id AND status='Running' AND worker_id=? AND retry_count=?`。rowcount 为 0
表示任务已被看门狗/重判/新一轮尝试接管，worker 立即返回 `Superseded`，不得继续写
提交结果或心跳。

**反例（已修复）**：僵尸 worker 的 ORM 心跳只写 `last_heartbeat_at`，会把 Queued
任务的看门狗时钟一直刷新，导致 stale-queue 兜底永不触发；重判/重启后还可能作用到
复用 rowid 的新任务行。

**回归测试**：`test_judge_log_is_attempt_scoped_and_only_linked_by_its_owner`
覆盖 CAS 失败；真实引擎冒烟覆盖正常心跳。

## INV-29 判题期间测试点不可变

**命题**：只要存在针对该题目的 `Queued/Dispatched/Running` 任务，管理端拒绝上传或
删除测试点；判题扫描的用例集合在整个任务期间保持不变。

**反例（已修复）**：判题先扫描目录、再逐个读取；管理员在运行中删除第 5 个用例会让
读取抛 `TestcaseDataError` → `SystemError` 重试，或静默让同一份代码按不同的用例集
判定。上传同理。

**回归测试**：`test_testcase_delete_is_refused_while_the_problem_is_judging`、
`test_testcase_upload_is_refused_while_the_problem_is_judging`。

## INV-30 主机压力暂停不转化为批量失败

**命题**：`dispatch_pause_reason` 非空（CPU/内存不足或指标不可用）时，看门狗不把
`Queued` 任务判失败，而是刷新其 `last_heartbeat_at`；暂停结束后任务继续排队。

**反例（已修复）**：暂停期间调度器不认领任务、也不刷新心跳；360 秒后 stale-queue
看门狗把全班排队提交改成 `Failed`，学生页面只显示英文常量。

**回归测试**：`test_host_pause_refreshes_queued_age_instead_of_failing_submissions`。

## INV-31 健康检查统计 worker 进程

**命题**：`/healthz` 的 judge 就绪条件只统计存活的 worker **进程**，dispatcher 线程
本身不能让就绪为真；`SANDBOX_ENABLED` 时还要求沙箱后端可用。

**反例（已修复）**：`engine.workers` 同时包含 dispatcher 线程，所有 worker 进程死亡
时 `/healthz` 仍返回 200，部署器/管理员误以为判题正常。

**回归测试**：`test_healthz_is_not_ready_when_only_the_dispatcher_thread_survives`、
`test_healthz_is_not_ready_when_the_sandbox_backend_is_unavailable`。
