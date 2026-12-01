"""插件市场实现：市场源管理、目录浏览、一键安装、启用停用、卸载。

``PluginMarket`` 实现 ``core.protocols.MarketplaceProvider`` 的全部 8 个**同步**方法；
只 import ``core`` + 标准库，运行期通过 ``ctx.capabilities.plugins() / reload()`` 协作，
绝不 import 其它 ``modules.*``。

落盘：
- ``.runtime/marketplaces.json`` → ``{"sources": [{id, source, kind, plugins, added_at}]}``
- ``.runtime/plugins.json``      → ``{"enabled": {plugin_id: bool}}``（capabilities 读取）
"""
from __future__ import annotations

import asyncio
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Coroutine

from core import util

from . import sources

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

CATALOG_FIELDS: tuple[str, ...] = (
    "id", "name", "description", "version", "author", "marketplace", "source", "installed",
)
RECORD_FIELDS: tuple[str, ...] = ("id", "source", "kind", "plugins", "added_at")


class PluginMarket:
    """插件市场：源清单在盘、索引按需读取；所有对外方法返回 plain dict / list[dict] / bool。"""

    def __init__(self, ctx: "Context") -> None:
        self.ctx = ctx
        self.runtime_dir: Path = Path(ctx.runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.marketplaces_path: Path = self.runtime_dir / "marketplaces.json"
        self.plugins_path: Path = self.runtime_dir / "plugins.json"
        self.clone_root: Path = self.runtime_dir / "marketplaces"
        self.clone_root.mkdir(parents=True, exist_ok=True)
        # 持有 create_task 的强引用，防止异步 reload 被 GC；回调里消费异常避免告警
        self._reload_tasks: set[asyncio.Task[Any]] = set()
        self._ensure_files()

    # ------------------------------------------------------------ 落盘工具
    def _ensure_files(self) -> None:
        """确保两个 runtime 文件存在；已有文件绝不覆盖（capabilities 依赖 plugins.json）。"""
        if not self.marketplaces_path.is_file():
            util.atomic_write_json(self.marketplaces_path, {"sources": []})
        if not self.plugins_path.is_file():
            util.atomic_write_json(self.plugins_path, {"enabled": {}})

    def _read_sources(self) -> list[dict[str, Any]]:
        """读市场源列表；损坏文件按空列表处理。"""
        data = util.read_json(self.marketplaces_path, {}) or {}
        raw = data.get("sources") if isinstance(data, dict) else None
        return [dict(rec) for rec in raw if isinstance(rec, dict)] if isinstance(raw, list) else []

    def _write_sources(self, records: list[dict[str, Any]]) -> None:
        """原子写市场源列表。"""
        util.atomic_write_json(self.marketplaces_path, {"sources": records})

    def _read_enabled(self) -> dict[str, Any]:
        """读 enabled 映射；损坏文件按空映射处理。"""
        data = util.read_json(self.plugins_path, {}) or {}
        enabled = data.get("enabled") if isinstance(data, dict) else None
        return dict(enabled) if isinstance(enabled, dict) else {}

    def _write_enabled(self, enabled: dict[str, Any]) -> None:
        """原子写 enabled 映射，供 capabilities 下次扫描时读取。"""
        util.atomic_write_json(self.plugins_path, {"enabled": enabled})

    def _plugins_root(self) -> Path:
        """workspace/plugins/ 根路径，目录名与 capabilities 的 paths.plugins 保持一致。

        ``paths.plugins`` 可被 ``POST /api/config`` 改写，若不做 within 校验，
        ``uninstall`` 会对 workspace 之外的 ``<root>/<name>`` 执行 ``shutil.rmtree``，
        ``install`` 也会把插件 copytree 到外部。越界或等于 workspace 根时回退默认 plugins。
        """
        try:
            rel = (self.ctx.config().get("paths") or {}).get("plugins", "plugins")
        except Exception:  # noqa: BLE001
            rel = "plugins"
        base = Path(self.ctx.workspace).resolve()
        try:
            resolved = (base / str(rel)).resolve()
        except (OSError, RuntimeError, ValueError):
            return base / "plugins"
        if not util.within(resolved, base) or resolved == base:
            return base / "plugins"
        return resolved

    def _source_root(self, rec: dict[str, Any]) -> Path:
        """市场源根目录：git 源为 clone 目录，本地源为记录里的绝对路径。"""
        if rec.get("kind") == "git":
            return self.clone_root / str(rec.get("id") or "")
        return Path(str(rec.get("source") or "")).expanduser().resolve()

    def _marketplace_root(self, mid: str) -> Path | None:
        """按市场源 id 找根目录；未指定 id 时回退到第一个本地源。"""
        records = self._read_sources()
        for rec in records:
            if mid and str(rec.get("id") or "") == mid:
                return self._source_root(rec)
        for rec in records:
            if rec.get("kind") == "local":
                return self._source_root(rec)
        return None

    @staticmethod
    def _run_sync(coro: Coroutine[Any, Any, Any]) -> Any:
        """同步执行 coroutine：无 running loop 用 asyncio.run；有 loop 时挪到线程池跑。

        add_marketplace 的 git clone 需要立刻拿到结果来统计插件数，而同步方法不能
        在已有 event loop 里再 ``asyncio.run``，因此借一个独立线程承载新 loop。
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    # ------------------------------------------------------- reload 调度
    def _schedule_reload(self) -> None:
        """触发 ``ctx.capabilities.reload()``，抹平「同步 Protocol / async reload」的错位。

        有 running loop（API 层 async 上下文）时用 ``asyncio.create_task`` 异步触发，
        不阻塞同步调用；无 loop（后台脚本 / 自测）时用 ``asyncio.run`` 跑完再返回。
        reload 失败一律吞掉，不影响安装 / 启停 / 卸载的结果。
        """
        caps = getattr(self.ctx, "capabilities", None)
        reload_fn = getattr(caps, "reload", None) if caps is not None else None
        if reload_fn is None:
            return
        try:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(reload_fn())
                return
            task = loop.create_task(reload_fn())
            self._reload_tasks.add(task)
            task.add_done_callback(self._reload_done)
        except Exception:  # noqa: BLE001
            pass

    def _reload_done(self, task: asyncio.Task[Any]) -> None:
        """清理 task 引用并消费异常，避免 ``Task exception was never retrieved`` 告警。"""
        self._reload_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.exception()
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- 目录内部项
    def _iter_items(self) -> list[dict[str, Any]]:
        """汇总所有市场源的可安装项（内部条目，含 root 等定位字段）。"""
        out: list[dict[str, Any]] = []
        for rec in self._read_sources():
            mid = str(rec.get("id") or "")
            root = self._source_root(rec)
            manifest = sources.read_manifest(root)
            if manifest is None:
                continue
            for entry in sources.normalize_plugins(manifest, root):
                out.append(
                    {
                        **entry,
                        "root": str(entry.get("root") or root),
                        "id": f"plugin:{entry['name']}",
                        "marketplace": mid,
                        "_marketplace_source": str(rec.get("source") or ""),
                        "_marketplace_name": str(manifest.get("name") or ""),
                    }
                )
        return out

    def _installed_keys(self) -> tuple[set[str], set[str]]:
        """从 capabilities 拿已安装插件的 id / name 集合，用于 catalog 的 installed 标记。"""
        caps = getattr(self.ctx, "capabilities", None)
        try:
            plugins = list(caps.plugins()) if caps is not None else []
        except Exception:  # noqa: BLE001
            plugins = []
        return (
            {str(p.get("id") or "") for p in plugins},
            {str(p.get("name") or "") for p in plugins},
        )

    @staticmethod
    def _match_marketplace(item: dict[str, Any], marketplace: str) -> bool:
        """marketplace 过滤：匹配源 id / 源地址 / 清单 name。"""
        return marketplace in (
            str(item.get("marketplace") or ""),
            str(item.get("_marketplace_source") or ""),
            str(item.get("_marketplace_name") or ""),
        )

    # ============================================================ Protocol
    def list_marketplaces(self) -> list[dict[str, Any]]:
        """返回市场源列表 ``[{id, source, kind, plugins, added_at}]``。"""
        return [
            {field: rec.get(field) for field in RECORD_FIELDS}
            for rec in self._read_sources()
        ]

    def add_marketplace(self, source: str) -> dict[str, Any]:
        """注册市场源：本地目录直接读清单；git URL 用 ``git clone --depth 1``（120s 超时）。

        成功返回 ``{"ok": true, "marketplace": <记录>}``，失败返回 ``{"ok": false, "error": ...}``，
        任何异常都不外抛。同一源重复添加幂等。
        """
        raw = (source or "").strip()
        if not raw or raw.startswith("-"):
            return {"ok": False, "error": "非法的市场源地址"}
        is_git = sources.is_git_source(raw)
        canonical = raw if is_git else str(Path(raw).expanduser().resolve())
        records = self._read_sources()
        for rec in records:
            if str(rec.get("id") or "") == sources.marketplace_id(canonical) or rec.get("source") == canonical:
                return {
                    "ok": True,
                    "marketplace": {field: rec.get(field) for field in RECORD_FIELDS},
                }

        if is_git:
            kind = "git"
            root = self.clone_root / sources.marketplace_id(canonical)
            ok, error = self._run_sync(sources.clone_git(canonical, root))
            if not ok:
                return {"ok": False, "error": error}
        else:
            kind = "local"
            root = Path(canonical)
            if not root.is_dir():
                return {"ok": False, "error": f"本地市场源不存在: {root}"}

        manifest = sources.read_manifest(root)
        if manifest is None:
            return {
                "ok": False,
                "error": "市场源缺少 marketplace.json / .claude-plugin/marketplace.json",
            }
        record: dict[str, Any] = {
            "id": sources.marketplace_id(canonical),
            "source": canonical,
            "kind": kind,
            "plugins": len(sources.normalize_plugins(manifest, root)),
            "added_at": util.now(),
        }
        records.append(record)
        self._write_sources(records)
        return {"ok": True, "marketplace": dict(record)}

    def remove_marketplace(self, mid: str) -> bool:
        """移除市场源记录；git 源连带删除其 clone 目录（不碰用户本地源目录）。"""
        records = self._read_sources()
        removed: dict[str, Any] | None = None
        kept: list[dict[str, Any]] = []
        for rec in records:
            if str(rec.get("id") or "") == mid or rec.get("source") == mid:
                removed = rec
            else:
                kept.append(rec)
        if removed is None:
            return False
        if removed.get("kind") == "git":
            clone = self.clone_root / str(removed.get("id") or "")
            if (
                clone.is_dir()
                and util.within(clone, self.clone_root)
                and clone.resolve() != self.clone_root.resolve()
            ):
                shutil.rmtree(clone, ignore_errors=True)
        self._write_sources(kept)
        return True

    def catalog(self, query: str = "", marketplace: str = "") -> list[dict[str, Any]]:
        """汇总可安装项（插件 + 剧本）。

        字段：``{id,kind,name,description,version,author,marketplace,source,root,installed}``。
        ``kind`` 为 ``plugin`` 或 ``playbook``；``query`` 过滤 name+description，
        ``marketplace`` 按源过滤。
        """
        needle = (query or "").strip().lower()
        installed_ids, installed_names = self._installed_keys()
        playbook_dir = self._playbooks_root()
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for item in list(self._iter_items()) + list(self._iter_playbook_items()):
            if marketplace and not self._match_marketplace(item, marketplace):
                continue
            if needle and needle not in f"{item['name']} {item['description']}".lower():
                continue
            kind = str(item.get("kind") or "plugin")
            key = (kind, str(item.get("marketplace") or ""), str(item["name"]))
            if key in seen:
                continue
            seen.add(key)
            if kind == "playbook":
                installed = (playbook_dir / f"{item['name']}.md").is_file()
            else:
                installed = item["id"] in installed_ids or item["name"] in installed_names
            out.append(
                {
                    "id": item["id"],
                    "kind": kind,
                    "name": item["name"],
                    "description": item["description"],
                    "version": item["version"],
                    "author": item["author"],
                    "marketplace": item["marketplace"],
                    "source": item["source"],
                    "root": str(item.get("root") or ""),
                    "installed": installed,
                }
            )
        return sorted(out, key=lambda c: (c["kind"], c["name"], c["marketplace"]))

    # ------------------------------------------------------------- 剧本上架
    def _playbooks_root(self) -> Path:
        """剧本落地目录 ``<workspace>/playbooks``；路径越界时回退默认。"""
        paths = self.ctx.cfg.get("paths") or {}
        rel = str(paths.get("playbooks") or "playbooks")
        base = Path(self.ctx.workspace).resolve()
        candidate = (base / rel).resolve()
        return candidate if util.within(candidate, base) else base / "playbooks"

    @staticmethod
    def _md_meta(path: Path) -> tuple[str, str]:
        """读剧本 .md 的标题与描述：优先 YAML frontmatter，其次首个标题与正文首行。"""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return path.stem, ""
        title = ""
        desc = ""
        if text.startswith("---"):
            end = text.find("\n---", 3)
            if end != -1:
                for line in text[3:end].splitlines():
                    low = line.lower()
                    if low.startswith("name:"):
                        title = line.split(":", 1)[1].strip().strip("'\"")
                    elif low.startswith("description:"):
                        desc = line.split(":", 1)[1].strip().strip("'\"")
                text = text[end + 4:]
        for line in text.splitlines():
            raw = line.strip()
            if not raw:
                continue
            if not title and raw.startswith("#"):
                title = raw.lstrip("#").strip()
            elif not desc and not raw.startswith("#") and not raw.startswith("-"):
                desc = raw[:120]
            if title and desc:
                break
        return title or path.stem, desc

    def _iter_playbook_items(self) -> list[dict[str, Any]]:
        """汇总各市场源里的剧本（约定目录 ``<root>/playbooks/*.md``）。"""
        items: list[dict[str, Any]] = []
        for rec in self._read_sources():
            mid = str(rec.get("id") or "")
            root = self._source_root(rec)
            if root is None or not Path(root).is_dir():
                continue
            folder = Path(root) / "playbooks"
            if not folder.is_dir():
                continue
            manifest = sources.read_manifest(root) or {}
            owner = manifest.get("owner")
            author = str(owner.get("name") if isinstance(owner, dict) else (owner or "market"))
            for path in sorted(folder.glob("*.md")):
                if path.name.startswith("."):  # 跳过备份/隐藏文件（如 .foo.bak.20260101.md）
                    continue
                name = path.stem
                if not util.safe_name(name):
                    continue
                title, desc = self._md_meta(path)
                items.append({
                    "kind": "playbook",
                    "name": name,
                    "description": desc or title or f"剧本 {name}",
                    "version": "1.0.0",
                    "author": author,
                    "source": str(path),
                    "root": str(path),
                    "id": f"playbook:{name}",
                    "marketplace": mid,
                    "_marketplace_source": str(rec.get("source") or ""),
                    "_marketplace_name": str(manifest.get("name") or ""),
                })
        return items

    def _install_playbook(self, item: dict[str, Any]) -> dict[str, Any]:
        """把市场里的剧本安装进 ``workspace/playbooks/<name>.md``，并异步 reload。"""
        name = str(item.get("name") or "").strip()
        if not name:
            cid = str(item.get("id") or "")
            name = (cid[len("playbook:"):] if cid.startswith("playbook:") else cid).strip()
        if not util.safe_name(name):
            return {"ok": False, "error": "剧本名非法"}

        raw = str(item.get("root") or item.get("source") or "").strip()
        src = Path(raw).expanduser()
        if not src.is_file():
            base = self._marketplace_root(str(item.get("marketplace") or ""))
            if base is not None:
                cand = (Path(base) / raw).resolve()
                if cand.is_file():
                    src = cand
        if not src.is_file():
            return {"ok": False, "error": "剧本源文件不存在"}

        dest_dir = self._playbooks_root()
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{name}.md"
        if not util.within(dest.resolve(), dest_dir.resolve()):
            return {"ok": False, "error": "安装目标路径非法"}
        try:
            if dest.exists():  # 已存在则先备份，避免覆盖用户改过的剧本
                stamp = datetime.now().strftime("%Y%m%d%H%M%S")
                shutil.copy2(dest, dest_dir / f".{name}.bak.{stamp}.md")
            shutil.copy2(src, dest)
        except OSError as exc:
            return {"ok": False, "error": f"写入剧本失败: {exc}"}
        self._schedule_reload()
        return {"ok": True, "capability": {"id": f"playbook:{name}", "name": name, "kind": "playbook"}}

    # ------------------------------------------------------------- install
    def _clone_plugin_source(self, url: str, name: str, marketplace: str) -> Path | None:
        """清单里插件 source 是 git URL 时，clone 到 runtime 下的独立目录作为插件源。"""
        if not util.safe_name(name):
            return None
        tag = sources.marketplace_id(f"{marketplace}/{url}/{name}")
        dest = self.clone_root / "_plugins" / tag
        ok, _ = self._run_sync(sources.clone_git(url, dest))
        return dest if ok and dest.is_dir() else None

    def _resolve_install_root(self, item: dict[str, Any], name: str) -> Path | None:
        """定位插件源目录：root（绝对）> source（git URL / 绝对 / 相对市场源）> 目录反查。"""
        raw_root = str(item.get("root") or "").strip()
        if raw_root:
            candidate = Path(raw_root).expanduser()
            if candidate.is_dir():
                return candidate
        source = str(item.get("source") or "").strip()
        if source:
            if sources.is_git_source(source):
                return self._clone_plugin_source(source, name, str(item.get("marketplace") or ""))
            candidate = Path(source).expanduser()
            if not candidate.is_absolute():
                base = self._marketplace_root(str(item.get("marketplace") or ""))
                if base is None:
                    return None
                candidate = base / candidate
            return candidate.resolve()
        for entry in self._iter_items():
            if entry["name"] != name:
                continue
            if item.get("marketplace") and entry["marketplace"] != str(item["marketplace"]):
                continue
            if entry["root"]:
                return Path(entry["root"])
            if sources.is_git_source(entry["source"]):
                return self._clone_plugin_source(entry["source"], name, entry["marketplace"])
        return None

    @staticmethod
    def _backup(target: Path, name: str, plugins_root: Path) -> Path | None:
        """把已存在的同名插件备份成 ``.backups/<name>.bak.<ts>``。

        备份放在点开头的 ``.backups/`` 下，capabilities 会忽略该目录，
        因此备份不会被误认成一个已安装插件。
        """
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        base = plugins_root / ".backups"
        base.mkdir(parents=True, exist_ok=True)
        backup = base / f"{name}.bak.{stamp}"
        index = 1
        while backup.exists():
            backup = base / f"{name}.bak.{stamp}-{index}"
            index += 1
        try:
            shutil.move(str(target), str(backup))
            return backup
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _restore_backup(backup: Path, target: Path) -> None:
        """安装失败时把备份移回原位，尽量不丢用户已有插件。"""
        try:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            shutil.move(str(backup), str(target))
        except Exception:  # noqa: BLE001
            pass

    def _plugin_info(
        self, name: str, target: Path, item: dict[str, Any], *, enabled: bool = True
    ) -> dict[str, Any]:
        """构造 install 返回的 PluginInfo：优先取 capabilities 的真实结果，否则本地兜底。

        异步 reload（create_task 分支）可能尚未完成，此时从目标目录的清单直接构造一份
        字段齐全的 PluginInfo，保证同步 install 永远能立刻返回合法对象。
        """
        caps = getattr(self.ctx, "capabilities", None)
        if caps is not None:
            try:
                for plugin in caps.plugins():
                    if plugin.get("name") == name or plugin.get("id") in (f"plugin:{name}", name):
                        return plugin
            except Exception:  # noqa: BLE001
                pass

        manifest_path = sources.plugin_manifest_path(target)
        data: dict[str, Any] = {}
        if manifest_path is not None:
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
            except Exception:  # noqa: BLE001
                data = {}
        pname = str(data.get("name") or name).strip()
        if not util.safe_name(pname):
            pname = name
        kind = "claude-plugin" if manifest_path and ".claude-plugin" in str(manifest_path) else "dsh-plugin"
        mcp_names: list[str] = []
        hidden = target / ".mcp.json"
        if hidden.is_file():
            try:
                raw = json.loads(hidden.read_text(encoding="utf-8"))
                servers = (raw.get("mcpServers") or raw.get("servers") or {}) if isinstance(raw, dict) else {}
                if isinstance(servers, dict):
                    mcp_names = sorted(str(k) for k in servers if not str(k).startswith("_"))
            except Exception:  # noqa: BLE001
                mcp_names = []
        return {
            "id": f"plugin:{pname}",
            "name": pname,
            "version": str(data.get("version") or ""),
            "description": str(data.get("description") or ""),
            "author": str(data.get("author") or ""),
            "kind": kind,
            "root": str(target.resolve()),
            "enabled": bool(enabled),
            "components": {
                "skills": sorted(p.parent.name for p in target.glob("skills/*/SKILL.md")),
                "agents": sorted(p.stem for p in target.glob("agents/*.md")),
                "commands": sorted(p.stem for p in target.glob("commands/*.md")),
                "hooks": sorted(p.stem for p in target.glob("hooks/*.json")),
                "mcp": mcp_names,
                "playbooks": sorted(p.stem for p in target.glob("playbooks/*.md")),
            },
            "marketplace": str(item.get("marketplace") or ""),
            "error": "",
        }

    def install(self, item: dict[str, Any]) -> dict[str, Any]:
        """安装插件：校验清单 → 备份同名 → copytree 到 workspace/plugins/<name> → 置 enabled → reload。

        成功返回 ``{"ok": true, "plugin": <PluginInfo>}``；源目录不含 plugin.json 时返回
        ``{"ok": false, "error": "不是合法插件包"}``。同步签名，reload 由 ``_schedule_reload`` 调度。
        """
        data = item if isinstance(item, dict) else {}
        # 剧本与插件共用同一入口，按 kind / id 前缀分流
        if str(data.get("kind") or "") == "playbook" or str(data.get("id") or "").startswith("playbook:"):
            return self._install_playbook(data)
        name = str(data.get("name") or "").strip()
        if not name:
            cid = str(data.get("id") or "")
            name = (cid[len("plugin:"):] if cid.startswith("plugin:") else cid).split("/", 1)[0].strip()
        if not util.safe_name(name):
            return {"ok": False, "error": "插件名非法"}

        root = self._resolve_install_root(data, name)
        if root is None or not root.is_dir():
            return {"ok": False, "error": "插件源目录不存在"}
        if not sources.has_plugin_manifest(root):
            return {"ok": False, "error": "不是合法插件包"}

        plugins_root = self._plugins_root()
        plugins_root.mkdir(parents=True, exist_ok=True)
        target = plugins_root / name
        if (
            not util.within(target, plugins_root)
            or target.resolve() == plugins_root.resolve()
            or util.within(target, root)  # 目标不能落在源目录内，避免 copytree 递归
        ):
            return {"ok": False, "error": "安装目标路径非法"}

        backup: Path | None = None
        if target.exists():
            backup = self._backup(target, name, plugins_root)
            if backup is None:
                return {"ok": False, "error": "备份已有插件失败"}
        try:
            shutil.copytree(
                root,
                target,
                symlinks=True,  # 复制链接本身而非跟随，避免把外部文件（如 ~/.ssh）带进插件目录
                ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", "*.pyc", ".tmp_*"),
            )
        except Exception as exc:  # noqa: BLE001
            if backup is not None:
                self._restore_backup(backup, target)
            return {"ok": False, "error": f"复制插件失败: {exc}"}

        enabled = self._read_enabled()
        enabled[f"plugin:{name}"] = True
        enabled[name] = True
        self._write_enabled(enabled)
        self._schedule_reload()
        return {"ok": True, "plugin": self._plugin_info(name, target, data, enabled=True)}

    # ------------------------------------------------------ 已装 / 启停 / 卸载
    def installed(self) -> list[dict[str, Any]]:
        """等价 ``ctx.capabilities.plugins()``，但用 plugins.json 的 enabled 映射覆盖状态。"""
        caps = getattr(self.ctx, "capabilities", None)
        try:
            plugins = list(caps.plugins()) if caps is not None else []
        except Exception:  # noqa: BLE001
            plugins = []
        enabled_map = self._read_enabled()
        out: list[dict[str, Any]] = []
        for plugin in plugins:
            copy = dict(plugin)
            name = str(plugin.get("name") or "")
            value = enabled_map.get(f"plugin:{name}", enabled_map.get(name, plugin.get("enabled", True)))
            copy["enabled"] = util.as_bool(value, default=bool(plugin.get("enabled", True)))
            out.append(copy)
        return out

    def toggle(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        """写 plugins.json 置启用状态并 reload；plugin_id 可为 ``plugin:<name>`` 或裸名。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return {"ok": False, "error": "plugin_id 不能为空"}
        name = (pid[len("plugin:"):] if pid.startswith("plugin:") else pid).split("/", 1)[0].strip()
        if not util.safe_name(name):
            return {"ok": False, "error": "插件名非法"}
        state = bool(enabled)
        enabled_map = self._read_enabled()
        # 用规范化的 name 写键，避免 `../escape` 之类脏键污染 plugins.json
        enabled_map[f"plugin:{name}"] = state
        enabled_map[name] = state
        self._write_enabled(enabled_map)
        self._schedule_reload()
        return {"ok": True, "plugin_id": f"plugin:{name}", "enabled": state}

    def uninstall(self, plugin_id: str) -> bool:
        """卸载插件：within 校验后删除 ``workspace/plugins/<name>``，清 enabled 记录并 reload。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return False
        # 剧本：只删本地 workspace/playbooks/<name>.md（插件内随插件卸载，不在此处处理）
        if pid.startswith("playbook:"):
            name = pid[len("playbook:"):].strip()
            if not util.safe_name(name):
                return False
            root = self._playbooks_root()
            dest = root / f"{name}.md"
            try:
                if not dest.is_file() or not util.within(dest.resolve(), root.resolve()):
                    return False
                dest.unlink()
            except OSError:
                return False
            self._schedule_reload()
            return True
        name = (pid[len("plugin:"):] if pid.startswith("plugin:") else pid).split("/", 1)[0].strip()
        if not util.safe_name(name) or name.startswith("."):
            return False
        plugins_root = self._plugins_root()
        target = plugins_root / name

        caps = getattr(self.ctx, "capabilities", None)
        if caps is not None:
            try:
                for plugin in caps.plugins():
                    if plugin.get("id") == pid or plugin.get("name") == name:
                        candidate = Path(str(plugin.get("root") or ""))
                        if (
                            candidate.is_dir()
                            and util.within(candidate, plugins_root)
                            and candidate.parent.resolve() == plugins_root.resolve()
                        ):
                            target = candidate
                            name = str(plugin.get("name") or name)
                        break
            except Exception:  # noqa: BLE001
                pass

        if (
            not util.within(target, plugins_root)
            or target.resolve() == plugins_root.resolve()
            or target.parent.resolve() != plugins_root.resolve()
            or target.name.startswith(".")
        ):
            return False

        existed = target.is_dir()
        if existed:
            shutil.rmtree(target)  # 仅限 workspace/plugins/<name> 这一明确目标

        enabled_map = self._read_enabled()
        keys = (pid, name, f"plugin:{name}", target.name, f"plugin:{target.name}")
        had_record = any(key in enabled_map for key in keys)
        for key in keys:
            enabled_map.pop(key, None)
        self._write_enabled(enabled_map)
        self._schedule_reload()
        return existed or had_record
