"""通用工具：原子写、frontmatter、路径安全、ID、脱敏。"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SNAPSHOT_DIRNAME = ".snapshots"
SNAPSHOT_KEEP = 20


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


def atomic_write_json(
    path: str | Path, data: Any, *, snapshot: bool = False, keep: int = SNAPSHOT_KEEP
) -> None:
    """原子写 JSON。``snapshot=True`` 时先把当前合法副本滚动进 ``.snapshots/``。

    只给 ``.runtime`` 里的「真相源」文件（sessions / workspaces / schedules / auth）
    打开快照，配置、审批、任务文件不开：前者是全局单点，后者数量多且可重建。
    """
    target = Path(path)
    if snapshot:
        snapshot_write_ahead(target, keep=keep)
    atomic_write_text(
        target,
        json.dumps(data, ensure_ascii=False, indent=2, default=str),
    )
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def _snapshot_home(path: Path) -> Path:
    """快照目录：``<父目录>/.snapshots/<文件名>/``，与源文件同名分组便于排查。"""
    return path.parent / SNAPSHOT_DIRNAME / path.name


def snapshot_write_ahead(path: str | Path, keep: int = SNAPSHOT_KEEP) -> Path | None:
    """写前快照：当前文件仍是合法 JSON 时复制一份，滚动保留最近 ``keep`` 份。

    已经是坏文件的**不做**快照——否则坏内容会顶掉更早的好快照，恢复时无路可走。
    """
    target = Path(path)
    if not target.is_file():
        return None
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        json.loads(text)
    except Exception:  # noqa: BLE001  坏文件不进快照
        return None

    home = _snapshot_home(target)
    home.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    snap = home / f"{stamp}-{uuid.uuid4().hex[:6]}.json"
    atomic_write_text(snap, text)
    try:
        os.chmod(snap, 0o600)
    except OSError:
        pass

    if keep > 0:
        history = sorted(home.glob("*.json"))
        for stale in history[:-keep]:
            try:
                stale.unlink()
            except OSError:
                pass
    return snap


def latest_snapshot(path: str | Path) -> str | None:
    """返回最近一份能解析的快照文本；没有则 ``None``。"""
    home = _snapshot_home(Path(path))
    if not home.is_dir():
        return None
    for snap in sorted(home.glob("*.json"), reverse=True):
        try:
            text = snap.read_text(encoding="utf-8")
            json.loads(text)
            return text
        except (OSError, ValueError):
            continue
    return None


def _quarantine(path: Path) -> Path | None:
    """把损坏文件改名保留（``<name>.corrupt.<ts>``），而不是直接覆盖。"""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    bad = path.with_name(f"{path.name}.corrupt.{stamp}")
    suffix = 1
    while bad.exists():
        bad = path.with_name(f"{path.name}.corrupt.{stamp}-{suffix}")
        suffix += 1
    try:
        os.replace(path, bad)
        return bad
    except OSError:
        return None


def read_json_recover(path: str | Path, default: Any = None) -> Any:
    """读 JSON；解析失败时把坏文件隔离，并从最近快照恢复回源文件（FR-17）。

    与 :func:`read_json` 的区别：后者是「读不到就当没有」，用于配置等可重建数据；
    这个函数用于 ``sessions.json`` 这类真相源——坏了要留证据（``.corrupt.<ts>``）、
    要能从快照救回来，而不是静默变成空列表。
    """
    target = Path(path)
    if not target.exists():
        return default
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return default
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001  落到恢复分支
        pass

    bad = _quarantine(target)
    snapshot = latest_snapshot(target)
    if snapshot is None:
        print(
            f"[harness] {target.name} 损坏且无可用快照，已隔离为 "
            f"{bad.name if bad else '(隔离失败)'}",
            file=sys.stderr,
        )
        return default
    atomic_write_text(target, snapshot)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    print(
        f"[harness] {target.name} 损坏，已从最近快照恢复（坏文件保留为 "
        f"{bad.name if bad else '(隔离失败)'}）",
        file=sys.stderr,
    )
    try:
        return json.loads(snapshot)
    except Exception:  # noqa: BLE001  快照本身异常则当作没有
        return default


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
