# Windows 局域网部署

[English](WINDOWS_DEPLOYMENT_EN.md) · 中文

本部署方案面向一台普通 Windows 电脑、服务可信的学校局域网。它不能代替虚拟机或面向公网加固的服务。日常管理 OJ 时不要使用管理员账户登录 Windows，也不要把 5000 端口暴露到公网。

## 首次安装

教室里的默认做法是双击根目录的 **启动 EasyOJ.bat**：首次运行会先准备工具链，再打开本机浏览器中的配置页（管理员用户名、密码、邮箱、站点名称、端口；只监听 127.0.0.1），提交后才初始化数据库。工具链会先对官方源和多个国内镜像测速，再从最快的源下载（校验失败则按测速顺序回退；传输中断会断点续传，假 ZIP 会被丢弃）。若 5000 已被其他程序占用，配置页会提示改用别的端口，启动器不会把别人的实例当成自己已经启动。启动器超时为 3 小时。中途失败后再次启动会继续补齐缺失的编译器，不会因为已经有 `.venv` 而跳过。

如果还没有项目内的 `.venv`，也可以只借用本机 Python 一次来创建它；之后应用依赖、学生提交用的嵌入式 Python、MinGW 和 JDK 都放在项目目录里。`.venv` 只运行网站，不用来执行不受信任的学生代码。

需要开机自启、托盘和修工具链时，再打开部署助手：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe scripts\deploy\windows\deploy_gui.py
```

选择 **Repair toolchain** 只会补齐编译器和 `.venv`，**不会**创建管理员。首次开户请用 **启动 EasyOJ.bat** 的浏览器配置页。可以重复执行修复；不会修改系统 PATH。仅修复工具链时，仍可使用旧的 `setup_toolchain.ps1`。
学生用户名必须是 **3–32** 个字符，仅限小写字母、数字、`.`、`-` 或 `_`；注册页用户名旁有说明。
CodeMirror 编辑器已经编译在 `app/static/vendor/codemirror/`，部署不需要下载编辑器代码，也不需要 Node.js。Node 和 pnpm 只给开发者重建这些已入库的静态资源。

## 启动与日常运行

```powershell
.\scripts\deploy\windows\start_easyoj.ps1
```

或双击 **启动 EasyOJ.bat**。停止服务用 **停止 EasyOJ.bat**。

生产模式使用 Waitress，监听 `0.0.0.0:5000` 供局域网访问，并默认先启动 4 个判题 Worker，再按队列深度扩展到逻辑 CPU 数量（可用 `JUDGE_WARM_WORKERS` 和 `MAX_JUDGE_WORKERS` 调整）。本机自测时可设 `EASYOJ_HOST=127.0.0.1`。服务**不会**绑定 80 或 443（需要管理员权限和 TLS）。启动器会打印 `0.0.0.0:5000` 以及 RFC1918 教室地址；会忽略回环、链路本地、Cloudflare WARP（`198.18.0.0/15`）、CGNAT（`100.64.0.0/10`），并且在已有物理网卡时忽略 Hyper-V / Docker / WSL 虚拟网卡。请把 Windows 防火墙规则限制在校园网段。

生产判题要求 Windows AppContainer 和 Job Object。任一能力或本地工具链缺失时，代码会被拒绝执行，而不会在无沙箱下降级运行。对学生提交不要设置 `JUDGE_REQUIRE_SANDBOX=0`。

每份提交限制：源码 64 KB、捕获输出 64 KB、运行 20 秒、内存 512 MB、工作区 64 MB、工作区文件 1024 个。非管理员每分钟最多 30 次提交，这是共享教室机上的保守值。可用内存低于 1 GB 时调度器会暂停，避免把主机换到死机。判题 Worker 和沙箱进程以低于正常的优先级运行：空闲时仍可占满 CPU，桌面和网站需要时可以抢占；提交无法把自己提升到 HIGH/REALTIME。只有在你还希望 CPU 高负载时暂停调度，才把 `JUDGE_HOST_MAX_CPU_PERCENT` 设到 100 以下。队列、全局并发和每用户并发上限会在耗尽主机前拒掉多余任务。网页练习运行默认再限制为同时 1 个进程、5 秒。

## 备份与恢复

先停服务，把 `data/database.db` 和 `data/problems/` 拷到离线备份，再启动。`.env` 含会话密钥，不要公开。
双击 **启动 EasyOJ.bat** 的首次安装使用配置页里设定的管理员密码。部署助手不再生成一次性临时管理员密码。需要受控的初始密码时可在网页里自行填写。之后用管理后台重置流程发放临时密码。重置页标记为 `no-store`，并强制对方下次改密。

## 安全验证

教室安装的 `.venv` 只含 `requirements.txt`，没有 Ruff 和 pytest。`--safe` 只检查本地工具链和 AppContainer 沙箱：

```powershell
.\.venv\Scripts\python.exe scripts\verify_windows.py --safe
```

开发机装了 `requirements-dev.txt` 时，加上 `--dev` 才会跑 compileall、Ruff 和 pytest：

```powershell
.\.venv\Scripts\python.exe scripts\verify_windows.py --safe --dev
```

竞赛演练和有界负载测试使用临时数据库：

```powershell
.\.venv\Scripts\python.exe scripts\demo_automated_contest.py --timeout-seconds 20
.\.venv\Scripts\python.exe tests\load\safe_load_test.py --duration 10 --users 4 --workers 2 --max-requests 20
```

竞赛演练使用隔离的临时库、两个判题 Worker、五个并发用户。负载命令只做有界 GET，超过 30 秒、12 用户、2 Worker 或 100 请求会被拒绝。判题压测需要运维明确决定，上课期间不要跑。
