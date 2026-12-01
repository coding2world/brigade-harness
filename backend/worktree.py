"""Git worktree 隔离：为每个任务创建独立工作副本。

对标 noodle 的 worktree 生命周期：create → execute → merge → cleanup。
这里用 Python 实现同样的隔离语义，避免多任务互相污染。
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from config import ROOT, workspace_path

WORKTREES = ROOT / ".worktrees"
STATE = ROOT / ".runtime" / "worktrees.json"


def _load() -> dict[str, Any]:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save(data: dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


async def _git(repo: Path, *args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=repo,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin", "HOME": str(ROOT), "GIT_TERMINAL_PROMPT": "0"},
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    return proc.returncode or 0, (out + err).decode("utf-8", errors="replace").strip()


def list_projects() -> list[dict[str, Any]]:
    """列出 workspace/projects/ 下的 git 仓库。"""
    root = workspace_path("projects")
    projects = []
    for path in sorted(root.iterdir()):
        if path.is_dir() and (path / ".git").exists():
            projects.append({"name": path.name, "path": str(path)})
    return projects


async def create(task_id: str, project_name: str) -> dict[str, Any]:
    """为任务创建独立 worktree。"""
    repo = workspace_path("projects") / project_name
    if not (repo / ".git").exists():
        raise ValueError(f"不是 git 仓库: {project_name}")
    safe_id = re.sub(r"[^a-zA-Z0-9-]", "", task_id)[:16]
    target = WORKTREES / f"{project_name}-{safe_id}"
    WORKTREES.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return {"path": str(target), "reused": True, "task": task_id}

    code, out = await _git(repo, "worktree", "add", "-b", f"brigade/{safe_id}", str(target), "HEAD")
    if code != 0:
        raise RuntimeError(f"worktree 创建失败: {out}")
    data = _load()
    data[task_id] = {"project": project_name, "path": str(target), "branch": f"brigade/{safe_id}"}
    _save(data)
    return {"path": str(target), "reused": False, "task": task_id}


async def status(task_id: str) -> dict[str, Any]:
    data = _load()
    entry = data.get(task_id)
    if not entry:
        return {"exists": False}
    path = Path(entry["path"])
    if not path.exists():
        return {"exists": False}
    repo = workspace_path("projects") / entry["project"]
    code, out = await _git(path, "status", "--short")
    return {"exists": True, "path": str(path), "branch": entry["branch"], "changes": out, "repo": str(repo)}


async def merge(task_id: str, message: str = "") -> dict[str, Any]:
    """把任务 worktree 的改动提交并合并回主仓库。"""
    data = _load()
    entry = data.get(task_id)
    if not entry:
        raise ValueError(f"任务 {task_id} 没有 worktree")
    path = Path(entry["path"])
    repo = workspace_path("projects") / entry["project"]
    if not path.exists():
        raise ValueError("worktree 目录不存在")

    code, out = await _git(path, "status", "--short")
    if not out:
        return {"merged": False, "reason": "no changes"}
    await _git(path, "add", "-A")
    code, out = await _git(path, "commit", "-m", message or f"brigade: task {task_id}")
    if code != 0:
        return {"merged": False, "reason": out}
    code, out = await _git(repo, "merge", "--no-ff", "-m", f"brigade: merge {task_id}", f"brigade/{entry['branch'].split('/')[-1]}")
    if code != 0:
        return {"merged": False, "reason": f"merge conflict: {out}"}
    return {"merged": True, "branch": entry["branch"]}


async def cleanup(task_id: str) -> bool:
    """删除 worktree 和分支。"""
    data = _load()
    entry = data.get(task_id)
    if not entry:
        return False
    repo = workspace_path("projects") / entry["project"]
    path = Path(entry["path"])
    if path.exists():
        await _git(repo, "worktree", "remove", "--force", str(path))
    await _git(repo, "branch", "-D", entry["branch"])
    del data[task_id]
    _save(data)
    return True
