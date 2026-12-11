# EasyOJ on Linux

EasyOJ is developed on Windows, where judging uses an AppContainer and a Job
Object. This page describes the supported Linux setup: the same Flask app,
SQLite database and judge engine, with a bubblewrap sandbox for submissions.

## Requirements

- Linux with user namespaces enabled and **bubblewrap >= 0.7** (Ubuntu 24.04+,
  Debian 12+, Fedora 38+, Arch current; tested on all four). Ubuntu 22.04 ships
  bwrap 0.6, which lacks `--size`; `scripts/verify_linux.py` will refuse it.
- Python 3.10 or newer (3.10, 3.11, 3.12 and 3.13 are covered by the test matrix)
- `g++` for C++, a JDK for Java, and `bubblewrap` for the sandbox
- `prlimit` (util-linux; on Alpine it is in `util-linux-misc`)
- On ARM64, use the distro JDK or `scripts/deploy/linux/setup_toolchain.sh`,
  which selects the aarch64 Temurin build from `uname -m`; 32-bit ARM is not
  covered

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip build-essential default-jdk \
                    bubblewrap util-linux rsync curl
```

Fedora: `sudo dnf install -y python3 python3-pip gcc-c++ java-21-openjdk-devel bubblewrap util-linux`.
Arch: `sudo pacman -S --needed python python-pip base-devel jdk-openjdk bubblewrap util-linux`.
Alpine: `apk add python3 py3-pip g++ openjdk17-jdk bubblewrap util-linux-misc py3-psutil`
(or install `python3-dev musl-dev` if pip must build psutil from source; the pinned
psutil 7.2.2 publishes musllinux and aarch64 wheels).

## Install and run

```bash
git clone <this repository> easyoj
cd easyoj
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python init_db.py
.venv/bin/python scripts/verify_linux.py
.venv/bin/python run.py development
```

`run.py production` uses Waitress and requires a `SECRET_KEY` of at least 32
characters in the environment or `.env`.

The toolchain paths are discovered automatically on Linux (`g++`, `javac`,
`java` from `PATH`, the project `.venv` interpreter). `toolchain/` and
`runtime/` are optional: put a JDK or Python there only when the host does not
provide one.

## Sandbox

`app/judge/sandbox_linux.py` runs every testcase inside a bubblewrap user
namespace:

- read-only `/usr`, `/lib`, `/lib64`, `/bin`, `/sbin` and explicit toolchain
  directories (not `/opt`; deployments commonly live in `/opt/easyoj`, so
  binding it would expose `.env`, the database and test answers); no access to
  the repository or the database
- the per-submission workspace is the only writable bind mount
- `--unshare-all` removes the network, PID, IPC and UTS namespaces
- `prlimit` enforces CPU time and address space (Java relies on `-Xmx` plus the
  RSS watcher), and the parent enforces the wall clock
- output and workspace quotas are checked by the same monitors as Windows

If `bwrap` is missing the judge fails closed with `SystemError`; set
`SANDBOX_ENABLED=0 JUDGE_REQUIRE_SANDBOX=0` only on a trusted development host.

Verify isolation yourself:

```bash
.venv/bin/python -m pytest tests/unit/test_sandbox_linux.py -q
```

## systemd

`scripts/deploy/linux/easyoj.service` is a template. Create the service user and
make `data/` writable first:

```bash
sudo useradd --system --home /opt/easyoj --shell /usr/sbin/nologin easyoj
sudo chown -R easyoj:easyoj /opt/easyoj/data
sudo chmod -R go-rwx /opt/easyoj/data /opt/easyoj/.env
```

The unit sets `UMask=0077`, `ProtectSystem=strict`, a `MemoryMax` ceiling and an
`io_uring` syscall filter. Adjust `MemoryHigh/MemoryMax` to the host; without a
cgroup ceiling, tmpfs/shmem written by a case is not charged to its RSS.

On Ubuntu 23.10+/24.04, AppArmor may block unprivileged user namespaces. If
`bwrap --unshare-all --ro-bind / / -- /bin/true` fails, load the distro's
`bwrap-userns-restrict` profile (or set
`kernel.apparmor_restrict_unprivileged_userns=0`); `scripts/verify_linux.py`
reports the host as unsupported until then. Do not install bwrap setuid: the
unit's `NoNewPrivileges=true` blocks the setuid fallback.

Copy the unit to
`/etc/systemd/system/easyoj.service`, adjust `User`, `WorkingDirectory` and the
environment file, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now easyoj
journalctl -u easyoj -f
```

## Differences from Windows

- The Windows GUI launcher (`启动 EasyOJ.bat`) and `scripts/deploy/windows`
  are Windows-only; use `run.py`/systemd on Linux.
- AppContainer/Job Object tests skip on Linux (`tests/unit/test_sandbox_*.py`
  keep the Windows assertions for Windows runs).
- Log and temp retention, backups, SQLite WAL and the judge queue behave the
  same; paths use `data/` under the repository.

## Test matrix (VM verification)

Web/unit full-suite matrix (unit + integration + e2e + safety, psutil 7.2.2 wheels).
Sandbox coverage is a separate column: the default `TestingConfig` disables the
sandbox, so a green row does not by itself prove bwrap works on that image.

| Family | Images | Python |
|---|---|---|
| Ubuntu | 22.04, 24.04 | 3.10, 3.12 |
| Debian | 12 (bookworm), 13 (trixie) | 3.11, 3.13 |
| Fedora | 41, 42 | 3.13 |
| Arch | current | 3.13 |
| Alpine (musl) | current | 3.13 |
| openSUSE | Tumbleweed, Leap 15.6 | 3.13, 3.11 |
| RHEL clones | AlmaLinux 9, Rocky 9, Oracle 9 | 3.11 |
| Amazon Linux | 2023 | 3.11 |
| Kali | rolling | 3.14 |
| Python images | 3.10-slim, 3.11-slim, 3.12-slim | 3.10–3.12 |

Sandbox tests (10 cases, including nested-userns denial and output limits) pass
on Ubuntu 24.04, Debian 12, Fedora 42, Arch and Alpine (run with
`--privileged` containers in the matrix). Ubuntu 22.04 ships bwrap 0.6.1, which
lacks `--size`; `is_supported()` returns False and the judge fails closed with a
configuration error instead of RE/CE. The test matrix therefore has two
columns: web/unit green everywhere, sandbox green only where bwrap >= 0.7 is
available.

ARM64 (emulated): unit suite passes on Debian 12 and Alpine, and on
`python:3.12-slim`, with the aarch64 psutil wheel. A real ARM64 host is still
recommended for an end-to-end judge test.

Windows-only tests are skipped. Run `scripts/verify_linux.py` on any new
distribution before deploying.

## Sandbox limits (Linux)

`/tmp` and `/dev/shm` are sized tmpfs mounts (default: max(64 MiB, submission
memory limit)); `prlimit` sets hard CPU/address-space/file-size limits and the
monitor also kills a process tree whose aggregate CPU or RSS exceeds the limit.
Output over `MAX_OUTPUT_SIZE` is reported as OLE and stops the run. For stronger
memory accounting than tmpfs/RSS, run the service in a cgroup v2 slice with
`MemoryMax=` (systemd) — bwrap itself does not create a cgroup.
