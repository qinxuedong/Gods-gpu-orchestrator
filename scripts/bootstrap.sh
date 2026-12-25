#!/usr/bin/env bash
# 一键环境初始化脚本（Linux / macOS）：安装 Python 依赖 + 自动拉取校验底座 + 初始化 .local 配置模板
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

echo "=== 1/3 安装 Python 依赖 ==="
if command -v uv >/dev/null 2>&1; then
  uv sync --extra dev
else
  python3 -m pip install -e ".[dev]"
fi

echo "=== 2/3 安装并校验 llama-swap 底座 ==="
bash "$SCRIPT_DIR/install-llama-swap.sh"

echo "=== 3/3 初始化本机私有配置模板（.local/configs/） ==="
mkdir -p "$REPO_ROOT/.local/configs"
for name in llama-swap gpu-gate; do
  dst="$REPO_ROOT/.local/configs/$name.yaml"
  src="$REPO_ROOT/configs/$name.example.yaml"
  if [[ ! -f "$dst" ]]; then
    cp "$src" "$dst"
    echo "已生成: .local/configs/$name.yaml（请按本机模型路径与显存容量编辑）"
  else
    echo "已保留现有配置: .local/configs/$name.yaml"
  fi
done

echo "初始化完成！编辑 .local/configs/*.yaml 后即可启动。"
