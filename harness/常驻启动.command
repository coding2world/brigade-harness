#!/bin/bash
# 双击本文件即可把 Brigade Harness 注册为常驻服务（开机自启 + 崩溃重启）。
# 服务注册成功后会脱离本窗口继续运行，关闭窗口不影响。
cd "$(dirname "$0")" || exit 1

echo "================================================"
echo " Brigade Harness · 常驻服务注册"
echo "================================================"
echo

# 先清掉可能残留的旧注册
./启动Harness.sh stop >/dev/null 2>&1

if lsof -nP -iTCP:3080 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "检测到 3080 已被占用，先停掉前台的 Harness 进程…"
  OLD="$(lsof -tiTCP:3080 -sTCP:LISTEN 2>/dev/null)"
  if [ -n "$OLD" ]; then
    # 只停止命令行里包含 app.py 的进程，避免误杀
    for pid in $OLD; do
      if ps -p "$pid" -o command= 2>/dev/null | grep -q "app.py"; then
        kill "$pid" 2>/dev/null && echo "  已停止进程 $pid"
      else
        echo "  端口被其它程序占用（PID $pid），请手动处理后再试。"
        echo
        read -r -p "按回车关闭…" _
        exit 1
      fi
    done
    sleep 1
  fi
fi

./启动Harness.sh daemon

echo
echo "================================================"
echo " 如果上面显示「已注册为常驻服务」，就完成了："
echo "   · 开机自动启动"
echo "   · 进程崩溃自动重启"
echo "   · 关闭本窗口不影响服务"
echo
echo " 手机访问：http://192.168.5.8:3080/"
echo " 停止服务：在 harness 目录执行 ./启动Harness.sh stop"
echo "================================================"
echo
read -r -p "按回车关闭本窗口…" _
