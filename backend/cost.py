"""成本计量与预算闸门。

统计每次 LLM 调用的 token 用量，按模型定价估算花费，
任务级预算超限时抛出 BudgetExceeded 由引擎终止任务。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from config import ROOT, load_config

STATE = ROOT / ".runtime" / "cost.json"

# 每百万 token 价格（USD），按已知模型设置；未知模型用 0 并标记
PRICING: dict[str, dict[str, float]] = {
    "deepseek-flash": {"input": 0.1, "output": 0.4},
    "deepseek-v4-pro": {"input": 0.5, "output": 2.0},
    "gpt-4o-mini": {"input": 0.15, "output": 0.6},
    "gpt-4o": {"input": 2.5, "output": 10.0},
    "claude-sonnet-4": {"input": 3.0, "output": 15.0},
    "claude-opus-4": {"input": 15.0, "output": 75.0},
}


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0


@dataclass
class TaskCost:
    task_id: str
    model: str = ""
    usage: Usage = field(default_factory=Usage)
    started_at: str = ""
    budget_usd: float = 0.0
    exceeded: bool = False

    @property
    def cost_usd(self) -> float:
        price = PRICING.get(self.model, {"input": 0.0, "output": 0.0})
        return (
            self.usage.prompt_tokens * price["input"]
            + self.usage.completion_tokens * price["output"]
        ) / 1_000_000

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["cost_usd"] = round(self.cost_usd, 6)
        return data


_registry: dict[str, TaskCost] = {}


def _load() -> dict[str, Any]:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            # 损坏的账单不能静默丢弃，备份后从零开始
            import logging
            logging.getLogger("brigade.cost").warning("成本账本损坏，已备份: %s", exc)
            try:
                backup = STATE.with_suffix(".corrupt")
                STATE.replace(backup)
            except OSError:
                pass
    return {}


def _save() -> None:
    """原子写：先写临时文件再替换，避免中断留下截断 JSON。"""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({k: v.to_dict() for k, v in _registry.items()}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(STATE)


def start_task(task_id: str, budget_usd: float = 0.0) -> TaskCost:
    cfg = load_config()
    if budget_usd <= 0:
        budget_usd = float(cfg.get("execution", {}).get("budget_usd", 0.0) or 0.0)
    cost = TaskCost(
        task_id=task_id,
        model=cfg["llm"]["model"],
        started_at=datetime.now().isoformat(timespec="seconds"),
        budget_usd=budget_usd,
    )
    _registry[task_id] = cost
    _save()
    return cost


def _ensure_loaded(task_id: str) -> None:
    """进程重启后按需恢复单个任务的成本记录。"""
    if task_id in _registry:
        return
    data = _load()
    if task_id in data:
        d = data[task_id]
        _registry[task_id] = TaskCost(
            task_id=task_id,
            model=d.get("model", ""),
            usage=Usage(**d.get("usage", {})),
            started_at=d.get("started_at", ""),
            budget_usd=d.get("budget_usd", 0.0),
            exceeded=d.get("exceeded", False),
        )


def record(task_id: str, usage: dict[str, Any] | None) -> TaskCost | None:
    _ensure_loaded(task_id)
    cost = _registry.get(task_id)
    if not cost:
        return None
    if usage:
        cost.usage.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        cost.usage.completion_tokens += int(usage.get("completion_tokens") or 0)
        cost.usage.total_tokens += int(usage.get("total_tokens") or 0)
    cost.usage.calls += 1
    if cost.budget_usd > 0 and cost.cost_usd >= cost.budget_usd:
        cost.exceeded = True
        _save()
        raise BudgetExceeded(
            f"预算超限：已花费 ${cost.cost_usd:.4f} / ${cost.budget_usd:.4f}"
        )
    _save()
    return cost


def get(task_id: str) -> dict[str, Any] | None:
    _ensure_loaded(task_id)
    cost = _registry.get(task_id)
    return cost.to_dict() if cost else None


def get_all() -> list[dict[str, Any]]:
    if not _registry:
        for task_id, data in _load().items():
            _registry[task_id] = TaskCost(
                task_id=task_id,
                model=data.get("model", ""),
                usage=Usage(**data.get("usage", {})),
                started_at=data.get("started_at", ""),
                budget_usd=data.get("budget_usd", 0.0),
                exceeded=data.get("exceeded", False),
            )
    return [c.to_dict() for c in sorted(_registry.values(), key=lambda x: x.started_at, reverse=True)]


def summary() -> dict[str, Any]:
    costs = get_all()
    total = sum(c["cost_usd"] for c in costs)
    tokens = sum(c["usage"]["total_tokens"] for c in costs)
    return {"tasks": len(costs), "total_tokens": tokens, "total_cost_usd": round(total, 6)}
