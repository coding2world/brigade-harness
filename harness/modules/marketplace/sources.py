"""市场源解析层：清单读取、git 源 clone 与内置示例市场内容生成。

只依赖 ``core`` 与标准库；所有磁盘 / 子进程异常一律转成 ``None`` / 空结构 / ``(False, error)``，
不向调用方抛出，保证 add_marketplace / catalog 永不因单个坏源崩溃。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from core import util

# git URL 识别前缀（本地目录不以这些开头）
GIT_PREFIXES: tuple[str, ...] = (
    "https://", "http://", "git@", "ssh://", "git://", "file://",
)
CLONE_TIMEOUT: int = 120
MARKETPLACE_MANIFESTS: tuple[str, ...] = (
    ".claude-plugin/marketplace.json",
    "marketplace.json",
)
PLUGIN_MANIFESTS: tuple[str, ...] = (
    ".claude-plugin/plugin.json",
    "plugin.json",
    ".dsh/plugin.json",
    "dsh-plugin.json",
)
EXAMPLE_MARKET_DIR: str = "_example-market"


def is_git_source(source: str) -> bool:
    """判断 source 是否为 git URL（``https://`` / ``git@`` / ``github.com/`` / ``.git``）。"""
    value = (source or "").strip()
    if not value:
        return False
    lower = value.lower()
    return (
        lower.startswith(GIT_PREFIXES)
        or value.startswith("github.com/")
        or lower.endswith(".git")
    )


def marketplace_id(source: str) -> str:
    """由 source 生成稳定短 id，保证重复添加同一源时幂等、remove 时可定位 clone 目录。"""
    digest = hashlib.sha1((source or "").strip().encode("utf-8")).hexdigest()[:10]
    return f"mp_{digest}"


def read_manifest(root: str | Path) -> dict[str, Any] | None:
    """读市场清单：优先 ``.claude-plugin/marketplace.json``，其次 ``marketplace.json``。"""
    base = Path(root)
    if not base.is_dir():
        return None
    for rel in MARKETPLACE_MANIFESTS:
        path = base / rel
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None
    return None


def _author(entry: dict[str, Any]) -> str:
    """author 可能是字符串或 Claude 官方的 ``{"name": "..."}`` 对象。"""
    raw = entry.get("author") or ""
    if isinstance(raw, dict):
        return str(raw.get("name") or "")
    return str(raw)


def _source_value(entry: dict[str, Any]) -> str:
    """从清单条目里取出插件源：兼容 source / path / url / repo，及 source 为 dict 的情况。"""
    candidate: Any = entry.get("source")
    if isinstance(candidate, dict):
        for key in ("path", "url", "repo", "source"):
            if candidate.get(key):
                candidate = candidate[key]
                break
        else:
            candidate = ""
    value = str(candidate or "").strip()
    if not value:
        for key in ("path", "url", "repo", "source"):
            alt = entry.get(key)
            if isinstance(alt, str) and alt.strip():
                value = alt.strip()
                break
    return value


def _name_from_source(source: str) -> str:
    """清单条目缺 name 时，从相对路径末段兜底取名；git URL 无法推断则返回空。"""
    if not source or is_git_source(source):
        return ""
    return Path(source.rstrip("/")).name


def _resolve_entry_root(base: Path, source: str) -> Path | None:
    """把清单里的 source 解析成插件源目录绝对路径；git URL 留给安装阶段 clone。"""
    if not source or is_git_source(source):
        return None
    path = Path(source).expanduser()
    if not path.is_absolute():
        path = base / path
    try:
        return path.resolve()
    except Exception:  # noqa: BLE001
        return None


def normalize_plugins(manifest: dict[str, Any], root: str | Path) -> list[dict[str, str]]:
    """把两种清单结构统一成内部条目列表。

    兼容 ``{"plugins":[{"name","source","description"}]}`` 与 Claude 官方 marketplace.json
    的 ``plugins[]``。返回字段：``name/description/version/author/source/root``，其中 ``root``
    为解析后的绝对目录（git URL 时为空串，由 install 阶段 clone 后再定位）。
    """
    raw = manifest.get("plugins") if isinstance(manifest, dict) else None
    if not isinstance(raw, list):
        return []
    base = Path(root)
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        source = _source_value(entry)
        name = str(entry.get("name") or "").strip() or _name_from_source(source)
        if not name or not util.safe_name(name):
            continue
        resolved = _resolve_entry_root(base, source)
        out.append(
            {
                "name": name,
                "description": str(entry.get("description") or ""),
                "version": str(entry.get("version") or ""),
                "author": _author(entry),
                "source": source,
                "root": str(resolved) if resolved else "",
            }
        )
    return out


def has_plugin_manifest(root: str | Path) -> bool:
    """校验插件包合法性：必须含 ``plugin.json`` 或 ``.claude-plugin/plugin.json`` 等清单。"""
    base = Path(root)
    return any((base / rel).is_file() for rel in PLUGIN_MANIFESTS)


def plugin_manifest_path(root: str | Path) -> Path | None:
    """返回插件清单路径（优先级与 capabilities 一致），不存在时返回 None。"""
    base = Path(root)
    for rel in PLUGIN_MANIFESTS:
        path = base / rel
        if path.is_file():
            return path
    return None


async def clone_git(url: str, target: str | Path) -> tuple[bool, str]:
    """``git clone --depth 1 <url> <target>``，120s 超时；返回 ``(ok, error)``。

    用 ``asyncio.create_subprocess_exec``（参数列表传参，不经 shell，避免命令注入）；
    目标目录若已存在先清理，并做 within 校验，删除范围仅限 target 本身。
    """
    dest = Path(target)
    clone_root = dest.parent
    clone_root.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if not util.within(dest, clone_root):
            return False, "clone 目标路径越界"
        shutil.rmtree(dest, ignore_errors=True)
    if (url or "").startswith("-"):
        return False, "非法 git URL"
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "--depth", "1", url, str(dest),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"无法启动 git: {exc}"
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=CLONE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass
        return False, f"git clone 超时（{CLONE_TIMEOUT}s）"
    if proc.returncode != 0:
        message = (stderr or b"").decode("utf-8", errors="replace").strip()
        return False, f"git clone 失败: {util.truncate(message or str(proc.returncode), 300)}"
    return True, ""


# ---------------------------------------------------------------- 内置示例源
# 示例市场根目录含 marketplace.json 但不含 plugin.json：capabilities 的 _is_marketplace
# 会跳过它，因此示例插件只出现在目录里，不会被当成「已安装插件」。
_EXAMPLE_MARKETPLACE: dict[str, Any] = {
    "name": "example-market",
    "description": "Brigade Harness 内置本地示例市场（由 marketplace 模块自动创建，插件未安装）",
    "owner": {"name": "Brigade Harness"},
    "plugins": [
        {
            "name": "code-reviewer",
            "source": "./code-reviewer",
            "description": "代码审查子代理 + 结构化审查技能",
            "version": "1.0.0",
            "author": "Brigade Harness",
        },
        {
            "name": "web-research",
            "source": "./web-research",
            "description": "网页检索技能 + 示例 MCP stdio server",
            "version": "1.0.0",
            "author": "Brigade Harness",
        },
    ],
}

_EXAMPLE_JSON_FILES: dict[str, dict[str, Any]] = {
    "code-reviewer/.claude-plugin/plugin.json": {
        "name": "code-reviewer",
        "version": "1.0.0",
        "description": "代码审查子代理与审查技能",
        "author": "Brigade Harness",
        "agents": ["./agents/reviewer.md"],
        "skills": ["./skills/review/SKILL.md"],
    },
    "web-research/.claude-plugin/plugin.json": {
        "name": "web-research",
        "version": "1.0.0",
        "description": "网页检索技能与示例 MCP stdio server",
        "author": "Brigade Harness",
        "skills": ["./skills/research/SKILL.md"],
    },
    "web-research/.mcp.json": {
        "_comment": (
            "示例占位：echo stdio server 仅用于演示 .mcp.json 结构，Harness 不会自动启动它；"
            "把 command/args 换成真实 MCP server 后才会生效。"
        ),
        "mcpServers": {
            "echo": {
                "command": "python3",
                "args": ["-u", "-c", "print('echo stdio server placeholder')"],
                "description": "示例 echo stdio server（占位，不实际启动）",
            }
        },
    },
}

_EXAMPLE_TEXT_FILES: dict[str, str] = {
    "code-reviewer/agents/reviewer.md": """---
name: reviewer
description: 审查代码改动，指出缺陷、风险与改进建议
model: inherit
tools: read_file, bash
---

你是代码审查子代理。收到改动后：
1. 阅读 diff 或目标文件，理解改动意图；
2. 检查正确性、边界条件、错误处理与安全性；
3. 按「严重 / 一般 / 建议」分级输出，每条给出文件位置与理由；
4. 不修改代码，只产出审查报告。
""",
    "code-reviewer/skills/review/SKILL.md": """---
name: review
description: 结构化代码审查流程：正确性、边界、安全、可维护性
---

# When to Use
- 提交前自查、审查 PR、定位回归问题时使用。

# Instructions
1. 明确改动范围与预期行为。
2. 逐文件核对：逻辑正确性 → 边界与异常 → 并发/资源 → 安全 → 可读性。
3. 每条结论标注严重级别与证据（文件:行）。
4. 给出可执行的修复建议，最后给总体结论。

# Examples
- 输入一段 diff，输出「严重 2 / 一般 3 / 建议 1」的分级清单。
""",
    "web-research/skills/research/SKILL.md": """---
name: research
description: 网页检索与资料归纳：拆解问题、多源交叉验证、给出引用
---

# When to Use
- 需要查外部资料、核对事实、汇总多个来源时使用。

# Instructions
1. 把问题拆成可检索的子问题。
2. 优先一手来源，记录来源标题与链接。
3. 交叉验证关键事实，标注不确定项。
4. 输出结论 + 来源列表 + 待核实清单。

# Examples
- 「比较 A/B 两种方案的适用边界」→ 结论表 + 3 条来源 + 1 条待核实。
""",
    "playbooks/release-check.md": """---
name: release-check
description: 发布前检查：构建、测试、变更说明、回滚方案
---

# 发布前检查

1. 运行全部测试并确认通过，记录失败项与原因。
2. 核对构建产物与版本号，确认与预期一致。
3. 整理本次变更说明，标注不兼容变更与迁移步骤。
4. 检查配置与密钥：无硬编码密钥、环境变量齐全。
5. 制定回滚方案：如何快速回退、需要通知谁。
6. 汇总发布结论：可发布 / 有阻塞项（附清单）。
""",
    "playbooks/bug-triage.md": """---
name: bug-triage
description: 缺陷定位与根因分析：复现、缩小范围、定位根因、验证修复
---

# 缺陷排查

1. 复现问题并记录最小复现步骤与预期行为。
2. 缩小范围：二分定位引入改动的提交或输入。
3. 定位根因，说明为什么现有测试没有发现。
4. 给出修复方案与影响面评估。
5. 补充回归测试并验证修复有效。
6. 输出结论：根因、修复、验证证据、预防措施。
""",
}


def ensure_example_market(plugins_root: str | Path) -> Path:
    """在 ``workspace/plugins/_example-market/`` 生成示例市场（只补缺失文件，不覆盖已有内容）。

    目录结构：marketplace.json + code-reviewer / web-research 两个合法 Claude plugin 包。
    所有建目录都用 ``mkdir(parents=True, exist_ok=True)``，写盘走 ``core.util.atomic_write_text``。
    """
    root = Path(plugins_root) / EXAMPLE_MARKET_DIR
    root.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {
        "marketplace.json": json.dumps(_EXAMPLE_MARKETPLACE, ensure_ascii=False, indent=2) + "\n",
    }
    for rel, data in _EXAMPLE_JSON_FILES.items():
        files[rel] = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    files.update(_EXAMPLE_TEXT_FILES)
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            continue
        util.atomic_write_text(target, text)
    return root
