#!/usr/bin/env sh
# Server Monitor 启动脚本（Linux / macOS 通用）
cd "$(dirname "$0")" || exit 1
if command -v python3 >/dev/null 2>&1; then
  exec python3 monitor.py "$@"
elif command -v python >/dev/null 2>&1; then
  exec python monitor.py "$@"
else
  echo "未找到 Python 3，请先安装 Python 3.8+ 后重试。" >&2
  exit 1
fi
