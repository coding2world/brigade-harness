"""事件总线：seq 去重、SSE 流、NDJSON 日志、hook 注册。"""
from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from core import util

TERMINAL_EVENTS = {"task_done", "error", "paused", "cancelled"}


class EventBus:
    def __init__(self, runtime_dir: str | Path) -> None:
        self.runtime_dir = Path(runtime_dir)
        self._queues: dict[str, list[asyncio.Queue]] = defaultdict(list)
        self._history: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._seq: dict[str, int] = defaultdict(int)
        self._hooks: list[Callable[[dict[str, Any]], None]] = []
        self._max_history = 800

    def hook(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._hooks.append(fn)

    def subscribe(self, task_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self._queues[task_id].append(queue)
        return queue

    def unsubscribe(self, task_id: str, queue: asyncio.Queue) -> None:
        queues = self._queues.get(task_id, [])
        if queue in queues:
            queues.remove(queue)

    def emit(self, task_id: str, event: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        seq = self._seq[task_id] + 1
        self._seq[task_id] = seq
        message: dict[str, Any] = {
            "event": event,
            "data": data or {},
            "ts": util.now(),
            "seq": seq,
            "task_id": task_id,
        }
        history = self._history[task_id]
        history.append(message)
        if len(history) > self._max_history:
            del history[: len(history) - self._max_history]
        for queue in list(self._queues.get(task_id, [])):
            queue.put_nowait(message)
        self._write_ndjson(message)
        for fn in list(self._hooks):
            try:
                fn(message)
            except Exception:  # noqa: BLE001
                pass
        return message

    def _write_ndjson(self, message: dict[str, Any]) -> None:
        """落 NDJSON 前脱敏，避免把 API Key / MCP 凭据写进事件日志。"""
        import re

        exact_secrets = {
            "api_key", "apikey", "authorization", "password", "passwd", "secret",
            "token", "access_token", "private_key", "credential", "headers", "env",
        }
        sk_pattern = re.compile(r"\b(sk-[A-Za-z0-9_-]{12,})\b")

        def redact(value: Any) -> Any:
            if isinstance(value, dict):
                out: dict[str, Any] = {}
                for key, item in value.items():
                    lower = str(key).lower()
                    if lower in exact_secrets or (lower.endswith("_key") and "tokens" not in lower):
                        out[key] = "***"
                    else:
                        out[key] = redact(item)
                return out
            if isinstance(value, (list, tuple)):
                return [redact(item) for item in value]
            if isinstance(value, str):
                return sk_pattern.sub(lambda m: m.group(1)[:7] + "***", value)
            return value

        try:
            folder = self.runtime_dir / "events"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{date.today().isoformat()}.ndjson"
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(redact(message), ensure_ascii=False, default=str) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def history(self, task_id: str) -> list[dict[str, Any]]:
        return list(self._history.get(task_id, []))

    def last_seq(self, task_id: str) -> int:
        return self._seq.get(task_id, 0)

    def read_ndjson(self, day: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        target = day or date.today().isoformat()
        if not util.safe_name(target):
            return []
        path = self.runtime_dir / "events" / f"{target}.ndjson"
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[-max(1, limit):]
        except Exception:  # noqa: BLE001
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        return out

    def read_task_events(self, task_id: str, limit: int = 2000, days: int = 30) -> list[dict[str, Any]]:
        """按 task_id 回捞历史 NDJSON 事件（刷新后回放工具卡 / 多轮消息用）。

        只读最近 ``days`` 天的日志，按 seq 排序；坏行跳过，不影响调用方。
        """
        if not util.safe_name(task_id):
            return []
        folder = self.runtime_dir / "events"
        if not folder.is_dir():
            return []
        cutoff = date.today() - timedelta(days=max(1, days))
        out: list[dict[str, Any]] = []
        for path in sorted(folder.glob("*.ndjson")):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day < cutoff:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("task_id") == task_id:
                    out.append(event)
        out.sort(key=lambda ev: int(ev.get("seq") or 0))
        return out[-max(1, limit):]

    async def stream(self, task_id: str, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        """先订阅再回放历史，按 seq 去重，避免竞态丢事件。"""
        queue = self.subscribe(task_id)
        cursor = after_seq
        try:
            for event in self.history(task_id):
                if event["seq"] > cursor:
                    cursor = event["seq"]
                    yield event
                    if event["event"] in TERMINAL_EVENTS:
                        return
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25)
                    if event["seq"] <= cursor:
                        continue
                    cursor = event["seq"]
                    yield event
                    if event["event"] in TERMINAL_EVENTS:
                        return
                except asyncio.TimeoutError:
                    yield {
                        "event": "heartbeat",
                        "data": {},
                        "ts": util.now(),
                        "seq": cursor,
                        "task_id": task_id,
                    }
        finally:
            self.unsubscribe(task_id, queue)
