"""marketplace 模块：插件市场（``MarketplaceProvider`` 的本地实现）。

只依赖 ``core`` + 标准库，通过 ``ctx.capabilities`` 在运行期协作；
``create(ctx)`` 是 app.py 装配该模块的唯一入口。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import sources
from .market import PluginMarket

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["PluginMarket", "create"]


def create(ctx: "Context") -> PluginMarket:
    """构造 ``PluginMarket``；首次运行（marketplaces.json 为空）时自动注册本地示例源。

    示例源位于 ``ctx.workspace/plugins/_example-market/``，含 marketplace.json 与
    code-reviewer / web-research 两个合法演示插件。它只出现在可安装目录里，不写入
    plugins.json，因此示例插件不算「已安装」，也不改动 workspace 其它内容。
    """
    market = PluginMarket(ctx)
    if not market._read_sources():
        example_root = sources.ensure_example_market(market._plugins_root())
        market.add_marketplace(str(example_root))  # 失败也不抛，模块保持可用
    return market
