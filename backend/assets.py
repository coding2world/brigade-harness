"""Skill / Playbook 解析器：YAML frontmatter + Markdown 正文。"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import yaml

from config import workspace_path

FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


@dataclass
class Asset:
    name: str
    description: str
    path: str
    body: str
    kind: str
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_asset(path: Path, kind: str) -> Asset | None:
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    meta: dict[str, Any] = {}
    body = text
    match = FRONTMATTER.match(text)
    if match:
        try:
            meta = yaml.safe_load(match.group(1)) or {}
        except Exception:  # noqa: BLE001
            meta = {}
        body = text[match.end():]
    fallback = path.parent.name if kind == "skill" else path.stem
    name = str(meta.get("name") or fallback)
    return Asset(
        name=name,
        description=str(meta.get("description", "")),
        path=str(path),
        body=body.strip(),
        kind=kind,
        meta=meta,
    )


def list_assets(kind: str) -> list[Asset]:
    if kind == "skill":
        root = workspace_path("skills")
        files = sorted(root.glob("*/SKILL.md"))
    else:
        root = workspace_path("playbooks")
        files = sorted(root.glob("*.md"))
    assets = []
    for file in files:
        asset = parse_asset(file, kind)
        if asset:
            asset.path = str(file)
            assets.append(asset)
    return assets


def get_asset(kind: str, name: str) -> Asset | None:
    for asset in list_assets(kind):
        if asset.name == name or Path(asset.path).stem == name:
            return asset
    return None


def delete_asset(kind: str, name: str) -> bool:
    for asset in list_assets(kind):
        if asset.name == name or Path(asset.path).stem == name:
            path = Path(asset.path)
            if kind == "skill":
                # 删除整个 skill 目录
                import shutil
                shutil.rmtree(path.parent)
            else:
                path.unlink()
            return True
    return False


def write_asset(kind: str, name: str, description: str, body: str) -> Asset:
    # 检测路径穿越企图：含 / \ 或 .. 直接拒绝
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError("名称不能包含路径分隔符或 ..")
    # 消毒名称
    safe = "".join(c for c in name if c.isalnum() or c in "-_ ").strip().replace(" ", "-")
    if not safe:
        raise ValueError("名称不能为空或仅含非法字符")
    if kind == "skill":
        root = workspace_path("skills") / safe
        root.mkdir(parents=True, exist_ok=True)
        path = root / "SKILL.md"
    else:
        root = workspace_path("playbooks")
        path = root / f"{safe}.md"
    if not path.resolve().is_relative_to(workspace_path("skills" if kind == "skill" else "playbooks").resolve()):
        raise ValueError("路径越界")
    front = yaml.safe_dump(
        {"name": name, "description": description}, allow_unicode=True, sort_keys=False
    )
    path.write_text(f"---\n{front}---\n\n{body.strip()}\n", encoding="utf-8")
    return parse_asset(path, kind)  # type: ignore[return-value]
