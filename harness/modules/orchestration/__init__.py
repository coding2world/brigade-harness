"""orchestration 模块入口：orders / mise / worktree / cost 的调度中枢。

实现 ``core.protocols.Orchestrator`` 的全部方法，导出 ``create(ctx) -> OrchestratorImpl``。
仅依赖 ``core`` 与标准库，不 import 任何其它 ``modules.*``。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from core import util
from core.context import Context
from core.protocols import Orchestrator

from .cost import BudgetExceeded, CostLedger
from .orders import OrdersStore
from .worktree import WorktreeManager

__all__ = ["create", "OrchestratorImpl", "BudgetExceeded"]


class OrchestratorImpl(Orchestrator):
    """调度中枢：组合 orders / cost / worktree 三个领域对象并对外暴露统一接口。"""

    def __init__(self, ctx: Context) -> None:
        self.ctx: Context = ctx
        runtime = Path(ctx.runtime_dir)
        self._orders = OrdersStore(runtime / "orders.json")
        self._cost = CostLedger(ctx, runtime / "cost.json")
        self._worktree = WorktreeManager(ctx, runtime / "worktrees.json", runtime / "worktrees")

    # ------------------------------------------------------------------ 内部
    def _emit(self, task_id: str, event: str, data: dict[str, Any]) -> None:
        """安全发事件：任何失败都不得影响主流程。"""
        if not task_id:
            return
        try:
            self.ctx.emit(task_id, event, data)
        except Exception:  # noqa: BLE001
            pass

    def _budget_of(self, task: dict[str, Any], fallback: float) -> float:
        """取任务预算；未设置（0 / 非法）时回退到全局默认。"""
        try:
            budget = float(task.get("budget_usd") or 0.0)
        except (TypeError, ValueError):
            budget = 0.0
        return budget if budget > 0 else fallback

    # ------------------------------------------------------------------ orders
    def list_orders(self) -> list[dict[str, Any]]:
        """按优先级降序、创建时间倒序返回订单列表。"""
        return self._orders.list()

    def get_order(self, oid: str) -> dict[str, Any] | None:
        """按 id 取订单，不存在返回 ``None``。"""
        return self._orders.get(oid)

    def create_order(self, data: dict[str, Any]) -> dict[str, Any]:
        """新建订单并补齐 id / stages / current_stage / created_at。"""
        return self._orders.create(data)

    def advance(self, oid: str) -> dict[str, Any]:
        """推进订单当前阶段，全部完成时返回 ``done=True``。"""
        return self._orders.advance(oid)

    # ------------------------------------------------------------------ mise
    def mise(self, tasks: list[dict[str, Any]]) -> dict[str, Any]:
        """生成 noodle 式上下文快照（任务概况 + 订单阶段 + 成本 + 可注入文本）。"""
        generated_at = util.now()
        counts = {"running": 0, "paused": 0, "done": 0}
        # 只接受 list/tuple：非可迭代或字符串 / dict 不应被误遍历或抛 TypeError
        rows = tasks if isinstance(tasks, (list, tuple)) else []
        for task in rows:
            if not isinstance(task, dict):
                continue
            status = str(task.get("status") or "").lower()
            if status in ("running", "queued"):
                counts["running"] += 1
            elif status == "paused":
                counts["paused"] += 1
            elif status in ("completed", "failed", "cancelled", "done"):
                counts["done"] += 1

        orders = self._orders.rows()
        summary = self._cost.summary()
        cost = {"total_usd": summary.get("total_usd", 0.0), "tokens": summary.get("total_tokens", 0)}

        lines = [
            "## Mise 快照",
            f"- 生成时间：{generated_at}",
            f"- 任务：进行中 {counts['running']} / 暂停 {counts['paused']} / 已结束 {counts['done']}",
            f"- 订单：{len(orders)} 个",
            f"- 成本：{cost['total_usd']:.6f} USD / {cost['tokens']} tokens",
        ]
        if orders:
            lines.append("- 订单进度：")
            for row in orders:
                lines.append(f"  - [{row['id']}] {row['title']} → {row['stage']}")
        return {
            "generated_at": generated_at,
            "tasks": counts,
            "orders": orders,
            "cost": cost,
            "text": "\n".join(lines),
        }

    # ------------------------------------------------------------------ worktree
    async def prepare(self, task: dict[str, Any]) -> dict[str, Any]:
        """任务就绪：初始化成本账本 + 按需创建 git worktree（失败不抛，返回 error）。"""
        task = task or {}
        task_id = str(task.get("id") or "")
        if task_id:
            try:
                budget = self._budget_of(task, self._cost.default_budget())
                self._cost.start(task_id, budget)
            except Exception:  # noqa: BLE001  成本初始化失败不阻断 worktree
                pass

        try:
            result = await self._worktree.prepare(task)
        except Exception as exc:  # noqa: BLE001  任何异常都降级为 error 字段
            result = {"worktree_path": None, "error": str(exc)}

        if result.get("worktree_path"):
            self._emit(
                task_id,
                "worktree",
                {"path": result["worktree_path"], "reused": bool(result.get("reused"))},
            )
        return result

    async def finish(self, task: dict[str, Any]) -> None:
        """收尾：成本封账，保留 worktree 供用户合并 / 查看。"""
        task_id = str((task or {}).get("id") or "")
        if not task_id:
            return
        try:
            self._cost.finalize(task_id)
        except Exception:  # noqa: BLE001
            pass

    async def status_worktree(self, task_id: str) -> dict[str, Any]:
        """查看 worktree 变更状态与分支。"""
        return await self._worktree.status(task_id)

    async def merge_worktree(self, task_id: str, message: str = "") -> dict[str, Any]:
        """把 worktree 分支合并回主仓库，冲突时返回 ``conflict`` 不抛错。"""
        return await self._worktree.merge(task_id, message)

    async def cleanup_worktree(self, task_id: str) -> bool:
        """移除 worktree、删除分支与记录。"""
        return await self._worktree.cleanup(task_id)

    def worktree_projects(self) -> list[dict[str, Any]]:
        """列出可作为隔离项目的 git 仓库（含 workspace 本身）。"""
        return self._worktree.projects()

    # ------------------------------------------------------------------ cost
    def cost_summary(self) -> dict[str, Any]:
        """全局成本汇总。"""
        return self._cost.summary()

    def cost_tasks(self) -> list[dict[str, Any]]:
        """按 usd 降序返回各任务成本。"""
        return self._cost.tasks()

    def record_cost(self, task_id: str, usage: dict[str, Any]) -> dict[str, Any]:
        """记录一次 LLM 用量，累加并原子落盘，同时推送 ``cost`` 事件。"""
        cost = self._cost.record(task_id, usage)
        self._emit(task_id, "cost", cost)
        return cost

    def budget_check(self, task_id: str) -> None:
        """预算闸门：超预算时抛出 :class:`BudgetExceeded`。"""
        self._cost.check(task_id)


def create(ctx: Context) -> OrchestratorImpl:
    """模块工厂：由 ``app.py`` 按依赖顺序调用。"""
    return OrchestratorImpl(ctx)
