# EasyOJ

[English](README_EN.md) · 中文

EasyOJ 是一个基于 Flask 的轻量级在线评测系统，面向学校局域网环境。支持编程作业布置、课堂竞赛和本地练习。界面提供中英文切换，登录用户可以从题目页面直接运行 C++、Java 或 Python 代码。首次运行导入内置题库（30 道练习题，每题 10 个测试点）以及一道示例 A+B。

## 快速开始

双击项目根目录下的 **启动 EasyOJ.bat**。

首次运行会自动完成所有准备工作：创建项目内的 `.venv` 虚拟环境、安装本地的 MinGW、JDK 和 Python 提交运行时，生成 `SECRET_KEY`。全程不需要修改系统 `PATH`，不需要预装全局编译器。首次安装会探测官方源和多个国内镜像的速度，再从最快的源下载 MinGW、JDK 和 Python 运行时（SHA-256 校验失败则按测速结果依次回退），合计约 400MB；网络很慢时可能超过一小时。若第一次被中断，再次双击本文件会继续补齐工具链。

首次启动会先准备工具链，再自动打开本机浏览器里的配置页（只监听 127.0.0.1，教室里其他电脑打不开）。右上角可以切中文：

<img src="docs/images/setup-zh.png" alt="本机首次配置页（中文）" width="720">

按下面的顺序填写：

| 顺序 | 设置项 | 说明 |
| --- | --- | --- |
| 1 | 管理员用户名 | 登录后台的账号，默认 `admin`。 |
| 2 | 管理员邮箱 | 默认 `admin@oj.local`。 |
| 3 | 站点名称 | 显示在页面标题和导航栏，例如班级名或学校名。 |
| 4 | 端口 | 默认 5000；若该端口被占用，页面会提示改用其他端口。 |
| 5 | 管理员密码 | 至少 8 个字符，自行设置后不会打印或丢失。 |
| 6 | 再输入一次密码 | 两次必须一致。 |

学生自行注册与登录时，用户名会自动去除首尾空白并进行 NFKC 与不区分大小写规范化；规范化后须为 **3–32** 个字符，仅限小写字母、数字、`.`、`-` 或 `_`。

点「完成配置」之后才会初始化数据库并导入内置题库。导入会改写仓库里的 `data/problems/` 测试点文件，这是正常现象，不必提交。

<img src="docs/images/setup-done.png" alt="配置已保存" width="720">

之后每次启动直接进入服务状态，并打印局域网地址。用刚才设的账号登录；顶栏是你填的站点名称（下图里的名字只是示例）：

<img src="docs/images/login.png" alt="登录页" width="720">

后台能看到内置题库（30 道练习 + 示例 A+B）：

<img src="docs/images/admin-dashboard.png" alt="管理后台" width="720">

用 A+B 验收判题：正确代码应是 Accepted，故意提交 `print(0)` 应是 Wrong answer。

<p>
<img src="docs/images/submission-ac.png" alt="A+B 正确提交为 Accepted" width="48%">
<img src="docs/images/submission-wa.png" alt="A+B 错误提交为 Wrong answer" width="48%">
</p>

没有桌面环境时（例如通过 SSH 远程访问），在项目根目录运行：

```powershell
py -3 scripts\launcher.py start
```

控制台会打印本机配置页地址，用浏览器打开即可。不要把配置页端口转发到局域网。所有配置保存在 `.env` 文件中，后续可直接编辑修改。

服务启动后会在后台运行，关闭窗口不会停止。双击 **停止 EasyOJ.bat** 可停止服务。只需系统中安装了 Python 3.10 或更高版本；启动器会在缺失时自动提示安装方式。

教室安装完成后，用下面这条检查本地工具链和沙箱（不要加 `--dev`，教室环境没有 Ruff 和 pytest）：

```powershell
.\.venv\Scripts\python.exe scripts\verify_windows.py --safe
```

## 部署助手（可选）

如需开机自启、自动备份和通知区图标：

```powershell
.\.venv\Scripts\python.exe scripts\deploy\windows\deploy_gui.py
```

也可以在部署助手窗口中通过 **Repair toolchain** 重新下载编译器。这条路径**不会**创建管理员账号。首次配置请双击 **启动 EasyOJ.bat**，在浏览器里设定密码。

在同一局域网的其他电脑上打开 `http://<本机IP>:5000` 即可访问。请在 Windows 防火墙中限制为校内网段，不要暴露到公网。

## Linux 部署

EasyOJ 同样可以在 Linux 上运行（Ubuntu 24.04、Debian 12、Fedora 42、Arch 均已验证）。
判题使用 bubblewrap 用户命名空间隔离文件系统与网络，`prlimit` 限制 CPU/地址空间，支持编译静态批量执行器 `easyoj_shim` 以实现单次容器复用多测试点评测（20 测试点 C++ 评测提速 **32.7×**），Python 3.10–3.13 都在测试矩阵内：

```bash
sudo apt install -y python3 python3-venv build-essential default-jdk bubblewrap util-linux
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
gcc -static -O2 -Wall -Wextra -s -o app/judge/easyoj_shim app/judge/easyoj_shim.c  # 可选：启用批量沙箱加速
.venv/bin/python init_db.py
.venv/bin/python scripts/verify_linux.py
.venv/bin/python run.py production
```

完整的 systemd、沙箱和发行版说明见 [docs/LINUX_DEPLOYMENT.md](docs/LINUX_DEPLOYMENT.md)，详细性能评测见 [docs/PERFORMANCE.md](docs/PERFORMANCE.md)。

## 后台静默运行

部署助手窗口提供了日常操作控制：

- **开机自启** 在开机登录时自动在后台启动服务，不需要管理员权限。使用 `pythonw.exe` 运行，不会弹出命令行窗口。再次点击可取消自启。
- **最小化到托盘** 将窗口隐藏到通知区而不关闭服务；关闭窗口的行为相同。双击通知区图标可恢复窗口。
- **立即备份** 立刻生成一次数据库备份。

服务还会自动备份：启动时备份一次（距上次不足 20 小时则跳过），之后每天备份一次。备份保存在 `data/backups/` 目录，最多保留 14 份。备份使用 SQLite `VACUUM INTO`，服务运行中无需停机，且备份文件一致可靠。**直接复制 `database.db` 并不等价**——在 WAL 模式下，已提交的数据分散在数据库文件和 `-wal` 侧车文件中。

如偏好命令行，等价操作：

```powershell
.\.venv\Scripts\python.exe scripts\deploy\windows\autostart.py status
.\.venv\Scripts\python.exe scripts\deploy\windows\autostart.py enable
.\.venv\Scripts\python.exe scripts\deploy\windows\autostart.py disable
.\.venv\Scripts\python.exe scripts\backup_now.py
```

也可以通过 `autostart.py enable --method scheduled-task` 注册为计划任务，这样服务在任何人登录前就会启动，但需要管理员权限运行。

管理后台的 **判题状态** 页面显示服务运行状况——判题引擎状态、运行时长、待评测数量以及上次备份时间。无窗口启动的日志记录在 `data/logs/service.log` 中。

详见 [docs/WINDOWS_DEPLOYMENT.md](docs/WINDOWS_DEPLOYMENT.md)（中文）或 [docs/WINDOWS_DEPLOYMENT_EN.md](docs/WINDOWS_DEPLOYMENT_EN.md)（English）了解备份、防火墙、沙箱和故障恢复的详细说明。

## 安全模型与形式化验证

生产环境的判题在 Windows AppContainer + Job Object 或 Linux bubblewrap 沙箱不可用时会拒绝执行（fail-closed）。每个提交进程有 CPU 时间、内存、进程数、输出大小、工作区容量、工作区文件数和超时限制，并统一处理 C++/Java/Python OOM（归类为 `MLE`）。提交代码使用项目内的绝对路径，禁止网络访问，启动方式为 `shell=False`。Web 端启用严格内容安全策略（`script-src 'self'; style-src 'self' 'nonce-...'`，零 `'unsafe-inline'`，每请求独立 nonce）、CSRF 保护、登录速率限制与会话令牌校验。核心安全、并发与判题不变量均已固化为 Z3 形式化证明（`scripts/verify_invariants_z3.py`，241 项全通过）。

## 开发与验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\verify_invariants_z3.py
.\.venv\Scripts\ruff.exe check app scripts tests problem_bank
.\.venv\Scripts\python.exe scripts\verify_windows.py --safe --dev
```

导入或修复内置题库，然后进行一场隔离的竞赛演练（5 个用户并发注册和提交）：

```powershell
.\.venv\Scripts\python.exe scripts\seed_problem_bank.py
.\.venv\Scripts\python.exe scripts\demo_automated_contest.py --timeout-seconds 20
```

安全负载测试仅执行有界 GET 请求：

```powershell
.\.venv\Scripts\python.exe tests\load\safe_load_test.py
```

## 前端编辑器资源

题目页面使用项目本地的 CodeMirror 6 编辑器，提供语法高亮、自动补全、代码片段、括号匹配、代码折叠、搜索和多光标编辑功能。`app/static/vendor/codemirror/` 下的生成文件随 EasyOJ 一起分发，正常 Windows 部署不需要 Node.js 或网络连接。

开发者如需重新构建编辑器包，本地需安装 Node.js 20+ 和 pnpm：

```powershell
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend test
pnpm --dir frontend run build
```

请勿将本地资源替换为 CDN 链接；学生提交代码和编辑器流量必须保持在局域网内。

## 新增语言支持

在 `app/judge/languages.py` 中注册参数向量格式的编译/运行配置，在 Windows 部署层添加工具链的绝对路径，并补充单元测试和沙箱安全测试。不要使用 shell 命令字符串拼接，也不要静默降级为无沙箱的生产执行。
