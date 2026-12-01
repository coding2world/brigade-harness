#!/bin/bash
# Brigade Harness v2 启动脚本
#   ./启动Harness.sh          仅本机访问（127.0.0.1:3080）
#   ./启动Harness.sh lan      对局域网开放（手机同 WiFi 可访问）
cd "$(dirname "$0")" || exit 1
PY="../venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi
echo "使用解释器: $PY"

if [ "$1" = "lan" ]; then
  export HARNESS_HOST=0.0.0.0
  PORT="${HARNESS_PORT:-3080}"
  echo "[harness] 局域网模式，手机请连同一 WiFi 后访问："
  for IFACE in en0 en1; do
    IP="$(ipconfig getifaddr "$IFACE" 2>/dev/null)"
    [ -n "$IP" ] && echo "  http://${IP}:${PORT}/"
  done
else
  echo "[harness] 仅本机模式： http://127.0.0.1:3080/"
  echo "          手机访问请改用： ./启动Harness.sh lan"
fi

exec "$PY" app.py
