#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="${1:-}"
USE_CN_MIRROR="${USE_CN_MIRROR:-0}"
FORCE_REINSTALL="${FORCE_REINSTALL:-0}"
case "$(uname -m)" in
  x86_64|amd64)
    JDK_ARCH="x64"
    JDK_SHA256="a3af83983fb94dd7d11b13ba2dba0fb6819dc2caaf87e6937afd22ad4680ae9a"
    ;;
  aarch64|arm64)
    JDK_ARCH="aarch64"
    JDK_SHA256="62efc3e83fc9bcd08db7c4f02977328cb3559a54519078d8337314cf025d19b7"
    ;;
  *) echo "Unsupported CPU architecture: $(uname -m)" >&2; exit 1 ;;
esac
JDK_URL_DEFAULT="https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.14%2B7/OpenJDK17U-jdk_${JDK_ARCH}_linux_hotspot_17.0.14_7.tar.gz"

resolve_root() {
  if [[ -n "$PROJECT_ROOT" && -f "$PROJECT_ROOT/run.py" ]]; then
    echo "$PROJECT_ROOT"
    return
  fi
  if [[ -f "./run.py" ]]; then
    pwd
    return
  fi
  if [[ -f "./EasyOJ/run.py" ]]; then
    echo "$(pwd)/EasyOJ"
    return
  fi
  echo "Cannot locate EasyOJ root. Pass path as first argument." >&2
  exit 1
}

verify_sha256() {
  local file="$1"
  local expected="$2"
  local actual=""
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$file" | awk '{print tolower($1)}')"
  elif command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "$file" | awk '{print tolower($1)}')"
  else
    echo "Neither sha256sum nor shasum is available to verify $file." >&2
    return 1
  fi
  if [[ "$actual" != "${expected,,}" ]]; then
    echo "SHA-256 mismatch for $file (expected $expected, got $actual)." >&2
    return 1
  fi
  return 0
}

download_with_fallback() {
  local out="$1"
  local expected_sha256="$2"
  shift 2
  for url in "$@"; do
    echo "Downloading: $url"
    if curl -fL --proto '=https' --tlsv1.2 --connect-timeout 15 --max-time 600 "$url" -o "$out" && verify_sha256 "$out" "$expected_sha256"; then
      return 0
    fi
    rm -f "$out"
    echo "Download or checksum verification failed, trying next source..."
  done
  return 1
}

ROOT="$(resolve_root)"
TOOLCHAIN_DIR="$ROOT/toolchain"
JDK_DIR="$TOOLCHAIN_DIR/jdk"
mkdir -p "$TOOLCHAIN_DIR"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/easyoj-toolchain.XXXXXX")"
STAGING_DIR=""
BACKUP_DIR=""
cleanup_toolchain() {
  if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" && ! -d "$JDK_DIR" ]]; then
    mv "$BACKUP_DIR" "$JDK_DIR" || true
  fi
  [[ -n "$STAGING_DIR" ]] && rm -rf "$STAGING_DIR" || true
  [[ -n "$TMP_DIR" ]] && rm -rf "$TMP_DIR" || true
}
trap cleanup_toolchain EXIT INT TERM

SUDO=""
if [[ "${EUID:-$(id -u)}" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
  SUDO="sudo"
fi

if ! command -v g++ >/dev/null 2>&1; then
  echo "g++ not found, trying to install via apt/dnf/yum..."
  if command -v apt-get >/dev/null 2>&1; then
    ${SUDO:+$SUDO }apt-get update && ${SUDO:+$SUDO }apt-get install -y build-essential
  elif command -v dnf >/dev/null 2>&1; then
    ${SUDO:+$SUDO }dnf install -y gcc gcc-c++
  elif command -v yum >/dev/null 2>&1; then
    ${SUDO:+$SUDO }yum install -y gcc gcc-c++
  else
    echo "No supported package manager found, install g++ manually." >&2
    exit 1
  fi
fi

if ! command -v bwrap >/dev/null 2>&1; then
  echo "bubblewrap (bwrap) not found, trying to install..."
  if command -v apt-get >/dev/null 2>&1; then
    ${SUDO:+$SUDO }apt-get update && ${SUDO:+$SUDO }apt-get install -y bubblewrap
  elif command -v dnf >/dev/null 2>&1; then
    ${SUDO:+$SUDO }dnf install -y bubblewrap
  elif command -v yum >/dev/null 2>&1; then
    ${SUDO:+$SUDO }yum install -y bubblewrap
  else
    echo "Warning: bubblewrap (bwrap) not installed; Linux sandbox requires bwrap." >&2
  fi
fi

if ! command -v prlimit >/dev/null 2>&1; then
  echo "prlimit (util-linux) not found, trying to install..."
  if command -v apt-get >/dev/null 2>&1; then
    ${SUDO:+$SUDO }apt-get update && ${SUDO:+$SUDO }apt-get install -y util-linux
  elif command -v dnf >/dev/null 2>&1; then
    ${SUDO:+$SUDO }dnf install -y util-linux
  elif command -v yum >/dev/null 2>&1; then
    ${SUDO:+$SUDO }yum install -y util-linux
  else
    echo "Warning: prlimit (util-linux) not installed; Linux sandbox requires prlimit." >&2
  fi
fi

EXISTING_JAVAC="$(find "$JDK_DIR" -type f -name javac 2>/dev/null | head -n 1 || true)"
if [[ "$FORCE_REINSTALL" != "1" && -n "$EXISTING_JAVAC" && -x "$EXISTING_JAVAC" ]] && "$EXISTING_JAVAC" -version >/dev/null 2>&1; then
  echo "Existing JDK is healthy ($EXISTING_JAVAC); skipping download (set FORCE_REINSTALL=1 to reinstall)."
else
  JDK_ARCHIVE="$TMP_DIR/jdk.tar.gz"
  JDK_URLS=()
  if [[ "$USE_CN_MIRROR" == "1" ]]; then
    JDK_URLS+=("https://ghfast.top/$JDK_URL_DEFAULT")
    JDK_URLS+=("https://ghproxy.cn/$JDK_URL_DEFAULT")
  fi
  JDK_URLS+=("$JDK_URL_DEFAULT")

  download_with_fallback "$JDK_ARCHIVE" "$JDK_SHA256" "${JDK_URLS[@]}"

  STAGING_DIR="$TOOLCHAIN_DIR/.jdk.staging.$$"
  BACKUP_DIR="$TOOLCHAIN_DIR/.jdk.backup.$$"
  rm -rf "$STAGING_DIR" "$BACKUP_DIR"
  mkdir -p "$STAGING_DIR"
  if ! tar -xzf "$JDK_ARCHIVE" -C "$STAGING_DIR"; then
    rm -rf "$STAGING_DIR"
    echo "Failed to extract JDK archive." >&2
    exit 1
  fi
  if [[ -d "$JDK_DIR" ]]; then
    mv "$JDK_DIR" "$BACKUP_DIR"
  fi
  if mv "$STAGING_DIR" "$JDK_DIR"; then
    rm -rf "$BACKUP_DIR"
  else
    [[ -d "$BACKUP_DIR" ]] && mv "$BACKUP_DIR" "$JDK_DIR"
    rm -rf "$STAGING_DIR"
    echo "Failed to install staged JDK directory." >&2
    exit 1
  fi
fi

GPP_PATH="$(command -v g++)"
BWRAP_PATH="$(command -v bwrap || true)"
PRLIMIT_PATH="$(command -v prlimit || true)"
JAVAC_PATH="$(find "$JDK_DIR" -type f -name javac 2>/dev/null | head -n 1 || true)"

echo
echo "Toolchain setup finished."
echo "ProjectRoot : $ROOT"
echo "g++ path    : $GPP_PATH"
echo "bwrap path  : ${BWRAP_PATH:-<missing>}"
echo "prlimit path: ${PRLIMIT_PATH:-<missing>}"
echo "JDK path    : $JDK_DIR"
echo "javac exists: $([[ -n "$JAVAC_PATH" ]] && echo true || echo false)"

gpp_ver="$("$GPP_PATH" --version)"
printf '%s\n' "${gpp_ver%%$'\n'*}"
if [[ -n "$JAVAC_PATH" ]]; then
  "$JAVAC_PATH" -version
fi

echo
echo "Next step:"
echo "  .venv/bin/python run.py development"
