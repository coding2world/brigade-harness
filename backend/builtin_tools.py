"""内置工具：让 agent 开箱即可读写工作区文件、执行只读 shell 命令。

这些工具不依赖 MCP 配置，始终可用。工具名前缀 builtin__。
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from config import ROOT, WORKSPACE

MAX_OUTPUT = 8000

# 任务级工作目录（由 engine 在 stage 执行前设置），用于 worktree 隔离
import contextvars

_task_root: contextvars.ContextVar[Path | None] = contextvars.ContextVar("task_root", default=None)


def set_task_root(path: Path | None) -> None:
    _task_root.set(path)


def _base_root() -> Path:
    return _task_root.get() or ROOT


def _safe_path(raw: str) -> Path:
    """把路径限制在任务根目录内（默认是项目根）。"""
    base = _base_root()
    p = Path(raw)
    if not p.is_absolute():
        p = base / p
    resolved = p.resolve()
    if not resolved.is_relative_to(base.resolve()) and not resolved.is_relative_to(ROOT.resolve()):
        raise ValueError(f"路径越界：{raw}（只允许访问 {base} 内）")
    return resolved


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "builtin__list_files",
            "description": "列出目录内容。传相对路径（如 workspace/playbooks）或 '.' 表示项目根目录。",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "目录路径"}},
                "required": ["path"],
            },
            "_builtin": True,
        },
        {
            "name": "builtin__read_file",
            "description": "读取文本文件内容。路径相对于项目根目录。",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "文件路径"}},
                "required": ["path"],
            },
            "_builtin": True,
        },
        {
            "name": "builtin__write_file",
            "description": "写入文本文件。只允许写在 workspace/ 内。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {"type": "string", "description": "文件内容"},
                },
                "required": ["path", "content"],
            },
            "_builtin": True,
        },
        {
            "name": "builtin__search",
            "description": "在项目内按关键词搜索文件内容，返回匹配行。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "搜索关键词"},
                    "path": {"type": "string", "description": "起始路径，默认项目根目录"},
                },
                "required": ["pattern"],
            },
            "_builtin": True,
        },
        {
            "name": "builtin__run_command",
            "description": "在项目根目录执行只读 shell 命令（git status/log/diff、ls、cat 等）。禁止写操作和网络命令。",
            "inputSchema": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "命令"}},
                "required": ["command"],
            },
            "_builtin": True,
        },
    ]


async def call_builtin(name: str, args: dict[str, Any]) -> str:
    short = name.removeprefix("builtin__")

    if short == "list_files":
        path = _safe_path(args.get("path", "."))
        if path.is_file():
            path = path.parent
        entries = sorted(path.iterdir())
        lines = []
        for entry in entries:
            kind = "d" if entry.is_dir() else "f"
            lines.append(f"{kind}  {entry.name}")
        return "\n".join(lines)[:MAX_OUTPUT] or "(空目录)"

    if short == "read_file":
        path = _safe_path(args.get("path", ""))
        if not path.exists():
            return f"文件不存在: {path}"
        if not path.is_file():
            return f"不是文件: {path}"
        return path.read_text(encoding="utf-8", errors="replace")[:MAX_OUTPUT]

    if short == "write_file":
        path = _safe_path(args.get("path", ""))
        if not path.is_relative_to(WORKSPACE.resolve()):
            return "拒绝：write_file 只允许写入 workspace/ 目录"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(args.get("content", "")), encoding="utf-8")
        return f"已写入: {path.relative_to(ROOT)}"

    if short == "search":
        pattern = str(args.get("pattern", ""))
        start = _safe_path(args.get("path", "."))
        results = []
        for file in start.rglob("*"):
            if not file.is_file() or ".runtime" in file.parts or "venv" in file.parts:
                continue
            try:
                text = file.read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pattern.lower() in line.lower():
                    results.append(f"{file.relative_to(ROOT)}:{number}: {line.strip()[:200]}")
                    if len(results) > 80:
                        return "\n".join(results) + "\n(结果过多，已截断)"
        return "\n".join(results)[:MAX_OUTPUT] or "无匹配"

    if short == "run_command":
        # 白名单：只允许只读命令，且用 shell=False 参数化执行，杜绝注入
        import shlex

        raw = str(args.get("command", "")).strip()
        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            return f"命令解析失败: {exc}"
        if not parts:
            return "命令为空"

        ALLOWED = {
            "ls": {"-la", "-l", "-a", "-R", "-1", "-lh"},
            "pwd": set(),
            "cat": set(),
            "head": {"-n"},
            "tail": {"-n"},
            "wc": {"-l", "-w", "-c"},
            "grep": {"-n", "-r", "-i", "-E", "-v", "-l"},
            "find": set(),
            "git": set(),  # git 子命令另行校验
        }
        executable = parts[0]
        if executable not in ALLOWED:
            return f"拒绝：命令 '{executable}' 不在白名单。允许: {', '.join(sorted(ALLOWED))}"

        # git 只允许只读子命令
        if executable == "git":
            if len(parts) < 2 or parts[1] not in (
                "status", "log", "diff", "show", "branch", "remote", "ls-files", "describe", "blame"
            ):
                return "拒绝：git 只允许只读子命令 (status/log/diff/show/branch/remote/ls-files/describe/blame)"

        # 所有路径参数必须落在项目根内（git 子命令本身除外）
        # 拒绝 ~ 开头的路径（shell 会展开到主目录，绕过检查）
        git_subcommands = {"status", "log", "diff", "show", "branch", "remote", "ls-files", "describe", "blame"}
        for part in parts[1:]:
            if part.startswith("~") or part.startswith("$"):
                return f"拒绝：不允许 ~ 或 $ 开头的路径 '{part}'"
            if part.startswith("-") or part in git_subcommands:
                continue
            candidate = Path(part)
            if not candidate.is_absolute():
                candidate = ROOT / candidate
            if not candidate.resolve().is_relative_to(ROOT.resolve()):
                return f"拒绝：路径越界 '{part}'"

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(ROOT),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        try:
            proc = await asyncio.create_subprocess_exec(
                *parts,
                cwd=ROOT,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return "命令执行超时（30 秒），已终止"
        except FileNotFoundError:
            return f"命令不存在: {executable}"
        output = stdout.decode("utf-8", errors="replace") + stderr.decode("utf-8", errors="replace")
        return output[:MAX_OUTPUT] or "(无输出)"

    return f"未知内置工具: {name}"
