#!/bin/bash
# Brigade 一键启动
cd "$(dirname "$0")" || exit 1

if [ ! -x venv/bin/python ]; then
  echo "虚拟环境不存在，正在创建…"
  python3 -m venv venv
  venv/bin/pip install -q fastapi "uvicorn[standard]" httpx pyyaml python-multipart mcp
fi

echo "Brigade 启动中…"
echo "打开浏览器访问 http://127.0.0.1:8765"
echo "按 Ctrl+C 停止"
exec venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8765
