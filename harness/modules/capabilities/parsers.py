"""能力解析层：把散装资产与插件清单解析成 Capability / PluginInfo plain dict。

本模块只依赖 core 与标准库 / pyyaml，全部函数为纯解析，磁盘异常一律返回 None / 空列表。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from core import util

KINDS: tuple[str, ...] = ("skill", "agent", "playbook", "command", "hook", "mcp", "plugin")
KIND_TITLES: dict[str, str] = {
    "skill": "技能",
    "playbook": "剧本",
    "agent": "Agent",
    "command": "命令",
    "hook": "Hook",
    "mcp": "MCP",
    "plugin": "插件",
}

IGNORED_DIRS: frozenset[str] = frozenset({".git", "node_modules", "__pycache__"})
HIDDEN_ALLOW: frozenset[str] = frozenset({".claude-plugin", ".dsh", ".mcp.json"})
ROOT_TOKEN: str = "${CLAUDE_PLUGIN_ROOT}"
ROOT_TOKEN_BARE: str = "$CLAUDE_PLUGIN_ROOT"

_HEADING = re.compile(r"^#{1,6}\s*")
_DECOR = re.compile(r"^[#>*\-\s]+")


def make_id(kind: str, name: str, plugin: str = "") -> str:
    """生成能力 id：散装 <kind>:<name>，插件内 plugin:<plugin>/<kind>:<name>。"""
    return f"plugin:{plugin}/{kind}:{name}" if plugin else f"{kind}:{name}"


def make_capability(
    *,
    cap_id: str,
    kind: str,
    name: str,
    description: str,
    source: str,
    origin: str,
    path: Path,
    body: str,
    metadata: dict[str, Any] | None,
    enabled: bool,
) -> dict[str, Any]:
    """按黄金契约构造完整 Capability dict（字段一个不少）。"""
    return {
        "id": cap_id,
        "kind": kind,
        "name": name,
        "description": description,
        "source": source,
        "origin": origin,
        "path": str(path),
        "body": body,
        "metadata": dict(metadata or {}),
        "enabled": bool(enabled),
    }


def is_ignored(rel: Path) -> bool:
    """相对路径是否应忽略：缓存目录、隐藏目录与隐藏文件（.claude-plugin / .dsh / .mcp.json 例外）。

    注意最后一段也要判断：剧本备份 ``.foo.bak.20260101.md`` 这种隐藏**文件**
    若只查父目录，会被当成一个新剧本扫进资产列表。
    """
    parts = rel.parts
    for part in parts[:-1]:
        if part in IGNORED_DIRS:
            return True
        if part.startswith(".") and part not in HIDDEN_ALLOW:
            return True
    name = parts[-1] if parts else ""
    if name.startswith(".") and name not in HIDDEN_ALLOW:
        return True
    return False


def is_ignored_dir(name: str) -> bool:
    """判断单个目录名是否忽略（用于插件一级子目录过滤）。"""
    if name in IGNORED_DIRS:
        return True
    return name.startswith(".") and name not in HIDDEN_ALLOW


def infer_description(raw: Any, body: str, fallback: str) -> str:
    """推断非空描述：优先 frontmatter，其次正文首行（去掉 #/* 修饰），最后用名字兜底。"""
    value = str(raw or "").strip()
    if value:
        return value
    for line in (body or "").splitlines():
        line = line.strip()
        if not line:
            continue
        line = _HEADING.sub("", line)
        line = line.strip().strip("*").strip()
        line = _DECOR.sub("", line).strip()
        if line:
            return line[:200]
    return fallback or "未命名能力"


def parse_markdown(
    path: Path,
    kind: str,
    *,
    fallback_name: str = "",
    source: str = "local",
    origin: str = "",
    plugin: str = "",
    enabled: bool = True,
    metadata_extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """解析带 YAML frontmatter 的 markdown 资产；无 frontmatter 时推断 name/description。"""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    meta, body = util.parse_frontmatter(text)
    if not isinstance(meta, dict):
        meta = {}
    name = str(meta.get("name") or "").strip() or fallback_name or path.stem
    description = infer_description(meta.get("description"), body, name)
    metadata = dict(meta)
    if metadata_extra:
        metadata.update(metadata_extra)
    return make_capability(
        cap_id=make_id(kind, name, plugin),
        kind=kind,
        name=name,
        description=description,
        source=source,
        origin=origin,
        path=path,
        body=body.strip(),
        metadata=metadata,
        enabled=enabled,
    )


def parse_json_asset(
    path: Path,
    kind: str,
    *,
    source: str = "local",
    origin: str = "",
    plugin: str = "",
    enabled: bool = True,
) -> dict[str, Any] | None:
    """解析散装 JSON 资产（hook / mcp）：body 保留原 JSON 文本，供 tools 直接消费。"""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        data = None
    meta: dict[str, Any] = dict(data) if isinstance(data, dict) else {}
    name = str(meta.get("name") or "").strip() or path.stem
    description = str(meta.get("description") or "").strip() or f"{kind} {name}"
    return make_capability(
        cap_id=make_id(kind, name, plugin),
        kind=kind,
        name=name,
        description=description,
        source=source,
        origin=origin,
        path=path,
        body=text,
        metadata=meta,
        enabled=enabled,
    )


def expand_root(text: str, root: Path) -> str:
    """把 ${CLAUDE_PLUGIN_ROOT} 占位符替换为插件根目录绝对路径。"""
    value = str(root.resolve())
    return (text or "").replace(ROOT_TOKEN, value).replace(ROOT_TOKEN_BARE, value)


def parse_mcp_servers(
    path: Path,
    root: Path,
    *,
    plugin: str,
    source: str,
    enabled: bool,
) -> list[dict[str, Any]]:
    """把 .mcp.json 的每个 server 拆成一个 kind=mcp 的 Capability（tools 消费的唯一通道）。"""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(expand_root(raw, root))
    except Exception:  # noqa: BLE001
        return []
    servers: Any = None
    if isinstance(data, dict):
        for key in ("mcpServers", "servers", "mcp_servers"):
            if isinstance(data.get(key), dict):
                servers = data[key]
                break
        if servers is None and data and all(isinstance(v, dict) for v in data.values()):
            servers = data
    if not isinstance(servers, dict):
        return []
    out: list[dict[str, Any]] = []
    for server_name, conf in servers.items():
        name = str(server_name).strip()
        if not name:
            continue
        cfg: dict[str, Any] = dict(conf) if isinstance(conf, dict) else {"value": conf}
        description = str(cfg.get("description") or "").strip() or f"MCP server {name} (plugin {plugin})"
        out.append(
            make_capability(
                cap_id=make_id("mcp", name, plugin),
                kind="mcp",
                name=name,
                description=description,
                source=source,
                origin=plugin,
                path=path,
                body=json.dumps(cfg, ensure_ascii=False),
                metadata={"server": name, "plugin": plugin},
                enabled=enabled,
            )
        )
    return out


def parse_hook_file(
    path: Path,
    root: Path,
    *,
    plugin: str,
    source: str,
    enabled: bool,
) -> dict[str, Any] | None:
    """解析插件 hooks.json，替换 ${CLAUDE_PLUGIN_ROOT} 后整体作为一个 hook 能力。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    text = expand_root(raw, root)
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        data = None
    meta: dict[str, Any] = dict(data) if isinstance(data, dict) else {}
    name = str(meta.get("name") or "").strip() or path.stem
    description = str(meta.get("description") or "").strip() or f"{plugin} hook: {name}"
    return make_capability(
        cap_id=make_id("hook", name, plugin),
        kind="hook",
        name=name,
        description=description,
        source=source,
        origin=plugin,
        path=path,
        body=text,
        metadata={"plugin": plugin, "file": path.name},
        enabled=enabled,
    )


def parse_manifest(path: Path) -> dict[str, Any]:
    """宽松读插件清单；失败时返回带 _error 的 dict，不抛异常。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"_error": f"清单解析失败: {exc}"}
    if not isinstance(data, dict):
        return {"_error": "清单不是 JSON 对象"}
    return data


def manifest_candidates(root: Path) -> tuple[str, Path] | None:
    """按优先级定位清单，返回 (plugin kind, 清单路径)。"""
    candidates = (
        ("claude-plugin", ".claude-plugin/plugin.json"),
        ("dsh-plugin", "plugin.json"),
        ("dsh-plugin", ".dsh/plugin.json"),
        ("dsh-plugin", "dsh-plugin.json"),
    )
    for kind, rel in candidates:
        path = root / rel
        if path.is_file():
            return kind, path
    return None


def resolve_entries(
    root: Path,
    value: Any,
    exts: tuple[str, ...],
    *,
    skill_layout: bool = False,
) -> list[Path]:
    """把清单里的组件路径（字符串或列表）解析成文件列表，禁止越出插件根目录。"""
    raw = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else []
    out: list[Path] = []
    for item in raw:
        try:
            path = Path(str(item))
            if not path.is_absolute():
                path = root / path
            if not util.within(path, root):
                continue
            if path.is_dir():
                for file in sorted(path.rglob("*")):
                    if not file.is_file() or is_ignored(file.relative_to(root)):
                        continue
                    if skill_layout:
                        if not (file.name == "SKILL.md" or (file.suffix == ".md" and file.parent == path)):
                            continue
                    elif file.suffix not in exts:
                        continue
                    out.append(file)
            elif path.is_file() and path.suffix in exts:
                out.append(path)
        except Exception:  # noqa: BLE001
            continue
    return sorted(set(out))
