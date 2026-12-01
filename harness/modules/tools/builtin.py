"""内置工具：文件读写、内容搜索、只读 shell 命令与 git 状态。

安全边界（任务书 C 的硬性要求）：
- 所有路径参数 resolve 后必须落在 ``execute(call, root=...)`` 传入的 root 内，
  越界一律抛 :class:`ToolError`，由 ToolRegistry.execute 转成 ``is_error=True``。
- ``run_command`` 使用首命令白名单 + ``shlex.split`` + ``shell=False``，
  拒绝含 shell 元字符的原始命令串，裁剪子进程 env，60 秒超时强杀，输出截断 8000。
"""
from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shlex
import signal
from pathlib import Path
from typing import Any

from core import util

MAX_OUTPUT = 8_000          # run_command / list_files 输出截断上限（字符）
MAX_READ_BYTES = 200_000    # read_file 默认上限 200KB
MAX_SEARCH_HITS = 100       # search_files 命中上限
COMMAND_TIMEOUT = 60        # 子进程超时（秒）
MAX_LIST_ENTRIES = 400      # list_files 最大条目数
MAX_SEARCH_FILES = 2_000    # search_files 最大扫描文件数

# 首命令白名单（任务书 C §1 给定，不可扩增）
ALLOWED_COMMANDS = frozenset(
    {
        "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "git",
        "python", "python3", "pytest", "node", "npm", "pnpm", "yarn",
        "go", "cargo", "make", "echo", "pwd", "tree", "sed", "awk",
        "sort", "uniq", "diff",
    }
)

# 原始命令串中禁止出现的字符；这些字符在 shell 下具备拼接/注入语义。
# 换行/回车/NUL 可把单个参数悄悄拆成多条语句，必须一并拒绝。
FORBIDDEN_CHARS = frozenset({";", "|", "&", ">", "<", "$", "`", "~", "\n", "\r", "\x00"})

# 各命令禁止的「内联代码执行 / 逃逸」类参数（argv 级精确匹配）。
# 只校验首命令远不足以阻止 `python3 -c '...'`、`node -e '...'`、`git -c alias.x='!id'`
# 这类一句式任意代码执行，故按命令逐项封堵。
FORBIDDEN_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c", "-m", "-", "--command"}),
    "python3": frozenset({"-c", "-m", "-", "--command"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "npm": frozenset({"exec", "x", "run", "run-script", "explore"}),
    "pnpm": frozenset({"exec", "dlx", "run"}),
    "yarn": frozenset({"exec", "dlx", "run"}),
    "go": frozenset({"run", "generate"}),
    "cargo": frozenset({"run", "script", "install"}),
    "make": frozenset({"-f", "--file", "--makefile", "--eval", "-E"}),
    "find": frozenset({
        "-exec", "-execdir", "-ok", "-okdir", "-delete",
        "-fprint", "-fprint0", "-fprintf", "-fls",
    }),
    "git": frozenset({
        "-c", "--exec-path", "--upload-pack", "--receive-pack",
        "--config", "--git-dir", "--work-tree", "--namespace",
    }),
    "rg": frozenset({"--pre", "--hostname-bin", "--search-zip"}),
    "sed": frozenset({"-i", "--in-place", "-f", "--file", "-e", "--expression"}),
    "tail": frozenset({"--pid"}),
}

# git 只放行只读子命令；`git config`、`git checkout` 等可改仓库状态或写配置的入口不在其内。
GIT_READONLY = frozenset({
    "status", "log", "diff", "show", "branch", "rev-parse",
    "ls-files", "blame", "describe", "tag", "remote", "whatchanged",
})

# ---------------------------------------------------------------- 解释器执行闸门
# `python3 x.py` / `pytest` / `node x.js` / `go run` 这类「以脚本为参数」的执行，
# 语义上等价于「在本机跑任意代码」。白名单拦住内联形式（-c/-e）之后仍然留着这条路，
# 所以单独设一个总开关，默认关闭（FR-09 / 安全底线第 5 条）。
INTERPRETER_COMMANDS = frozenset({
    "python", "python3", "pytest", "node", "npm", "pnpm", "yarn",
    "go", "cargo", "make", "deno", "bun", "ruby", "perl", "php",
    "sh", "bash", "zsh",
})

# 闸门关闭时仍然放行的「探测式」调用：只读版本/帮助信息，不执行任何脚本。
PROBE_ARGS = frozenset({"--version", "-V", "-v", "--help", "-h", "help", "version"})

INTERPRETER_CLOSED_HINT = (
    "拒绝：解释器执行已关闭（execution.allow_interpreters = false）。"
    "`python3 x.py` / `pytest` / `node x.js` / `go run` 这类「以脚本为参数」的执行，"
    "等价于在本机运行任意代码。"
    "开启方式：设置 → 执行与安全 → 允许解释器执行（或启动前设 HARNESS_ALLOW_INTERPRETERS=1），"
    "开启后每次调用仍需人工审批。"
    "只读命令（ls / cat / grep / find / git status 等）不受影响。"
)


def interpreter_enabled(options: dict[str, Any] | None) -> bool:
    """解释器执行是否放行；与设置页、启动横幅共用 ``core.config`` 的同一判断。"""
    from core import config

    return config.allow_interpreters(options)


def _is_probe(parts: list[str]) -> bool:
    """只有全部参数都是 --version / --help 这类探测参数时才放行（不执行脚本）。

    裸解释器（``python3`` 无参数）等于交互式 REPL，同样不放行。
    """
    args = parts[1:]
    return bool(args) and all(tok in PROBE_ARGS for tok in args)


# awk 程序体里出现下列标识即视为命令执行 / 环境读取，直接拒绝。
AWK_DANGER = ("system", "getline", "ENVIRON", "fflush", "|")

# 遍历目录时跳过的目录名（避免扫描依赖与运行时垃圾）
SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".runtime", "venv", ".venv",
     ".mypy_cache", ".pytest_cache", ".idea", ".vscode"}
)

SENSITIVE_NAMES = frozenset({"builtin__write_file", "builtin__run_command"})
WRITABLE_NAMES = frozenset({"builtin__write_file", "builtin__run_command"})


class ToolError(Exception):
    """工具执行期的可预期错误：会被 execute 转成 is_error=True。"""


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """构造标准的 JSON Schema object。"""
    return {"type": "object", "properties": properties, "required": required}


BUILTIN_DEFS: list[dict[str, Any]] = [
    {
        "name": "builtin__list_files",
        "description": "列出目录内容（默认当前工作根目录）。返回 'd 目录' / 'f 文件' 行，可用 depth 控制递归层数。",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "目录相对路径，默认 '.'"},
                "depth": {"type": "integer", "description": "递归层数 1-5，默认 1", "minimum": 1, "maximum": 5},
            },
            [],
        ),
        "origin": "builtin",
    },
    {
        "name": "builtin__read_file",
        "description": "读取文本文件内容。路径必须在工作根目录内，默认最多读 200KB。",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "文件相对路径"},
                "max_bytes": {"type": "integer", "description": "读取字节上限，默认 200000"},
            },
            ["path"],
        ),
        "origin": "builtin",
    },
    {
        "name": "builtin__write_file",
        "description": "原子写入文本文件（敏感工具）。路径必须在工作根目录内，父目录会自动创建。",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "文件相对路径"},
                "content": {"type": "string", "description": "要写入的文本内容"},
            },
            ["path", "content"],
        ),
        "origin": "builtin",
    },
    {
        "name": "builtin__search_files",
        "description": "按正则表达式搜索文件内容，返回 'path:line: text'，最多 100 条。",
        "inputSchema": _schema(
            {
                "pattern": {"type": "string", "description": "正则表达式（忽略大小写）"},
                "path": {"type": "string", "description": "起始目录，默认 '.'"},
                "glob": {"type": "string", "description": "文件名过滤，如 '*.py'"},
            },
            ["pattern"],
        ),
        "origin": "builtin",
    },
    {
        "name": "builtin__run_command",
        "description": "执行只读 shell 命令（敏感工具）。仅白名单首命令，禁止 ; | & > < $ ` ~，cwd 必须在工作根目录内。",
        "inputSchema": _schema(
            {
                "command": {"type": "string", "description": "命令串，如 'ls -la' 或 'git status --short'"},
                "cwd": {"type": "string", "description": "工作目录相对路径，默认根目录"},
            },
            ["command"],
        ),
        "origin": "builtin",
    },
    {
        "name": "builtin__git_status",
        "description": "查看指定目录的 git 状态（只读，等价于 git status --short）。",
        "inputSchema": _schema(
            {"path": {"type": "string", "description": "仓库目录相对路径，默认 '.'"}},
            [],
        ),
        "origin": "builtin",
    },
]


def readonly_defs() -> list[dict[str, Any]]:
    """返回只读工具定义（不含 write_file / run_command）。"""
    return [dict(item) for item in BUILTIN_DEFS if item["name"] not in WRITABLE_NAMES]


def all_defs() -> list[dict[str, Any]]:
    """返回全部内置工具定义的浅拷贝。"""
    return [dict(item) for item in BUILTIN_DEFS]


def _safe_path(raw: Any, root: Path) -> Path:
    """把路径限制在 root 内：绝对路径与 ../ 逃逸都会被拒绝。"""
    base = root.resolve()
    text = str(raw if raw is not None else "").strip()
    if not text:
        text = "."
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"拒绝：路径无法解析 {text!r}: {exc}") from exc
    if not util.within(resolved, base):
        raise ToolError(f"拒绝：路径越界 {text!r}（只允许访问 {base} 内）")
    return resolved


def _positive_int(raw: Any, default: int, cap: int) -> int:
    """读取正整数参数，非法值回退默认值并做上限钳制。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, cap)


def _rel(path: Path, base: Path) -> str:
    """输出相对 root 的路径，越界时退化为绝对路径字符串。"""
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _list_files(path: Path, depth: int, base: Path) -> str:
    """列目录，depth=1 只列一层；跳过依赖目录与符号链接目录的递归。"""
    if not path.exists():
        raise ToolError(f"目录不存在: {path}")
    target = path.parent if path.is_file() else path
    if not target.is_dir():
        raise ToolError(f"不是目录: {target}")
    lines: list[str] = []

    def walk(directory: Path, level: int) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            lines.append(f"!  无法读取 {_rel(directory, base)}: {exc}")
            return
        for entry in entries:
            if entry.name in SKIP_DIRS:
                continue
            kind = "d" if entry.is_dir() else "f"
            lines.append(f"{kind}  {_rel(entry, base)}")
            if len(lines) >= MAX_LIST_ENTRIES:
                return
            if entry.is_dir() and level < depth and not entry.is_symlink():
                walk(entry, level + 1)
            if len(lines) >= MAX_LIST_ENTRIES:
                return

    walk(target, 1)
    text = "\n".join(lines) or "(空目录)"
    if len(lines) >= MAX_LIST_ENTRIES:
        text += "\n(条目过多，已截断)"
    return util.truncate(text, MAX_OUTPUT)


def _read_file(path: Path, max_bytes: int) -> str:
    """读取文本，按字节上限截断；二进制文件会做替换解码。"""
    if not path.exists():
        raise ToolError(f"文件不存在: {path}")
    if not path.is_file():
        raise ToolError(f"不是文件: {path}")
    try:
        data = path.read_bytes()[:max_bytes]
    except OSError as exc:
        raise ToolError(f"读取失败: {exc}") from exc
    text = data.decode("utf-8", errors="replace")
    if len(data) >= max_bytes:
        try:
            if path.stat().st_size > max_bytes:
                text += "\n...(已达 max_bytes 上限，内容被截断)"
        except OSError:
            pass
    return text or "(空文件)"


def _write_file(path: Path, content: str) -> str:
    """原子写入（core.util.atomic_write_text 会创建父目录）。"""
    if path.exists() and path.is_dir():
        raise ToolError(f"拒绝：目标是一个目录: {path}")
    try:
        util.atomic_write_text(path, content)
    except OSError as exc:
        raise ToolError(f"写入失败: {exc}") from exc
    return f"已写入: {path}"


def _search_files(start: Path, pattern: str, glob_pattern: str, base: Path) -> str:
    """正则搜索文件内容，用 os.walk 剪枝避免扫描依赖目录。"""
    if not pattern:
        raise ToolError("pattern 不能为空")
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ToolError(f"非法正则表达式: {exc}") from exc
    if not start.exists():
        raise ToolError(f"路径不存在: {start}")

    files: list[Path] = [start] if start.is_file() else []
    if start.is_dir():
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for filename in filenames:
                if glob_pattern and not fnmatch.fnmatch(filename, glob_pattern):
                    continue
                files.append(Path(dirpath) / filename)
                if len(files) >= MAX_SEARCH_FILES:
                    break
            if len(files) >= MAX_SEARCH_FILES:
                break

    hits: list[str] = []
    for file in files:
        # 遍历中可能遇到指向 root 之外的符号链接；resolve 后仍须 within(root) 才读取
        try:
            if not util.within(file.resolve(), base):
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        try:
            raw = file.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw:  # 跳过二进制文件
            continue
        for number, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            if regex.search(line):
                hits.append(f"{_rel(file, base)}:{number}: {line.strip()[:200]}")
                if len(hits) >= MAX_SEARCH_HITS:
                    break
        if len(hits) >= MAX_SEARCH_HITS:
            break

    if not hits:
        return "无匹配"
    text = "\n".join(hits)
    if len(hits) >= MAX_SEARCH_HITS:
        text += f"\n(命中已达 {MAX_SEARCH_HITS} 条上限，结果被截断)"
    return text


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """超时后强杀整个进程组，避免子进程残留。"""
    try:
        if proc.pid:
            os.killpg(proc.pid, signal.SIGKILL)
            return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


async def _read_capped(stream: Any, cap: int) -> bytes:
    """读到 EOF，但内存里只保留前 ``cap`` 字节；超出部分读掉即丢。

    直接 ``communicate()`` 会把子进程全部输出读进内存，一条
    ``python3 -c 'while 1: print(1)'`` 就能在 60s 内耗尽内存。这里改成有界读。
    """
    head = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        if len(head) < cap:
            head.extend(chunk[: cap - len(head)])
    return bytes(head)


async def _exec(argv: list[str], cwd: Path, base: Path) -> str:
    """以 shell=False 执行参数化命令；env 裁剪为 PATH/HOME/LANG/TERM。"""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(base),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "dumb"),
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        raise ToolError(f"命令启动失败: {exc}") from exc

    cap = MAX_OUTPUT * 4  # UTF-8 多字节余量
    try:
        stdout, stderr, _code = await asyncio.wait_for(
            asyncio.gather(
                _read_capped(proc.stdout, cap),
                _read_capped(proc.stderr, cap),
                proc.wait(),
            ),
            timeout=COMMAND_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        _kill_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:  # noqa: BLE001
            pass
        raise ToolError(f"命令执行超时（{COMMAND_TIMEOUT} 秒），已强制终止") from exc

    output = stdout.decode("utf-8", errors="replace")
    output += stderr.decode("utf-8", errors="replace")
    if proc.returncode:
        output += f"\n[退出码 {proc.returncode}]"
    return util.truncate(output.strip() or "(无输出)", MAX_OUTPUT)


async def _run_command(args: dict[str, Any], root: Path, options: dict[str, Any] | None = None) -> str:
    """白名单命令执行：字符串层面拒绝元字符，再 shlex.split 成 argv。"""
    raw = str(args.get("command") or "").strip()
    if not raw:
        raise ToolError("命令为空")
    bad = sorted(char for char in FORBIDDEN_CHARS if char in raw)
    if bad:
        raise ToolError(f"拒绝：命令含禁止字符 {''.join(bad)}（禁止 ; | & > < $ ` ~）")
    try:
        parts = shlex.split(raw)
    except ValueError as exc:
        raise ToolError(f"命令解析失败: {exc}") from exc
    if not parts:
        raise ToolError("命令为空")

    executable = parts[0]
    if executable not in ALLOWED_COMMANDS:
        allowed = ", ".join(sorted(ALLOWED_COMMANDS))
        raise ToolError(f"拒绝：命令 '{executable}' 不在白名单。允许: {allowed}")

    # argv 级：拦截内联代码执行与逃逸参数（--flag=value 取等号左侧匹配）。
    # 只校验首命令拦不住 `python3 -c '...'` / `node -e '...'` / `git -c alias.x='!id'`。
    banned = FORBIDDEN_FLAGS.get(executable, frozenset())
    for token in parts[1:]:
        if token in banned or token.split("=", 1)[0] in banned:
            raise ToolError(f"拒绝：'{executable}' 不允许参数 {token.split('=', 1)[0]}")

    # 解释器执行总开关：默认关闭时，拒绝一切「以脚本为参数」的形式（FR-09）。
    # 放在内联参数检查之后 —— `python3 -c` 已经有更精确的拒绝理由。
    if executable in INTERPRETER_COMMANDS and not _is_probe(parts):
        if not interpreter_enabled(options):
            raise ToolError(INTERPRETER_CLOSED_HINT)

    # git 只放行只读子命令（git config / checkout 等可改配置或工作区，一律拒绝）
    if executable == "git":
        sub = next((tok for tok in parts[1:] if not tok.startswith("-")), "")
        if sub not in GIT_READONLY:
            raise ToolError(
                f"拒绝：git 子命令 '{sub or '(空)'}' 不在只读白名单。"
                f"允许: {', '.join(sorted(GIT_READONLY))}"
            )

    # awk 程序体禁止命令执行 / 环境读取（system()/getline/ENVIRON 等）
    if executable in ("awk", "gawk", "mawk"):
        program = next((tok for tok in parts[1:] if not tok.startswith("-")), "")
        hit = next((word for word in AWK_DANGER if word in program), "")
        if hit:
            raise ToolError(f"拒绝：awk 程序含命令执行/环境访问关键字 '{hit}'")

    base = root.resolve()
    cwd = _safe_path(args.get("cwd") or ".", root)
    if not cwd.is_dir():
        raise ToolError(f"cwd 不是目录: {cwd}")

    # 命令参数中的路径同样不得逃逸出 root（含绝对路径与 ../）
    def _ensure_within_path(value: str, source: str) -> None:
        """单个路径参数必须 within(root)；只对含路径特征的参数生效。"""
        if not (value.startswith("/") or value.startswith("..") or "/" in value or "\\" in value):
            return
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ToolError(f"拒绝：命令参数路径无法解析 '{source}'") from exc
        if not util.within(resolved, base):
            raise ToolError(f"拒绝：命令参数路径越界 '{source}'（只允许访问 {base} 内）")

    for token in parts[1:]:
        if token.startswith("-"):
            # 选项里可能夹带路径（如 grep --file=/etc/passwd），取 = 右侧校验；
            # 纯开关（-la 等）直接跳过。
            if "=" in token:
                _ensure_within_path(token.split("=", 1)[1], token)
            continue
        _ensure_within_path(token, token)

    return await _exec(parts, cwd, base)


async def _git_status(args: dict[str, Any], root: Path) -> str:
    """在 within(root) 的目录里执行只读 git status。"""
    path = _safe_path(args.get("path") or ".", root)
    if not path.is_dir():
        raise ToolError(f"不是目录: {path}")
    return await _exec(["git", "status", "--short"], path, root.resolve())


async def run_builtin(
    name: str,
    args: dict[str, Any],
    root: Path,
    options: dict[str, Any] | None = None,
) -> str:
    """分发内置工具；未知名字抛 ToolError（转为 is_error=True）。

    ``options`` 是 ``config["execution"]`` 段，供解释器闸门等策略判断使用；
    不传时按默认（最严格）处理，便于测试与旧调用点保持不变。
    """
    short = name.removeprefix("builtin__")
    if short == "list_files":
        path = _safe_path(args.get("path") or ".", root)
        depth = _positive_int(args.get("depth"), 1, 5)
        return _list_files(path, depth, root.resolve())
    if short == "read_file":
        path = _safe_path(args.get("path"), root)
        limit = _positive_int(args.get("max_bytes"), MAX_READ_BYTES, 2_000_000)
        return _read_file(path, limit)
    if short == "write_file":
        path = _safe_path(args.get("path"), root)
        return _write_file(path, str(args.get("content") or ""))
    if short == "search_files":
        start = _safe_path(args.get("path") or ".", root)
        return _search_files(start, str(args.get("pattern") or ""), str(args.get("glob") or ""), root.resolve())
    if short == "run_command":
        return await _run_command(args, root, options)
    if short == "git_status":
        return await _git_status(args, root)
    raise ToolError(f"未知内置工具: {name}")
