"""从三个上游仓库迁移 skill / playbook / principle 到 Brigade workspace。

用法：
    ./venv/bin/python backend/migrate_assets.py /tmp/pstack-src /tmp/brainmaxxing-src /tmp/noodle-src

命名策略：
- pstack 的 skill 直接迁入 skills/<name>/
- brainmaxxing 的 6 个 skill 加前缀 brain-（避免与 pstack 的 reflect 等重名）
- noodle 的 skill 加前缀 noodle-（同理）
- 每个 skill 的 frontmatter 加 source 字段标明来源
- playbook 全部迁入 playbooks/
- principles 迁入 brain/principles/（16 条）
"""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
WS = BASE / "workspace"
SKILLS = WS / "skills"
PLAYBOOKS = WS / "playbooks"
BRAIN_PRINCIPLES = WS / "brain" / "principles"

FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


def add_source(text: str, source: str, name: str = "", description: str = "") -> str:
    """加 source 字段；若缺 name/description 则从正文推断。"""
    match = FRONTMATTER.match(text)
    if match:
        front = match.group(1)
        body = text[match.end():]
    else:
        front = ""
        body = text
    lines = [line for line in front.splitlines() if line.strip()]
    if name and not any(line.startswith("name:") for line in lines):
        lines.insert(0, f"name: {_yaml_safe(name)}")
    if description and not any(line.startswith("description:") for line in lines):
        lines.insert(0, f"description: {_yaml_safe(description)}")
    if not any(line.startswith("source:") for line in lines):
        lines.append(f"source: {source}")
    return f"---\n{chr(10).join(lines)}\n---\n{body}"


def _yaml_safe(value: str) -> str:
    """简单 YAML 字符串转义。"""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def infer_playbook(text: str, fallback: str) -> tuple[str, str]:
    """从 pstack 剧本正文推断 name 和 description。"""
    name = fallback
    title = re.search(r"^#{1,4}\s+(.+)$", text, re.MULTILINE)
    if title:
        name = title.group(1).strip().lower().replace(" ", "-")
    # 取标题后的第一段叙述（跳过标题、加粗声明、编号步骤、分隔线）
    desc = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("**") or line.startswith("---"):
            continue
        if re.match(r"^\d+[\.\)]\s", line) or line.startswith("- "):
            continue
        if len(line) > 30:
            desc = line[:140]
            break
    if not desc:
        desc = f"pstack 剧本：{name.replace('-', ' ')}"
    return name, desc


def migrate_skill(src: Path, dest: Path, source: str) -> bool:
    text = src.read_text(encoding="utf-8", errors="replace")
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "SKILL.md").write_text(add_source(text, source), encoding="utf-8")
    # 连同目录下的 references/ scripts/ 一起复制
    for child in src.parent.iterdir():
        if child.name == "SKILL.md":
            continue
        target = dest / child.name
        if child.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(child, target)
        else:
            shutil.copy2(child, target)
    return True


def main() -> None:
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(1)
    pstack, brainmaxxing, noodle = (Path(p) for p in sys.argv[1:4])

    counts = {"pstack": 0, "brainmaxxing": 0, "noodle": 0}

    # pstack skills
    for skill in sorted((pstack / "skills").glob("*/SKILL.md")):
        name = skill.parent.name
        migrate_skill(skill, SKILLS / name, "pstack")
        counts["pstack"] += 1

    # pstack playbooks（补 name/description，否则自动匹配失效）
    for pb in sorted((pstack / "skills" / "poteto-mode" / "playbooks").glob("*.md")):
        text = pb.read_text(encoding="utf-8", errors="replace")
        name, desc = infer_playbook(text, pb.stem)
        (PLAYBOOKS / pb.name).write_text(add_source(text, "pstack", name, desc), encoding="utf-8")

    # brainmaxxing skills（加前缀避免与 pstack 重名）
    for skill in sorted((brainmaxxing / ".agents" / "skills").glob("*/SKILL.md")):
        name = "brain-" + skill.parent.name
        migrate_skill(skill, SKILLS / name, "brainmaxxing")
        counts["brainmaxxing"] += 1

    # noodle skills（加前缀）
    for skill in sorted((noodle / ".agents" / "skills").glob("*/SKILL.md")):
        name = "noodle-" + skill.parent.name
        migrate_skill(skill, SKILLS / name, "noodle")
        counts["noodle"] += 1

    # brainmaxxing 16 条原则
    BRAIN_PRINCIPLES.mkdir(parents=True, exist_ok=True)
    principle_count = 0
    for principle in sorted((brainmaxxing / "brain" / "principles").glob("*.md")):
        shutil.copy2(principle, BRAIN_PRINCIPLES / principle.name)
        principle_count += 1

    # 更新 principles 索引
    index = BRAIN_PRINCIPLES.parent / "principles.md"
    links = "\n".join(
        f"- [[principles/{p.stem}|{p.stem}]]" for p in sorted(BRAIN_PRINCIPLES.glob("*.md"))
    )
    index.write_text(
        f"# 工程原则\n\n从 brainmaxxing 迁入的 16 条原则 starter content。\n\n{links}\n",
        encoding="utf-8",
    )

    print(f"迁移完成：pstack {counts['pstack']} skills / 22 playbooks, "
          f"brainmaxxing {counts['brainmaxxing']} skills / {principle_count} principles, "
          f"noodle {counts['noodle']} skills")


if __name__ == "__main__":
    main()
