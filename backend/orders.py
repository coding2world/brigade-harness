"""Orders 编排与 mise 上下文，对标 noodle 的核心架构。

- mise: "mise en place"，任务开始前聚合的上下文（backlog、活跃任务、历史、容量）
- order: 一个任务批次，包含有序的 stages 流水线
- stage: 一个可执行步骤，对应一种 task type（如 execute/quality/reflect）
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from config import ROOT

ORDERS_DIR = ROOT / ".runtime" / "orders"
ORDERS_DIR.mkdir(parents=True, exist_ok=True)


def _order_path(order_id: str) -> Path:
    return ORDERS_DIR / f"{order_id}.json"


def save_order(order: dict[str, Any]) -> None:
    _order_path(order["id"]).write_text(
        json.dumps(order, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def get_order(order_id: str) -> dict[str, Any] | None:
    path = _order_path(order_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_orders() -> list[dict[str, Any]]:
    out = []
    for path in sorted(ORDERS_DIR.glob("*.json"), reverse=True):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return out


def create_order(
    title: str,
    stages: list[dict[str, Any]],
    task_id: str | None = None,
    plan: str | None = None,
    priority: int = 0,
) -> dict[str, Any]:
    """创建 order。stages 形如 [{"do":"execute","prompt":"..."}, ...]。"""
    order_id = uuid.uuid4().hex[:12]
    for index, stage in enumerate(stages):
        stage.setdefault("index", index)
        stage.setdefault("status", "pending")
    order = {
        "id": order_id,
        "title": title,
        "task_id": task_id,
        "plan": plan,
        "priority": priority,
        "status": "active",
        "stages": stages,
        "current_stage": 0,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_order(order)
    return order


def build_mise(tasks: list[dict[str, Any]], orders: list[dict[str, Any]]) -> dict[str, Any]:
    """构建 mise 上下文：任务开始前给调度器的全局快照。"""
    backlog = [
        {"id": t["id"], "title": t["title"], "status": t["status"]}
        for t in tasks
        if t["status"] in ("queued", "paused")
    ]
    active = [
        {"id": t["id"], "title": t["title"], "step": t.get("current_step", 0)}
        for t in tasks
        if t["status"] == "running"
    ]
    history = [
        {"id": t["id"], "title": t["title"], "status": t["status"], "created": t.get("created_at")}
        for t in tasks[-10:]
    ]
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "backlog": backlog,
        "active": active,
        "history": history,
        "orders": [{"id": o["id"], "title": o["title"], "status": o["status"]} for o in orders],
        "capacity": {"active": len(active), "queued": len(backlog)},
    }


def advance_stage(order_id: str, status: str = "completed") -> dict[str, Any] | None:
    """推进 order 到下一 stage，返回下一个待执行 stage。"""
    order = get_order(order_id)
    if not order:
        return None
    stages = order["stages"]
    index = order["current_stage"]
    if index < len(stages):
        stages[index]["status"] = status
    next_index = index + 1
    if next_index >= len(stages):
        order["status"] = "completed"
        order["completed_at"] = datetime.now().isoformat(timespec="seconds")
        save_order(order)
        return None
    order["current_stage"] = next_index
    stages[next_index]["status"] = "active"
    save_order(order)
    return stages[next_index]
