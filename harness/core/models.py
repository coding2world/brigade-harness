"""数据契约的可执行规范（Pydantic 模型，可选使用）。

跨模块传递仍一律用 plain dict；这里的类用于校验 / 文档 / 默认值生成。
字段名严格对齐 specs/01-黄金契约.md。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from core import util

CapabilityKind = Literal["skill", "agent", "playbook", "command", "hook", "mcp", "plugin"]
TaskStatus = Literal["queued", "running", "paused", "completed", "failed", "cancelled"]

# 单实例阶段的「本地归属」：还没有登录页时，所有新建对象都记在这个管理员名下。
# 固定 id 便于迁移脚本与多份数据互相对照（不要改成随机 uid：迁移报告会引用它）。
LOCAL_OWNER_ID = "u_admin"


class Capability(BaseModel):
    id: str
    kind: str
    name: str
    description: str = ""
    source: str = "local"
    origin: str = ""
    path: str = ""
    body: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class PluginInfo(BaseModel):
    id: str
    name: str
    version: str = ""
    description: str = ""
    author: str = ""
    kind: str = "claude-plugin"
    root: str = ""
    enabled: bool = True
    components: dict[str, list[str]] = Field(default_factory=dict)
    marketplace: str = ""
    error: str = ""


class ToolDef(BaseModel):
    name: str
    description: str = ""
    inputSchema: dict[str, Any] = Field(default_factory=dict)
    origin: str = "builtin"


class ToolCall(BaseModel):
    id: str = Field(default_factory=lambda: util.uid("call_"))
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    call_id: str
    name: str
    content: str = ""
    is_error: bool = False
    duration_ms: int = 0
    started_at: str = ""
    origin: str = "builtin"
    arguments: dict[str, Any] = Field(default_factory=dict)


class ApprovalRequest(BaseModel):
    id: str = Field(default_factory=lambda: util.uid("a_"))
    task_id: str
    session_id: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    status: str = "pending"
    created_at: str = Field(default_factory=util.now)
    resolved_at: str = ""


class PlanStep(BaseModel):
    index: int
    title: str
    status: str = "pending"
    output: str = ""


class Session(BaseModel):
    id: str = Field(default_factory=lambda: util.uid("s_"))
    title: str = "新会话"
    workspace: str = ""
    mode: str = "standard"
    model: str = ""
    playbook: str | None = None
    skills: list[str] = Field(default_factory=list)
    budget_usd: float = 0.0
    created_at: str = Field(default_factory=util.now)
    updated_at: str = Field(default_factory=util.now)
    task_ids: list[str] = Field(default_factory=list)
    always_allow: list[str] = Field(default_factory=list)
    # 归属：S1 起每个会话都必须能回答「这是谁的」。默认值只服务本机单实例；
    # 多实例 / 多成员时由 auth 层写入真实 user_id（S2 接入票据）。
    owner_id: str = LOCAL_OWNER_ID


class User(BaseModel):
    """成员/管理员。口令是「部署级」共享口令，不挂在单个用户上（PRD 5.1-A）。"""

    id: str = Field(default_factory=lambda: util.uid("u_"))
    name: str = "成员"
    role: str = "member"          # admin | member
    created_at: str = Field(default_factory=util.now)
    last_seen_at: str = ""
    disabled: bool = False


class Task(BaseModel):
    id: str = Field(default_factory=lambda: util.uid("t_"))
    session_id: str
    title: str = ""
    prompt: str = ""
    mode: str = "standard"
    model: str = ""
    workspace: str = ""
    playbook: str | None = None
    skills: list[str] = Field(default_factory=list)
    budget_usd: float = 0.0
    status: str = "queued"
    current_step: int = 0
    paused_at_step: int = 0
    pause_reason: str = ""
    plan: list[dict[str, Any]] = Field(default_factory=list)
    results: list[dict[str, Any]] = Field(default_factory=list)
    worktree_path: str | None = None
    worktree_project: str | None = None
    fresh: bool = False
    cached_from: str = ""
    cache_key: str = ""
    cache_fingerprint: str = ""
    final: str = ""
    error: str = ""
    created_at: str = Field(default_factory=util.now)
    started_at: str = ""
    completed_at: str = ""


def new_task(data: dict[str, Any]) -> dict[str, Any]:
    """按契约生成完整 Task dict（补齐所有字段）。"""
    return Task(**{k: v for k, v in data.items() if k in Task.model_fields}).model_dump()


def new_session(data: dict[str, Any]) -> dict[str, Any]:
    return Session(**{k: v for k, v in data.items() if k in Session.model_fields}).model_dump()
