"""OpenAI 兼容 LLM 客户端。每次调用重新读配置，改模型/Key 立即生效。"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from core.context import Context


class LLMClient:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    def _llm(self) -> dict[str, Any]:
        return self.ctx.config().get("llm") or {}

    def _endpoint(self) -> tuple[str, str, str]:
        llm = self._llm()
        return str(llm.get("base_url", "")).rstrip("/"), str(llm.get("api_key", "")), str(llm.get("model", ""))

    def _headers(self) -> dict[str, str]:
        _, key, _ = self._endpoint()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _payload(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, stream: bool) -> dict[str, Any]:
        llm = self._llm()
        payload: dict[str, Any] = {
            "model": llm.get("model", ""),
            "messages": messages,
            "temperature": llm.get("temperature", 0.3),
            "max_tokens": llm.get("max_tokens", 4096),
            "stream": stream,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return payload

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        message, _ = await self.chat_with_usage(messages, tools)
        return message

    async def chat_with_usage(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        base, _, _ = self._endpoint()
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"{base}/chat/completions",
                headers=self._headers(),
                json=self._payload(messages, tools, False),
            )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"], data.get("usage") or {}

    async def chat_stream(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        base, _, _ = self._endpoint()
        async with httpx.AsyncClient(timeout=180) as client:
            async with client.stream(
                "POST",
                f"{base}/chat/completions",
                headers=self._headers(),
                json=self._payload(messages, None, True),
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

    @staticmethod
    def to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for tool in tools:
            if tool.get("_error"):
                continue
            params = tool.get("inputSchema") or tool.get("parameters") or {"type": "object", "properties": {}}
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": params,
                    },
                }
            )
        return out

    async def health(self) -> dict[str, Any]:
        base, key, model = self._endpoint()
        result: dict[str, Any] = {"base_url": base, "model": model, "api_key_set": bool(key), "reachable": False}
        if not key:
            result["error"] = "未配置 API Key"
            return result
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(f"{base}/models", headers=self._headers())
            result["reachable"] = resp.status_code < 400
            if not result["reachable"]:
                result["error"] = f"HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            result["error"] = str(exc)
        return result
