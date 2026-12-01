"""通用工具：原子写、frontmatter、路径安全、ID、脱敏。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def uid(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def atomic_write_text(path: str | Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_", suffix=".swp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str | Path, data: Any) -> None:
    atomic_write_text(
        Path(path),
        json.dumps(data, ensure_ascii=False, indent=2, default=str),
    )


def read_json(path: str | Path, default: Any = None) -> Any:
    target = Path(path)
    if not target.exists():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


_FRONTMATTER = re.compile(r"^\ufeff?---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """解析 YAML frontmatter，返回 (metadata, body)。无 frontmatter 时原样返回。"""
    match = _FRONTMATTER.match(text or "")
    if not match:
        return {}, text or ""
    try:
        import yaml

        meta = yaml.safe_load(match.group(1)) or {}
        if not isinstance(meta, dict):
            meta = {}
    except Exception:  # noqa: BLE001
        meta = {}
    return meta, match.group(2)


def safe_name(name: str) -> bool:
    """文件名安全：拒绝空、路径分隔符、.. 、控制字符。"""
    if not name or not isinstance(name, str):
        return False
    if name.strip() in ("", ".", ".."):
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    if any(ord(ch) < 32 for ch in name):
        return False
    return True


def within(path: str | Path, root: str | Path) -> bool:
    """resolve 后判断 path 是否落在 root 内。"""
    try:
        p = Path(path).resolve()
        r = Path(root).resolve()
        return p == r or r in p.parents
    except Exception:  # noqa: BLE001
        return False


def truncate(text: Any, n: int = 2000) -> str:
    value = str(text)
    return value if len(value) <= n else value[:n] + "\n...(已截断)"


_WIKI = re.compile(r"\[\[([^\]]+)\]\]")


def wikilinks(text: str) -> list[str]:
    """提取 [[...]]，支持 [[path|alias]] 与 [[path#heading]]。"""
    out: list[str] = []
    for match in _WIKI.finditer(text or ""):
        raw = match.group(1).strip()
        target = raw.split("|", 1)[0].strip()
        target = target.split("#", 1)[0].strip()
        if target:
            out.append(target)
    return out


def scan_files(root: str | Path, patterns: Iterable[str]) -> list[Path]:
    base = Path(root)
    if not base.exists():
        return []
    found: set[Path] = set()
    for pattern in patterns:
        try:
            found.update(base.rglob(pattern))
        except Exception:  # noqa: BLE001
            continue
    return sorted(found)


def slug(text: str) -> str:
    value = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "-", (text or "").strip())
    return value.strip("-")[:48] or "untitled"


def as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default
