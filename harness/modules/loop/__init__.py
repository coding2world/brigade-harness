"""loop 模块入口：Agent Loop（系统心脏），实现 ``core.protocols.LoopRunner``。

app.py 在依赖装配的最后一步调用 ``create(ctx)``；模块本身只依赖 ``core`` 与标准库。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .runner import AgentLoop

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["create", "AgentLoop"]


def create(ctx: "Context") -> AgentLoop:
    """模块工厂：构造主循环实例（不做任何跨模块调用，运行期一律经 ctx）。"""
    return AgentLoop(ctx)
