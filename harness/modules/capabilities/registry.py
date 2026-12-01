"""能力注册表：统一扫描散装资产与 Claude/DSH plugin 包，实现 CapabilityProvider 全部方法。

文件即真相，索引只在内存；任何磁盘 / 解析异常都被局部吞掉，绝不外抛。
"""
from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any

import yaml

from core import util

from . import parsers

# 步骤语法与前端 playbooks.js 保持一致：编号行 1. / 1) 或 todo 复选框 - [ ] / - [x]。
# 刻意不匹配裸 bullet（"- 说明"），避免把剧本里的普通列表误当成 Plan 步骤。
STEP_RE = re.compile(
    r"^\s*(?:\d+[\.\)]\s*|[-*+]\s*\[[ xX]\]\s*)\*{0,2}(.+?)\*{0,2}\s*$",
    re.M,
)
# 行首 0-3 空格 + 至少 3 个反引号 / 波浪号 = Markdown fenced code block 边界
_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
BODY_LIMIT = 6000
RENDER_LIMIT = 24000


def _strip_code_fences(text: str) -> str:
    """把 fenced code block（``` / ~~~）内的行替换为空行，保留换行维持行结构。

    剧本常在代码块里给步骤示例，其中的 ``- [ ]`` / ``1.`` 不应被抽成 Plan 步骤。
    """
    out: list[str] = []
    fence: str | None = None
    for line in (text or "").splitlines(keepends=True):
        match = _FENCE_LINE.match(line.rstrip("\r\n"))
        if match:
            marker = match.group(1)[0]
            if fence is None:
                fence = marker
                out.append("\n")
                continue
            if marker == fence:
                fence = None
                out.append("\n")
                continue
        out.append("\n" if fence is not None else line)
    return "".join(out)

DIR_KINDS: dict[str, str] = {
    "skills": "skill",
    "playbooks": "playbook",
    "agents": "agent",
    "commands": "command",
    "hooks": "hook",
    "mcp": "mcp",
}
KIND_KEYS: dict[str, str] = {v: k for k, v in DIR_KINDS.items()}
STANDARD_GLOBS: dict[str, list[str]] = {
    "skills": ["skills/*/SKILL.md", "skills/*.md"],
    "agents": ["agents/*.md"],
    "commands": ["commands/*.md"],
    "playbooks": ["playbooks/*.md"],
    "hooks": ["hooks/*.json"],
}
COMPONENTS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("skills", "skill", (".md",)),
    ("agents", "agent", (".md",)),
    ("commands", "command", (".md",)),
    ("playbooks", "playbook", (".md",)),
    ("hooks", "hook", (".json",)),
)
COMPONENT_KEYS: tuple[str, ...] = ("skills", "agents", "commands", "hooks", "mcp", "playbooks", "scripts")


def _count_kinds(caps: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for cap in caps:
        out[cap["kind"]] = out.get(cap["kind"], 0) + 1
    return out


def _fallback_from_path(cap: dict[str, Any]) -> str:
    """从磁盘路径推出备用名字：技能用目录名，其余用文件名（去扩展名）。"""
    path = Path(cap["path"])
    if cap["kind"] == "skill" and path.name.lower() == "skill.md":
        return path.parent.name
    return path.stem


def _reid(cap: dict[str, Any], name: str) -> dict[str, Any]:
    """用新名字重建 id / name（保持原 source、origin 等字段不变）。"""
    plugin = cap["origin"] if cap["source"] != "local" else ""
    copy = dict(cap)
    copy["name"] = name
    copy["id"] = parsers.make_id(cap["kind"], name, plugin)
    return copy


def _dedup(caps: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """按 id 去重；frontmatter name 撞车时用目录名消歧，仍撞则加序号，保证不丢资产。"""
    unique: dict[str, dict[str, Any]] = {}
    for cap in caps:
        if cap["id"] not in unique:
            unique[cap["id"]] = cap
            continue
        alt = _fallback_from_path(cap)
        if not alt or alt.startswith("."):
            continue
        for suffix in range(1, 50):
            candidate = alt if suffix == 1 else f"{alt}-{suffix}"
            renamed = _reid(cap, candidate)
            if renamed["id"] not in unique:
                unique[renamed["id"]] = renamed
                break
    return unique


def _content_text(resp: Any) -> str:
    """从 LLM 返回的 message 里取出文本内容，兼容 str / dict / 多模态列表。"""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        content = resp.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    return ""


def _clean_llm_name(text: str) -> str:
    """清洗 LLM 输出：去反引号、引号、常见前缀，只留名字候选。"""
    value = (text or "").strip().replace("`", "").strip().strip("\"'").strip()
    first = value.splitlines()[0].strip() if value else ""
    return re.sub(r"^(剧本|playbook|选择|name)\s*[:：]\s*", "", first, flags=re.I).strip()


def _is_none(text: str) -> bool:
    return _clean_llm_name(text).lower() in ("none", "null", "无", "没有", "n/a", "nil")


def _match_playbook(text: str, playbooks: list[dict[str, Any]]) -> str | None:
    """把 LLM 输出匹配到剧本名：先精确 / 首行，再从多余解释里找子串（长名优先）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    by_lower = {c["name"].lower(): c["name"] for c in playbooks}
    cleaned = _clean_llm_name(raw)
    for candidate in (cleaned.lower(), raw.lower().replace("`", "").strip()):
        if candidate in by_lower:
            return by_lower[candidate]
    for name in sorted(by_lower, key=len, reverse=True):
        if name in raw.lower():
            return by_lower[name]
    return None


def _fallback_route(prompt: str, playbooks: list[dict[str, Any]]) -> str | None:
    """LLM 异常 / 无结果时的关键词兜底路由。"""
    text = (prompt or "").lower()
    if any(k in text for k in ("bug", "修复", "报错", "fix", "error", "异常", "崩溃")):
        for cap in playbooks:
            if "fix" in cap["name"].lower():
                return cap["name"]
    if any(k in text for k in ("调查", "为什么", "查清", "investigat", "why", "排查")):
        for cap in playbooks:
            if "investigat" in cap["name"].lower():
                return cap["name"]
    return None


def _parse_route_json(content: str) -> dict[str, Any] | None:
    """从模型回复里提取第一段 JSON 对象；解析失败返回 None。"""
    import json as _json

    text = content or ""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = _json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _fallback_skills(prompt: str, skills: list[dict[str, Any]], limit: int = 3) -> list[str]:
    """关键词兜底选技能：名字命中优先，其次描述命中；宁可少选，不硬塞。"""
    import re as _re

    text = (prompt or "").lower()
    tokens = [tok for tok in _re.findall(r"[a-z0-9][a-z0-9_-]{2,}", text)]
    scored: list[tuple[int, str]] = []
    for cap in skills:
        name = str(cap.get("name") or "").lower()
        desc = str(cap.get("description") or "").lower()
        if not name:
            continue
        score = 0
        if name in text:
            score += 5
        for tok in tokens:
            if tok in name:
                score += 3
            elif tok in desc:
                score += 1
        if score > 0:
            scored.append((score, cap["name"]))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [name for _, name in scored[:limit]]


class CapabilityRegistry:
    """能力注册表：构造时全量扫描，之后 reload / write / delete 自动重建索引。"""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self._lock = threading.Lock()
        # 并发 reload 串行化：全盘扫描是 CPU 密集（rglob + yaml 解析）操作，
        # 多线程并发抢 GIL 会成倍拖慢且重复劳动。
        self._reload_lock = asyncio.Lock()
        self._caps: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._plugins: list[dict[str, Any]] = []
        self._refresh()

    # ------------------------------------------------------------------ 扫描
    def _paths(self) -> dict[str, str]:
        """读取配置里的资产目录名（改设置立即生效）。"""
        try:
            cfg = self.ctx.config()
        except Exception:  # noqa: BLE001
            cfg = getattr(self.ctx, "cfg", {}) or {}
        paths = (cfg.get("paths") or {}) if isinstance(cfg, dict) else {}
        return {str(k): str(v) for k, v in paths.items()}

    def _workspace(self) -> Path:
        return Path(self.ctx.workspace)

    def _refresh(self) -> None:
        """全量重扫并原子替换索引；异常时保留旧索引。"""
        try:
            caps, plugins = self._scan()
        except Exception:  # noqa: BLE001
            return
        by_id = {cap["id"]: cap for cap in caps}
        with self._lock:
            self._caps, self._by_id, self._plugins = caps, by_id, plugins

    def _scan(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        workspace = self._workspace()
        paths = self._paths()
        dir_to_kind = {rel: kind for key, kind in DIR_KINDS.items() if (rel := paths.get(key, key))}
        caps: list[dict[str, Any]] = []

        # 一次 rglob 批量扫描散装资产（95+ 技能也能快速完成）
        try:
            all_files = list(workspace.rglob("*"))
        except Exception:  # noqa: BLE001
            all_files = []
        for file in all_files:
            try:
                if not file.is_file():
                    continue
                rel = file.relative_to(workspace)
                if parsers.is_ignored(rel) or len(rel.parts) < 2:
                    continue
                kind = dir_to_kind.get(rel.parts[0])
                if not kind:
                    continue
                cap = self._local_cap(file, rel, kind)
                if cap:
                    caps.append(cap)
            except Exception:  # noqa: BLE001
                continue

        plugins = self._scan_plugins(workspace, paths, caps)

        unique = _dedup(caps)
        ordered = sorted(unique.values(), key=lambda c: (c["kind"], c["name"], c["id"]))
        return ordered, sorted(plugins, key=lambda p: p["name"])

    def _local_cap(self, file: Path, rel: Path, kind: str) -> dict[str, Any] | None:
        """按目录形态判定散装文件并解析。"""
        parts = rel.parts
        if kind == "skill":
            if not ((len(parts) == 3 and parts[2] == "SKILL.md") or (len(parts) == 2 and file.suffix == ".md")):
                return None
            fallback = parts[1] if len(parts) == 3 else file.stem
        elif kind in ("hook", "mcp"):
            if len(parts) != 2 or file.suffix not in (".json", ".md"):
                return None
            fallback = file.stem
        else:
            if len(parts) != 2 or file.suffix != ".md":
                return None
            fallback = file.stem
        if file.suffix == ".json":
            return parsers.parse_json_asset(file, kind)
        return parsers.parse_markdown(file, kind, fallback_name=fallback)

    # ------------------------------------------------------------- 插件扫描
    def _enabled_map(self) -> dict[str, Any]:
        """只读 marketplace 维护的 .runtime/plugins.json：{"enabled": {plugin_id: bool}}。"""
        try:
            data = util.read_json(Path(self.ctx.runtime_dir) / "plugins.json", {}) or {}
        except Exception:  # noqa: BLE001
            return {}
        enabled = data.get("enabled") if isinstance(data, dict) else None
        return dict(enabled) if isinstance(enabled, dict) else {}

    @staticmethod
    def _plugin_enabled(enabled_map: dict[str, Any], name: str, dirname: str) -> bool:
        for key in (f"plugin:{name}", name, f"plugin:{dirname}", dirname):
            if key in enabled_map:
                return util.as_bool(enabled_map[key], default=True)
        return True

    @staticmethod
    def _is_marketplace(root: Path) -> bool:
        """市场源示例目录（含 marketplace.json 且无插件清单）不算已安装插件。"""
        has_catalog = (root / "marketplace.json").is_file() or (root / ".claude-plugin" / "marketplace.json").is_file()
        return has_catalog and parsers.manifest_candidates(root) is None

    def _standard_entries(self, root: Path, key: str) -> list[Path]:
        """按 Claude plugin 标准目录结构发现组件。"""
        out: list[Path] = []
        for pattern in STANDARD_GLOBS.get(key, []):
            try:
                out.extend(
                    file for file in root.glob(pattern)
                    if file.is_file() and not parsers.is_ignored(file.relative_to(root))
                )
            except Exception:  # noqa: BLE001
                continue
        return sorted(set(out))

    def _standard_mcp(self, root: Path) -> list[Path]:
        """插件 MCP 声明：优先 .mcp.json，兼容 mcp/*.json。"""
        out: list[Path] = []
        hidden = root / ".mcp.json"
        if hidden.is_file():
            out.append(hidden)
        try:
            out.extend(file for file in sorted((root / "mcp").glob("*.json")) if file.is_file())
        except Exception:  # noqa: BLE001
            pass
        return sorted(set(out))

    def _plugin_cap(
        self, file: Path, kind: str, root: Path, name: str, source: str, enabled: bool
    ) -> dict[str, Any] | None:
        """把插件内单个组件文件解析成 Capability。"""
        if kind == "hook":
            return parsers.parse_hook_file(file, root, plugin=name, source=source, enabled=enabled)
        if file.suffix == ".json":
            return parsers.parse_json_asset(file, kind, source=source, origin=name, plugin=name, enabled=enabled)
        fallback = file.parent.name if kind == "skill" and file.name == "SKILL.md" else file.stem
        return parsers.parse_markdown(
            file, kind,
            fallback_name=fallback,
            source=source,
            origin=name,
            plugin=name,
            enabled=enabled,
        )

    def _scan_plugins(
        self, workspace: Path, paths: dict[str, str], caps: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """扫描 workspace/plugins/<name>/ 一级子目录，逐个建 PluginInfo 与组件 Capability。"""
        plugins_dir = workspace / paths.get("plugins", "plugins")
        enabled_map = self._enabled_map()
        infos: list[dict[str, Any]] = []
        try:
            children = sorted(file for file in plugins_dir.iterdir() if file.is_dir())
        except Exception:  # noqa: BLE001
            return infos
        for root in children:
            try:
                if parsers.is_ignored_dir(root.name) or self._is_marketplace(root):
                    continue
                found = parsers.manifest_candidates(root)
                if not found:
                    continue
                pkind, manifest_path = found
                infos.append(self._build_plugin(root, pkind, manifest_path, enabled_map, caps))
            except Exception:  # noqa: BLE001
                continue
        return infos

    def _build_plugin(
        self,
        root: Path,
        pkind: str,
        manifest_path: Path,
        enabled_map: dict[str, Any],
        caps: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """构造 PluginInfo 并把所有组件 Capability 追加进 caps。"""
        raw_manifest = parsers.parse_manifest(manifest_path)
        manifest = dict(raw_manifest)
        error = str(manifest.pop("_error", "") or "")
        name = str(manifest.get("name") or "").strip() or root.name
        enabled = self._plugin_enabled(enabled_map, name, root.name)
        source = pkind
        components: dict[str, list[str]] = {key: [] for key in COMPONENT_KEYS}

        for key, kind, exts in COMPONENTS:
            if manifest.get(key):
                entries = parsers.resolve_entries(root, manifest[key], exts, skill_layout=(key == "skills"))
            else:
                entries = self._standard_entries(root, key)
            for file in entries:
                cap = self._plugin_cap(file, kind, root, name, source, enabled)
                if cap:
                    caps.append(cap)
                    components[key].append(cap["name"])

        # .mcp.json：每个 server 拆成一个 kind=mcp，供 tools 模块消费
        mcp_entries = (
            parsers.resolve_entries(root, manifest["mcp"], (".json",))
            if manifest.get("mcp") else self._standard_mcp(root)
        )
        for file in mcp_entries:
            for cap in parsers.parse_mcp_servers(file, root, plugin=name, source=source, enabled=enabled):
                caps.append(cap)
                components["mcp"].append(cap["name"])

        scripts_dir = root / "scripts"
        if scripts_dir.is_dir():
            try:
                components["scripts"] = sorted(
                    file.name for file in scripts_dir.rglob("*")
                    if file.is_file() and not parsers.is_ignored(file.relative_to(root))
                )
            except Exception:  # noqa: BLE001
                pass

        return {
            "id": f"plugin:{name}",
            "name": name,
            "version": str(manifest.get("version") or ""),
            "description": str(manifest.get("description") or ""),
            "author": str(manifest.get("author") or ""),
            "kind": pkind,
            "root": str(root.resolve()),
            "enabled": enabled,
            "components": components,
            "marketplace": str(manifest.get("marketplace") or ""),
            "error": error,
        }

    # ------------------------------------------------------- Protocol 方法
    def list(self, kind: str | None = None, *, enabled_only: bool = True, query: str = "") -> list[dict[str, Any]]:
        """按 kind / enabled / query 过滤，稳定排序（kind → name）。"""
        caps = self._caps
        needle = (query or "").strip().lower()
        out: list[dict[str, Any]] = []
        for cap in caps:
            if kind and cap["kind"] != kind:
                continue
            if enabled_only and not cap["enabled"]:
                continue
            if needle and needle not in f"{cap['name']} {cap['description']}".lower():
                continue
            out.append(dict(cap))
        return out

    def get(self, capability_id: str) -> dict[str, Any] | None:
        """按 id 精确查询；返回副本避免外部改动索引。"""
        cap = self._by_id.get(capability_id)
        return dict(cap) if cap else None

    def by_name(self, kind: str, name: str) -> dict[str, Any] | None:
        """按 kind + name 精确查询，优先返回 local 源。"""
        other: dict[str, Any] | None = None
        for cap in self._caps:
            if cap["kind"] == kind and cap["name"] == name:
                if cap["source"] == "local":
                    return dict(cap)
                if other is None:
                    other = cap
        return dict(other) if other else None

    def _resolve_ref(self, token: str) -> dict[str, Any] | None:
        """把 id 或 name 解析成能力：先按 id，再按 name 反查（优先 local）。

        前端技能 chip 传的是 name 而非 id（如 ``bug-fix`` 而非 ``skill:bug-fix``），
        这里同时兼容两种写法，避免选中技能却不注入 prompt。
        """
        cap = self._by_id.get(token)
        if cap:
            return cap
        other: dict[str, Any] | None = None
        for item in self._caps:
            if item["name"] != token or item["kind"] == "plugin":
                continue
            if item["source"] == "local":
                return item
            if other is None:
                other = item
        return other

    def render(self, ids: list[str]) -> str:
        """把若干能力拼成给 LLM 的 system 上下文：单 body 截断 6000，总量上限 24000。"""
        chunks: list[str] = []
        total = 0
        for cid in ids or []:
            cap = self._resolve_ref(cid)
            if not cap:
                continue
            title = parsers.KIND_TITLES.get(cap["kind"], cap["kind"].capitalize())
            body = util.truncate(cap["body"] or "", BODY_LIMIT)
            chunk = f"## {title} {cap['name']}\n{body}"
            if total + len(chunk) + 2 > RENDER_LIMIT:
                break
            chunks.append(chunk)
            total += len(chunk) + 2
        return "\n\n".join(chunks)

    def steps(self, playbook: str) -> list[str]:
        """从剧本正文抽编号步骤；上限取 execution.max_steps，抽不到返回 [剧本名]。"""
        cap = self._by_id.get(playbook) or self.by_name("playbook", playbook)
        name = cap["name"] if cap else str(playbook)
        body = (cap or {}).get("body", "") or ""
        try:
            limit = max(1, int(self.ctx.config()["execution"].get("max_steps", 25)))
        except Exception:  # noqa: BLE001
            limit = 25
        out: list[str] = []
        for match in STEP_RE.finditer(_strip_code_fences(body)):
            title = match.group(1).replace("*", "").strip()
            if title:
                out.append(title)
            if len(out) >= limit:
                break
        return out or [name]

    async def route(self, prompt: str) -> str | None:
        """用 LLM 选最合适的剧本名，清洗后匹配；异常/无结果按关键词兜底。"""
        playbooks = [cap for cap in self._caps if cap["kind"] == "playbook" and cap["enabled"]]
        if not playbooks or not (prompt or "").strip():
            return _fallback_route(prompt, playbooks)
        catalog = "\n".join(f"- {cap['name']}: {cap['description']}" for cap in playbooks)
        messages = [
            {
                "role": "system",
                "content": "你是剧本路由器。从清单中选最合适的一个剧本，只输出剧本名（name 字段）或 none，不要解释、标点或代码块。",
            },
            {
                "role": "user",
                "content": f"剧本清单：\n{catalog}\n\n用户请求：\n{prompt}\n\n只输出剧本名或 none：",
            },
        ]
        try:
            llm = getattr(self.ctx, "llm", None)
            if llm is None:
                return _fallback_route(prompt, playbooks)
            resp = await asyncio.wait_for(llm.chat(messages), timeout=20)
            content = _content_text(resp)
            if _is_none(content):
                return None
            picked = _match_playbook(content, playbooks)
            if picked:
                return picked
        except Exception:  # noqa: BLE001
            pass
        return _fallback_route(prompt, playbooks)

    async def route_plan(
        self, prompt: str, *, need_playbook: bool = True, need_skills: bool = True
    ) -> dict[str, Any]:
        """一次调用同时给出「剧本建议 + 技能建议」（留空即自动匹配时用）。

        返回 ``{"playbook": str|None, "skills": [str], "source": "llm"|"fallback"}``。
        LLM 失败 / 超时 / 返回不可解析时退回关键词匹配，绝不阻塞任务。
        """
        playbooks = [c for c in self._caps if c["kind"] == "playbook" and c["enabled"]]
        skills = [c for c in self._caps if c["kind"] == "skill" and c["enabled"]]
        if not need_playbook:
            playbooks = []
        if not need_skills:
            skills = []
        text = (prompt or "").strip()
        if not text or (not playbooks and not skills):
            return {"playbook": None, "skills": [], "source": "fallback"}

        result = {"playbook": None, "skills": [], "source": "fallback"}
        try:
            llm = getattr(self.ctx, "llm", None)
            if llm is not None:
                pb_lines = "\n".join(
                    f"- {c['name']}: {(c.get('description') or '')[:80]}" for c in playbooks
                ) or "（空）"
                sk_lines = "\n".join(
                    f"- {c['name']}: {(c.get('description') or '')[:60]}" for c in skills
                ) or "（空）"
                messages = [
                    {
                        "role": "system",
                        "content": (
                            "你是 Brigade Harness 的任务路由器。根据用户请求，从给定的剧本清单与技能清单里选："
                            "最多 1 个剧本、最多 3 个技能；都不合适就留空。"
                            "只输出一行 JSON，不要解释、不要代码块："
                            '{"playbook": "剧本名或 null", "skills": ["技能名"]}'
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"剧本清单：\n{pb_lines}\n\n技能清单：\n{sk_lines}\n\n用户请求：\n{text}",
                    },
                ]
                resp = await asyncio.wait_for(llm.chat(messages), timeout=15)
                content = _content_text(resp)
                parsed = _parse_route_json(content)
                if parsed is not None:
                    pb = _match_playbook(str(parsed.get("playbook") or ""), playbooks) if playbooks else None
                    picked = []
                    for raw in parsed.get("skills") or []:
                        name = _match_playbook(str(raw), skills)
                        if name and name not in picked:
                            picked.append(name)
                    result["playbook"] = pb
                    result["skills"] = picked[:3]
                    result["source"] = "llm"
                    return result
        except Exception:  # noqa: BLE001  路由失败不阻塞任务
            pass

        if playbooks:
            result["playbook"] = _fallback_route(text, playbooks)
        if skills:
            result["skills"] = _fallback_skills(text, skills)
        return result

    async def reload(self) -> dict[str, Any]:
        """异步重扫全部来源，重建内存索引。

        并发调用串行化：每次仍是完整的最新快照，但避免同一时刻多个线程
        各自全盘重扫导致的 GIL 争用与耗时退化。
        """
        async with self._reload_lock:
            await asyncio.to_thread(self._refresh)
        return {"total": len(self._caps), "by_kind": _count_kinds(self._caps), "plugins": len(self._plugins)}

    def plugins(self) -> list[dict[str, Any]]:
        """返回已安装插件清单（副本）。"""
        out: list[dict[str, Any]] = []
        for plugin in self._plugins:
            copy = dict(plugin)
            copy["components"] = {k: list(v) for k, v in (plugin.get("components") or {}).items()}
            out.append(copy)
        return out

    def stats(self) -> dict[str, Any]:
        """统计：total / by_kind / plugins / sources。"""
        sources: dict[str, int] = {}
        for cap in self._caps:
            sources[cap["source"]] = sources.get(cap["source"], 0) + 1
        return {
            "total": len(self._caps),
            "by_kind": _count_kinds(self._caps),
            "plugins": len(self._plugins),
            "sources": sources,
        }

    def write(self, kind: str, name: str, description: str, body: str) -> dict[str, Any]:
        """写散装资产（带 frontmatter），写完自动 reload，返回新 Capability。"""
        if kind not in parsers.KINDS or kind == "plugin" or not util.safe_name(name):
            return {}
        try:
            paths = self._paths()
            key = KIND_KEYS.get(kind, kind)
            base = self._workspace() / paths.get(key, key)
            target = base / name / "SKILL.md" if kind == "skill" else base / f"{name}.md"
            if not util.within(target, base):
                return {}
            # 编辑已有资产时保留 frontmatter 里的其它元数据（tags / source / author 等）
            extra: dict[str, Any] = {}
            if target.exists():
                try:
                    old_meta, _ = util.parse_frontmatter(target.read_text(encoding="utf-8"))
                    extra = {k: v for k, v in old_meta.items() if k not in ("name", "description")}
                except Exception:  # noqa: BLE001
                    extra = {}
            front = yaml.safe_dump(
                {**extra, "name": name, "description": str(description or "")},
                allow_unicode=True,
                sort_keys=False,
            ).strip()
            util.atomic_write_text(target, f"---\n{front}\n---\n\n{str(body or '')}")
            self._refresh()
            cap = self._by_id.get(parsers.make_id(kind, name))
            return dict(cap) if cap else {}
        except Exception:  # noqa: BLE001
            return {}

    def delete(self, kind: str, name: str) -> bool:
        """只删散装资产；插件内组件禁止删，路径需 within 校验。"""
        if kind not in parsers.KINDS or kind == "plugin" or not util.safe_name(name):
            return False
        cap = self.by_name(kind, name)
        if not cap or cap["source"] != "local":
            return False
        try:
            paths = self._paths()
            key = KIND_KEYS.get(kind, kind)
            base = self._workspace() / paths.get(key, key)
            path = Path(cap["path"])
            if not util.within(path, base):
                return False
            path.unlink(missing_ok=True)
            self._refresh()
            return True
        except Exception:  # noqa: BLE001
            return False
