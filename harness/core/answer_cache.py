"""答案缓存：同 prompt + 同 workspace + 同 git 指纹时直接复用上次结论。

只缓存已完成任务的最终答复；指纹含 HEAD 与 tracked dirty 状态，
workspace 不是 git 仓库时返回空指纹，调用方据此跳过缓存。
"""
from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from core import util

MAX_ENTRIES = 200
MAX_AGE_DAYS = 7


def normalize_prompt(text: str) -> str:
    """压空白但保留大小写，避免把不同问题误判成同一个。"""
    return " ".join(str(text or "").split()).strip()


def workspace_fingerprint(workspace: str) -> str:
    """返回 ``git:<HEAD>:<dirty-hash>``；非 git / 读取失败返回空串。"""
    path = str(workspace or "").strip()
    if not path:
        return ""
    try:
        head = subprocess.run(
            ["git", "-C", path, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=2,
        )
        if head.returncode != 0 or not head.stdout.strip():
            return ""
        dirty = subprocess.run(
            ["git", "-C", path, "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=2,
        )
        status = dirty.stdout if dirty.returncode == 0 else ""
        digest = hashlib.sha256(status.encode("utf-8")).hexdigest()[:12]
        return f"git:{head.stdout.strip()}:{digest}"
    except Exception:  # noqa: BLE001
        return ""


def make_key(prompt: str, workspace: str, mode: str, fingerprint: str) -> str:
    raw = "\x00".join([
        normalize_prompt(prompt),
        str(workspace or ""),
        str(mode or ""),
        str(fingerprint or ""),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cache_path(runtime_dir: str | Path) -> Path:
    return Path(runtime_dir) / "cache" / "answers.json"


def _load_all(runtime_dir: str | Path) -> dict[str, Any]:
    data = util.read_json(_cache_path(runtime_dir), {})
    return data if isinstance(data, dict) else {}


def load(runtime_dir: str | Path, key: str, max_age_days: int = MAX_AGE_DAYS) -> dict[str, Any] | None:
    """读取未过期缓存条目；不存在/过期/坏数据返回 None。"""
    entry = _load_all(runtime_dir).get(key)
    if not isinstance(entry, dict) or not str(entry.get("final") or "").strip():
        return None
    try:
        saved = datetime.fromisoformat(str(entry.get("saved_at") or ""))
        if datetime.now() - saved > timedelta(days=max_age_days):
            return None
    except Exception:  # noqa: BLE001
        return None
    return dict(entry)


def save(runtime_dir: str | Path, key: str, entry: dict[str, Any]) -> None:
    """写入/覆盖缓存，按 saved_at 裁剪到 MAX_ENTRIES。"""
    data = _load_all(runtime_dir)
    data[key] = dict(entry)
    rows = sorted(
        ((k, v) for k, v in data.items() if isinstance(v, dict)),
        key=lambda kv: str(kv[1].get("saved_at") or ""),
        reverse=True,
    )[:MAX_ENTRIES]
    path = _cache_path(runtime_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    util.atomic_write_json(path, dict(rows))
