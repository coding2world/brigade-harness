"""MCP 服务器管理：配置、连接、工具发现与调用。

配置文件为 workspace/mcp/*.json，每条一个 server：
  {"name": "filesystem", "transport": "stdio", "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]}
  {"name": "remote", "transport": "http", "url": "http://127.0.0.1:3000/mcp", "headers": {}}
"""
from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from config import workspace_path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def mcp_dir() -> Path:
    return workspace_path("mcp")


def list_servers() -> list[dict[str, Any]]:
    servers = []
    for path in sorted(mcp_dir().glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["_file"] = path.name
            servers.append(data)
        except Exception:  # noqa: BLE001
            continue
    return servers


def save_server(name: str, config: dict[str, Any]) -> dict[str, Any]:
    # 禁止 __ 因为工具名用 __ 分隔 server 和 tool
    safe = "".join(c for c in name if c.isalnum() or c in "-_") or "server"
    safe = safe.replace("__", "_")
    path = mcp_dir() / f"{safe}.json"
    config["name"] = safe
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return config


def delete_server(file_name: str) -> bool:
    path = mcp_dir() / file_name
    if path.exists() and path.parent == mcp_dir():
        path.unlink()
        return True
    return False


async def _session(config: dict[str, Any], stack: AsyncExitStack):
    transport = config.get("transport", "stdio")
    if transport == "stdio":
        params = StdioServerParameters(
            command=config["command"],
            args=config.get("args", []),
            env=config.get("env") or None,
        )
        read, write = await stack.enter_async_context(stdio_client(params))
    elif transport == "http":
        import httpx
        from mcp.client.streamable_http import streamable_http_client  # type: ignore[attr-defined]

        headers = config.get("headers") or {}
        http_client = httpx.AsyncClient(headers=headers, timeout=30)
        await stack.enter_async_context(http_client)
        read, write, _ = await stack.enter_async_context(
            streamable_http_client(config["url"], http_client=http_client)
        )
    else:
        raise ValueError(f"不支持的 transport: {transport}")
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def discover_tools() -> list[dict[str, Any]]:
    """连接所有 server，汇总工具。每个 server 单独处理失败，单个不超过 15 秒。"""
    tools: list[dict[str, Any]] = []
    for server in list_servers():
        try:
            async with AsyncExitStack() as stack:
                session = await asyncio.wait_for(_session(server, stack), timeout=15)
                result = await asyncio.wait_for(session.list_tools(), timeout=10)
                for tool in result.tools:
                    tools.append(
                        {
                            "name": f"{server.get('name', 'mcp')}__{tool.name}",
                            "description": tool.description or "",
                            "inputSchema": tool.inputSchema,
                            "_server": server.get("name"),
                            "_tool": tool.name,
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            tools.append(
                {
                    "name": f"{server.get('name', 'mcp')}__error",
                    "description": f"连接失败: {exc}",
                    "inputSchema": {"type": "object", "properties": {}},
                    "_error": True,
                }
            )
    return tools


async def call_tool(full_name: str, arguments: dict[str, Any]) -> Any:
    if "__" not in full_name:
        raise ValueError(f"非法工具名: {full_name}")
    server_name, tool_name = full_name.split("__", 1)
    for server in list_servers():
        if server.get("name") == server_name:
            async with AsyncExitStack() as stack:
                session = await asyncio.wait_for(_session(server, stack), timeout=15)
                result = await asyncio.wait_for(session.call_tool(tool_name, arguments), timeout=60)
                parts = []
                for block in result.content:
                    text = getattr(block, "text", None)
                    parts.append(text if text is not None else str(block))
                return "\n".join(parts) or "(空结果)"
    raise ValueError(f"未找到 MCP server: {server_name}")
