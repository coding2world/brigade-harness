"""sessions 模块入口：会话 / 模式 / 工作区 / 任务 / Plan / 审批闸门。

对外只暴露 ``create(ctx)``，由 ``app.py`` 按 ``... → sessions → loop`` 顺序装配，
并注入到 ``ctx.sessions``。实现 ``core.protocols.SessionManager`` 全部方法。
仅依赖 ``core`` 与标准库，不 import 任何其它 ``modules.*``。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .store import MODES, SessionStore

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["SessionStore", "MODES", "create"]


def create(ctx: "Context") -> SessionStore:
    """按黄金契约构造 SessionManager 实例。"""
    return SessionStore(ctx)
