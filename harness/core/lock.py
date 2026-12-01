"""单实例互斥锁：禁止两个进程写同一份 ``runtime/``（FR-17）。

为什么需要：``sessions.json`` 的原子写只保证「单进程内不被写坏」，
两个进程各持一把进程内 ``RLock`` 时，互相之间完全不可见，会直接丢更新。
这里用 ``flock`` 做跨进程互斥 —— 进程无论怎么退出（Ctrl+C / kill -9），
内核都会自动释放锁，因此不需要「陈旧锁清理」这类易错的启发式。

锁文件同时写一份 ``pid / started_at / host / port``，方便第二个实例启动时
把「谁占着」直接告诉用户，而不是只丢一句「端口被占用」。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

try:  # pragma: no cover - 非 Unix 平台降级为不加锁
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

LOCK_NAME = "harness.lock"


class InstanceLockError(RuntimeError):
    """已有实例在运行。消息面向用户，包含持有者信息。"""


class InstanceLock:
    """对 ``runtime/harness.lock`` 的排他锁，生命周期与进程一致。"""

    def __init__(self, runtime_dir: str | Path) -> None:
        self.path = Path(runtime_dir) / LOCK_NAME
        self._fh: Any = None

    # ------------------------------------------------------------------ 读取
    def holder(self) -> dict[str, Any]:
        """读当前锁文件里的持有者信息；读不到就返回空 dict。"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    # ------------------------------------------------------------------ 获取
    def acquire(self, meta: dict[str, Any] | None = None) -> None:
        """拿到锁则写入 meta；拿不到抛 :class:`InstanceLockError`。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                info = self.holder()
                fh.close()
                pid = info.get("pid", "?")
                since = info.get("started_at", "?")
                who = info.get("host") or ""
                port = info.get("port")
                addr = f"{who}:{port}" if who and port else "同一端口"
                raise InstanceLockError(
                    f"已有 Harness 实例在运行（pid {pid}，启动于 {since}，监听 {addr}）。\n"
                    "禁止两个进程写同一份 .runtime/ —— 会互相覆盖 sessions.json。\n"
                    "请先停掉那一个（Ctrl+C 或 kill），再启动本实例。"
                ) from None

        payload = dict(meta or {})
        payload.setdefault("pid", os.getpid())
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        except OSError:
            pass  # 锁已经拿到，写元信息失败不影响互斥本身
        self._fh = fh

    # ------------------------------------------------------------------ 释放
    def release(self) -> None:
        """释放锁；重复调用安全。"""
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass
