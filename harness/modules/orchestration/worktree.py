"""git worktree 隔离：项目扫描、创建、状态、合并与清理。

- 记录落盘在 ``ctx.runtime_dir/worktrees.json``：
  ``{task_id: {"path", "project", "branch", "created_at", "repo"}}``
  （``repo`` 为主仓库绝对路径，供 merge / cleanup 精确定位）。
- 工作副本落在 ``ctx.runtime_dir/worktrees/<task_id>/``。
- 所有 git 调用一律 ``asyncio.create_subprocess_exec`` 参数列表，绝不 ``shell=True``，
  超时 60s；失败只返回 ``error`` 字段，**不抛异常**。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
from pathlib import Path
from typing import Any

from core import util
from core.context import Context

GIT_TIMEOUT = 60  # 单条 git 命令超时（秒）


class WorktreeManager:
    """git worktree 领域对象，由 :class:`OrchestratorImpl` 持有并复用。"""

    def __init__(self, ctx: Context, records_path: Path, worktrees_dir: Path) -> None:
        self.ctx: Context = ctx
        self.records_path: Path = Path(records_path)
        self.worktrees_dir: Path = Path(worktrees_dir)

    # ------------------------------------------------------------------ 存储
    def _load(self) -> dict[str, Any]:
        """安全读取 worktree 记录表。"""
        data = util.read_json(self.records_path, {})
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, Any]) -> None:
        """原子写盘。"""
        util.atomic_write_json(self.records_path, data)

    # ------------------------------------------------------------------ git
    async def _git(self, repo: Path, *args: str) -> tuple[int, str, str]:
        """在 ``repo`` 上执行 ``git -C <repo> <args...>``，返回 ``(returncode, stdout, stderr)``。

        子进程以参数列表启动（无 shell），超时 60s；任何启动失败均转为错误元组。
        """
        cmd = ["git", "-C", str(repo), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # 独立进程组：超时时可整组 SIGKILL，避免 hook / 孙进程残留
                start_new_session=True,
            )
        except OSError as exc:  # git 不存在 / 无执行权限等
            return -1, "", f"无法启动 git: {exc}"
        try:
            out, err = await asyncio.wait_for(proc.communicate(), GIT_TIMEOUT)
        except asyncio.TimeoutError:
            # 只 kill 直接子进程不够：孙进程仍持有 stdout/stderr 管道，
            # 若再无界 await communicate() 会一直挂到孙进程退出，超时形同虚设。
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001  进程可能已退出
                    pass
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except Exception:  # noqa: BLE001  收尾失败不影响返回错误
                pass
            return -1, "", f"git 命令超时（{GIT_TIMEOUT}s）"
        return (
            proc.returncode if proc.returncode is not None else -1,
            out.decode("utf-8", errors="replace"),
            err.decode("utf-8", errors="replace"),
        )

    # ------------------------------------------------------------------ 探测
    @staticmethod
    def _is_git_repo(path: Path) -> bool:
        """目录内存在 ``.git``（文件或目录）即视为 git 仓库。"""
        try:
            return path.is_dir() and (path / ".git").exists()
        except OSError:
            return False

    @staticmethod
    def _read_head(repo: Path) -> str:
        """不启子进程、直接读 ``.git/HEAD`` 得到当前分支名（detached 时返回短 hash）。"""
        git_path = repo / ".git"
        head: Path | None = None
        try:
            if git_path.is_dir():
                head = git_path / "HEAD"
            elif git_path.is_file():
                # worktree / submodule 的 .git 是文本："gitdir: <abs>"
                line = git_path.read_text(encoding="utf-8").strip()
                if line.startswith("gitdir:"):
                    head = (Path(line.split(":", 1)[1].strip()) / "HEAD").resolve()
            if head is None or not head.exists():
                return ""
            text = head.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        prefix = "ref: refs/heads/"
        if text.startswith(prefix):
            return text[len(prefix):]
        return text[:8] if text else ""

    def _projects_root(self) -> Path:
        """``workspace/projects`` 目录（路径取自当前配置 ``paths.projects``）。"""
        rel = str((self.ctx.cfg.get("paths") or {}).get("projects") or "projects")
        return self.ctx.workspace / rel

    def _safe_worktree_path(self, task_id: str, raw: Any) -> Path | None:
        """校验并规范化 worktree 路径：必须严格等于 ``worktrees_dir/<task_id>``。

        ``worktrees.json`` 与 ``task.worktree_path`` 都可能被污染；这里用 resolve
        后精确比较，杜绝 ``..`` / 绝对路径伪造 / 符号链接指向外部目录，
        保证 cleanup 的删除范围绝不会越出 ``.runtime/worktrees/<task_id>``。
        """
        if not util.safe_name(task_id):
            return None
        text = str(raw or "")
        if not text:
            return None
        try:
            expected = (self.worktrees_dir / task_id).resolve()
            candidate = Path(text).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        return expected if candidate == expected else None

    def projects(self) -> list[dict[str, Any]]:
        """扫描可隔离的项目：``workspace/projects/*`` 为 git 仓库的子目录 + workspace 本身。

        返回 ``[{"name", "path", "branch"}]``。符号链接一律跳过，且解析后的路径
        必须仍落在 ``workspace/projects`` 内，防止软链把扫描骗出 workspace。
        """
        out: list[dict[str, Any]] = []
        root = self._projects_root()
        try:
            root_resolved = root.resolve()
        except (OSError, RuntimeError):
            root_resolved = root
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if child.is_symlink():
                    continue
                try:
                    resolved = child.resolve()
                except (OSError, RuntimeError):
                    continue
                if not util.within(resolved, root_resolved):
                    continue
                if self._is_git_repo(child):
                    out.append(
                        {
                            "name": child.name,
                            "path": str(resolved),
                            "branch": self._read_head(child),
                        }
                    )
        workspace = self.ctx.workspace
        if self._is_git_repo(workspace):
            out.append(
                {
                    "name": "workspace",
                    "path": str(workspace.resolve()),
                    "branch": self._read_head(workspace),
                }
            )
        return out

    def _resolve_project(self, project: str) -> Path | None:
        """把项目名（或绝对路径）解析为主仓库路径；找不到返回 ``None``。"""
        if not project:
            return None
        candidate = Path(project)
        if candidate.is_absolute() and self._is_git_repo(candidate):
            return candidate
        for item in self.projects():
            if item.get("name") == project:
                return Path(str(item["path"]))
        return None

    def _resolve_repo(self, record: dict[str, Any]) -> Path | None:
        """由记录定位主仓库：优先用 ``repo`` 字段，退回按项目名反查。"""
        repo = record.get("repo")
        if repo and Path(str(repo)).is_dir():
            return Path(str(repo))
        return self._resolve_project(str(record.get("project") or ""))

    # ------------------------------------------------------------------ 创建
    async def prepare(self, task: dict[str, Any]) -> dict[str, Any]:
        """为任务准备 worktree。

        无 ``worktree_project`` 时返回 ``{"worktree_path": None, "reused": False}``；
        已有可用 worktree 时复用（``reused: True``）；否则执行
        ``git worktree add -b harness/<task_id> <runtime>/worktrees/<task_id>``。
        任一步失败都返回带 ``error`` 的字典，不抛异常。
        """
        task = task or {}
        task_id = str(task.get("id") or "")
        project = task.get("worktree_project")
        if not project:
            return {"worktree_path": None, "reused": False}
        if not util.safe_name(task_id):
            return {"worktree_path": None, "error": f"非法 task_id: {task_id!r}"}

        records = self._load()
        record = records.get(task_id)
        # 复用路径必须严格落在 worktrees/<task_id>：task 与落盘记录都可能携带
        # 伪造 / 越界路径（如 /api/chat 透传的 worktree_path），不得直接信任。
        existing: Path | None = None
        for raw in (task.get("worktree_path"), (record or {}).get("path")):
            candidate = self._safe_worktree_path(task_id, raw)
            if candidate is not None and candidate.is_dir():
                existing = candidate
                break
        if existing is not None:
            if not isinstance(record, dict):
                records[task_id] = {
                    "path": str(existing),
                    "project": str(project),
                    "branch": f"harness/{task_id}",
                    "created_at": util.now(),
                }
                self._save(records)
            return {"worktree_path": str(existing), "reused": True}

        # 记录存在但目录已消失：丢弃脏记录后重建
        if isinstance(record, dict):
            records.pop(task_id, None)
            self._save(records)

        repo = self._resolve_project(str(project))
        if repo is None:
            return {"worktree_path": None, "error": f"未找到可用的 git 项目: {project}"}

        worktree_path = self.worktrees_dir / task_id
        branch = f"harness/{task_id}"
        try:
            worktree_path.parent.mkdir(parents=True, exist_ok=True)
            # 清理可能残留的目录 / 分支（失败无害，仅用于自愈）
            if worktree_path.exists():
                await self._git(repo, "worktree", "remove", "--force", str(worktree_path))
                shutil.rmtree(worktree_path, ignore_errors=True)
            await self._git(repo, "branch", "-D", branch)

            code, out, err = await self._git(
                repo, "worktree", "add", "-b", branch, str(worktree_path)
            )
        except OSError as exc:
            shutil.rmtree(worktree_path, ignore_errors=True)
            return {"worktree_path": None, "error": f"创建 worktree 目录失败: {exc}"}

        if code != 0:
            shutil.rmtree(worktree_path, ignore_errors=True)
            return {"worktree_path": None, "error": (err or out).strip() or "git worktree add 失败"}

        records[task_id] = {
            "path": str(worktree_path),
            "project": str(project),
            "branch": branch,
            "created_at": util.now(),
            "repo": str(repo),
        }
        self._save(records)
        return {"worktree_path": str(worktree_path), "reused": False}

    # ------------------------------------------------------------------ 状态
    async def status(self, task_id: str) -> dict[str, Any]:
        """查看 worktree 状态：``git status --short`` 结果 + 变更文件数 + 当前分支。"""
        record = self._load().get(task_id)
        if not isinstance(record, dict):
            return {"error": f"未找到 worktree 记录: {task_id}"}
        worktree_path = self._safe_worktree_path(task_id, record.get("path"))
        if worktree_path is None:
            return {"error": "worktree 路径非法或越界", "task_id": task_id}
        if not worktree_path.is_dir():
            return {"error": "worktree 目录不存在", "path": str(worktree_path), "task_id": task_id}

        code, out, err = await self._git(worktree_path, "status", "--short")
        if code != 0:
            return {"error": (err or out).strip() or "git status 失败", "task_id": task_id}

        files = [line.strip() for line in out.splitlines() if line.strip()]
        branch_code, branch_out, _ = await self._git(worktree_path, "branch", "--show-current")
        branch = branch_out.strip() if branch_code == 0 and branch_out.strip() else str(record.get("branch") or "")
        return {
            "task_id": task_id,
            "path": str(worktree_path),
            "branch": branch,
            "changed": len(files),
            "files": files,
            "clean": len(files) == 0,
        }

    # ------------------------------------------------------------------ 合并
    async def merge(self, task_id: str, message: str = "") -> dict[str, Any]:
        """在主仓库执行 ``git merge --no-ff harness/<task_id>``。

        冲突时不抛错：收集冲突文件、``merge --abort`` 后返回
        ``{"ok": False, "conflict": [...]}``。
        """
        record = self._load().get(task_id)
        if not isinstance(record, dict):
            return {"ok": False, "error": f"未找到 worktree 记录: {task_id}"}
        if self._safe_worktree_path(task_id, record.get("path")) is None:
            return {"ok": False, "error": "worktree 路径非法或越界，拒绝合并"}
        repo = self._resolve_repo(record)
        if repo is None:
            return {"ok": False, "error": "主仓库不可达，无法合并"}
        branch = str(record.get("branch") or f"harness/{task_id}")
        msg = message or f"Merge worktree {task_id} ({branch})"

        code, out, err = await self._git(repo, "merge", "--no-ff", "-m", msg, branch)
        if code == 0:
            return {"ok": True, "branch": branch, "output": out.strip()}

        _, conflict_out, _ = await self._git(repo, "diff", "--name-only", "--diff-filter=U")
        conflicts = [line.strip() for line in conflict_out.splitlines() if line.strip()]
        if conflicts:
            await self._git(repo, "merge", "--abort")
        return {
            "ok": False,
            "branch": branch,
            "conflict": conflicts,
            "error": (err or out).strip() or "git merge 失败",
        }

    # ------------------------------------------------------------------ 清理
    async def cleanup(self, task_id: str) -> bool:
        """移除 worktree：``git worktree remove --force`` + 删分支 + 删记录。

        无论 git 是否报错，最终都会删掉工作副本目录与记录，返回是否确实清理了记录。
        """
        records = self._load()
        record = records.get(task_id)
        if not isinstance(record, dict):
            return False
        # 只接受 .runtime/worktrees/<task_id> 这一精确路径；伪造 / 越界路径
        # 一律跳过 git 操作与 rmtree，仅清掉脏记录，绝不删除外部目录。
        worktree_path = self._safe_worktree_path(task_id, record.get("path"))
        branch = str(record.get("branch") or f"harness/{task_id}")
        repo = self._resolve_repo(record)

        if worktree_path is not None:
            if repo is not None:
                await self._git(repo, "worktree", "remove", "--force", str(worktree_path))
                await self._git(repo, "worktree", "prune")
                await self._git(repo, "branch", "-D", branch)
            shutil.rmtree(worktree_path, ignore_errors=True)

        records.pop(task_id, None)
        self._save(records)
        return True
