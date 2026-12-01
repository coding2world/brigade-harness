"""审批请求的持久化与内存等待器管理。

落盘结构：``ctx.runtime_dir/approvals/<task_id>.json``，每个任务一份审批列表
（顶层为 ``list[ApprovalRequest]``，字段严格对齐黄金契约 §1）。本模块只负责
「文件读写 + 记录定位 + asyncio.Event 等待器注册表」，不感知会话、不 emit 事件，
事件与 ``always_allow`` 编排统一由 :mod:`store` 的 ``SessionStore`` 负责。

写入一律走 ``core.util.atomic_write_json``；删除文件只用 ``Path.unlink``。
所有「读-改-写」复合操作在同一把可重入锁内完成，避免多任务并发时
审批文件被旧快照覆盖而丢记录 / 丢状态。
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any, Iterator

from core import util

__all__ = ["ApprovalStore"]


class ApprovalStore:
    """审批存储领域对象，由 ``SessionStore`` 持有并复用。

    ``_waiters`` 是「审批 id -> asyncio.Event」的内存映射，仅存活于当前进程；
    进程重启后字典为空，此时 ``pending_approvals`` 仍能从文件读出记录，
    ``wake`` 对不存在的 waiter 静默跳过，从而满足「重启后只更新文件、不报错」。
    """

    def __init__(self, folder: str | Path) -> None:
        """初始化并确保审批目录存在。"""
        self.folder: Path = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._waiters: dict[str, asyncio.Event] = {}
        # 保护审批文件的读-改-写与 _waiters 注册表（跨线程可见性 + 防丢更新）
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 路径
    def path_for(self, task_id: str) -> Path | None:
        """由 task_id 得到审批文件路径；文件名不安全时返回 ``None``。

        拒绝 ``/``、``..``、控制字符等，防止路径穿越（黄金契约硬规则 5）。
        """
        tid = str(task_id or "")
        if not util.safe_name(tid):
            return None
        return self.folder / f"{tid}.json"

    def _read(self, path: Path) -> list[dict[str, Any]]:
        """安全读取一份审批文件，兼容顶层 list 与 ``{"approvals": [...]}`` 两种形态。"""
        raw = util.read_json(path, [])
        if isinstance(raw, dict):
            raw = raw.get("approvals", [])
        if not isinstance(raw, list):
            return []
        return [dict(item) for item in raw if isinstance(item, dict)]

    def _write(self, path: Path, items: list[dict[str, Any]]) -> None:
        """原子写回一份审批文件（顶层统一为列表）。"""
        util.atomic_write_json(path, items)

    # ------------------------------------------------------------------ 记录
    def append(self, approval: dict[str, Any]) -> bool:
        """追加一条审批记录；task_id 不安全时返回 ``False``（不落盘）。

        整段读-改-写加锁，避免并发 append 互相覆盖丢记录。
        """
        path = self.path_for(str(approval.get("task_id") or ""))
        if path is None:
            return False
        with self._lock:
            items = self._read(path)
            items.append(dict(approval))
            self._write(path, items)
        return True

    def iter_records(
        self, task_id: str | None = None
    ) -> Iterator[tuple[Path, list[dict[str, Any]], dict[str, Any]]]:
        """遍历审批记录，产出 ``(文件路径, 该文件的全部记录, 当前记录)``。

        ``当前记录`` 是 ``全部记录`` 列表内的同一个对象，直接修改它再调用
        :meth:`save` 即可写回。``task_id=None`` 时扫描整个审批目录（重启后
        waiter 丢失仍可定位记录）。
        """
        if task_id is not None:
            path = self.path_for(str(task_id))
            paths: list[Path] = [path] if path is not None else []
        else:
            paths = sorted(self.folder.glob("*.json"))
        for item_path in paths:
            if not item_path.exists():
                continue
            items = self._read(item_path)
            for record in items:
                yield item_path, items, record

    def locate(
        self, aid: str
    ) -> tuple[Path, list[dict[str, Any]], dict[str, Any]] | None:
        """按审批 id 定位记录，返回 ``(路径, 全部记录, 记录)``；找不到返回 ``None``。"""
        with self._lock:
            for item_path, items, record in self.iter_records():
                if record.get("id") == aid:
                    return item_path, items, record
        return None

    def get(self, aid: str) -> dict[str, Any] | None:
        """按 id 取单条审批记录副本；不存在返回 ``None``。"""
        with self._lock:
            located = self.locate(aid)
            return dict(located[2]) if located else None

    def pending(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """返回 ``status=="pending"`` 的审批记录副本列表。"""
        with self._lock:
            return [
                dict(record)
                for _, _, record in self.iter_records(task_id)
                if record.get("status") == "pending"
            ]

    def save(self, path: Path, items: list[dict[str, Any]]) -> None:
        """把修改后的记录列表原子写回指定文件（加锁，避免覆盖并发 append）。"""
        with self._lock:
            self._write(path, items)

    def mutate(self, aid: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        """在同一把锁内完成「定位 -> 打补丁 -> 写回」，返回更新后的记录副本。

        供 ``resolve_approval`` 使用，避免 locate 与 save 之间被并发 append 插入
        新记录时，旧 items 覆盖文件导致记录丢失。
        """
        with self._lock:
            for item_path, items, record in self.iter_records():
                if record.get("id") == aid:
                    record.update(patch)
                    self._write(item_path, items)
                    return dict(record)
        return None

    def settle_if_pending(
        self, aid: str, status: str, reason: str = ""
    ) -> dict[str, Any] | None:
        """仅当记录仍为 ``pending`` 时把它收敛到终态，返回最终记录副本。

        供超时 / 任务取消 / 协程被取消时调用：保证文件里的 pending 不会永久挂起，
        同时尊重期间的并发人工裁决（已非 pending 则原样返回、不覆盖）。
        """
        with self._lock:
            for item_path, items, record in self.iter_records():
                if record.get("id") != aid:
                    continue
                if record.get("status") == "pending":
                    record["status"] = status
                    record["resolved_at"] = util.now()
                    if reason:
                        record["reason"] = reason
                    self._write(item_path, items)
                return dict(record)
        return None

    def delete_for_task(self, task_id: str) -> bool:
        """删除某任务的整份审批文件；文件不存在返回 ``False``。"""
        path = self.path_for(str(task_id or ""))
        with self._lock:
            if path is None or not path.exists():
                return False
            path.unlink()
            return True

    # ------------------------------------------------------------- 内存等待器
    def new_waiter(self, aid: str) -> asyncio.Event:
        """为一条待审批记录创建并登记 ``asyncio.Event``，返回该事件供 await。"""
        event = asyncio.Event()
        with self._lock:
            self._waiters[aid] = event
        return event

    def wake(self, aid: str) -> bool:
        """唤醒等待中的 ``request_approval``；无 waiter（如重启后）静默返回 ``False``。"""
        with self._lock:
            event = self._waiters.get(aid)
            if event is None:
                return False
            event.set()
            return True

    def drop(self, aid: str) -> None:
        """清理等待器（审批已结束或超时后调用）。"""
        with self._lock:
            self._waiters.pop(aid, None)
