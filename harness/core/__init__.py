"""Brigade Harness v2 · 共享内核。

这是所有模块的唯一依赖。任何模块都不得 import 其它模块。
"""
from __future__ import annotations

from . import config, events, llm, models, protocols, util
from .context import Context

__all__ = ["config", "events", "llm", "models", "protocols", "util", "Context"]
