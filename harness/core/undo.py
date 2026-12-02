"""文件写入撤销：记录 write_file 前后内容，按记录恢复。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from core import util

MAX_FILE_BYTES = 2_000_000


def _dir(runtime_dir: str | Path, task_id: str) -> Path:
    return Path(runtime_dir) / "undo" / task_id


def save(runtime_dir: str | Path, task_id: str, record: dict[str, Any]) -> str:
    """保存一条撤销记录，返回 undo_id。"""
    if not util.safe_name(task_id):
        raise ValueError("非法任务 id")
    uid = str(record.get("id") or util.uid("u_"))
    record = dict(record)
    record["id"] = uid
    record.setdefault("created_at", util.now())
    folder = _dir(runtime_dir, task_id)
    folder.mkdir(parents=True, exist_ok=True)
    util.atomic_write_json(folder / f"{uid}.json", record)
    return uid


def load(runtime_dir: str | Path, task_id: str, undo_id: str) -> dict[str, Any] | None:
    if not util.safe_name(task_id) or not util.safe_name(undo_id):
        return None
    path = _dir(runtime_dir, task_id) / f"{undo_id}.json"
    data = util.read_json(path, None)
    return dict(data) if isinstance(data, dict) else None


def restore(
    runtime_dir: str | Path,
    task_id: str,
    undo_id: str,
    root: str | Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """把文件恢复到写入前；当前内容与记录不一致时默认拒绝。"""
    record = load(runtime_dir, task_id, undo_id)
    if not record:
        raise FileNotFoundError("撤销记录不存在")
    if record.get("undone_at"):
        raise ValueError("这次写入已经撤销过")
    rel = str(record.get("path") or "")
    base = Path(root).resolve()
    abs_path = str(record.get("abs_path") or "").strip()
    target = Path(abs_path).resolve() if abs_path else (base / rel).resolve()
    if not rel or not util.within(target, base):
        raise ValueError("撤销路径越界")
    before = record.get("before")
    after = record.get("after")
    current = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
    if current != after and not force:
        raise ValueError("文件在写入后已变化；确认要覆盖时使用 force=1")
    if before is None:
        if target.exists():
            target.unlink()
        action = "deleted"
    else:
        util.atomic_write_text(target, str(before))
        action = "restored"
    record["undone_at"] = util.now()
    record["undo_action"] = action
    util.atomic_write_json(_dir(runtime_dir, task_id) / f"{undo_id}.json", record)
    return {"ok": True, "path": rel, "action": action}
