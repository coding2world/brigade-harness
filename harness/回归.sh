#!/bin/bash
# Brigade Harness 一键回归
#   串起 harness/tests 下全部可重复断言，输出 PASS/FAIL 汇总；任一 FAIL 非零退出。
#   H0 阶段先跑既有 4 套 + Gate A；S1 追加迁移/快照/身份数据层验收；
#   Provider 追加 OpenAI / Anthropic 双接口验收；
#   S6 再把权限隔离与 eval 命中率并入这里（PRD FR-19）。
cd "$(dirname "$0")" || exit 1
PY="../venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

# 依赖自检：缺 yaml/httpx 时直接说清楚，而不是抛一堆 Traceback
if ! "$PY" -c "import yaml, httpx" >/dev/null 2>&1; then
  echo "解释器 $PY 缺少依赖（yaml / httpx），请用 brigade/venv 里的 python 运行" >&2
  exit 1
fi

SUITES=(
  "security_check|安全：命令注入 / 审批策略 / MCP / 插件路径"
  "review_loop|主循环：取消 / 并行 / 超时 / 预算"
  "schedules_full|定时任务：CRUD / 触发 / 历史"
  "smoke_final|集成冒烟：装配 / 端点 / 资产完整"
  "gate_a|H0 验收：解释器闸门 / 暴露面 / 工作区 / 单实例"
  "s1_migration|S1 地基：迁移幂等 / 回滚 / 快照恢复 / 身份数据 / 归属"
  "llm_providers|模型接口：OpenAI 兼容 / Anthropic / 工具调用 / 流式 / 试连"
  "ui_smoke|界面冒烟：导航 / 双接口 / 审批风险 / 搜索 / 暗色 / 移动端"
  "routing|自动匹配：剧本+技能路由 / JSON 解析 / 关键词兜底"
)

# schedules_full 需要 3080 上有实例；没有就临时起一个（回归结束停掉，不影响你已开的实例）。
# gate_a / smoke_final 用临时 runtime 隔离，因此不受这个实例的锁影响。
SERVER_PID=""
health_ok() { curl -s -m 1 "http://127.0.0.1:3080/api/health" >/dev/null 2>&1; }
cleanup_server() {
  if [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2>/dev/null
    wait "$SERVER_PID" 2>/dev/null
  fi
}
trap cleanup_server EXIT

if ! health_ok; then
  echo "[prep] 3080 无服务，临时启动一个实例（回归结束自动停止）"
  "$PY" app.py > /tmp/brigade_server_regression.log 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 60); do health_ok && break; sleep 0.5; done
  if ! health_ok; then
    echo "[prep] 服务启动失败，日志 /tmp/brigade_server_regression.log：" >&2
    tail -15 /tmp/brigade_server_regression.log >&2
    exit 1
  fi
fi

FAILED=0
echo "================================================================"
echo " Brigade Harness 回归"
echo "================================================================"

for item in "${SUITES[@]}"; do
  name="${item%%|*}"
  desc="${item#*|}"
  printf "\n[%s] %s\n" "$name" "$desc"
  if "$PY" "tests/${name}.py" > "/tmp/brigade_${name}.log" 2>&1; then
    line="$(grep -oE '[0-9]+/[0-9]+ 通过|ALL PASS' "/tmp/brigade_${name}.log" | tail -1)"
    echo "  PASS  ${line:-通过}"
  else
    FAILED=$((FAILED + 1))
    echo "  FAIL  详见 /tmp/brigade_${name}.log"
    grep -E "^FAIL|Traceback|Error" "/tmp/brigade_${name}.log" | head -5 | sed 's/^/        /'
  fi
done

echo
echo "================================================================"
if [ "$FAILED" -eq 0 ]; then
  echo " 全部通过"
  echo "================================================================"
  exit 0
fi
echo " ${FAILED} 套失败"
echo "================================================================"
exit 1
