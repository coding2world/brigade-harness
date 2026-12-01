"""子代理精简内循环（``subagent__delegate``）。

最多 4 轮工具调用，emit ``subagent_start`` / ``subagent_done``，返回文本报告；
**绝不递归派生子代理**。仅依赖 ``core`` 与标准库 + 本包 ``_common``。
敏感工具与主循环共用同一条审批链，避免委派绕过人工确认。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from core import util

from . import _common

MAX_ROUNDS = 4
GENERIC_SYSTEM = (
    "你是严谨的子代理。基于给定上下文完成子任务，输出简洁、可验证的文本报告；"
    "只依赖可用工具获取证据，不要派生其它子代理。"
)
READONLY_HINT = "当前模式为只读，不要执行写操作。"


def _safe_emit(ctx: Any, task_id: str, event: str, data: dict[str, Any]) -> None:
    """发事件；总线异常不得影响子代理。"""
    try:
        ctx.emit(task_id, event, data)
    except Exception:  # noqa: BLE001
        pass


def _agent_system(ctx: Any, agent: str) -> str:
    """取 ``capabilities.by_name("agent", agent)`` 的 body 作 system；找不到用通用兜底。"""
    if agent:
        try:
            cap = ctx.capabilities.by_name("agent", agent)
            body = str((cap or {}).get("body") or "")
            if body:
                return body[:6000]
        except Exception:  # noqa: BLE001
            pass
    return GENERIC_SYSTEM


def _sub_tools(ctx: Any, mode: str, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """子代理工具面：移除 delegate 自身；plan / chat 模式下不获得写工具。"""
    base = [dict(t) for t in tools if str(t.get("name") or "") != _common.DELEGATE_NAME]
    if mode not in ("plan", "chat"):
        return base
    out: list[dict[str, Any]] = []
    for tool in base:
        try:
            if ctx.tools.sensitive(str(tool.get("name") or "")):
                continue
        except Exception:  # noqa: BLE001
            pass
        out.append(tool)
    return out


async def _exec_one(
    ctx: Any, call: dict[str, Any], root: str, approval: dict[str, Any] | None = None
) -> str:
    """执行单个工具；敏感工具先走与主循环相同的审批链（拒绝则不执行）。"""
    name = str(call.get("name") or "")
    args = dict(call.get("arguments") or {})
    call_id = str(call.get("id") or util.uid("call_"))

    if approval:
        try:
            sensitive = bool(ctx.tools.sensitive(name))
        except Exception:  # noqa: BLE001
            sensitive = False
        allow = approval.get("always_allow") or set()
        policy = str(approval.get("policy") or "sensitive")
        if sensitive and policy in ("sensitive", "always") and name not in allow:
            request = {
                "id": util.uid("a_"),
                "task_id": str(approval.get("task_id") or ""),
                "session_id": str(approval.get("session_id") or ""),
                "tool": name,
                "arguments": args,
                "reason": f"子代理请求执行敏感工具 {name}",
                "status": "pending",
                "created_at": util.now(),
                "resolved_at": "",
            }
            try:
                decision = await ctx.sessions.request_approval(request) or {}
            except Exception:  # noqa: BLE001  审批通道故障按拒绝处理
                decision = {"status": "denied"}
            if str(decision.get("status") or "denied") == "denied":
                _safe_emit(ctx, request["task_id"], "tool_result", {
                    "id": call_id,
                    "name": name,
                    "content": "用户拒绝执行（子代理）",
                    "is_error": True,
                    "duration_ms": 0,
                    "started_at": util.now(),
                    "origin": "subagent",
                })
                return "用户拒绝执行该敏感工具（子代理）。"

    payload = {"id": call_id, "name": name, "arguments": args}
    try:
        result = await ctx.tools.execute(payload, root=root or None)
        return str((result or {}).get("content") or "")
    except Exception as exc:  # noqa: BLE001
        return f"工具执行失败：{type(exc).__name__}: {exc}"


async def run_subagent(
    ctx: Any,
    task_id: str,
    args: dict[str, Any],
    tools: list[dict[str, Any]],
    root: str,
    mode: str,
    approval: dict[str, Any] | None = None,
) -> str:
    """执行一个子代理任务，返回报告文本。

    :param args: ``{agent, task, context}``
    :param tools: 主循环已组装的工具定义列表
    :param root: 工具执行根目录（worktree 或 workspace）
    :param mode: 当前任务模式，plan / chat 时子代理无写工具
    :param approval: 主循环传入的审批上下文（task_id/session_id/policy/always_allow）
    """
    args = args if isinstance(args, dict) else {}
    agent = str(args.get("agent") or "").strip()
    subtask = str(args.get("task") or args.get("prompt") or "").strip()
    context = str(args.get("context") or "").strip()
    label = agent or "generic"
    _safe_emit(ctx, task_id, "subagent_start", {"agent": label, "task": subtask})

    system = _agent_system(ctx, agent)
    if mode in ("plan", "chat"):
        system += "\n\n" + READONLY_HINT
    user_parts = [f"子任务：{subtask or '（未提供）'}"]
    if context:
        user_parts.append(f"补充上下文：{context}")
    user_parts.append("请直接给出简洁的结论报告，不要派生新的子代理。")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    openai_tools = _common.to_openai_tools(_sub_tools(ctx, mode, tools))
    report = ""
    try:
        for _ in range(MAX_ROUNDS):
            try:
                message, usage = await ctx.llm.chat_with_usage(messages, openai_tools or None)
            except Exception:  # noqa: BLE001  模型不可用则结束内循环，保留已有报告
                break
            try:
                ctx.orc.record_cost(task_id, usage or {})
            except Exception:  # noqa: BLE001
                pass

            content = _common.strip_dsml(_common.content_of(message))
            # 关键：绝不递归派生子代理
            calls = [
                c for c in _common.normalize_calls(message)
                if c["name"] != _common.DELEGATE_NAME
            ]
            assistant = dict(message) if isinstance(message, dict) else {"role": "assistant", "content": content}
            assistant["role"] = "assistant"
            assistant["content"] = content
            if calls:
                assistant["tool_calls"] = [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {
                            "name": c["name"],
                            "arguments": json.dumps(c["arguments"], ensure_ascii=False),
                        },
                    }
                    for c in calls
                ]
            else:
                assistant.pop("tool_calls", None)
            messages.append(assistant)
            if content:
                report = content
            if not calls:
                break

            results = await asyncio.gather(*(_exec_one(ctx, c, root, approval) for c in calls))
            for call, text in zip(calls, results):
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
    except Exception:  # noqa: BLE001  子代理任何异常都收敛为兜底报告，不向主循环抛
        pass

    report = report or "子代理未产出有效结论。"
    _safe_emit(ctx, task_id, "subagent_done", {"agent": label, "report": report})
    return report
