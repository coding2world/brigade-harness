"""成本账本：模型定价、用量累加、预算闸门与全局汇总。

状态落盘在 ``ctx.runtime_dir/cost.json``，结构为 ``{"tasks": {task_id: Cost}}``，
写盘统一走 :func:`core.util.atomic_write_json`，保证并发下的原子替换。
字段严格对齐 ``specs/01-黄金契约.md`` §1 的 Cost 定义。
"""
from __future__ import annotations

import math
import threading
from pathlib import Path
from typing import Any

from core import util
from core.context import Context


class BudgetExceeded(Exception):
    """任务成本超出预算时抛出。

    ``loop`` 会用 ``except Exception`` 统一捕获并 emit ``error`` 事件，
    因此该异常在本模块内定义，不依赖任何跨模块导入。
    """


# 定价表：USD / 1M tokens -> (输入单价, 输出单价)
PRICING: dict[str, tuple[float, float]] = {
    "deepseek-flash": (0.14, 0.28),
    "deepseek-v4-pro": (1.0, 2.0),
}
# 未知模型回退到统一定价
DEFAULT_PRICING: tuple[float, float] = (0.5, 1.5)

_PER_MILLION = 1_000_000
# Cost 中必须是整数的字段
_INT_FIELDS: tuple[str, ...] = ("prompt_tokens", "completion_tokens", "total_tokens", "calls")


def _safe_int(value: Any) -> int:
    """脏数据（None / 字符串 / NaN / 负数）安全收敛为非负整数。"""
    try:
        number = int(value)
        return number if number > 0 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _safe_float(value: Any) -> float:
    """脏数据安全收敛为非负有限浮点数。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(number) or number < 0:
        return 0.0
    return number


def _safe_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _pricing(model: str) -> tuple[float, float]:
    """按模型名返回 ``(输入单价, 输出单价)``，未知模型按默认定价。"""
    return PRICING.get(model, DEFAULT_PRICING)


class CostLedger:
    """成本账本领域对象，由 :class:`OrchestratorImpl` 持有并复用。"""

    def __init__(self, ctx: Context, path: Path) -> None:
        self.ctx: Context = ctx
        self.path: Path = Path(path)
        # record / start 是「读盘 -> 累加 -> 写盘」的复合操作；原子写只保证
        # 单次替换不撕裂，无法防止并发下的 read-modify-write 丢更新。
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 存储
    def _load(self) -> dict[str, Any]:
        """安全读取账本；结构异常或字段脏数据一律就地规整，保证后续读写不抛。"""
        data = util.read_json(self.path, {"tasks": {}})
        if not isinstance(data, dict):
            return {"tasks": {}}
        raw_tasks = data.get("tasks")
        if not isinstance(raw_tasks, dict):
            data["tasks"] = {}
            return data
        clean: dict[str, Any] = {}
        for task_id, cost in raw_tasks.items():
            if not isinstance(cost, dict):
                continue
            row = dict(cost)
            row["task_id"] = str(row.get("task_id") or task_id)
            for key in _INT_FIELDS:
                row[key] = _safe_int(row.get(key))
            row["budget_usd"] = _safe_float(row.get("budget_usd"))
            row["usd"] = _safe_float(row.get("usd"))
            row["exceeded"] = _safe_bool(row.get("exceeded"))
            clean[str(task_id)] = row
        data["tasks"] = clean
        return data

    def _save(self, data: dict[str, Any]) -> None:
        """原子写盘（先写临时文件再 os.replace）。"""
        util.atomic_write_json(self.path, data)

    # ------------------------------------------------------------------ 构造
    @staticmethod
    def new_cost(task_id: str, budget_usd: float = 0.0) -> dict[str, Any]:
        """生成一份符合黄金契约的空 Cost。"""
        return {
            "task_id": task_id,
            "budget_usd": float(budget_usd),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "usd": 0.0,
            "calls": 0,
            "exceeded": False,
        }

    @staticmethod
    def _budget_from(cfg: dict[str, Any]) -> float:
        """从配置快照读取全局默认预算 ``execution.budget_usd``。"""
        try:
            return float((cfg.get("execution") or {}).get("budget_usd") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _fill_defaults(cost: dict[str, Any]) -> None:
        """为旧数据补齐缺失字段，避免 KeyError。"""
        baseline = CostLedger.new_cost(str(cost.get("task_id") or ""), float(cost.get("budget_usd") or 0.0))
        for key, value in baseline.items():
            cost.setdefault(key, value)

    def default_budget(self) -> float:
        """重新读盘取最新全局预算，保证「改设置立即生效」。"""
        return self._budget_from(self.ctx.config())

    # ------------------------------------------------------------------ 写入
    def start(self, task_id: str, budget_usd: float | None = None) -> dict[str, Any]:
        """初始化账本（幂等）。

        - 不存在：按 ``budget_usd``（None 时取 config 默认）新建。
        - 已存在：仅同步预算，**不重置**已累计的 token / usd / calls。
        """
        with self._lock:
            data = self._load()
            tasks: dict[str, Any] = data["tasks"]
            cost = tasks.get(task_id)
            if not isinstance(cost, dict):
                budget = self.default_budget() if budget_usd is None else float(budget_usd or 0.0)
                cost = self.new_cost(task_id, budget)
                tasks[task_id] = cost
            else:
                self._fill_defaults(cost)
                if budget_usd is not None and float(budget_usd or 0.0) > 0:
                    cost["budget_usd"] = float(budget_usd)
            self._save(data)
            return dict(cost)

    def record(self, task_id: str, usage: dict[str, Any]) -> dict[str, Any]:
        """累加一次 LLM 用量并原子落盘，返回更新后的 Cost 副本。

        ``usage`` 可含 ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``
        / ``model``；``model`` 缺省时取当前配置里的 ``llm.model``。
        整个读-改-写过程在锁内完成，保证并发调用不丢累加。
        """
        with self._lock:
            data = self._load()
            tasks: dict[str, Any] = data["tasks"]
            cost = tasks.get(task_id)
            if not isinstance(cost, dict):
                cost = self.new_cost(task_id, self.default_budget())
                tasks[task_id] = cost
            else:
                self._fill_defaults(cost)

            usage = usage if isinstance(usage, dict) else {}
            cfg = self.ctx.config()
            model = str(usage.get("model") or (cfg.get("llm") or {}).get("model") or "")
            in_rate, out_rate = _pricing(model)
            try:
                prompt = int(usage.get("prompt_tokens") or 0)
                completion = int(usage.get("completion_tokens") or 0)
                total = int(usage.get("total_tokens") or (prompt + completion))
            except (TypeError, ValueError, OverflowError):
                prompt = completion = total = 0

            delta_usd = (prompt * in_rate + completion * out_rate) / _PER_MILLION
            cost["prompt_tokens"] = int(cost.get("prompt_tokens") or 0) + prompt
            cost["completion_tokens"] = int(cost.get("completion_tokens") or 0) + completion
            cost["total_tokens"] = int(cost.get("total_tokens") or 0) + total
            cost["usd"] = round(float(cost.get("usd") or 0.0) + delta_usd, 10)
            cost["calls"] = int(cost.get("calls") or 0) + 1
            budget = float(cost.get("budget_usd") or 0.0)
            if budget > 0 and cost["usd"] > budget:
                cost["exceeded"] = True

            self._save(data)
            return dict(cost)

    def finalize(self, task_id: str) -> dict[str, Any]:
        """成本封账：确保最终累计值已落盘（不删除 worktree）。"""
        return self.start(task_id)

    # ------------------------------------------------------------------ 读取
    def check(self, task_id: str) -> None:
        """预算闸门：超预算时抛出 :class:`BudgetExceeded`。"""
        cost = self._load()["tasks"].get(task_id)
        if not isinstance(cost, dict):
            return
        budget = float(cost.get("budget_usd") or 0.0)
        used = float(cost.get("usd") or 0.0)
        if budget > 0 and (cost.get("exceeded") or used > budget):
            raise BudgetExceeded(
                f"任务 {task_id} 成本超预算：已用 {used:.6f} USD / 预算 {budget:.6f} USD"
            )

    def summary(self) -> dict[str, Any]:
        """全局汇总：``total_usd`` / ``total_tokens`` / ``tasks`` / ``exceeded``。"""
        tasks = self._load()["tasks"]
        rows = [c for c in tasks.values() if isinstance(c, dict)]
        total_usd = sum(float(c.get("usd") or 0.0) for c in rows)
        total_tokens = sum(int(c.get("total_tokens") or 0) for c in rows)
        exceeded = sum(1 for c in rows if c.get("exceeded"))
        return {
            "total_usd": round(total_usd, 10),
            "total_tokens": total_tokens,
            "tasks": len(rows),
            "exceeded": exceeded,
        }

    def tasks(self) -> list[dict[str, Any]]:
        """按 ``usd`` 降序返回全部 Cost 副本。"""
        rows = [dict(c) for c in self._load()["tasks"].values() if isinstance(c, dict)]
        return sorted(rows, key=lambda c: float(c.get("usd") or 0.0), reverse=True)
