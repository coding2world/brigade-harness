"""依赖注入容器。模块之间不互相 import，一律通过 ctx 拿依赖。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, TYPE_CHECKING

from core import config

if TYPE_CHECKING:  # pragma: no cover
    from core.events import EventBus
    from core.llm import LLMClient
    from core.protocols import (
        AuthProvider,
        BrainProvider,
        CapabilityProvider,
        LoopRunner,
        MarketplaceProvider,
        Orchestrator,
        SchedulerProvider,
        SessionManager,
        ToolExecutor,
    )


class Context:
    def __init__(self, cfg: dict[str, Any], bus: "EventBus", llm: "LLMClient") -> None:
        self._cfg = cfg
        self.bus = bus
        self.llm = llm
        self.root: Path = config.ROOT
        self.workspace: Path = config.WORKSPACE
        self.runtime_dir: Path = config.RUNTIME_DIR
        # 由 app.py 在启动期写入：{"host", "port", "lan"}，供 /health 暴露监听状态
        self.server_bind: dict[str, Any] = {}

        # 由 app.py 按依赖顺序注入
        self.auth: "AuthProvider | None" = None
        self.capabilities: "CapabilityProvider | None" = None
        self.brain: "BrainProvider | None" = None
        self.tools: "ToolExecutor | None" = None
        self.orc: "Orchestrator | None" = None
        self.marketplace: "MarketplaceProvider | None" = None
        self.sessions: "SessionManager | None" = None
        self.loop: "LoopRunner | None" = None
        self.scheduler: "SchedulerProvider | None" = None

    @property
    def cfg(self) -> dict[str, Any]:
        return self._cfg

    def config(self) -> dict[str, Any]:
        """重新读盘，保证「保存模型设置后立即生效」。"""
        self._cfg = config.load()
        return self._cfg

    def emit(self, task_id: str, event: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.bus.emit(task_id, event, data or {})
