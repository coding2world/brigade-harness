"""LLM 客户端：同一套内部消息格式，背后可走 OpenAI 兼容接口或 Anthropic Messages 接口。

内部一律用 OpenAI 风格的 plain dict（loop/sessions 只认识这个）：

* ``{"role": "system"|"user"|"assistant", "content": "..."}``
* assistant 带工具调用时额外挂 ``tool_calls``（``function.arguments`` 是 JSON 字符串）
* 工具结果以 ``{"role": "tool", "tool_call_id": "...", "content": "..."}`` 回填

``provider`` 取 ``openai``（默认，兼容 DeepSeek / Ollama / vLLM 等）或 ``anthropic``。
每次调用重新读配置，改模型 / Key / 接口立即生效。
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from core.context import Context

PROVIDERS = ("openai", "anthropic")
DEFAULT_BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
}
ANTHROPIC_VERSION = "2023-06-01"


def infer_provider(llm: dict[str, Any]) -> str:
    """显式 provider 优先；否则按 base_url 猜（兼容旧配置）。"""
    value = str(llm.get("provider") or "").strip().lower()
    if value in PROVIDERS:
        return value
    base = str(llm.get("base_url") or "").lower()
    return "anthropic" if "anthropic" in base else "openai"


def _json_args(raw: Any) -> dict[str, Any]:
    """工具参数统一成 dict：字符串按 JSON 解析，非法则包成 ``{"input": raw}``。"""
    if isinstance(raw, dict):
        return raw
    if raw in (None, ""):
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {"input": parsed}
    except (TypeError, ValueError):
        return {"input": raw}


class LLMClient:
    def __init__(self, ctx: Context, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.ctx = ctx
        # 仅测试注入（httpx.MockTransport）；生产保持 None
        self._transport = transport

    # ------------------------------------------------------------------ 配置
    def _llm(self) -> dict[str, Any]:
        return self.ctx.config().get("llm") or {}

    def _settings(self) -> dict[str, Any]:
        return self._settings_from(self._llm())

    def _settings_from(self, llm: dict[str, Any]) -> dict[str, Any]:
        llm = llm or {}
        provider = infer_provider(llm)
        base = str(llm.get("base_url") or "").strip().rstrip("/")
        if not base:
            base = DEFAULT_BASE[provider]
        return {
            "provider": provider,
            "base_url": base,
            "api_key": str(llm.get("api_key") or ""),
            "model": str(llm.get("model") or ""),
            "temperature": llm.get("temperature", 0.3),
            "max_tokens": int(llm.get("max_tokens") or 4096),
        }

    def _headers(self, cfg: dict[str, Any]) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = cfg["api_key"]
        if cfg["provider"] == "anthropic":
            headers["anthropic-version"] = ANTHROPIC_VERSION
            if key:
                headers["x-api-key"] = key
        elif key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {"timeout": 180}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    # --------------------------------------------------------------- 请求构造
    def _openai_payload(
        self, cfg: dict[str, Any], messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None, stream: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": cfg["model"],
            "messages": messages,
            "temperature": cfg["temperature"],
            "max_tokens": cfg["max_tokens"],
            "stream": stream,
        }
        if tools:
            payload["tools"] = self._openai_tools(tools)
            payload["tool_choice"] = "auto"
        return payload

    def _openai_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """兼容两种入参：已是 OpenAI 工具格式就原样用，内部工具面则现场转换。"""
        if tools and all(("type" in tool or "function" in tool) for tool in tools):
            return tools
        return self.to_openai(tools)

    def _anthropic_payload(
        self, cfg: dict[str, Any], messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None, stream: bool,
    ) -> dict[str, Any]:
        system, converted = self.to_anthropic_messages(messages)
        payload: dict[str, Any] = {
            "model": cfg["model"],
            "messages": converted,
            "max_tokens": cfg["max_tokens"],
            "temperature": cfg["temperature"],
            "stream": stream,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = self.to_anthropic_tools(tools)
            payload["tool_choice"] = {"type": "auto"}
        return payload

    # --------------------------------------------------------------- 消息转换
    @staticmethod
    def to_anthropic_messages(
        messages: list[dict[str, Any]],
    ) -> tuple[str, list[dict[str, Any]]]:
        """OpenAI 风格消息 → (system, Anthropic messages)。

        连续的工具结果合并进同一条 user 消息的 ``tool_result`` 块，
        否则 Anthropic 会拒绝「tool_use 后必须紧跟 tool_result」的结构。
        """
        system_parts: list[str] = []
        out: list[dict[str, Any]] = []
        pending_results: list[dict[str, Any]] = []

        def flush_results() -> None:
            if pending_results:
                out.append({"role": "user", "content": list(pending_results)})
                pending_results.clear()

        for message in messages or []:
            role = str(message.get("role") or "")
            content = message.get("content")
            if role == "system":
                text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                if text:
                    system_parts.append(text)
                continue
            if role == "tool":
                pending_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": str(message.get("tool_call_id") or ""),
                        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                    }
                )
                continue
            flush_results()
            if role == "user":
                out.append({"role": "user", "content": content if isinstance(content, str) else str(content or "")})
                continue
            if role != "assistant":
                continue

            blocks: list[dict[str, Any]] = []
            if content:
                blocks.append({"type": "text", "text": str(content)})
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "input": _json_args(fn.get("arguments")),
                    }
                )
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        flush_results()
        return "\n\n".join(part for part in system_parts if part), out

    @staticmethod
    def to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """内部工具面 → Anthropic ``tools``（``input_schema``）。"""
        out: list[dict[str, Any]] = []
        for tool in tools:
            if tool.get("_error"):
                continue
            params = tool.get("inputSchema") or tool.get("parameters") or {
                "type": "object",
                "properties": {},
            }
            if not isinstance(params, dict) or params.get("type") != "object":
                params = {"type": "object", "properties": params if isinstance(params, dict) else {}}
            out.append(
                {
                    "name": str(tool.get("name") or ""),
                    "description": str(tool.get("description") or ""),
                    "input_schema": params,
                }
            )
        return out

    @staticmethod
    def from_anthropic_message(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Anthropic Messages 响应 → (OpenAI 风格 message, 统一 usage)。"""
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text") or ""))
            elif kind == "tool_use":
                calls.append(
                    {
                        "id": str(block.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
        message: dict[str, Any] = {"role": "assistant", "content": "".join(texts)}
        if calls:
            message["tool_calls"] = calls
        usage_raw = data.get("usage") or {}
        prompt = int(usage_raw.get("input_tokens") or 0)
        completion = int(usage_raw.get("output_tokens") or 0)
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "input_tokens": prompt,
            "output_tokens": completion,
        }
        return message, usage

    # --------------------------------------------------------------- 调用
    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        message, _ = await self.chat_with_usage(messages, tools)
        return message

    async def chat_with_usage(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        cfg = self._settings()
        async with self._client() as client:
            if cfg["provider"] == "anthropic":
                resp = await client.post(
                    f"{cfg['base_url']}/v1/messages",
                    headers=self._headers(cfg),
                    json=self._anthropic_payload(cfg, messages, tools, False),
                )
                resp.raise_for_status()
                return self.from_anthropic_message(resp.json())
            resp = await client.post(
                f"{cfg['base_url']}/chat/completions",
                headers=self._headers(cfg),
                json=self._openai_payload(cfg, messages, tools, False),
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"], data.get("usage") or {}

    async def chat_stream(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        cfg = self._settings()
        async with self._client() as client:
            if cfg["provider"] == "anthropic":
                async with client.stream(
                    "POST",
                    f"{cfg['base_url']}/v1/messages",
                    headers=self._headers(cfg),
                    json=self._anthropic_payload(cfg, messages, None, True),
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        raw = line[6:].strip()
                        if not raw or raw == "[DONE]":
                            continue
                        try:
                            event = json.loads(raw)
                        except ValueError:
                            continue
                        if event.get("type") == "content_block_delta":
                            delta = event.get("delta") or {}
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                yield str(delta["text"])
                    return
            async with client.stream(
                "POST",
                f"{cfg['base_url']}/chat/completions",
                headers=self._headers(cfg),
                json=self._openai_payload(cfg, messages, None, True),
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

    # --------------------------------------------------------------- 健康检查
    async def health(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        """健康检查；``override`` 只用于「测试连接」按表单值试连，不落盘。"""
        llm = dict(self._llm())
        if isinstance(override, dict):
            for key in ("provider", "base_url", "api_key", "model"):
                value = override.get(key)
                if isinstance(value, str) and value.strip():
                    llm[key] = value.strip()
        cfg = self._settings_from(llm)
        result: dict[str, Any] = {
            "provider": cfg["provider"],
            "base_url": cfg["base_url"],
            "model": cfg["model"],
            "api_key_set": bool(cfg["api_key"]),
            "reachable": False,
        }
        if not cfg["api_key"]:
            result["error"] = "未配置 API Key"
            return result
        try:
            async with self._client() as client:
                if cfg["provider"] == "anthropic":
                    resp = await client.get(
                        f"{cfg['base_url']}/v1/models",
                        headers=self._headers(cfg),
                        timeout=20,
                    )
                else:
                    resp = await client.get(f"{cfg['base_url']}/models", headers=self._headers(cfg), timeout=20)
            result["reachable"] = resp.status_code < 400
            if not result["reachable"]:
                if resp.status_code in (401, 403):
                    result["error"] = "API Key 被拒绝"
                else:
                    result["error"] = f"HTTP {resp.status_code}"
            else:
                result["models"] = self._model_names(resp)
        except Exception as exc:  # noqa: BLE001
            result["error"] = str(exc)
        return result

    @staticmethod
    def _model_names(resp: httpx.Response) -> list[str]:
        """从 /models 响应提取模型名（OpenAI 与 Anthropic 结构不同，尽量兼容）。"""
        try:
            data = resp.json()
        except ValueError:
            return []
        rows = data.get("data") if isinstance(data, dict) else None
        names: list[str] = []
        for row in rows or []:
            if isinstance(row, dict):
                name = row.get("id") or row.get("name")
                if name:
                    names.append(str(name))
        return names[:50]
