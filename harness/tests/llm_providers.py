"""LLM provider 验收：OpenAI 兼容接口与 Anthropic Messages 接口共用同一套内部消息格式。

全部走 ``httpx.MockTransport``，不发真实网络请求、不花 token：
1. OpenAI：请求体 / 响应 / usage 原样透传；
2. Anthropic：system 提取、tool_use / tool_result 转换、工具 schema、usage 映射；
3. 两家的流式文本增量都能正确拼接；
4. 健康检查区分 401 / 可达，provider 推断兼容旧配置；
5. 工具参数 JSON 非法时降级不崩。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from core.llm import LLMClient, infer_provider  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    RESULTS.append((bool(ok), label))
    print(("OK   " if ok else "FAIL ") + label + (f" | {detail}" if detail else ""))


class Ctx:
    def __init__(self, llm: dict) -> None:
        self._llm = llm

    def config(self) -> dict:
        return {"llm": self._llm}


def collect(gen) -> str:
    async def run() -> str:
        chunks = []
        async for part in gen:
            chunks.append(part)
        return "".join(chunks)

    return asyncio.run(run())


# ------------------------------------------------------------------ 1. OpenAI
def test_openai() -> None:
    print("\n[1] OpenAI 兼容接口")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "done",
                            "tool_calls": [
                                {"id": "call_1", "type": "function",
                                 "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}}
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    client = LLMClient(
        Ctx({"provider": "openai", "base_url": "https://api.example.com/v1",
             "api_key": "sk-test", "model": "gpt-x", "temperature": 0.2, "max_tokens": 128}),
        transport=httpx.MockTransport(handler),
    )
    tools = [{"name": "read_file", "description": "read", "inputSchema": {"type": "object", "properties": {}}}]
    message, usage = asyncio.run(
        client.chat_with_usage(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            tools,
        )
    )
    check(seen["path"] == "/v1/chat/completions", "走 /chat/completions", seen["path"])
    check(seen["auth"] == "Bearer sk-test", "Bearer 鉴权头")
    check(seen["body"]["model"] == "gpt-x" and seen["body"]["max_tokens"] == 128, "模型/参数透传")
    check(seen["body"]["tools"][0]["type"] == "function", "工具按 OpenAI 格式发送")
    check(message["content"] == "done" and message["tool_calls"][0]["id"] == "call_1", "响应透传")
    check(usage["total_tokens"] == 15, "usage 透传", str(usage))


# --------------------------------------------------------------- 2. Anthropic
def test_anthropic() -> None:
    print("\n[2] Anthropic Messages 接口")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "我来查看文件。"},
                    {"type": "tool_use", "id": "toolu_1", "name": "read_file",
                     "input": {"path": "a.txt"}},
                ],
                "usage": {"input_tokens": 21, "output_tokens": 7},
            },
        )

    client = LLMClient(
        Ctx({"provider": "anthropic", "base_url": "https://api.anthropic.com",
             "api_key": "sk-ant", "model": "claude-x", "max_tokens": 256}),
        transport=httpx.MockTransport(handler),
    )
    tools = [
        {"name": "read_file", "description": "read",
         "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
        {"name": "bad", "inputSchema": "not-a-dict"},
    ]
    message, usage = asyncio.run(
        client.chat_with_usage(
            [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "看一下 a.txt"},
                {"role": "assistant", "content": "我调用工具",
                 "tool_calls": [{"id": "toolu_0", "type": "function",
                                 "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}}]},
                {"role": "tool", "tool_call_id": "toolu_0", "content": "hello"},
                {"role": "tool", "tool_call_id": "toolu_0", "content": "world"},
            ],
            tools,
        )
    )
    check(seen["path"] == "/v1/messages", "走 /v1/messages", seen["path"])
    check(seen["headers"].get("x-api-key") == "sk-ant", "x-api-key 鉴权")
    check(seen["headers"].get("anthropic-version") == "2023-06-01", "anthropic-version 头")
    check(seen["body"]["system"] == "你是助手", "system 提取到顶层")
    check(seen["body"]["tools"][0]["input_schema"]["type"] == "object", "工具用 input_schema")
    check(seen["body"]["tools"][1]["input_schema"]["type"] == "object", "非法 schema 降级为 object")
    # 两条 tool 结果应合并进同一条 user 消息
    tool_msgs = [m for m in seen["body"]["messages"] if m["role"] == "user"
                 and isinstance(m["content"], list)
                 and m["content"] and m["content"][0].get("type") == "tool_result"]
    check(len(tool_msgs) == 1 and len(tool_msgs[0]["content"]) == 2,
          "连续 tool 结果合并为一条 user 消息", f"{len(tool_msgs)} 条")
    check(message["content"] == "我来查看文件。" and message["tool_calls"][0]["function"]["name"] == "read_file",
          "响应转回内部格式")
    check(usage == {"prompt_tokens": 21, "completion_tokens": 7, "total_tokens": 28,
                    "input_tokens": 21, "output_tokens": 7}, "usage 映射", str(usage))


# ------------------------------------------------------------------ 3. 流式
def test_stream() -> None:
    print("\n[3] 流式增量")
    openai_sse = (
        'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
        'data: [DONE]\n\n'
    )
    anthropic_sse = (
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"你"}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"好"}}\n\n'
        'event: message_stop\n'
        'data: {"type":"message_stop"}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        stream = openai_sse if body.get("model") == "gpt-x" else anthropic_sse
        return httpx.Response(200, content=stream.encode("utf-8"),
                              headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    openai = LLMClient(Ctx({"provider": "openai", "base_url": "https://x/v1", "api_key": "k",
                            "model": "gpt-x"}), transport=transport)
    anthropic = LLMClient(Ctx({"provider": "anthropic", "base_url": "https://x", "api_key": "k",
                               "model": "claude-x"}), transport=transport)
    check(collect(openai.chat_stream([{"role": "user", "content": "hi"}])) == "你好", "OpenAI 流式拼接")
    check(collect(anthropic.chat_stream([{"role": "user", "content": "hi"}])) == "你好", "Anthropic 流式拼接")


# ------------------------------------------------------------------ 4. 健康检查
def test_health() -> None:
    print("\n[4] 健康检查与 provider 推断")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == "Bearer bad":
            return httpx.Response(401, json={"error": "bad key"})
        return httpx.Response(200, json={"data": [{"id": "m-1"}, {"id": "m-2"}]})

    transport = httpx.MockTransport(handler)
    ok = LLMClient(Ctx({"provider": "openai", "base_url": "https://x/v1", "api_key": "k",
                        "model": "m"}), transport=transport)
    bad = LLMClient(Ctx({"provider": "openai", "base_url": "https://x/v1", "api_key": "bad",
                         "model": "m"}), transport=transport)
    no_key = LLMClient(Ctx({"provider": "openai", "base_url": "https://x/v1", "api_key": "",
                            "model": "m"}), transport=transport)
    r_ok = asyncio.run(ok.health())
    r_bad = asyncio.run(bad.health())
    r_no = asyncio.run(no_key.health())
    check(r_ok["reachable"] and r_ok["models"] == ["m-1", "m-2"], "可达并返回模型列表", str(r_ok.get("models")))
    check(not r_bad["reachable"] and "拒绝" in r_bad.get("error", ""), "401 明确提示 Key 被拒", str(r_bad.get("error")))
    check(not r_no["reachable"] and "未配置" in r_no.get("error", ""), "无 Key 明确提示")
    check(infer_provider({"base_url": "https://api.anthropic.com"}) == "anthropic", "旧配置按 base_url 推断")
    check(infer_provider({"provider": "anthropic", "base_url": "https://x/v1"}) == "anthropic", "显式 provider 优先")


# ------------------------------------------------------------------ 5. 边界
def test_edges() -> None:
    print("\n[5] 边界：非法工具参数 / 空正文")
    msgs = [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "x", "arguments": "{not json"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    system, out = LLMClient.to_anthropic_messages(msgs)
    check(system == "" and out[0]["role"] == "assistant", "空 system / assistant 结构")
    block = out[0]["content"][0]
    check(block["type"] == "tool_use" and block["input"] == {"input": "{not json"},
          "非法参数降级不崩", str(block["input"]))
    check(out[1]["content"][0]["type"] == "tool_result", "tool 结果紧随其后")


def main() -> int:
    print("=" * 68)
    print("LLM Provider 验收（OpenAI / Anthropic）")
    print("=" * 68)
    test_openai()
    test_anthropic()
    test_stream()
    test_health()
    test_edges()
    passed = sum(1 for ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 68)
    for ok, label in RESULTS:
        if not ok:
            print(f"FAIL {label}")
    print(f"==== LLM：{passed}/{total} 通过 ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
