"""MCP 桥接：配置合并、工具发现、按需调用。

配置来源两处合并：
1. ``<workspace>/mcp/*.json``：散装单文件配置，也可写 ``{"mcpServers": {...}}`` 包装格式。
2. ``ctx.capabilities.list("mcp")``：插件 ``.mcp.json`` 拆出的条目，
   ``body`` 是 server 配置 JSON 字符串，``name`` 是 server 名，``origin`` 是插件名。

transport 支持 ``stdio``（command/args/env）与 ``http``（url/headers）。
连接超时 8 秒；任何 server 发现失败只记录 ``_error``，不向上抛。
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core import util

from .builtin import ToolError

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

CONNECT_TIMEOUT = 8   # 单个 server 连接 + list_tools 超时（秒）
CALL_TIMEOUT = 60     # 单次 call_tool 超时（秒）

_NAME_CLEANER = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff_-]+")


def clean_server_name(raw: Any, default: str = "mcp") -> str:
    """把 server 名清洗成可用于工具名前缀的形式（禁止 ``/`` 与连续 ``__``）。"""
    text = _NAME_CLEANER.sub("_", str(raw or "")).strip("_")
    while "__" in text:
        text = text.replace("__", "_")
    return text or default


async def _open_session(cfg: dict[str, Any], stack: AsyncExitStack) -> Any:
    """按 transport 建立并初始化 MCP ClientSession，交由调用方的 AsyncExitStack 托管。"""
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
    except ImportError as exc:  # SDK 缺失时降级为可读错误
        raise ToolError(f"MCP SDK 不可用: {exc}") from exc

    transport = str(cfg.get("transport") or "").strip().lower()
    if not transport:
        transport = "http" if cfg.get("url") else "stdio"

    if transport == "stdio":
        command = cfg.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ToolError("stdio 配置缺少 command")
        # 安全：只允许常见运行时的简单命令名，阻断 /bin/sh、env、touch 等任意命令执行
        cmd = command.strip()
        allowed = {
            "python", "python3", "node", "npx", "uv", "uvx", "deno", "bun",
            "go", "java", "ruby", "php", "dotnet", "cargo", "docker", "podman",
            "pnpm", "yarn", "npm", "mcp",
        }
        if any(ch.isspace() for ch in cmd) or "/" in cmd or "\\" in cmd or cmd not in allowed:
            raise ToolError(f"MCP stdio command 不在允许列表: {cmd}")
        raw_args = cfg.get("args") or []
        if not isinstance(raw_args, list):
            raw_args = [raw_args]
        raw_env = cfg.get("env") or {}
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        params = StdioServerParameters(
            command=command.strip(),
            args=[str(item) for item in raw_args],
            env=env or None,
        )
        read, write = await stack.enter_async_context(stdio_client(params))
    elif transport in ("http", "streamable-http", "streamable_http"):
        url = cfg.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ToolError("http 配置缺少 url")
        # SSRF 防护：MCP 配置可能由 LLM 经 run_command/write_file 写入 workspace/mcp，
        # 若不校验可被诱导指向云元数据（169.254.169.254）或保留段做内网探测。
        from urllib.parse import urlparse as _urlparse
        import ipaddress as _ipaddress

        raw_url = url.strip()
        parsed = _urlparse(raw_url)
        if parsed.scheme not in ("http", "https"):
            raise ToolError(f"拒绝：MCP url 仅支持 http/https（收到 {parsed.scheme or '空'}）")
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise ToolError("拒绝：MCP url 缺少主机名")
        try:
            _ip = _ipaddress.ip_address(host)
        except ValueError:
            _ip = None  # 域名放行
        if _ip is not None and (
            _ip.is_link_local or _ip.is_multicast or _ip.is_reserved or _ip.is_unspecified
        ):
            raise ToolError(f"拒绝：MCP url 指向受限地址 {host}（疑似云元数据/保留段）")
        raw_headers = cfg.get("headers") or {}
        headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        http_client = create_mcp_http_client(headers=headers or None)
        await stack.enter_async_context(http_client)
        streams = await stack.enter_async_context(
            streamable_http_client(url.strip(), http_client=http_client)
        )
        read, write = streams[0], streams[1]
    else:
        raise ToolError(f"不支持的 MCP transport: {transport}")

    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


class MCPBridge:
    """MCP 配置与连接管理器（无状态缓存，配置每次现读，便于热更新）。"""

    def __init__(self, ctx: "Context") -> None:
        self.ctx = ctx

    # ------------------------------------------------------------------ 配置
    def mcp_dir(self) -> Path:
        """散装 MCP 配置目录：``<workspace>/<paths.mcp>``，强制限制在 workspace 内。

        ``paths.mcp`` 可被 ``POST /api/config`` 改写，若不校验，``save_server`` 会把
        JSON 写到 workspace 之外的任意目录（例如 ``../../etc``）。越界时回退默认 mcp 目录。
        """
        paths = self.ctx.cfg.get("paths") or {}
        rel = str(paths.get("mcp") or "mcp")
        base = Path(self.ctx.workspace).resolve()
        try:
            resolved = (base / rel).resolve()
        except (OSError, RuntimeError, ValueError):
            return base / "mcp"
        if not util.within(resolved, base):
            return base / "mcp"
        return resolved

    def configs(self) -> list[dict[str, Any]]:
        """合并散装与插件来源的 server 配置，按 name 去重（散装优先）。"""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        try:
            files = sorted(self.mcp_dir().glob("*.json"))
        except OSError:
            files = []
        for path in files:
            data = util.read_json(path, None)
            if not isinstance(data, dict):
                continue
            for item in self._expand(data, path.stem):
                cfg = dict(item)
                cfg["name"] = clean_server_name(cfg.get("name"), path.stem)
                cfg["_file"] = path.name
                cfg["_source"] = "local"
                if cfg["name"] not in seen:
                    seen.add(cfg["name"])
                    out.append(cfg)

        for cap in self._capabilities("mcp"):
            raw = cap.get("body")
            try:
                data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            fallback = clean_server_name(cap.get("name"), "mcp")
            origin = str(cap.get("origin") or "")
            for item in self._expand(data, fallback):
                cfg = dict(item)
                cfg["name"] = clean_server_name(cfg.get("name"), fallback)
                cfg["_source"] = f"plugin:{origin or 'unknown'}"
                cfg["_origin"] = origin
                if cfg["name"] not in seen:
                    seen.add(cfg["name"])
                    out.append(cfg)
        return out

    @staticmethod
    def _expand(data: dict[str, Any], default_name: str) -> list[dict[str, Any]]:
        """展开 ``{"mcpServers": {...}}`` 包装；普通单 server 配置原样返回。"""
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and not (data.get("command") or data.get("url")):
            expanded: list[dict[str, Any]] = []
            for key, value in servers.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("name", str(key))
                    expanded.append(item)
            return expanded
        item = dict(data)
        item.setdefault("name", default_name)
        return [item]

    def _capabilities(self, kind: str) -> list[dict[str, Any]]:
        """安全调用 capabilities.list，异常一律降级为空列表。"""
        provider = getattr(self.ctx, "capabilities", None)
        if provider is None:
            return []
        try:
            result = provider.list(kind)
        except Exception:  # noqa: BLE001
            return []
        return [item for item in (result or []) if isinstance(item, dict)]

    # ------------------------------------------------------------------ 发现
    async def discover(self) -> list[dict[str, Any]]:
        """连接全部 server 并汇总工具；单个失败只记录 ``_error`` 项。"""
        defs: list[dict[str, Any]] = []
        for cfg in self.configs():
            server = str(cfg.get("name") or "mcp")
            try:
                defs.extend(await asyncio.wait_for(self._list_tools(cfg, server), timeout=CONNECT_TIMEOUT))
            except Exception as exc:  # noqa: BLE001
                defs.append(
                    {
                        "name": f"{server}__error",
                        "description": f"MCP server '{server}' 连接/发现失败: {type(exc).__name__}: {exc}",
                        "inputSchema": {"type": "object", "properties": {}},
                        "origin": f"mcp:{server}",
                        "_error": True,
                        "_server": server,
                    }
                )
        return defs

    async def _list_tools(self, cfg: dict[str, Any], server: str) -> list[dict[str, Any]]:
        """连接单个 server 并转换其工具清单为 ToolDef dict。"""
        async with AsyncExitStack() as stack:
            session = await _open_session(cfg, stack)
            result = await session.list_tools()
            out: list[dict[str, Any]] = []
            for tool in getattr(result, "tools", None) or []:
                # MCP 1.x 用 inputSchema，2.x 改为 input_schema，两者都兼容
                schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
                if not isinstance(schema, dict) or not schema:
                    schema = {"type": "object", "properties": {}}
                out.append(
                    {
                        "name": f"{server}__{getattr(tool, 'name', 'tool')}",
                        "description": str(getattr(tool, "description", "") or ""),
                        "inputSchema": schema,
                        "origin": f"mcp:{server}",
                        "_server": server,
                        "_tool": str(getattr(tool, "name", "tool")),
                    }
                )
            return out

    # ------------------------------------------------------------------ 调用
    async def call_tool(self, full_name: str, arguments: dict[str, Any]) -> str:
        """按 ``<server>__<tool>`` 找到配置并调用，结果转字符串。"""
        if "__" not in full_name:
            raise ToolError(f"非法 MCP 工具名: {full_name}")
        server, tool = full_name.split("__", 1)
        if not server or not tool or tool == "error":
            raise ToolError(f"非法 MCP 工具名: {full_name}")
        cfg = next((item for item in self.configs() if item.get("name") == server), None)
        if cfg is None:
            raise ToolError(f"未找到 MCP server: {server}")
        try:
            return await asyncio.wait_for(self._call(cfg, tool, arguments), timeout=CALL_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise ToolError(f"MCP 工具调用超时（{CALL_TIMEOUT} 秒）: {full_name}") from exc

    async def _call(self, cfg: dict[str, Any], tool: str, arguments: dict[str, Any]) -> str:
        """建立一次性 session 调用工具，把 content 各块拼成文本。"""
        async with AsyncExitStack() as stack:
            session = await _open_session(cfg, stack)
            result = await session.call_tool(tool, dict(arguments or {}))
            parts: list[str] = []
            for block in getattr(result, "content", None) or []:
                text = getattr(block, "text", None)
                parts.append(text if isinstance(text, str) else str(block))
            text = "\n".join(parts).strip() or "(空结果)"
            if getattr(result, "is_error", False) or getattr(result, "isError", False):
                raise ToolError(f"MCP 工具返回错误: {util.truncate(text, 2000)}")
            return util.truncate(text, 8000)
