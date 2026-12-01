"""tools 模块：内置工具 + MCP 桥接 + 插件命令，实现 ToolExecutor。

app.py 通过 ``create(ctx)`` 拿到 ToolRegistry 后注入 ``ctx.tools``。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .registry import ToolRegistry

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["ToolRegistry", "create"]


def create(ctx: "Context") -> ToolRegistry:
    """模块工厂：按依赖注入容器构造 ToolRegistry。"""
    return ToolRegistry(ctx)
