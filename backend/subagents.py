"""子代理机制：对标 pstack 的 poteto-agent 和 comment-sicko。

poteto-agent：通用执行子代理，读完整 skill 与原则后工作
comment-sicko：只读代码审查子代理，按严重度编号问题

每个子代理有独立的 messages 上下文，通过工具定义暴露给主 agent。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import json

from assets import get_asset
from builtin_tools import call_builtin, tool_definitions as builtin_tool_definitions
from config import ROOT
from llm import chat, chat_with_usage, tools_to_openai
from memory import inject_context
from principles import context_for as principle_context

AGENTS_DIR = ROOT / "workspace" / "agents"
AGENTS_DIR.mkdir(parents=True, exist_ok=True)


def list_agents() -> list[dict[str, Any]]:
    out = []
    builtin = [
        {
            "name": "poteto-agent",
            "description": "通用执行子代理。读完整 skill 与原则后工作，适合委派独立任务。",
            "builtin": True,
        },
        {
            "name": "comment-sicko",
            "description": "只读审查子代理。按严重度编号问题，每条给权衡选项。不写代码。",
            "builtin": True,
        },
    ]
    out.extend(builtin)
    for path in sorted(AGENTS_DIR.glob("*.md")):
        out.append({"name": path.stem, "description": path.stem, "builtin": False, "path": str(path)})
    return out


def tool_definitions() -> list[dict[str, Any]]:
    """把子代理暴露为可调用工具。"""
    return [
        {
            "name": "subagent__delegate",
            "description": (
                "派生一个子代理执行独立任务。poteto-agent 用于执行，comment-sicko 用于只读代码审查。"
                "子代理有独立上下文，完成后返回报告。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {"type": "string", "enum": ["poteto-agent", "comment-sicko"], "description": "子代理类型"},
                    "task": {"type": "string", "description": "派给子代理的具体任务"},
                    "context": {"type": "string", "description": "子代理需要的上下文（可选）"},
                },
                "required": ["agent", "task"],
            },
            "_builtin": True,
        }
    ]


async def delegate(agent: str, task: str, context: str = "") -> str:
    """执行子代理，返回报告。"""
    if agent not in ("poteto-agent", "comment-sicko"):
        return f"未知子代理: {agent}"

    # 加载 agent 定义（如果有自定义文件）
    agent_file = AGENTS_DIR / f"{agent}.md"
    agent_instructions = ""
    if agent_file.exists():
        agent_instructions = agent_file.read_text(encoding="utf-8")

    if agent == "comment-sicko":
        system = (
            "你是 Comment Sicko，一个只读的代码审查子代理。\n"
            + agent_instructions
            + "\n按严重度（blocker/major/minor/nit）编号每个问题，每条给两个修法及代价。"
            "不要修改任何文件。没问题就说没问题。"
        )
    else:
        system = (
            "你是 poteto-agent，一个严谨的工程执行子代理。\n"
            + agent_instructions
            + "\n动手前读完整 skill 和原则。每条结论给证据或标注为推测。"
        )

    # 注入记忆与自动引用的原则
    brain = inject_context(2000)
    principles = principle_context(task)
    if brain:
        system += "\n\n## 记忆\n" + brain
    if principles:
        system += "\n\n" + principles

    user = f"任务：{task}"
    if context:
        user += f"\n\n上下文：\n{context}"

    # 子代理也获得内置工具（只读为主），能真正读代码
    tools = builtin_tool_definitions()
    if agent == "comment-sicko":
        # 审查者只读：去掉写文件工具
        tools = [t for t in tools if t["name"] != "builtin__write_file"]
    openai_tools = tools_to_openai(tools)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    final = ""
    max_rounds = 6
    try:
        for round_index in range(max_rounds):
            # 第 3 轮起提醒收尾，但不撤工具（DeepSeek 在无工具模式会输出 DSML 伪调用）
            if round_index == 3:
                messages.append({
                    "role": "user",
                    "content": "提醒：最多再查一项，下一轮必须直接输出文字结论，不要再调用工具。",
                })
            message, _ = await chat_with_usage(messages, openai_tools)
            final = str(message.get("content") or "")
            # 过滤 DSML 伪工具标记
            if "｜｜DSML｜｜" in final:
                final = final.split("<｜｜DSML｜｜")[0].strip()
            calls = message.get("tool_calls") or []
            if not calls:
                break
            messages.append(message)
            for call in calls:
                fn = call.get("function", {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:  # noqa: BLE001
                    args = {}
                try:
                    result = await call_builtin(name, args) if name.startswith("builtin__") else f"未知工具: {name}"
                except Exception as exc:  # noqa: BLE001
                    result = f"工具失败: {exc}"
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": str(result)[:6000]})
        if not final:
            # 兜底：给一次无工具收尾，并把已收集的工具结果塞进 prompt
            collected = "\n\n".join(
                str(m.get("content", ""))[:3000]
                for m in messages if m.get("role") == "tool"
            )[:8000]
            message, _ = await chat_with_usage([
                {"role": "system", "content": "你是审查助手。直接输出文字结论，禁止任何工具调用标记。"},
                {"role": "user", "content": f"任务：{task}\n\n已收集的材料：\n{collected}\n\n请基于材料给出结论。"},
            ], None)
            final = str(message.get("content") or "")
            if "｜｜DSML｜｜" in final:
                final = final.split("<｜｜DSML｜｜")[0].strip()
        return final or "(无输出)"
    except Exception as exc:  # noqa: BLE001
        return f"子代理执行失败: {exc}"
