"""OpenAI 兼容 LLM 客户端。支持普通调用、流式调用与 tool calling。"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from config import load_config


def _endpoint() -> tuple[str, str, str]:
    cfg = load_config()
    llm = cfg["llm"]
    base = llm["base_url"].rstrip("/")
    return base, llm["api_key"], llm["model"]


def _headers() -> dict[str, str]:
    _, key, _ = _endpoint()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _payload(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, stream: bool) -> dict[str, Any]:
    cfg = load_config()["llm"]
    payload: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": cfg.get("temperature", 0.3),
        "max_tokens": cfg.get("max_tokens", 4096),
        "stream": stream,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return payload


async def chat(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """非流式调用，返回完整 assistant message（usage 存在 _last_usage 上下文变量）。"""
    result, _ = await chat_with_usage(messages, tools)
    return result


async def chat_with_usage(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """非流式调用，同时返回 message 和 usage。"""
    base, _, _ = _endpoint()
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await client.post(
            f"{base}/chat/completions", headers=_headers(), json=_payload(messages, tools, False)
        )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"], data.get("usage") or {}


async def chat_stream(messages: list[dict[str, Any]]) -> AsyncIterator[str]:
    """流式输出文本增量。"""
    base, _, _ = _endpoint()
    async with httpx.AsyncClient(timeout=180) as client:
        async with client.stream(
            "POST", f"{base}/chat/completions", headers=_headers(), json=_payload(messages, None, True)
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if raw == "[DONE]":
                    break
                try:
                    delta = json.loads(raw)["choices"][0]["delta"].get("content")
                except Exception:  # noqa: BLE001
                    continue
                if delta:
                    yield delta


async def check_health() -> dict[str, Any]:
    base, key, model = _endpoint()
    result: dict[str, Any] = {"base_url": base, "model": model, "api_key_set": bool(key), "reachable": False}
    if not key:
        result["error"] = "未配置 API Key"
        return result
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(f"{base}/models", headers=_headers())
        result["reachable"] = resp.status_code < 400
        if not result["reachable"]:
            result["error"] = f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
    return result


def tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把内部工具描述转成 OpenAI function calling 格式。"""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("inputSchema") or t.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for t in tools
    ]
