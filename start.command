#!/bin/bash
# Server Monitor 启动脚本（macOS：在访达中双击本文件即可运行）
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 Python 3，请先安装 Python 3.8+（https://www.python.org/downloads/）后重试。"
  read -r -p "按回车键退出…" _
  exit 1
fi
python3 monitor.py "$@"
