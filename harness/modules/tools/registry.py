"""统一工具面：内置工具、MCP 动态发现、插件命令，以及安全边界与计时包装。

实现 ``core.protocols.ToolExecutor`` 的全部 7 个方法。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core import util

from . import builtin
from .builtin import ToolError
from .mcp_bridge import MCPBridge, clean_server_name

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

DISCOVER_TTL = 60.0  # discover() 结果缓存秒数

# session mode -> 工具策略（未列出的 mode 视为全量 "*"）
_MODE_POLICY = {"chat": "none", "plan": "readonly"}

# MCP 工具短名命中这些关键词即视为「写类」，需要审批
_WRITE_HINTS = (
    "write", "create", "update", "delete", "remove", "set", "put", "patch",
    "save", "move", "copy", "rename", "execute", "run", "send", "post", "edit",
    "append", "mkdir", "touch", "install", "commit", "push", "drop", "insert",
    "modify", "upload", "replace", "truncate", "chmod", "kill", "stop", "start",
)

# 明确的只读语义片段：仅这些外部（MCP）工具无需审批，其余一律按敏感处理，
# 避免 `mcp__x__exec` / `mcp__x__shell` / `mcp__x__force_merge` 因关键词表缺失而免审批。
_READONLY_HINTS = (
    "read", "list", "get", "search", "find", "query", "fetch", "describe",
    "show", "view", "info", "status", "stat", "check", "lookup", "resolve",
    "browse", "inspect", "count", "summar", "explain", "preview",
)

# MCP 配置中可能承载密钥的字段名片段（小写、去掉分隔符后比较）
_SECRET_HINTS = (
    "authorization", "apikey", "token", "secret", "password", "passwd",
    "credential", "cookie", "privatekey", "sessionkey",
)


def _is_secret_field(name: str) -> bool:
    """字段名是否像密钥（headers/env 的键、配置顶层键）。"""
    lowered = str(name or "").lower().replace("-", "").replace("_", "")
    return any(hint in lowered for hint in _SECRET_HINTS)


def _is_masked(value: str) -> bool:
    """与 POST /api/config 一致：含 '...' 或全 '*' 视为前端回传的掩码。"""
    return isinstance(value, str) and (("..." in value) or (bool(value) and set(value) == {"*"}))


def _mask_secrets(cfg: dict[str, Any]) -> dict[str, Any]:
    """把配置里的密钥字段掩码，避免 ``servers()`` 经 /api/bootstrap 明文回传前端。"""
    out = {key: (dict(value) if isinstance(value, dict) else value) for key, value in cfg.items()}
    for field in ("headers", "env"):
        mapping = out.get(field)
        if isinstance(mapping, dict):
            out[field] = {
                key: (util.mask_key(str(value)) if _is_secret_field(key) and isinstance(value, str) and value else value)
                for key, value in mapping.items()
            }
    for key, value in list(out.items()):
        if key in ("headers", "env"):
            continue
        if _is_secret_field(key) and isinstance(value, str) and value:
            out[key] = util.mask_key(value)
    return out


def _restore_masked(new_cfg: dict[str, Any], old_cfg: dict[str, Any]) -> dict[str, Any]:
    """把前端回传的掩码值还原为磁盘上的真实值，避免把 'sk-e...d905' 覆盖写回。"""
    out = {key: (dict(value) if isinstance(value, dict) else value) for key, value in new_cfg.items()}
    for field in ("headers", "env"):
        mapping = out.get(field)
        old = old_cfg.get(field) if isinstance(old_cfg, dict) else None
        if isinstance(mapping, dict) and isinstance(old, dict):
            merged = dict(mapping)
            for key, value in mapping.items():
                if isinstance(value, str) and _is_masked(value) and key in old:
                    merged[key] = old[key]
            out[field] = merged
    for key, value in list(out.items()):
        if key in ("headers", "env"):
            continue
        if isinstance(value, str) and _is_masked(value) and isinstance(old_cfg, dict) and key in old_cfg:
            out[key] = old_cfg[key]
    return out


class ToolRegistry:
    """工具注册表：把定义查询、执行、审批判定与 MCP 管理收敛到一处。"""

    def __init__(self, ctx: "Context") -> None:
        self.ctx = ctx
        self._bridge = MCPBridge(ctx)
        self._cache: list[dict[str, Any]] | None = None
        self._cache_ts = 0.0
        self._plugin_bodies: dict[str, str] = {}

    # ------------------------------------------------------------------ 定义
    def definitions(self, mode: str = "standard") -> list[dict[str, Any]]:
        """按 session mode 过滤内置工具定义。

        ``chat``/``none`` → 空；``plan``/``readonly`` → 只读（去掉 write_file/run_command）；
        其余（含 ``standard``/``handyman``/``*``）→ 全部 6 个。
        """
        value = str(mode or "").strip().lower()
        policy = _MODE_POLICY.get(value, value)
        if policy == "none":
            return []
        if policy == "readonly":
            return builtin.readonly_defs()
        return builtin.all_defs()

    # ------------------------------------------------------------------ 发现
    async def discover(self) -> list[dict[str, Any]]:
        """返回 MCP 工具 + 插件命令的 ToolDef 列表（60 秒缓存，失败不抛）。"""
        now = time.monotonic()
        if self._cache is not None and (now - self._cache_ts) < DISCOVER_TTL:
            return [dict(item) for item in self._cache]

        tools: list[dict[str, Any]] = []
        try:
            tools.extend(await self._bridge.discover())
        except Exception as exc:  # noqa: BLE001  发现整体失败也不能拖垮 loop
            tools.append(
                {
                    "name": "mcp__error",
                    "description": f"MCP 发现失败: {type(exc).__name__}: {exc}",
                    "inputSchema": {"type": "object", "properties": {}},
                    "origin": "mcp:error",
                    "_error": True,
                }
            )
        tools.extend(self._plugin_commands())

        self._cache = tools
        self._cache_ts = now
        return [dict(item) for item in tools]

    def _plugin_commands(self) -> list[dict[str, Any]]:
        """把插件内 command 转成工具定义，同时缓存其 body 作为提示词。"""
        self._plugin_bodies = {}
        provider = getattr(self.ctx, "capabilities", None)
        if provider is None:
            return []
        try:
            caps = provider.list("command")
        except Exception:  # noqa: BLE001
            return []

        out: list[dict[str, Any]] = []
        for cap in caps or []:
            if not isinstance(cap, dict):
                continue
            origin = str(cap.get("origin") or "")
            if not origin:
                continue  # 只收插件内的命令，散装 command 不暴露
            command = clean_server_name(cap.get("name"), "")
            if not command:
                continue
            plugin = clean_server_name(origin, "plugin")
            full = f"plugin__{plugin}__{command}"
            self._plugin_bodies[full] = str(cap.get("body") or "")
            out.append(
                {
                    "name": full,
                    "description": str(cap.get("description") or f"插件 {origin} 的命令 {command}"),
                    "inputSchema": {
                        "type": "object",
                        "properties": {"context": {"type": "string", "description": "可选的补充上下文"}},
                        "required": [],
                    },
                    "origin": f"plugin:{origin}",
                }
            )
        return out

    # ------------------------------------------------------------------ 执行
    async def execute(self, call: dict[str, Any], *, root: str | None = None) -> dict[str, Any]:
        """执行一次工具调用，永远返回完整 ToolResult dict，绝不向外抛异常。"""
        started_at = util.now()
        begin = time.perf_counter()

        name = str(call.get("name") or "")
        call_id = str(call.get("id") or util.uid("call_"))
        arguments = self._coerce_arguments(call.get("arguments"))
        origin = self._origin(name)
        base = self._resolve_root(root)

        content = ""
        is_error = False
        try:
            content = await self._dispatch(name, arguments, base)
        except ToolError as exc:
            is_error, content = True, str(exc)
        except Exception as exc:  # noqa: BLE001  任何异常转 is_error，绝不外抛
            is_error, content = True, f"{type(exc).__name__}: {exc}"
        if not isinstance(content, str):
            content = str(content)

        return {
            "call_id": call_id,
            "name": name,
            "content": content,
            "is_error": is_error,
            "duration_ms": int((time.perf_counter() - begin) * 1000),
            "started_at": started_at,
            "origin": origin,
            "arguments": arguments,
        }

    async def _dispatch(self, name: str, arguments: dict[str, Any], base: Path) -> str:
        """按工具名前缀路由到内置 / 插件命令 / MCP。"""
        if not name:
            raise ToolError("工具名为空")
        if name.startswith("builtin__"):
            execution = self.ctx.cfg.get("execution") or {}
            return await builtin.run_builtin(name, arguments, base, execution)
        if name.startswith("plugin__"):
            if name not in self._plugin_bodies:
                self._plugin_commands()
            body = self._plugin_bodies.get(name)
            if body is None:
                raise ToolError(f"未知插件命令: {name}")
            return body or "（该插件命令没有正文）"
        if "__" not in name:
            raise ToolError(f"未知工具: {name}")
        return await self._bridge.call_tool(name, arguments)

    @staticmethod
    def _coerce_arguments(raw: Any) -> dict[str, Any]:
        """容错解析 arguments：dict 直接用，JSON 字符串尝试解析，其余给空 dict。"""
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    def _resolve_root(self, root: str | None) -> Path:
        """root 由 loop 传入（worktree 或 workspace），缺省回落到 ctx.workspace。"""
        if root:
            try:
                return Path(str(root)).resolve()
            except (OSError, RuntimeError, ValueError):
                pass
        return Path(self.ctx.workspace).resolve()

    @staticmethod
    def _origin(name: str) -> str:
        """根据工具名前缀推断 origin，用于 ToolResult 与前端展示。"""
        if name.startswith("builtin__"):
            return "builtin"
        if name.startswith("plugin__"):
            parts = name.split("__")
            return f"plugin:{parts[1]}" if len(parts) > 2 else "plugin:unknown"
        if "__" in name:
            return f"mcp:{name.split('__', 1)[0]}"
        return "builtin"

    # ------------------------------------------------------------------ 审批
    def sensitive(self, name: str) -> bool:
        """判断工具是否需要审批：写文件 / 跑命令 / 委派 / 外部 MCP 工具默认敏感。"""
        if not name:
            return False
        if name == "subagent__delegate":
            return True  # 委派需审批，防止子代理内部绕过审批链
        if name in builtin.SENSITIVE_NAMES:
            return True
        if name.startswith("builtin__"):
            return False
        if name.startswith("plugin__"):
            return False  # 插件组件是提示词类资产，不是可执行工具
        short = name.split("__", 1)[1] if "__" in name else name
        lowered = short.lower()
        if any(hint in lowered for hint in _WRITE_HINTS):
            return True
        # 外部（MCP）工具无法预知副作用：只有明确只读语义才豁免，其余一律要求审批
        if any(hint in lowered for hint in _READONLY_HINTS):
            return False
        return True

    # ------------------------------------------------------------------ MCP 管理
    def servers(self) -> list[dict[str, Any]]:
        """返回合并后的 server 列表；插件项带 ``source="plugin:<n>"`` 且不可删。"""
        out: list[dict[str, Any]] = []
        for cfg in self._bridge.configs():
            source = str(cfg.get("_source") or "local")
            config = {key: value for key, value in cfg.items() if not key.startswith("_")}
            if source == "local":
                file_name = str(cfg.get("_file") or f"{cfg.get('name')}.json")
            else:
                file_name = f"plugin:{source.split(':', 1)[-1]}__{cfg.get('name')}"
            out.append(
                {
                    "file_name": file_name,
                    "name": str(cfg.get("name") or ""),
                    "config": _mask_secrets(config),
                    "source": source,
                }
            )
        return out

    def save_server(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        """把 server 配置原子写入 ``<workspace>/mcp/<name>.json``。"""
        if not util.safe_name(name):
            raise ValueError(f"非法的 MCP server 名称: {name!r}")
        safe = clean_server_name(name, "")
        if not safe:
            raise ValueError(f"非法的 MCP server 名称: {name!r}")
        stored = dict(cfg or {})
        stored["name"] = safe
        target = self._bridge.mcp_dir() / f"{safe}.json"
        # 前端编辑回传的是掩码值（如 "sk-e...d905"），必须用磁盘旧值还原，绝不能把掩码写回
        old = util.read_json(target, {})
        if isinstance(old, dict):
            stored = _restore_masked(stored, old)
        util.atomic_write_json(target, stored)
        self._invalidate()
        return _mask_secrets(stored)

    def delete_server(self, file_name: str) -> bool:
        """删除散装 ``<workspace>/mcp/*.json``；插件项与非法名一律拒绝。"""
        if not file_name or file_name.startswith("plugin:"):
            return False
        if not util.safe_name(file_name) or not file_name.endswith(".json"):
            return False
        directory = self._bridge.mcp_dir()
        try:
            base = directory.resolve()
            target = (directory / file_name).resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        if target.parent != base or not target.is_file():
            return False
        try:
            target.unlink()
        except OSError:
            return False
        self._invalidate()
        return True

    def _invalidate(self) -> None:
        """配置变更后清空发现缓存。"""
        self._cache = None
        self._cache_ts = 0.0
        self._plugin_bodies = {}
