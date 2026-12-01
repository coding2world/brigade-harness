#!/bin/bash
# Brigade Harness v2 启动脚本
#   ./启动Harness.sh          仅本机访问（127.0.0.1:3080）
#   ./启动Harness.sh lan      对局域网开放（手机同 WiFi 可访问）
#
# 局域网模式必须走本脚本：它会设置 HARNESS_LAN_OK=1 作为「我知道这意味着什么」的显式确认。
# 直接改 HARNESS_HOST=0.0.0.0 而不带这个确认，服务会拒绝启动（见 harness/app.py 的暴露面守卫）。
cd "$(dirname "$0")" || exit 1
PY="../venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi
echo "使用解释器: $PY"

if [ "$1" = "lan" ]; then
  export HARNESS_HOST=0.0.0.0
  export HARNESS_LAN_OK=1
  PORT="${HARNESS_PORT:-3080}"
  echo "[harness] 局域网模式，手机请连同一 WiFi 后访问："
  for IFACE in en0 en1; do
    IP="$(ipconfig getifaddr "$IFACE" 2>/dev/null)"
    [ -n "$IP" ] && echo "  http://${IP}:${PORT}/"
  done
  echo "[harness] 注意：该模式对同网段所有人开放，且当前版本没有登录校验。"
  echo "[harness]       用完请 Ctrl+C 停止，或改回 ./启动Harness.sh（仅本机）。"
elif [ -n "$1" ]; then
  echo "[harness] 未知参数: $1"
  echo "          可用: ./启动Harness.sh        仅本机"
  echo "                ./启动Harness.sh lan    局域网"
  exit 1
else
  echo "[harness] 仅本机模式： http://127.0.0.1:3080/"
  echo "          手机访问请改用： ./启动Harness.sh lan"
fi

exec "$PY" app.py
