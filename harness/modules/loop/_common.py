"""loop 内部通用纯函数：DSML 伪标记剥离、tool_calls 规范化、OpenAI 工具面转换、结果补全。

仅依赖 ``core`` 与标准库，不触碰任何其它 ``modules.*``；供 ``runner.py`` / ``subagent.py``
共用，避免二者互相 import 造成循环依赖。
"""
from __future__ import annotations

import json
import re
from typing import Any

from core import util

# 子代理委派工具的定义（主循环追加到工具面，子代理自身不再派生）
DELEGATE_NAME = "subagent__delegate"
DELEGATE_TOOL: dict[str, Any] = {
    "name": DELEGATE_NAME,
    "description": "委派一个精简子代理处理独立子任务，返回文本报告。不可在子任务里继续派生子代理。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "能力库中 agent 的名称，可留空使用通用子代理"},
            "task": {"type": "string", "description": "要委派的子任务描述"},
            "context": {"type": "string", "description": "补充上下文，可留空"},
        },
        "required": ["task"],
    },
    "origin": "builtin",
}

# DSML / 伪工具调用块：整块剥离，绝不解析成真正的工具调用。
# DeepSeek 等模型偶发把工具调用写进 message.content（v1 踩过），这里统一清掉。
_DSML_BLOCKS = re.compile(
    r"<\|DSML\|>.*?<\|/DSML\|>"
    r"|<tool_call\b[^>]*>.*?</tool_call>"
    r"|<tool_response\b[^>]*>.*?</tool_response>"
    r"|<function_calls\b[^>]*>.*?</function_calls>",
    re.S | re.I,
)
# 零散的 DSML 特殊 token 与孤立标签
_DSML_TAGS = re.compile(
    r"<\|[^>|]*\|>"
    r"|</?(?:tool_call|tool_calls|tool_response|tool_separator|function_calls|invoke|parameter)\b[^>]*>",
    re.I,
)
# DeepSeek-flash 常用「全角竖线」写 DSML：<｜｜DSML｜｜ calls> ... </｜｜DSML｜｜ calls>。
# 这类标记独占一行、参数内容跟在 > 之后，按整行删除最干净（半角形式同样覆盖）。
_DSML_LINES = re.compile(
    r"^\s*</?[|｜]{0,2}\s*DSML\b[^\n]*$",
    re.M | re.I,
)


def looks_like_dsml(content: str) -> bool:
    """正文是否含 DSML 伪工具标记（供主循环决定要不要重试纯文本回答）。"""
    if not content:
        return False
    return "DSML" in content or "tool_call" in content or "<｜｜" in content


def strip_dsml(content: str) -> str:
    """剥离正文里的 DSML / 伪工具调用标记，只保留可读文本。

    含 ``<|DSML|>`` / ``<｜｜DSML｜｜`` / ``<tool_call>`` 之类标记的片段会被清掉，
    但**不会**被解析成工具调用；真正的工具调用只认 ``message["tool_calls"]``（OpenAI 标准）。
    """
    if not content:
        return ""
    text = _DSML_BLOCKS.sub("", content)
    text = _DSML_LINES.sub("", text)
    text = _DSML_TAGS.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def content_of(message: Any) -> str:
    """从 LLM 返回的 message 中取出文本内容，兼容 str / dict / 多模态列表。"""
    if isinstance(message, str):
        return message
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    return ""


def coerce_arguments(raw: Any) -> dict[str, Any]:
    """解析 arguments：dict 直接用，JSON 字符串尝试解析，失败一律返回 ``{}`` 不崩。"""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def normalize_calls(message: Any) -> list[dict[str, Any]]:
    """把 OpenAI ``message["tool_calls"]`` 规范化为 ``[{id, name, arguments}]``。

    兼容嵌套 ``function`` 与扁平 ``{id, name, arguments}`` 两种形态；缺 id 时补齐。
    DSML 伪标记写在正文里，不在此处解析。
    """
    if not isinstance(message, dict):
        return []
    raw = message.get("tool_calls")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = str(function.get("name") or item.get("name") or "").strip()
        if not name:
            continue
        call_id = str(item.get("id") or item.get("tool_call_id") or util.uid("call_"))
        raw_args = function.get("arguments") if "arguments" in function else item.get("arguments")
        out.append({"id": call_id, "name": name, "arguments": coerce_arguments(raw_args)})
    return out


def as_openai_tool_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把规范化后的 call 列表还原成可回填进 messages 的 OpenAI tool_calls 结构。"""
    return [
        {
            "id": call["id"],
            "type": "function",
            "function": {
                "name": call["name"],
                "arguments": json.dumps(call["arguments"], ensure_ascii=False),
            },
        }
        for call in calls
    ]


def to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 ToolDef 列表转成 OpenAI ``tools`` 参数；跳过 ``_error`` 占位项。"""
    out: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or tool.get("_error"):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        schema = tool.get("inputSchema") or tool.get("parameters")
        params = dict(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "parameters": params,
                },
            }
        )
    return out


def dedup_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 name 去重（保留首个），丢弃无名称与 ``_error`` 占位项。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict) or tool.get("_error"):
            continue
        name = str(tool.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(dict(tool))
    return out


def origin_of(name: str) -> str:
    """按工具名前缀推断 origin，与 ``ToolResult.origin`` 保持一致。"""
    if not name or name.startswith("builtin__") or name == DELEGATE_NAME:
        return "builtin"
    if name.startswith("plugin__"):
        parts = name.split("__")
        return f"plugin:{parts[1]}" if len(parts) > 2 else "plugin:unknown"
    if "__" in name:
        return f"mcp:{name.split('__', 1)[0]}"
    return "builtin"


def schema_of(name: str, by_name: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """取工具定义里的 inputSchema，缺失时给空的 object schema（供 tool_call 事件用）。"""
    tool = by_name.get(name) or {}
    schema = tool.get("inputSchema") or tool.get("parameters")
    return dict(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}


def normalize_result(
    result: Any,
    call_id: str,
    name: str,
    origin: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """把 ``ctx.tools.execute`` 的返回值补全成契约 §1 的完整 ToolResult dict。"""
    data: dict[str, Any] = dict(result) if isinstance(result, dict) else {}
    data["call_id"] = str(data.get("call_id") or call_id)
    data["name"] = str(data.get("name") or name)
    data["content"] = str(data.get("content") if data.get("content") is not None else "")
    data["is_error"] = bool(data.get("is_error"))
    try:
        data["duration_ms"] = int(data.get("duration_ms") or 0)
    except (TypeError, ValueError):
        data["duration_ms"] = 0
    data["started_at"] = str(data.get("started_at") or util.now())
    data["origin"] = str(data.get("origin") or origin)
    raw_args = data.get("arguments")
    data["arguments"] = dict(raw_args) if isinstance(raw_args, dict) else dict(arguments)
    return data
