#!/bin/bash
# FirScan macOS 启动器
# 首次运行会自动创建 venv 并安装依赖（约 1-2 分钟），之后秒开。

set -e
cd "$(dirname "$0")"

VENV=".venv"
PY_SCRIPT="firscan.py"

# --- 找一个带 tkinter 的 Python（Homebrew 版默认不带 Tk）---
find_python() {
  for p in \
    "$HOME/miniforge3/bin/python3" \
    "$HOME/anaconda3/bin/python3" \
    /opt/homebrew/bin/python3.13 \
    /opt/homebrew/bin/python3.12 \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    /usr/bin/python3
  do
    if [ -x "$p" ] && "$p" -c "import tkinter" >/dev/null 2>&1; then
      echo "$p"; return 0
    fi
  done
  return 1
}

if [ ! -d "$VENV" ]; then
  PY="$(find_python)" || {
    echo "❌ 没找到带 tkinter 的 Python。"
    echo "   Homebrew 用户请先执行: brew install python-tk@3.12"
    exit 1
  }
  echo "使用解释器: $PY"
  "$PY" -m venv "$VENV"
  "$VENV/bin/pip" install --quiet --upgrade pip
  "$VENV/bin/pip" install --quiet -r requirements.txt
  echo "依赖安装完成。"
fi

exec "$VENV/bin/python" "$PY_SCRIPT" "$@"
