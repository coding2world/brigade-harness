"""orders / stages 流水线：订单的创建、查询、推进与列表。

状态落盘在 ``ctx.runtime_dir/orders.json``，结构为 ``{"orders": [Order...]}``，
字段严格对齐 ``specs/01-黄金契约.md`` §1 的 Order 定义。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from core import util

DEFAULT_STAGES: list[dict[str, str]] = [{"name": "执行", "status": "pending"}]


class OrdersStore:
    """订单存储领域对象，由 :class:`OrchestratorImpl` 持有并复用。"""

    def __init__(self, path: Path) -> None:
        self.path: Path = Path(path)

    # ------------------------------------------------------------------ 存储
    def _load(self) -> dict[str, Any]:
        """安全读取订单文件；结构异常时补全为 ``{"orders": []}``。"""
        data = util.read_json(self.path, {"orders": []})
        if not isinstance(data, dict):
            return {"orders": []}
        if not isinstance(data.get("orders"), list):
            data["orders"] = []
        return data

    def _save(self, data: dict[str, Any]) -> None:
        """原子写盘。"""
        util.atomic_write_json(self.path, data)

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _as_int(value: Any, default: int = 0) -> int:
        """宽松转 int，非法输入回落默认值（服务端不因脏数据崩溃）。"""
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _normalize_stages(raw: Any) -> list[dict[str, str]]:
        """规整 stages：空值缺省为单步「执行」，每项至少含 name / status。"""
        if not isinstance(raw, list) or not raw:
            return [dict(stage) for stage in DEFAULT_STAGES]
        stages: list[dict[str, str]] = []
        for item in raw:
            if isinstance(item, dict):
                stages.append(
                    {
                        "name": str(item.get("name") or ""),
                        "status": str(item.get("status") or "pending"),
                    }
                )
            else:
                stages.append({"name": str(item), "status": "pending"})
        return stages

    # ------------------------------------------------------------------ CRUD
    def list(self) -> list[dict[str, Any]]:
        """按 ``priority`` 降序、``created_at`` 倒序返回订单副本。"""
        orders = [dict(o) for o in self._load()["orders"] if isinstance(o, dict)]
        # 两次稳定排序：先按创建时间倒序，再按优先级降序（同优先级保持时间序）
        orders.sort(key=lambda o: str(o.get("created_at") or ""), reverse=True)
        orders.sort(key=lambda o: self._as_int(o.get("priority"), 0), reverse=True)
        return orders

    def get(self, oid: str) -> dict[str, Any] | None:
        """按 id 取单个订单，不存在返回 ``None``。"""
        for order in self._load()["orders"]:
            if isinstance(order, dict) and order.get("id") == oid:
                return dict(order)
        return None

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        """新建订单，补齐 ``id`` / ``stages`` / ``current_stage`` / ``created_at``。"""
        raw = dict(data or {})
        order: dict[str, Any] = {
            "id": str(raw.get("id") or util.uid("o_")),
            "title": str(raw.get("title") or ""),
            "stages": self._normalize_stages(raw.get("stages")),
            "current_stage": self._as_int(raw.get("current_stage"), 0),
            "task_id": str(raw.get("task_id") or ""),
            "plan": str(raw.get("plan") or ""),
            "priority": self._as_int(raw.get("priority"), 0),
            "created_at": str(raw.get("created_at") or util.now()),
        }
        store = self._load()
        store["orders"].append(order)
        self._save(store)
        return dict(order)

    def advance(self, oid: str) -> dict[str, Any]:
        """推进一个阶段。

        当前 stage 置 ``done``、``current_stage + 1``；若越界（全部完成）
        返回 ``{"done": True, ...}``，否则 ``{"done": False, ...}``。
        找不到订单时返回带 ``error`` 字段的字典，不抛异常。
        """
        store = self._load()
        for order in store["orders"]:
            if not isinstance(order, dict) or order.get("id") != oid:
                continue
            stages = order.get("stages")
            if not isinstance(stages, list):
                stages = []
                order["stages"] = stages
            index = self._as_int(order.get("current_stage"), 0)
            if index >= len(stages):
                # 已完成：幂等返回，不再让 current_stage 无限增长污染数据
                return {"done": True, "current_stage": index, "order": dict(order)}
            if index < 0:
                index = 0
            if 0 <= index < len(stages) and isinstance(stages[index], dict):
                stages[index]["status"] = "done"
            order["current_stage"] = index + 1
            done = order["current_stage"] >= len(stages)
            self._save(store)
            return {"done": done, "current_stage": order["current_stage"], "order": dict(order)}
        return {"done": False, "error": f"未找到订单: {oid}"}

    # ------------------------------------------------------------------ mise
    def rows(self) -> list[dict[str, Any]]:
        """给 mise 快照用的精简订单行：``[{id, title, stage}]``。"""
        rows: list[dict[str, Any]] = []
        for order in self.list():
            stages = order.get("stages") or []
            index = self._as_int(order.get("current_stage"), 0)
            if isinstance(stages, list) and 0 <= index < len(stages) and isinstance(stages[index], dict):
                stage = str(stages[index].get("name") or "")
            else:
                stage = "done"
            rows.append(
                {
                    "id": str(order.get("id") or ""),
                    "title": str(order.get("title") or ""),
                    "stage": stage,
                }
            )
        return rows
