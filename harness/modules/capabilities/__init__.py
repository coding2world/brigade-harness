"""capabilities 模块：能力注册表 + Claude/DSH plugin 统一解析。"""
from __future__ import annotations

from typing import Any

from .registry import CapabilityRegistry

__all__ = ["CapabilityRegistry", "create"]


def create(ctx: Any) -> CapabilityRegistry:
    """装配入口：构造注册表并做一次全量扫描。"""
    return CapabilityRegistry(ctx)
