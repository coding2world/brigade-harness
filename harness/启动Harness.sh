#!/bin/bash
# Brigade Harness v2 启动脚本
#   ./启动Harness.sh          仅本机（前台运行，Ctrl+C 停止）
#   ./启动Harness.sh lan      对局域网开放（前台运行）
#   ./启动Harness.sh daemon   注册为 launchd 常驻服务（开机自启 + 崩溃重启；需在「终端」App 内执行一次）
#   ./启动Harness.sh status   查看运行状态与地址
#   ./启动Harness.sh stop     停止常驻服务
#
# 局域网模式必须走本脚本：它会设置 HARNESS_LAN_OK=1 作为「我知道这意味着什么」的显式确认。
# 直接改 HARNESS_HOST=0.0.0.0 而不带这个确认，服务会拒绝启动（见 harness/app.py 的暴露面守卫）。
cd "$(dirname "$0")" || exit 1

HERE="$(pwd)"
ROOT="$(cd .. && pwd)"
PY="$ROOT/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
PORT="${HARNESS_PORT:-3080}"
LABEL="cn.brigade.harness"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_NUM="$(id -u)"

port_used() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; }

lan_hint() {
  echo "[harness] 访问地址："
  echo "  http://127.0.0.1:${PORT}/"
  for IFACE in en0 en1; do
    IP="$(ipconfig getifaddr "$IFACE" 2>/dev/null)"
    [ -n "$IP" ] && echo "  http://${IP}:${PORT}/   （手机同 WiFi）"
  done
}

write_plist() {
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>app.py</string></array>
  <key>WorkingDirectory</key><string>$HERE</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HARNESS_HOST</key><string>0.0.0.0</string>
    <key>HARNESS_LAN_OK</key><string>1</string>
    <key>HARNESS_PORT</key><string>$PORT</string>
    <key>PATH</key><string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HERE/.runtime/harness.out.log</string>
  <key>StandardErrorPath</key><string>$HERE/.runtime/harness.err.log</string>
</dict>
</plist>
PLIST_EOF
  plutil -lint "$PLIST" >/dev/null || { echo "[harness] plist 校验失败"; return 1; }
  return 0
}

case "$1" in
  daemon)
    if port_used; then
      echo "[harness] 端口 $PORT 已被占用。请先停止前台服务（Ctrl+C / 关闭后台进程）再执行 daemon。"
      exit 1
    fi
    write_plist || exit 1
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null
    if launchctl bootstrap "gui/$UID_NUM" "$PLIST" 2>/dev/null; then
      echo "[harness] 已注册为常驻服务：开机自启、崩溃自动重启，不再依赖终端窗口。"
      sleep 1
      curl -s -o /dev/null -w "[harness] HTTP %{http_code}\n" "http://127.0.0.1:$PORT/api/health"
      lan_hint
      echo "[harness] 日志： $HERE/.runtime/harness.out.log"
    else
      echo "[harness] 注册失败：当前终端缺少 launchd 权限。"
      echo "          请在 macOS 的「终端」App 里执行一次："
      echo "            cd \"$HERE\" && ./启动Harness.sh daemon"
      exit 1
    fi
    ;;
  status)
    if launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
      launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null | grep -E "state =|pid =|last exit code" | sed 's/^/  /'
    else
      echo "  未注册为常驻服务（前台运行时不会出现在这里）"
    fi
    curl -s -o /dev/null -w "  HTTP %{http_code}  http://127.0.0.1:$PORT/\n" "http://127.0.0.1:$PORT/" || true
    lan_hint
    ;;
  stop)
    if launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null; then
      echo "[harness] 常驻服务已停止"
    else
      echo "[harness] 没有正在运行的常驻服务"
    fi
    ;;
  lan)
    export HARNESS_HOST=0.0.0.0
    export HARNESS_LAN_OK=1
    echo "[harness] 局域网模式（前台运行）"
    lan_hint
    echo "[harness] 注意：对同网段所有人开放、无登录校验；用完 Ctrl+C。"
    echo "[harness] 想长期常驻请用： ./启动Harness.sh daemon"
    exec "$PY" app.py
    ;;
  "")
    echo "[harness] 仅本机模式（前台运行）： http://127.0.0.1:$PORT/"
    echo "          手机访问： ./启动Harness.sh lan"
    echo "          长期常驻： ./启动Harness.sh daemon"
    exec "$PY" app.py
    ;;
  *)
    echo "[harness] 未知参数: $1"
    echo "          可用: (空) | lan | daemon | status | stop"
    exit 1
    ;;
esac
