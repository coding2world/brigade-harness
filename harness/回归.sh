#!/bin/bash
# Brigade Harness 一键回归
#   串起 harness/tests 下全部可重复断言，输出 PASS/FAIL 汇总；任一 FAIL 非零退出。
#   H0 阶段先跑既有 4 套 + Gate A；S6 把权限隔离与 eval 命中率并入这里（PRD FR-19）。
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
)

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
