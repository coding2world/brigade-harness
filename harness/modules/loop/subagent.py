"""子代理内循环（``subagent__delegate``）。

上限 ``rounds`` 轮工具调用，emit ``subagent_start`` / ``subagent_done``（带 ``sub_id``），
返回文本报告；**绝不递归派生子代理**。仅依赖 ``core`` 与标准库 + 本包 ``_common``。

并行说明：父循环同轮的多个 delegate 调用会被 ``asyncio.gather`` 并发调度，
每个子代理有独立槽位、超时与预算。多个子代理共享同一 root 时，写类工具通过传入的
``write_lock`` 串行，读类工具不受影响，避免同文件并发写相互覆盖。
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

# 粗略单价（USD / 1M tokens），只用于子代理独立预算闸门，与 orc 正式计费无关
_PRICE_IN = 0.14
_PRICE_OUT = 0.28


def _usd(usage: dict[str, Any]) -> float:
    """按 token 数粗估花费，用于子代理预算保护。"""
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return 0.0
    return prompt / 1_000_000 * _PRICE_IN + completion / 1_000_000 * _PRICE_OUT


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
    ctx: Any,
    task_id: str,
    call: dict[str, Any],
    root: str,
    approval: dict[str, Any] | None,
    sub_id: str,
    round_no: int,
    write_lock: asyncio.Lock | None,
) -> str:
    """执行单个子代理工具调用，并发出 tool_call / tool_result 事件。

    敏感工具走与主循环相同的审批链（拒绝则不执行）；共享 root 时写类工具加锁串行。
    """
    name = str(call.get("name") or "")
    args = dict(call.get("arguments") or {})
    call_id = str(call.get("id") or util.uid("call_"))
    origin = _common.origin_of(name)
    try:
        sensitive = bool(ctx.tools.sensitive(name))
    except Exception:  # noqa: BLE001
        sensitive = False

    # 让前端能看到子代理在做什么（sub_id 区分不同子代理）
    _safe_emit(ctx, task_id, "tool_call", {
        "id": call_id,
        "name": name,
        "arguments": dict(args),
        "origin": origin,
        "round": max(1, int(round_no or 1)),
        "step": 0,
        "sub_id": sub_id,
    })

    denied = False
    if sensitive and approval:
        allow = approval.get("always_allow") or set()
        policy = str(approval.get("policy") or "sensitive")
        if policy in ("sensitive", "always") and name not in allow:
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
            denied = str(decision.get("status") or "denied") == "denied"

    if denied:
        content, is_error = "用户拒绝执行（子代理）", True
    else:
        payload = {"id": call_id, "name": name, "arguments": args}
        try:
            if write_lock is not None and sensitive:
                async with write_lock:  # 共享 root 时写操作串行，避免并发覆盖
                    result = await ctx.tools.execute(payload, root=root or None)
            else:
                result = await ctx.tools.execute(payload, root=root or None)
            content = str((result or {}).get("content") or "")
            is_error = bool((result or {}).get("is_error"))
        except Exception as exc:  # noqa: BLE001
            content, is_error = f"工具执行失败：{type(exc).__name__}: {exc}", True

    _safe_emit(ctx, task_id, "tool_result", {
        "id": call_id,
        "name": name,
        "content": content,
        "is_error": is_error,
        "duration_ms": 0,
        "started_at": util.now(),
        "origin": origin,
        "sub_id": sub_id,
    })
    return content


async def run_subagent(
    ctx: Any,
    task_id: str,
    args: dict[str, Any],
    tools: list[dict[str, Any]],
    root: str,
    mode: str,
    approval: dict[str, Any] | None = None,
    rounds: int = MAX_ROUNDS,
    budget_usd: float = 0.0,
    write_lock: asyncio.Lock | None = None,
) -> str:
    """执行一个子代理任务，返回报告文本。

    :param args: ``{agent, task, context}``
    :param tools: 主循环已组装的工具定义列表
    :param root: 工具执行根目录（worktree 或 workspace）
    :param mode: 当前任务模式，plan / chat 时子代理无写工具
    :param approval: 主循环传入的审批上下文（task_id/session_id/policy/always_allow）
    :param rounds: 该子代理最大轮次
    :param budget_usd: 该子代理独立预算（0 表示不限制）；用尽即提前收尾
    :param write_lock: 多子代理共享 root 时的写互斥锁
    """
    args = args if isinstance(args, dict) else {}
    agent = str(args.get("agent") or "").strip()
    subtask = str(args.get("task") or args.get("prompt") or "").strip()
    context = str(args.get("context") or "").strip()
    label = agent or "generic"
    sub_id = util.uid("sub_")
    try:
        rounds = max(1, int(rounds))
    except (TypeError, ValueError):
        rounds = MAX_ROUNDS

    _safe_emit(ctx, task_id, "subagent_start", {
        "sub_id": sub_id,
        "agent": label,
        "task": subtask,
        "rounds": rounds,
    })

    def _cancelled() -> bool:
        """父任务被取消时子代理应立即停止，避免资源泄漏与无效计费。"""
        try:
            return bool(getattr(ctx, "loop", None) and ctx.loop.is_cancelled(task_id))
        except Exception:  # noqa: BLE001
            return False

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
    used_rounds = 0
    spent = 0.0
    exhausted = False
    try:
        for round_no in range(1, rounds + 1):
            if _cancelled():
                break
            used_rounds = round_no
            try:
                message, usage = await ctx.llm.chat_with_usage(messages, openai_tools or None)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  模型不可用则结束内循环，保留已有报告
                break
            try:
                ctx.orc.record_cost(task_id, usage or {})
            except Exception:  # noqa: BLE001
                pass
            spent += _usd(usage or {})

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

            results = await asyncio.gather(*(
                _exec_one(ctx, task_id, c, root, approval, sub_id, round_no, write_lock)
                for c in calls
            ))
            for call, text in zip(calls, results):
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})

            # 独立预算闸门：用尽即收尾，不牵连父任务
            if budget_usd > 0 and spent >= budget_usd:
                exhausted = True
                if not report:
                    report = f"（子代理预算 {budget_usd:.4f} USD 已用尽，提前结束）"
                break
    except asyncio.CancelledError:
        raise  # 父任务取消时向上传播，让 gather 统一收敛
    except Exception:  # noqa: BLE001  其它异常收敛为兜底报告，不向主循环抛
        pass

    if not report:
        report = "子代理已取消，未产出结论。" if _cancelled() else "子代理未产出有效结论。"
    _safe_emit(ctx, task_id, "subagent_done", {
        "sub_id": sub_id,
        "agent": label,
        "report": report,
        "rounds": used_rounds,
        "cost_usd": round(spent, 6),
        "exhausted": bool(exhausted),
    })
    return report
