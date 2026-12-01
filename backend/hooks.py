"""Hook 机制：事件驱动的自动动作，对标 brainmaxxing 的两个 hooks。

内置 hooks：
- inject-brain：任务开始时把 brain 索引注入上下文（由 engine 调用）
- auto-index-brain：brain 文件变化时重建索引（由 memory 调用）
- log-ndjson：所有事件追加到 NDJSON 日志（由 EventBus 调用），供外部工具消费
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Awaitable

from config import ROOT

HOOKS_DIR = ROOT / ".runtime" / "hooks"
NDJSON_DIR = ROOT / ".runtime" / "events"
HOOKS_DIR.mkdir(parents=True, exist_ok=True)
NDJSON_DIR.mkdir(parents=True, exist_ok=True)

HookFn = Callable[[dict[str, Any]], Awaitable[None]]

_registry: dict[str, list[HookFn]] = {}


def register(event: str, fn: HookFn) -> None:
    _registry.setdefault(event, []).append(fn)


async def trigger(event: str, payload: dict[str, Any]) -> None:
    for fn in _registry.get(event, []):
        try:
            await fn(payload)
        except Exception:  # noqa: BLE001
            pass  # hook 失败不能拖垮主流程


async def write_ndjson(payload: dict[str, Any]) -> None:
    """把事件追加到当天的 NDJSON 日志。"""
    day = datetime.now().strftime("%Y-%m-%d")
    path = NDJSON_DIR / f"{day}.ndjson"
    line = json.dumps(payload, ensure_ascii=False) + "\n"

    def _write() -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    await asyncio.to_thread(_write)


def read_ndjson(day: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    day = day or datetime.now().strftime("%Y-%m-%d")
    path = NDJSON_DIR / f"{day}.ndjson"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            continue
    return out


def list_hook_files() -> list[dict[str, Any]]:
    """列出用户可放置自定义 hook 的目录内容。"""
    out = []
    for path in sorted(HOOKS_DIR.glob("*.py")):
        out.append({"name": path.stem, "path": str(path), "size": path.stat().st_size})
    return out


# 注册内置 hook：所有事件写 NDJSON
register("*", write_ndjson)


async def emit_all(payload: dict[str, Any]) -> None:
    await trigger("*", payload)
    await trigger(payload.get("event", ""), payload)
