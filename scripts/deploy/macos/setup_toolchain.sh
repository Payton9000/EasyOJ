#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="${1:-}"
USE_CN_MIRROR="${USE_CN_MIRROR:-0}"
FORCE_REINSTALL="${FORCE_REINSTALL:-0}"
case "$(uname -m)" in
  x86_64|amd64)
    JDK_ARCH="x64"
    JDK_SHA256="bc2e9225d156d27149fc7a91817e6b64f76132b2b81d1f44cb8c90d7497b6ea7"
    ;;
  arm64|aarch64)
    JDK_ARCH="aarch64"
    JDK_SHA256="95bcc8052340394b87644d71a60fb26f31857f4090a7dfee57113e9e0f2dfacb"
    ;;
  *) echo "Unsupported CPU architecture: $(uname -m)" >&2; exit 1 ;;
esac
JDK_URL_DEFAULT="https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.14%2B7/OpenJDK17U-jdk_${JDK_ARCH}_mac_hotspot_17.0.14_7.tar.gz"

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
  if command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "$file" | awk '{print tolower($1)}')"
  elif command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$file" | awk '{print tolower($1)}')"
  else
    echo "Neither shasum nor sha256sum is available to verify $file." >&2
    return 1
  fi
  local expected_lower
  expected_lower="$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]')"
  if [[ "$actual" != "$expected_lower" ]]; then
    echo "SHA-256 mismatch for $file (expected $expected_lower, got $actual)." >&2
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

find_working_cxx() {
  local cand p
  for cand in g++ clang++ g++-16 g++-15 g++-14 g++-13 g++-12; do
    p="$(command -v "$cand" 2>/dev/null || true)"
    if [[ -n "$p" ]] && "$p" --version >/dev/null 2>&1; then
      printf '%s\n' "$p"
      return 0
    fi
  done
  return 1
}

GPP_PATH="$(find_working_cxx || true)"
if [[ -z "$GPP_PATH" ]]; then
  echo "Working C++ compiler not found, trying to install via Homebrew..."
  if command -v brew >/dev/null 2>&1; then
    brew install gcc
    GPP_PATH="$(find_working_cxx || true)"
  else
    echo "Homebrew not found, install Xcode Command Line Tools or g++ manually." >&2
    exit 1
  fi
fi
if [[ -z "$GPP_PATH" ]]; then
  echo "Failed to locate a working C++ compiler after installation." >&2
  exit 1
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

GPP_PATH="$(find_working_cxx)"
JAVAC_PATH="$(find "$JDK_DIR" -type f -name javac 2>/dev/null | head -n 1 || true)"

echo
echo "Toolchain setup finished."
echo "ProjectRoot : $ROOT"
echo "g++ path    : $GPP_PATH"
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
