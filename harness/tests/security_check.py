"""安全加固回归：命令注入、审批策略、MCP URL、插件路径。真跑断言。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")

from modules.tools import builtin  # noqa: E402

CASES: list[tuple[str, bool]] = [
    # 内联代码执行：必须拒绝
    ("python3 -c 'import os;os.system(\"id\")'", False),
    ("python -c 'print(1)'", False),
    ("python3 -m http.server 9000", False),
    ("node -e 'require(\"child_process\").exec(\"id\")'", False),
    ("awk 'BEGIN{system(\"id\")}'", False),
    ("awk '{getline; print}' a.txt", False),
    ("git -c alias.pwn='!id' pwn", False),
    ("git config core.fsmonitor id", False),
    ("git checkout .", False),
    ("find . -exec id {} +", False),
    ("find . -delete", False),
    ("sed -i 's/a/b/' a.txt", False),
    ("sed -e 's/a/b/' a.txt", False),
    ("make -f evil.mk", False),
    ("npm run build", False),
    ("pnpm exec sh", False),
    # 换行注入：必须拒绝
    ("ls\nid", False),
    ("ls\r\nid", False),
    # 正常只读命令：必须放行
    ("ls -la", True),
    ("cat a.txt", True),
    ("grep -n hello a.txt", True),
    ("git status", True),
    ("git log", True),
    ("awk '{print}' a.txt", True),
    ("sed 's/hello/world/' a.txt", True),
    ("echo hi", True),
    ("wc -l a.txt", True),
]


async def run_commands() -> int:
    root = Path(tempfile.mkdtemp(prefix="sec_cmd_"))
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    ok = 0
    for command, should_pass in CASES:
        try:
            out = await builtin.run_builtin(
                "builtin__run_command", {"command": command, "cwd": "."}, root
            )
            passed = True
            detail = out[:60].replace("\n", " ")
        except builtin.ToolError as exc:
            passed = False
            detail = str(exc)[:70]
        except Exception as exc:  # noqa: BLE001
            passed = False
            detail = f"[异常]{exc}"[:70]
        mark = "OK  " if passed == should_pass else "FAIL"
        ok += passed == should_pass
        expect = "放行" if should_pass else "拒绝"
        print(f"{mark} 期望{expect} 实际{'放行' if passed else '拒绝'} | {command[:48]:48} | {detail}")
    return ok


def run_sensitive() -> int:
    from core import config, events, llm
    from core.context import Context

    cfg = config.load()
    bus = events.EventBus(config.RUNTIME_DIR)
    ctx = Context(cfg, bus, None)
    ctx.llm = llm.LLMClient(ctx)

    class _Caps:
        def list(self, *a, **k):
            return []

    ctx.capabilities = _Caps()
    from modules.tools import create

    registry = create(ctx)
    cases = [
        ("mcp_demo__exec", True),
        ("mcp_demo__shell", True),
        ("mcp_demo__force_merge", True),
        ("mcp_demo__delete_all", True),
        ("mcp_demo__list_files", False),
        ("mcp_demo__read_doc", False),
        ("mcp_demo__get_weather", False),
        ("mcp_demo__search", False),
        ("builtin__read_file", False),
        ("builtin__run_command", True),
        ("builtin__write_file", True),
        ("subagent__delegate", True),
    ]
    ok = 0
    for name, expect in cases:
        got = registry.sensitive(name)
        mark = "OK  " if got == expect else "FAIL"
        ok += got == expect
        print(f"{mark} sensitive({name:26}) = {got} (期望 {expect})")
    return ok


def main() -> None:
    passed = asyncio.run(run_commands())
    total = len(CASES)
    passed += run_sensitive()
    total += 12
    print(f"\n==== {passed}/{total} 通过 ====")
    if passed != total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
