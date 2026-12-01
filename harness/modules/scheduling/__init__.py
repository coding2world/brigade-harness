"""scheduling 模块入口：定时任务调度器。

实现 ``core.protocols.SchedulerProvider`` 的全部 12 个方法，导出
``create(ctx) -> Scheduler``。仅依赖 ``core`` 与标准库，不 import 任何其它
``modules.*``；运行期只通过 ``ctx.sessions`` / ``ctx.loop`` / ``ctx.bus``
协作。落盘 ``ctx.runtime_dir/schedules.json``，调度循环每 20 秒 tick 一次。
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
from datetime import datetime
from pathlib import Path
from typing import Any

from core import util
from core.context import Context
from core.protocols import SchedulerProvider

from .store import FMT, ScheduleStore, _redact

__all__ = ["create", "Scheduler"]


class Scheduler(SchedulerProvider):
    """定时任务调度器：持久化 CRUD + 20 秒 tick 循环 + 等价 /api/chat 的触发。"""

    def __init__(self, ctx: Context) -> None:
        self.ctx: Context = ctx
        auth = getattr(ctx, "auth", None)
        owner_id = str(getattr(auth, "admin_id", "") or "u_admin")
        self._store: ScheduleStore = ScheduleStore(
            Path(ctx.runtime_dir) / "schedules.json", owner_id=owner_id
        )
        self._tick_seconds: int = 20
        self._tick_task: asyncio.Task | None = None
        # 触发产生的后台任务强引用，避免被 GC 提前回收
        self._bg: set[asyncio.Task] = set()
        # sid -> 上一次触发的后台任务，用于「不并发重入」判断
        self._running_for: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ CRUD
    def list(self) -> list[dict[str, Any]]:
        """按 ``next_run_at`` 升序返回全部任务。"""
        try:
            rows = self._store.list()
            rows.sort(key=lambda row: row.get("next_run_at") or "9999-12-31T23:59:59")
            return rows
        except Exception:  # noqa: BLE001
            return []

    def get(self, sid: str) -> dict[str, Any] | None:
        """按 id 取单个任务，不存在返回 ``None``。"""
        try:
            return self._store.get(sid)
        except Exception:  # noqa: BLE001
            return None

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        """新建任务；trigger / name / action 非法时返回 ``{"ok": False, "error": ...}``。"""
        try:
            return self._store.create(data)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def update(self, sid: str, patch: dict[str, Any]) -> dict[str, Any]:
        """局部更新任务；校验失败返回带 ``error`` 的字典而不是抛异常。"""
        try:
            return self._store.update(sid, patch)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def delete(self, sid: str) -> bool:
        """删除任务，返回是否命中（不取消已经在跑的后台任务）。"""
        try:
            self._running_for.pop(sid, None)
            return self._store.delete(sid)
        except Exception:  # noqa: BLE001
            return False

    def toggle(self, sid: str, enabled: bool) -> dict[str, Any]:
        """启停任务，成功返回更新后的任务字典（含 ``enabled`` 字段）。"""
        try:
            return self._store.toggle(sid, enabled)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def history(self, sid: str) -> list[dict[str, Any]]:
        """返回该任务的运行历史（新在前，最多 30 条）。"""
        try:
            return self._store.history(sid)
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------ 触发
    def _on_done(self, sid: str, tid: str, job: asyncio.Task) -> None:
        """后台任务结束回调：丢弃强引用并把 ok / error 写入 history。"""
        self._bg.discard(job)
        if self._running_for.get(sid) is job:
            self._running_for.pop(sid, None)
        status, error = "ok", ""
        try:
            if job.cancelled():
                status, error = "error", "任务被取消"
            else:
                exc = job.exception()
                if exc is not None:
                    status, error = "error", str(exc)
        except Exception as exc:  # noqa: BLE001
            status, error = "error", str(exc)
        try:
            self._store.add_history(sid, {"status": status, "task_id": tid, "error": error})
        except Exception:  # noqa: BLE001
            pass

    def _fire(self, sid: str) -> dict[str, Any]:
        """触发一次任务，等价一次 ``POST /api/chat``；任何异常都转成 error 返回。"""
        try:
            sch = self._store.get(sid)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": _redact(str(exc))}
        if sch is None:
            return {"ok": False, "error": f"未找到定时任务：{sid}"}

        # 同一任务不并发重入：上次未跑完记 skipped 并跳过
        running = self._running_for.get(sid)
        if running is not None and not running.done():
            try:
                self._store.add_history(
                    sid, {"status": "skipped", "task_id": "", "error": "上次触发尚未完成，跳过"}
                )
                # 关键：跳过也要把过期的 next_run_at 推进到下一个未来时刻，
                # 否则每个 tick 都会重复记一条 skipped（history 洪泛 + 反复落盘）。
                self._store.reschedule(sid)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "error": "上次触发尚未完成，已跳过"}

        tid = ""
        try:
            sessions = self.ctx.sessions
            loop = self.ctx.loop
            if sessions is None or loop is None:
                raise RuntimeError("sessions / loop 模块未加载")
            action = sch.get("action") if isinstance(sch.get("action"), dict) else {}
            name = str(sch.get("name") or "")
            sess = sessions.create(
                {
                    "title": "⏰ " + name,
                    "mode": action.get("mode") or "auto",
                    "workspace": action.get("workspace") or "",
                    "playbook": action.get("playbook") or "",
                    "skills": action.get("skills") or [],
                }
            )
            session_id = str(sess.get("id") or "")
            if not session_id:
                raise RuntimeError("新建会话失败：缺少 id")
            task = sessions.create_task(
                {
                    "session_id": session_id,
                    "prompt": action.get("prompt") or "",
                    "mode": action.get("mode") or "auto",
                    "playbook": action.get("playbook") or "",
                    "skills": action.get("skills") or [],
                    "budget_usd": action.get("budget_usd") or 0.0,
                    "workspace": action.get("workspace") or "",
                }
            )
            tid = str(task.get("id") or "")
            if not tid:
                raise RuntimeError("创建任务失败：缺少 id")

            # 先完成同步记账（含原子落盘），再启动后台任务
            self._store.mark_triggered(sid)
            job = asyncio.create_task(loop.run(tid))
            self._bg.add(job)
            self._running_for[sid] = job
            job.add_done_callback(functools.partial(self._on_done, sid, tid))
            return {"ok": True, "task_id": tid}
        except Exception as exc:  # noqa: BLE001
            try:
                self._store.add_history(sid, {"status": "error", "task_id": tid, "error": str(exc)})
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "error": _redact(str(exc))}

    async def run_now(self, sid: str) -> dict[str, Any]:
        """立即触发一次，返回 ``{"ok": True, "task_id": ...}``；找不到返回 error 字典。"""
        try:
            return self._fire(sid)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": _redact(str(exc))}

    # ------------------------------------------------------------------ 循环
    def _tick_once(self) -> None:
        """一次 tick：逐个检查到期任务；单任务异常被吞掉，不影响其它任务与循环。"""
        moment = datetime.now()
        for sch in self._store.list():
            try:
                if not sch.get("enabled"):
                    continue
                raw_next = sch.get("next_run_at")
                if not isinstance(raw_next, str) or not raw_next:
                    continue
                if moment >= datetime.strptime(raw_next, FMT):
                    trigger = sch.get("trigger") if isinstance(sch.get("trigger"), dict) else {}
                    # once 只执行一次：已跑过（run_count>0）的任务即使被重新启用
                    # 或记录被改写，也不得再次补跑。
                    if trigger.get("type") == "once":
                        try:
                            if int(sch.get("run_count") or 0) > 0:
                                continue
                        except (TypeError, ValueError):
                            pass
                    self._fire(str(sch.get("id") or ""))
            except Exception:  # noqa: BLE001  单个任务失败不能终止调度器
                continue

    async def _tick_loop(self) -> None:
        """20 秒一轮的后台循环；被取消时干净退出，任何异常都不终止调度器。"""
        while True:
            try:
                await asyncio.sleep(self._tick_seconds)
            except asyncio.CancelledError:
                return
            try:
                self._tick_once()
            except Exception:  # noqa: BLE001
                continue

    def status(self) -> dict[str, Any]:
        """返回 ``{running, tick_seconds, total, enabled, now, next_run_at}``。"""
        try:
            rows = self._store.list()
            enabled_rows = [row for row in rows if row.get("enabled")]
            upcoming = [
                row["next_run_at"]
                for row in enabled_rows
                if isinstance(row.get("next_run_at"), str) and row["next_run_at"]
            ]
            return {
                "running": self._tick_task is not None and not self._tick_task.done(),
                "tick_seconds": self._tick_seconds,
                "total": len(rows),
                "enabled": len(enabled_rows),
                "now": util.now(),
                "next_run_at": min(upcoming) if upcoming else None,  # FMT 字典序即时间序
            }
        except Exception:  # noqa: BLE001
            return {
                "running": False,
                "tick_seconds": self._tick_seconds,
                "total": 0,
                "enabled": 0,
                "now": util.now(),
                "next_run_at": None,
            }

    async def start(self) -> None:
        """启动调度循环；已在运行时直接返回（幂等）。"""
        try:
            if self._tick_task is not None and not self._tick_task.done():
                return
            self._tick_task = asyncio.create_task(self._tick_loop())
        except Exception:  # noqa: BLE001
            self._tick_task = None

    async def stop(self) -> None:
        """取消调度循环并等待其退出；同时收尾已触发但仍在跑的后台任务。

        服务关闭时若把 ``_bg`` 里的任务原样留着，事件循环关闭会产生
        「Task was destroyed but it is pending」，且强引用 set 会一直持有它们。
        这里统一 cancel + await，确保干净退出。
        """
        job = self._tick_task
        self._tick_task = None
        if job is not None and not job.done():
            try:
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job
            except Exception:  # noqa: BLE001
                pass
        pending = [t for t in self._bg if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._bg.clear()
        self._running_for.clear()


def create(ctx: Context) -> Scheduler:
    """模块工厂：由 ``app.py`` 的 lifespan 按依赖顺序调用。"""
    return Scheduler(ctx)
