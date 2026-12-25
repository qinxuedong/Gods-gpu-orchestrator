#!/usr/bin/env bash
# 一键安装并校验 llama-swap 底座（Linux / macOS）
# 优先从本仓库 GitHub Releases 拉取随仓分发包，未命中时自动回退至上游官方 Releases。
set -euo pipefail

VERSION="${LLAMA_SWAP_VERSION:-v286}"
BUNDLE_TAG="${BUNDLE_RELEASE_TAG:-v0.2.0}"
BUNDLE_REPO="${BUNDLE_REPO:-qinxuedong/Gods-gpu-orchestrator}"
UPSTREAM_REPO="${UPSTREAM_REPO:-mostlygeek/llama-swap}"

VER_NUM="${VERSION#v}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BIN_DIR="$REPO_ROOT/bin"
TARGET_DIR="$BIN_DIR/llama-swap-$VERSION"
TARGET_BIN="$TARGET_DIR/llama-swap"

if [[ -x "$TARGET_BIN" && "${1:-}" != "--force" ]]; then
  echo "已存在 llama-swap ${VERSION}: $TARGET_BIN"
  exit 0
fi

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
RAW_ARCH="$(uname -m)"
case "$RAW_ARCH" in
  x86_64|amd64) ARCH="amd64" ;;
  arm64|aarch64) ARCH="arm64" ;;
  *) echo "不支持的 CPU 架构: $RAW_ARCH" >&2; exit 1 ;;
esac

ASSET="llama-swap_${VER_NUM}_${OS}_${ARCH}.tar.gz"
SUMS="llama-swap_${VER_NUM}_checksums.txt"

mkdir -p "$BIN_DIR" "$TARGET_DIR"
ARCHIVE_PATH="$BIN_DIR/$ASSET"
SUM_PATH="$BIN_DIR/$SUMS"

download_pair() {
  local base_url="$1"
  echo "尝试拉取: $base_url/$ASSET"
  curl -fsSL --retry 3 -o "$SUM_PATH" "$base_url/$SUMS" || return 1
  curl -fL --retry 3 -o "$ARCHIVE_PATH" "$base_url/$ASSET" || return 1
  return 0
}

if ! download_pair "https://github.com/$BUNDLE_REPO/releases/download/$BUNDLE_TAG"; then
  echo "本仓库 Release 未命中当前平台资产，自动回退至上游官方 Release..."
  download_pair "https://github.com/$UPSTREAM_REPO/releases/download/$VERSION"
fi

EXPECTED="$(grep "  $ASSET$" "$SUM_PATH" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')"
if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL="$(sha256sum "$ARCHIVE_PATH" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')"
else
  ACTUAL="$(shasum -a 256 "$ARCHIVE_PATH" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')"
fi

if [[ -z "$EXPECTED" || "$EXPECTED" != "$ACTUAL" ]]; then
  rm -f "$ARCHIVE_PATH"
  echo "SHA256 校验失败! 期望=$EXPECTED 实际=$ACTUAL" >&2
  exit 1
fi

echo "SHA256 校验通过: $ACTUAL"
tar -xzf "$ARCHIVE_PATH" -C "$TARGET_DIR"
chmod +x "$TARGET_BIN"
echo "llama-swap 安装就绪: $("$TARGET_BIN" --version)"
