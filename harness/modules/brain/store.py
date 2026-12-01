"""BrainProvider 实现：跨会话记忆注入、原则引用、结构化反思、记忆体检与 wikilink 索引。

数据根为 ``ctx.workspace / "brain"``（复用 v1 资产）。所有对外读写都经 ``_safe`` 做
路径安全校验（拒绝绝对路径、``..`` 段与越界），``delete`` 只用 ``Path.unlink``。

面向主流程的方法（``inject`` / ``principles`` / ``reflect`` 等）一律把异常吞在内部，
绝不因记忆模块故障影响任务执行。
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core import util

from . import principles as principle_rules
from . import reflect as reflection

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

# 注入块硬上限（字符数）
MAX_INJECT_CHARS = 8000

# 参与「教训」抽取的二级标题关键词
_LESSON_HEADS = ("教训", "学到了什么", "下次怎么做", "结论", "值得记住的结论", "反思")

# 合法的笔记类型
_KINDS = {"principle", "reflection", "lesson", "note"}

_H1 = re.compile(r"^#\s+(.+?)\s*$", re.M)
_HEADING = re.compile(r"^##\s*(.+?)\s*$", re.M)
_DRIVE = re.compile(r"^[A-Za-z]:")

# 体检规则：(名称, 扣分上限, 说明, 归属类别)
_CHECKS: tuple[tuple[str, int, str, str], ...] = (
    ("frontmatter 完整", 4, "缺 YAML frontmatter（kind/title 等元信息）", "fix_first"),
    ("正文充实（≥40字）", 3, "正文少于 40 字，信息量不足", "fix_first"),
    ("反思含 wikilink", 3, "reflection 缺少 [[...]] 关联", "can_tidy"),
    ("标题唯一", 2, "标题与其他笔记重复，易混淆", "needs_decision"),
    ("30 天内确认", 2, "超过 30 天未更新/确认，可能过时", "needs_decision"),
)


def _first_h1(body: str) -> str:
    """取正文第一个 H1 标题，找不到返回空串。"""
    match = _H1.search(body or "")
    return match.group(1).strip() if match else ""


def _mtime(path: Path) -> str:
    """文件修改时间的 ISO 字符串，失败返回空串。"""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return ""


def _mtime_key(path: Path) -> float:
    """按修改时间排序用的键，失败返回 0。"""
    try:
        return path.stat().st_mtime
    except Exception:  # noqa: BLE001
        return 0.0


def _infer_scope(rel: str) -> str:
    """从相对路径推断 scope：``projects/<名>/...`` 为 project:<名>，其余 global。"""
    parts = rel.split("/")
    if len(parts) >= 2 and parts[0] == "projects":
        return f"project:{parts[1]}"
    return "global"


def _infer_kind(rel: str, meta: dict[str, Any]) -> str:
    """推断笔记类型：优先 frontmatter.kind，其次按目录归属。"""
    declared = str(meta.get("kind") or "").strip().lower()
    if declared in _KINDS:
        return declared
    head = rel.split("/", 1)[0]
    if head == "principles":
        return "principle"
    if head == "reflections":
        return "reflection"
    if "lesson" in rel.lower():
        return "lesson"
    return "note"


def _scope_match(note_scope: str, scope: str) -> bool:
    """判断某笔记 scope 是否满足请求的过滤条件。"""
    want = (scope or "all").strip()
    return want in ("", "all") or note_scope == want


def _clean_excerpt(text: str, limit: int = 160) -> str:
    """把 Markdown 正文压成列表预览用的纯文本（去 frontmatter/注释/标记/表格线）。"""
    body = str(text or "")
    body = re.sub(r"^\s*---[\s\S]*?---\s*", "", body)
    body = re.sub(r"<!--[\s\S]*?-->", " ", body)
    body = re.sub(r"```[\s\S]*?```", " ", body)
    body = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", body)
    body = re.sub(r"\[\[([^\]]+)\]\]", r"\1", body)
    body = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", body)
    body = re.sub(r"^\s*#\s+.+\n", "", body, count=1)
    body = re.sub(r"^\s{0,3}#{1,6}\s*", "", body, flags=re.M)
    body = re.sub(r"^\s{0,3}>\s?", "", body, flags=re.M)
    body = re.sub(r"^\s*[-*+]\s+", "", body, flags=re.M)
    body = re.sub(r"^\s*\d+[.)]\s+", "", body, flags=re.M)
    body = body.replace("|", " ").replace("`", "").replace("*", "").replace("_", "")
    body = re.sub(r"\s+", " ", body).strip()
    return body[:limit]


def _lesson_excerpt(text: str, limit: int) -> str:
    """抽取反思里「教训」相关段落，找不到则退回正文首段。"""
    _, body = util.parse_frontmatter(text)
    body = body.strip()
    if not body:
        return ""
    marks = list(_HEADING.finditer(body))
    picked: list[str] = []
    for index, mark in enumerate(marks):
        if any(head in mark.group(1) for head in _LESSON_HEADS):
            end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
            chunk = body[mark.end(): end].strip()
            if chunk:
                picked.append(chunk)
    merged = "\n".join(picked).strip() or body
    return re.sub(r"\n{3,}", "\n\n", merged).strip()[:limit]


_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "into", "about", "what",
    "how", "why", "when", "where", "which", "does", "did", "are", "was", "were",
    "you", "your", "our", "它的", "可以", "什么", "怎么", "一下", "一个", "这个",
}
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _query_terms(prompt: str) -> list[str]:
    """从 prompt 抽检索词：英文整词 + 中文片段及其 2~3 字 n-gram。"""
    raw = str(prompt or "").lower()
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        if len(term) < 2 or term in seen or term in _STOPWORDS:
            return
        seen.add(term)
        terms.append(term)

    for word in _WORD_RE.findall(raw):
        add(word)
    for seg in _CJK_RE.findall(raw):
        add(seg[:8])
        for size in (2, 3):
            for i in range(0, max(0, len(seg) - size + 1)):
                add(seg[i:i + size])
    return terms[:80]


def _relevance(title: str, body: str, terms: list[str]) -> float:
    """粗略相关性：标题命中权重 3，正文命中权重 1，单次最多计 4 次。"""
    if not terms:
        return 0.0
    title_low = str(title or "").lower()
    hay = (title_low + "\n" + str(body or "").lower())
    score = 0.0
    for term in terms:
        count = hay.count(term)
        if count:
            score += min(count, 4) * (3 if term in title_low else 1)
    return score


def _rank_reflections(folder: Path, prompt: str, limit: int = 5,
                      with_score: bool = False) -> Any:
    """按「与 prompt 的相关性 + 新近度」挑反思，避免只取最近 5 条把同题笔记挤掉。"""
    files = sorted(folder.glob("*.md"), key=_mtime_key, reverse=True)
    if not files:
        return []
    terms = _query_terms(prompt)
    ranked: list[tuple[float, float, Path]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = util.parse_frontmatter(text)
        title = (
            str(meta.get("title") or "").strip()
            or str(meta.get("task") or "").strip()
            or _first_h1(body)
            or path.stem
        )
        score = _relevance(title, body, terms)
        if score:
            ranked.append((score, _mtime_key(path), path))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    scores = {item[2]: item[0] for item in ranked}
    picked = [item[2] for item in ranked[:limit]]
    if len(picked) < limit:
        for path in files:
            if path not in picked:
                picked.append(path)
            if len(picked) >= limit:
                break
    if with_score:
        return [(path, scores.get(path, 0.0)) for path in picked]
    return picked


def _project_dir(projects_root: Path, workspace: str) -> Path | None:
    """把 workspace（路径或项目名）解析成 brain/projects/<名>，并做安全校验。"""
    raw = (workspace or "").strip()
    if not raw:
        return None
    name = Path(raw.replace("\\", "/")).name
    if not util.safe_name(name):
        return None
    candidate = projects_root / name
    return candidate if util.within(candidate, projects_root) else None


def _rule_score(deduct: int, hits: int, applicable: int) -> float:
    """按命中比例折算某条规则的扣分，避免笔记越多扣分越离谱。"""
    if applicable <= 0:
        return 0.0
    return deduct * min(1.0, hits / applicable)


def _issue(path: str, reason: str, suggestion: str, severity: str) -> dict[str, str]:
    """构造一条体检问题。"""
    return {"path": path, "reason": reason, "suggestion": suggestion, "severity": severity}


def _older_than(updated: str, days: int) -> bool:
    """判断 updated（ISO 时间）是否早于 days 天前。"""
    if not updated:
        return False
    try:
        moment = datetime.fromisoformat(updated)
    except Exception:  # noqa: BLE001
        return False
    if moment.tzinfo is not None:
        moment = moment.replace(tzinfo=None)
    try:
        return (datetime.now() - moment).days > days
    except Exception:  # noqa: BLE001
        return False


class Brain:
    """BrainProvider 的具体实现，持有 ``ctx`` 以访问 llm / runtime_dir / emit。"""

    def __init__(self, ctx: "Context") -> None:
        self.ctx = ctx
        self.root: Path = Path(ctx.workspace) / "brain"
        # 只创建可写的新目录，不触碰已存在的 principles/
        for name in ("reflections", "notes", "projects"):
            try:
                (self.root / name).mkdir(parents=True, exist_ok=True)
            except Exception:  # noqa: BLE001
                pass

    # ---------- 路径安全 ----------

    def _safe(self, path: str) -> Path | None:
        """把相对路径解析为 brain 根内的绝对路径；不合法时返回 None。

        拒绝：非字符串 / 空串 / 绝对路径 / Windows 盘符 / ``~`` 开头 /
        含 ``..``、``.``、空段 / 控制字符 / resolve 后越界。
        """
        if not isinstance(path, str):
            return None
        raw = path.strip().replace("\\", "/")
        if not raw or raw.startswith("/") or raw.startswith("~") or _DRIVE.match(raw):
            return None
        parts = raw.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return None
        if any(any(ord(ch) < 32 for ch in part) for part in parts):
            return None
        target = self.root / raw
        return target if util.within(target, self.root) else None

    def _rel(self, path: Path) -> str:
        """相对 brain 根的 posix 路径。"""
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.name

    def _all_md(self) -> list[Path]:
        """列出 brain 根下所有 Markdown 文件（递归）。"""
        try:
            return util.scan_files(self.root, ["*.md"])
        except Exception:  # noqa: BLE001
            return []

    def _principle_map(self) -> dict[str, str]:
        """读取 principles/ 下全部原则文件，返回 {相对路径: 全文}。"""
        folder = self.root / "principles"
        out: dict[str, str] = {}
        if not folder.is_dir():
            return out
        for path in sorted(folder.glob("*.md")):
            try:
                out[self._rel(path)] = path.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001
                continue
        return out

    # ---------- 笔记解析 ----------

    def _parse_note(self, path: Path) -> dict[str, Any]:
        """把单个文件解析成 BrainNote dict。"""
        rel = self._rel(path)
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            text = ""
        meta, body = util.parse_frontmatter(text)
        title = (
            str(meta.get("title") or "").strip()
            or str(meta.get("task") or "").strip()
            or _first_h1(body)
            or path.stem
        )
        updated = str(meta.get("updated_at") or meta.get("date") or "").strip() or _mtime(path)
        excerpt = _clean_excerpt(body, 160)
        return {
            "path": rel,
            "title": title,
            "scope": _infer_scope(rel),
            "kind": _infer_kind(rel, meta),
            "updated_at": updated,
            "excerpt": excerpt,
        }

    # ---------- Protocol: 读取类 ----------

    def notes(self, scope: str = "all") -> list[dict[str, Any]]:
        """遍历 brain/**/*.md，返回符合 scope 的 BrainNote 列表。

        根目录的 ``index.md`` / ``principles.md`` 是索引文件，不进笔记列表与体检。
        """
        out: list[dict[str, Any]] = []
        for path in self._all_md():
            if self._rel(path) in ("index.md", "principles.md"):
                continue
            try:
                note = self._parse_note(path)
            except Exception:  # noqa: BLE001
                continue
            if _scope_match(note["scope"], scope):
                out.append(note)
        return out

    def read(self, path: str) -> str | None:
        """读取笔记全文；路径不合法或读取失败返回 None。"""
        target = self._safe(path)
        if target is None:
            return None
        try:
            return target.read_text(encoding="utf-8") if target.is_file() else None
        except Exception:  # noqa: BLE001
            return None

    # ---------- Protocol: 写入类 ----------

    def write(self, path: str, content: str) -> bool:
        """原子写入笔记；路径不合法或写盘失败返回 False。"""
        target = self._safe(path)
        if target is None:
            return False
        try:
            util.atomic_write_text(target, content or "")
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, path: str) -> bool:
        """删除单个笔记文件；只用 Path.unlink，删除前再做一次 within 校验。"""
        target = self._safe(path)
        if target is None:
            return False
        try:
            if not target.is_file() or not util.within(target, self.root):
                return False
            target.unlink()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---------- Protocol: 原则与注入 ----------

    def principles(self, text: str) -> str:
        """按关键词返回「## 适用原则」块；无匹配或出错返回空串。"""
        try:
            return principle_rules.render(text, self._principle_map())
        except Exception:  # noqa: BLE001
            return ""

    def inject(self, workspace: str = "", prompt: str = "") -> str:
        """拼接给 LLM 的 system 注入块（原则摘要 + 相关反思 + 项目笔记），≤8000 字。"""
        return self.inject_detail(workspace, prompt)[0]

    def inject_detail(self, workspace: str = "", prompt: str = "") -> tuple[str, dict[str, Any]]:
        """同 inject，但额外返回本次选中的原则/反思标题（用于运行条「记忆 N 条」）。"""
        meta: dict[str, Any] = {"principles": 0, "reflections": [], "relevant": [], "paths": []}
        try:
            blocks: list[str] = []

            # 1) 原则核心约定：最多 8 篇，每篇前 600 字；prompt 命中的优先
            pmap = self._principle_map()
            preferred = {h["path"] for h in principle_rules.match(prompt, pmap)} if prompt else set()
            if pmap:
                ordered = sorted(pmap.items(), key=lambda kv: (0 if kv[0] in preferred else 1, kv[0]))
                lines = ["## 工程原则（核心约定）"]
                for rel, text in ordered[:8]:
                    try:
                        _, body = util.parse_frontmatter(text)
                        lines.append(f"### {Path(rel).stem}\n{body.strip()[:600]}")
                    except Exception:  # noqa: BLE001
                        continue
                blocks.append("\n".join(lines))
                meta["principles"] = len(ordered[:8])

            # 2) 反思教训：相关优先（同题旧笔记不会被最近 5 条挤掉），不足再补最新
            folder = self.root / "reflections"
            if folder.is_dir():
                ranked = _rank_reflections(folder, prompt, 5, with_score=True)
                files = [path for path, _ in ranked]
                meta["reflections"] = []
                meta["relevant"] = []
                meta["paths"] = []
                for path, score in ranked:
                    try:
                        note_meta, note_body = util.parse_frontmatter(path.read_text(encoding="utf-8"))
                        note_title = (
                            str(note_meta.get("title") or "").strip()
                            or str(note_meta.get("task") or "").strip()
                            or _first_h1(note_body)
                            or path.stem
                        )
                    except OSError:
                        note_title = path.stem
                    meta["reflections"].append(note_title)
                    if score > 0:
                        meta["relevant"].append(note_title)
                        meta["paths"].append("brain/" + self._rel(path))
                lines = ["## 反思教训（相关优先）"]
                for file in files:
                    try:
                        lesson = _lesson_excerpt(file.read_text(encoding="utf-8"), 400)
                    except Exception:  # noqa: BLE001
                        continue
                    if lesson:
                        lines.append(
                            f"### {file.stem}\n"
                            f"完整记录：`brain/{self._rel(file)}`\n{lesson}"
                        )
                if len(lines) > 1:
                    blocks.append("\n".join(lines))

            # 3) 项目笔记：workspace 对应 brain/projects/<名>/，最多 5 篇
            if workspace:
                project = _project_dir(self.root / "projects", workspace)
                if project is not None and project.is_dir():
                    files = sorted(project.glob("*.md"))[:5]
                    lines = [f"## 项目笔记（{project.name}）"]
                    for file in files:
                        try:
                            _, body = util.parse_frontmatter(file.read_text(encoding="utf-8"))
                            lines.append(f"### {file.stem}\n{body.strip()[:300]}")
                        except Exception:  # noqa: BLE001
                            continue
                    if len(lines) > 1:
                        blocks.append("\n".join(lines))

            text = "\n\n".join(blocks).strip()
            meta["chars"] = len(text[:MAX_INJECT_CHARS]) if text else 0
            return (text[:MAX_INJECT_CHARS] if text else ""), meta
        except Exception:  # noqa: BLE001
            return "", meta

    # ---------- Protocol: 体检与索引 ----------

    def checkup(self, scope: str = "all") -> dict[str, Any]:
        """记忆体检：按 5 条规则计算 health（0~100）与三类 issues。"""
        notes = self.notes(scope)
        details: list[dict[str, Any]] = []
        for note in notes:
            text = self.read(note["path"]) or ""
            meta, body = util.parse_frontmatter(text)
            details.append({"note": note, "meta": meta, "body": body, "links": util.wikilinks(text)})

        count = len(details)
        issues: dict[str, list[dict[str, str]]] = {"fix_first": [], "needs_decision": [], "can_tidy": []}
        rules: list[dict[str, Any]] = []
        deduct_total = 0.0

        def record(index: int, hits: list[dict[str, Any]], reason: str, suggestion: str) -> None:
            """累计某条规则的扣分并登记 issues。"""
            nonlocal deduct_total
            name, deduct, _detail, bucket = _CHECKS[index]
            applicable = len(details) if index != 2 else sum(1 for d in details if d["note"]["kind"] == "reflection")
            deduct_total += _rule_score(deduct, len(hits), applicable)
            severity = {"fix_first": "high", "needs_decision": "medium", "can_tidy": "low"}[bucket]
            for item in hits:
                issues[bucket].append(_issue(item["note"]["path"], reason, suggestion, severity))
            rules.append({"name": name, "deduct": deduct, "detail": f"命中 {len(hits)}/{applicable} 篇"})

        record(0, [d for d in details if not d["meta"]],
               "缺少 YAML frontmatter", "补上 kind/title/date/tags 等字段")
        record(1, [d for d in details if len(d["body"].strip()) < 40],
               "正文少于 40 字", "补充结论、证据与教训")
        record(2, [d for d in details if d["note"]["kind"] == "reflection" and not d["links"]],
               "反思未关联任何原则", "在「关联」段补 [[principles/xxx]]")

        title_count: dict[str, int] = defaultdict(int)
        for detail in details:
            title_count[detail["note"]["title"]] += 1
        # 反思标题重复是常见的（同一目标多跑几次），不当作需要决策的问题
        record(3, [d for d in details if d["note"]["kind"] != "reflection" and title_count[d["note"]["title"]] > 1],
               "标题与其他笔记重复", "重命名或合并同类笔记")
        record(4, [d for d in details if _older_than(d["note"]["updated_at"], 30)],
               "超过 30 天未确认", "复核是否仍然适用，必要时归档")

        health = max(0, min(100, int(round(100 - deduct_total))))
        # 高优问题（缺 frontmatter / 正文过短）不能让分数好看：按命中数量封顶
        high = len(issues["fix_first"])
        if high:
            health = min(health, max(0, 100 - min(35, high * 4)))
        elif issues["needs_decision"]:
            health = min(health, 95)
        elif issues["can_tidy"]:
            health = min(health, 99)
        return {
            "scope": scope or "all",
            "health": health,
            "count": count,
            "last_check": util.now(),
            "issues": issues,
            "rules": rules,
        }

    def index(self) -> dict[str, Any]:
        """用 util.wikilinks 构图，返回 nodes / edges / orphans / updated_at。"""
        notes = self.notes()
        by_path = {note["path"]: note for note in notes}
        nodes = [{"path": n["path"], "title": n["title"], "kind": n["kind"]} for n in notes]
        edges: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        indeg: dict[str, int] = defaultdict(int)
        outdeg: dict[str, int] = defaultdict(int)
        for note in notes:
            text = self.read(note["path"]) or ""
            for raw in util.wikilinks(text):
                target = raw if raw in by_path else (raw + ".md" if raw + ".md" in by_path else raw)
                key = (note["path"], target)
                if key in seen:
                    continue
                seen.add(key)
                edges.append({"from": note["path"], "to": target})
                outdeg[note["path"]] += 1
                if target in by_path:
                    indeg[target] += 1
        orphans = [n["path"] for n in notes if indeg[n["path"]] == 0 and outdeg[n["path"]] == 0]
        return {"nodes": nodes, "edges": edges, "orphans": orphans, "updated_at": util.now()}

    # ---------- Protocol: 反思 ----------

    async def reflect(self, task: dict[str, Any], final: str) -> str:
        """生成并落盘一篇结构化反思，返回相对 brain 根的路径；失败返回空串。"""
        try:
            title = str(task.get("title") or task.get("prompt") or "未命名任务")
            stem = f"{date.today().isoformat()}-{util.slug(title)}"
            rel = f"reflections/{stem}.md"
            if (self.root / rel).exists():
                rel = f"reflections/{stem}-{util.uid()[:6]}.md"

            pmap = self._principle_map()
            probe = f"{title} {task.get('prompt') or ''} {final}"
            links = principle_rules.link_paths(probe, pmap, 4)
            if not links and pmap:
                first = sorted(pmap)[0]
                links = [first[:-3] if first.endswith(".md") else first]

            content = await reflection.generate(self.ctx, task, final, links)
            if not self.write(rel, content):
                return ""

            try:
                util.atomic_write_json(Path(self.ctx.runtime_dir) / "brain" / "index.json", self.index())
            except Exception:  # noqa: BLE001
                pass
            try:
                self.ctx.emit(str(task.get("id") or ""), "memory", {"path": rel})
            except Exception:  # noqa: BLE001
                pass
            return rel
        except Exception:  # noqa: BLE001
            return ""
