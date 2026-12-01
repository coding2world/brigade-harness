"""任务后结构化反思：调用 ``ctx.llm.chat()`` 生成带 YAML frontmatter 的 Markdown。

产出的文件固定包含四段：``## 结论`` / ``## 证据`` / ``## 教训`` / ``## 关联``，
其中「关联」用 ``[[principles/xxx]]`` 之类 wikilink 指向相关原则。

若模型不可用或返回空内容，退化为纯规则模板（``fallback``），整个过程不向主流程抛异常。
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from core import util

SECTIONS: tuple[str, ...] = ("结论", "证据", "教训", "关联")

SYSTEM = (
    "你是 Brigade 的工程记忆整理器。请把一次任务的执行结果整理成一篇结构化反思 Markdown 文件。\n"
    "硬性要求：\n"
    "1. 输出合法 YAML frontmatter，至少包含 kind: reflection、task、date、tags 四个字段；\n"
    "2. 正文必须依次出现四个二级标题：## 结论、## 证据、## 教训、## 关联；\n"
    "3. 「教训」写可迁移到下次的原则性结论，不要复述操作过程；\n"
    "4. 「关联」用 wikilink 列表指向相关原则，例如 - [[principles/fix-root-causes]]；\n"
    "5. 直接输出文件内容，不要解释，也不要用代码块包裹。"
)

_FENCE = re.compile(r"^\s*```[a-zA-Z]*\s*\n(.*?)\n```\s*$", re.S)
_HEAD = re.compile(r"^##\s*(.+?)\s*$", re.M)


def build_messages(task: dict[str, Any], final: str, links: list[str]) -> list[dict[str, str]]:
    """构造反思所需的对话消息（system + user）。"""
    title = str(task.get("title") or "未命名任务")
    prompt = util.truncate(task.get("prompt", ""), 600)
    summary = util.truncate(final, 1800)
    link_hint = "\n".join(f"- [[{w}]]" for w in links) or "- [[principles]]"
    user = (
        f"任务标题：{title}\n"
        f"任务提示：{prompt}\n"
        f"最终输出：\n{summary}\n\n"
        f"可关联的原则（优先从中选择）：\n{link_hint}\n"
    )
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def _frontmatter(task: dict[str, Any], links: list[str], source: str) -> str:
    """生成 YAML frontmatter，字符串用 JSON 转义以保证 YAML 安全。"""
    title = re.sub(r"\s+", " ", str(task.get("title") or task.get("prompt") or "未命名任务")).strip()[:120]
    tags: list[str] = []
    for key in ("playbook", "mode"):
        value = task.get(key)
        if value:
            tags.append(str(value))
    for wiki in links[:2]:
        tags.append(Path(wiki).name)
    tags.append(source)
    ordered: list[str] = []
    for tag in tags:
        if tag and tag not in ordered:
            ordered.append(tag)
    tag_text = ", ".join(json.dumps(t, ensure_ascii=False) for t in ordered)
    return "\n".join([
        "---",
        "kind: reflection",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"task: {json.dumps(title, ensure_ascii=False)}",
        f"date: {date.today().isoformat()}",
        f"tags: [{tag_text}]",
        "---",
    ])


def _clean(raw: str) -> str:
    """剥掉可能的 ```markdown 代码块包裹。"""
    text = (raw or "").strip()
    match = _FENCE.match(text)
    return match.group(1).strip() if match else text


def _split_sections(body: str) -> tuple[str, dict[str, str], str]:
    """按 ``## 标题`` 切段，返回 (前言, {规范段名: 内容}, 其它段落合并文本)。"""
    marks = list(_HEAD.finditer(body))
    if not marks:
        return body.strip(), {}, ""
    preamble = body[: marks[0].start()].strip()
    sections: dict[str, str] = {}
    extra: list[str] = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
        key = mark.group(1).strip()
        chunk = body[mark.end(): end].strip()
        canonical = next((s for s in SECTIONS if s in key), None)
        if canonical:
            sections[canonical] = (sections.get(canonical, "") + "\n" + chunk).strip()
        elif chunk:
            extra.append(chunk)
    return preamble, sections, "\n".join(extra).strip()


def _default_lesson(links: list[str]) -> str:
    """关联为空时给出一条兜底教训。"""
    if links:
        names = "、".join(w.split("/")[-1] for w in links[:3])
        return f"- 优先复用这些原则：{names}。"
    return "- 先明确可验证的完成标准，再动手。"


def normalize(raw: str, task: dict[str, Any], final: str, links: list[str]) -> str:
    """把模型输出规整成前端/API 可直接读取的结构化反思；空输入返回空串。"""
    text = _clean(raw)
    if not text:
        return ""
    _, body = util.parse_frontmatter(text)
    body = body.strip() or text
    preamble, sections, extra = _split_sections(body)
    fill = "\n".join(x for x in (preamble, extra) if x).strip()

    if not sections.get("结论", "").strip():
        sections["结论"] = util.truncate(final, 240).strip() or fill or "本次任务未提供明确结论。"
    if not sections.get("证据", "").strip():
        sections["证据"] = fill or "- 无显式证据记录。"
    if not sections.get("教训", "").strip():
        sections["教训"] = _default_lesson(links)

    related = sections.get("关联", "").strip()
    if not util.wikilinks(related):
        related = "\n".join(f"- [[{w}]]" for w in links[:4]) or "- [[principles]]"
    sections["关联"] = related

    lines: list[str] = [_frontmatter(task, links, "llm"), ""]
    for name in SECTIONS:
        lines.append(f"## {name}")
        lines.append(sections.get(name, "").strip())
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def fallback(task: dict[str, Any], final: str, links: list[str]) -> str:
    """LLM 不可用时的纯规则模板，保证一定产出结构化文件。"""
    title = str(task.get("title") or "未命名任务")
    prompt = util.truncate(task.get("prompt", ""), 200)
    output = re.sub(r"\s+", " ", util.truncate(final, 400)).strip()
    results = task.get("results") or []
    steps = len(task.get("plan") or [])
    related = "\n".join(f"- [[{w}]]" for w in links[:4]) or "- [[principles]]"

    evidence = [f"- 任务：{title}"]
    if prompt:
        evidence.append(f"- 提示：{prompt}")
    if steps:
        evidence.append(f"- 计划步骤数：{steps}")
    if results:
        evidence.append(f"- 已完成步骤数：{len(results)}")
    if output:
        evidence.append(f"- 终态输出摘录：{output[:200]}")

    body = [
        _frontmatter(task, links, "rule-based"),
        "",
        "## 结论",
        output[:200] or "任务已结束，结论见终态输出。",
        "",
        "## 证据",
        "\n".join(evidence),
        "",
        "## 教训",
        "- 本次反思由规则模板生成（LLM 不可用）：先保证可验证的完成标准，再复盘可迁移的结论。",
        _default_lesson(links),
        "",
        "## 关联",
        related,
        "",
    ]
    return "\n".join(body).strip() + "\n"


async def generate(ctx: Any, task: dict[str, Any], final: str, links: list[str]) -> str:
    """调用 LLM 生成结构化反思；任何失败都退化为规则模板，绝不外抛。"""
    try:
        message = await ctx.llm.chat(build_messages(task, final, links))
        raw = message.get("content", "") if isinstance(message, dict) else str(message or "")
        normalized = normalize(raw, task, final, links)
        if normalized:
            return normalized
    except Exception:  # noqa: BLE001
        pass
    return fallback(task, final, links)
