"""brain 模块入口：跨会话记忆注入、原则引用、任务后反思与记忆体检。

对外只暴露 ``create(ctx)``，由 ``app.py`` 按 ``capabilities → brain → ...`` 顺序装配。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .store import Brain

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["Brain", "create"]


def create(ctx: "Context") -> Brain:
    """按黄金契约构造 BrainProvider 实例。"""
    return Brain(ctx)
