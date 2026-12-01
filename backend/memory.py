"""记忆引擎：brain vault 的读写与 wikilink 索引维护。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from config import workspace_path

WIKILINK = re.compile(r"\[\[([^\]]+)\]\]")


def parse_wikilink(raw: str) -> dict[str, str]:
    """解析 [[path#heading|alias]]，拆成 target / heading / alias。"""
    target = raw.strip()
    alias = ""
    if "|" in target:
        target, alias = target.split("|", 1)
        alias = alias.strip()
    heading = ""
    if "#" in target:
        target, heading = target.split("#", 1)
    return {
        "target": target.strip(),
        "heading": heading.strip(),
        "alias": alias,
    }


def brain_root() -> Path:
    return workspace_path("brain")


def list_notes() -> list[dict[str, Any]]:
    root = brain_root()
    notes = []
    for path in sorted(root.rglob("*.md")):
        stat = path.stat()
        notes.append(
            {
                "path": str(path.relative_to(root)),
                "title": path.stem,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "links": [parse_wikilink(raw) for raw in WIKILINK.findall(path.read_text(encoding="utf-8"))],
            }
        )
    return notes


def read_note(rel_path: str) -> str | None:
    path = brain_root() / rel_path
    if not path.resolve().is_relative_to(brain_root().resolve()):
        return None
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8")


def write_note(rel_path: str, content: str) -> bool:
    root = brain_root()
    path = root / rel_path
    if not path.resolve().is_relative_to(root.resolve()):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _refresh_index()
    return True


def delete_note(rel_path: str) -> bool:
    root = brain_root()
    path = root / rel_path
    if not path.resolve().is_relative_to(root.resolve()):
        return False
    if not path.is_file():
        return False
    path.unlink()
    _refresh_index()
    return True


def inject_context(max_chars: int = 4000) -> str:
    """把 brain 的相关内容注入 agent 上下文，形成记忆闭环。

    优先注入：index.md 的链接、principles 摘要、最近的 reflections。
    """
    root = brain_root()
    parts: list[str] = []

    index = root / "index.md"
    if index.exists():
        text = index.read_text(encoding="utf-8", errors="replace")
        # 去掉 HTML 注释块，保留标题和手写说明
        text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
        text = re.sub(r"- \[\[.*?\]\]\n?", "", text)
        if text.strip() and text.strip() != "# Brain":
            parts.append("## 长期约定\n" + text.strip())

    principles = root / "principles.md"
    if principles.exists() and (root / "principles").exists():
        names = [p.stem for p in sorted((root / "principles").glob("*.md"))]
        if names:
            parts.append("## 可用的工程原则（可引用）\n" + "\n".join(f"- {n}" for n in names))

    reflections = sorted((root / "reflections").glob("*.md"), reverse=True)[:5] if (root / "reflections").exists() else []
    if reflections:
        recent = []
        for r in reflections:
            text = r.read_text(encoding="utf-8", errors="replace")
            # 只取"学到了"和"下次"段落，避免灌入整篇结论
            learned = re.search(r"##\s*学到了什么\s*\n([\s\S]*?)(?=\n##|\Z)", text)
            if learned:
                recent.append(f"### {r.stem}\n{learned.group(1).strip()[:400]}")
        if recent:
            parts.append("## 最近的教训\n" + "\n\n".join(recent))

    result = "\n\n".join(parts)
    return result[:max_chars]


async def append_reflection(task: dict[str, Any], result: str) -> str:
    """调用 LLM 生成结构化反思，写进 brain/reflections/，并更新索引。"""
    from datetime import datetime

    from llm import chat

    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    title = (task.get("title") or "任务")[:40]
    rel = f"reflections/{stamp}-{re.sub(r'[^a-zA-Z0-9\u4e00-\u9fff-]', '-', title)}.md"

    try:
        reflection = await chat([
            {
                "role": "system",
                "content": (
                    "你是一个工程团队的复盘助手。把任务结果提炼成可复用的反思。"
                    "严格输出以下 Markdown 结构，不要多余内容：\n"
                    "## 学到了什么\n- 3 条以内，每条一句话，只写可复用的知识或教训\n"
                    "## 下次怎么做\n- 2 条以内，具体的改进动作\n"
                    "## 值得记住的结论\n- 1 条，核心事实或决定"
                ),
            },
            {"role": "user", "content": f"任务：{title}\n剧本：{task.get('playbook', '未匹配')}\n\n执行结果：\n{result[:6000]}"},
        ])
        body = str(reflection.get("content") or "").strip()
        if not body:
            raise ValueError("空反思")
    except Exception:  # noqa: BLE001
        # LLM 反思失败时退回摘录，保证一定有记录
        body = (
            "## 学到了什么\n- " + result[:300].replace("\n", " ") + "\n"
            "## 下次怎么做\n- （本次反思生成失败，未提取）\n"
            "## 值得记住的结论\n- " + title
        )

    content = (
        f"# {title}\n\n"
        f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
        f"- 剧本：{task.get('playbook', '未匹配')}\n\n"
        f"{body}\n"
    )
    write_note(rel, content)
    return rel


def _refresh_index() -> None:
    """重建 index.md 的 wikilink 列表（保留手写段落）。"""
    root = brain_root()
    notes = [p for p in sorted(root.rglob("*.md")) if p.name != "index.md"]
    links = "\n".join(
        f"- [[{p.relative_to(root).with_suffix('').as_posix()}|{p.stem}]]" for p in notes
    )
    block = f"<!-- brigade-index-start -->\n{links}\n<!-- brigade-index-end -->"
    index = root / "index.md"
    if index.exists():
        text = index.read_text(encoding="utf-8")
        if "<!-- brigade-index-start -->" in text and "<!-- brigade-index-end -->" in text:
            before = text.split("<!-- brigade-index-start -->")[0]
            after = text.split("<!-- brigade-index-end -->")[1]
            index.write_text(f"{before}{block}{after}", encoding="utf-8")
            return
    index.write_text(f"# Brain\n\n{block}\n", encoding="utf-8")
