"""Brigade Harness v2 最终集成冒烟测试（lead 维护，可重复运行）。

覆盖：模块装配 / NDJSON 脱敏 / 子代理审批 / catalog root /
      空 worktree 不误发事件 / 全端点可用 / 资产完整性。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 隔离 runtime：本套件会 import app（模块级 create_app 会抢单实例锁），
# 不能和本机正在运行的真实实例抢同一份 .runtime；冒烟只验证装配与端点。
os.environ.setdefault("HARNESS_RUNTIME_DIR", tempfile.mkdtemp(prefix="smoke_runtime_"))

from core import config, events, llm  # noqa: E402
from core.context import Context  # noqa: E402


def build_ctx() -> Context:
    cfg = config.load()
    bus = events.EventBus(config.RUNTIME_DIR)
    ctx = Context(cfg, bus, None)  # type: ignore[arg-type]
    ctx.llm = llm.LLMClient(ctx)

    from modules.brain import create as brain
    from modules.capabilities import create as capabilities
    from modules.loop import create as loop
    from modules.marketplace import create as marketplace
    from modules.orchestration import create as orchestration
    from modules.sessions import create as sessions
    from modules.tools import create as tools

    ctx.capabilities = capabilities(ctx)
    ctx.brain = brain(ctx)
    ctx.tools = tools(ctx)
    ctx.orc = orchestration(ctx)
    ctx.marketplace = marketplace(ctx)
    ctx.sessions = sessions(ctx)
    ctx.loop = loop(ctx)
    return ctx


def main() -> None:
    ctx = build_ctx()
    print("[1] 7 个模块装配 OK")

    # NDJSON 脱敏：密钥被遮盖，但 token 计数字段必须保留
    tid = "t_smoke_redact"
    ctx.emit(tid, "tool_call", {
        "api_key": "sk-abcdef...1234",
        "prompt_tokens": 123,
        "nested": {"password": "p"},
        "text": "key sk-abcdefghijklmnopqrst",
    })
    rows = [r for r in ctx.bus.read_ndjson(limit=50) if r.get("task_id") == tid]
    assert rows, "NDJSON 未写入"
    data = rows[-1]["data"]
    assert data["api_key"] == "***", data
    assert data["prompt_tokens"] == 123, data
    assert data["nested"]["password"] == "***", data
    assert "sk-abcdef" not in json.dumps(data), data
    print("[2] NDJSON 密钥脱敏 OK（token 计数保留）")

    # 历史事件回放：刷新后按 task_id 回捞工具卡/多轮消息
    hist_tid = "t_smoke_history"
    ctx.emit(hist_tid, "tool_call", {"id": "c1", "name": "read_file", "arguments": {"path": "a.txt"}})
    ctx.emit(hist_tid, "tool_result", {"id": "c1", "content": "ok", "is_error": False})
    ctx.emit(hist_tid, "assistant_message", {"content": "完成"})
    replay = ctx.bus.read_task_events(hist_tid)
    assert [e["event"] for e in replay] == ["tool_call", "tool_result", "assistant_message"], replay
    assert replay[0]["data"]["arguments"] == {"path": "a.txt"}, replay[0]
    assert [e["event"] for e in ctx.bus.read_task_events(hist_tid, limit=2)] == ["tool_result", "assistant_message"]
    print("[2b] 历史事件回放 OK（工具调用 / 结果 / 消息，limit 生效）")

    assert ctx.tools.sensitive("subagent__delegate") is True
    # 记忆：索引文件不进笔记列表；标题优先 task；frontmatter 缺失触发体检；注入可用
    from modules.brain.store import Brain
    mem_root = Path(tempfile.mkdtemp(prefix="smoke_brain_"))
    (mem_root / "brain" / "principles").mkdir(parents=True)
    (mem_root / "brain" / "reflections").mkdir(parents=True)
    (mem_root / "brain" / "index.md").write_text("# Index\n- [[principles/rule]]\n", encoding="utf-8")
    (mem_root / "brain" / "principles" / "rule.md").write_text(
        "---\nkind: principle\ntitle: 规则一\ntags: [test]\n---\n# 规则一\n正文足够长，用于测试记忆注入。" * 2,
        encoding="utf-8",
    )
    (mem_root / "brain" / "reflections" / "r1.md").write_text(
        "---\nkind: reflection\ntitle: 测试任务\ntask: 测试任务\ndate: 2026-12-01\n---\n## 结论\n这是一条带 frontmatter 的反思结论，长度足够。\n",
        encoding="utf-8",
    )
    (mem_root / "brain" / "reflections" / "legacy.md").write_text(
        "# 旧反思\n这是一条没有 frontmatter 的旧反思，正文也足够长一些。\n", encoding="utf-8"
    )
    (mem_root / "brain" / "reflections" / "newer.md").write_text(
        "---\nkind: reflection\ntitle: 无关主题\ntask: 无关主题\ndate: 2026-12-01\n---\nNEW_TOPIC 是一条更新的、但和查询无关的反思。\n",
        encoding="utf-8",
    )
    mem = Brain(SimpleNamespace(workspace=str(mem_root)))
    mem_notes = mem.notes("all")
    assert all(n["path"] != "index.md" for n in mem_notes), mem_notes
    assert any(n["title"] == "测试任务" for n in mem_notes), mem_notes
    assert all(not n["excerpt"].startswith("#") for n in mem_notes), mem_notes
    ck = mem.checkup("all")
    assert ck["issues"]["fix_first"], "缺 frontmatter 未被体检发现"
    assert ck["health"] <= 96, ck["health"]
    inj, meta = mem.inject_detail("", "测试任务")
    assert "工程原则" in inj and "规则一" in inj, inj[:200]
    assert "测试任务" in meta["relevant"], meta
    assert any(p.startswith("brain/reflections/") for p in meta["paths"]), meta
    assert "brain/reflections/r1.md" in inj, inj[-300:]
    print("[2c] 记忆笔记 / 体检 / 注入 OK（索引剔除、task 标题、frontmatter 检查、相关反思优先、带完整路径）")

    # 剧本里的 checkpoint 元步骤已收敛为说明，不再变成独立执行阶段
    inv_steps = ctx.capabilities.steps("investigation")
    rt_steps = ctx.capabilities.steps("runtime-forensics")
    assert not any("throughput checkpoint" in s.lower() for s in inv_steps), inv_steps
    assert not any("throughput checkpoint" in s.lower() for s in rt_steps), rt_steps
    # 答案缓存：git 指纹随 HEAD/dirty 变化，命中才复用
    from core import answer_cache
    repo = Path(tempfile.mkdtemp(prefix="smoke_cache_"))
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
                    "commit", "--allow-empty", "-q", "-m", "init"], cwd=repo, check=True)
    (repo / "a.txt").write_text("one", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
                    "commit", "-q", "-m", "a"], cwd=repo, check=True)
    fp1 = answer_cache.workspace_fingerprint(str(repo))
    assert fp1.startswith("git:"), fp1
    key1 = answer_cache.make_key("同一个问题", str(repo), "standard", fp1)
    cache_rt = tempfile.mkdtemp(prefix="smoke_cache_rt_")
    answer_cache.save(cache_rt, key1, {
        "final": "缓存答案", "fingerprint": fp1, "workspace": str(repo),
        "mode": "standard", "saved_at": "2099-01-01T00:00:00", "task_id": "t_old",
    })
    assert answer_cache.load(cache_rt, key1)["final"] == "缓存答案"
    assert fp1 != answer_cache.workspace_fingerprint(str(Path("/tmp")))
    (repo / "a.txt").write_text("two", encoding="utf-8")
    fp2 = answer_cache.workspace_fingerprint(str(repo))
    assert fp2 != fp1, (fp1, fp2)
    # 撤销：绝对路径记录，恢复前内容
    from core import undo as undo_store
    undo_root = Path(tempfile.mkdtemp(prefix="smoke_undo_"))
    target = undo_root / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    undo_rt = tempfile.mkdtemp(prefix="smoke_undo_rt_")
    uid = undo_store.save(undo_rt, "t_undo", {
        "path": "a.txt", "abs_path": str(target),
        "before": "before\n", "after": "after\n", "created_at": "2026-12-02T00:00:00",
    })
    target.write_text("after\n", encoding="utf-8")
    undo_store.restore(undo_rt, "t_undo", uid, undo_root)
    assert target.read_text(encoding="utf-8") == "before\n"
    print("[2f] 写文件撤销 OK（恢复写入前内容，路径校验）")

    print("[2e] 答案缓存指纹 OK（HEAD/dirty 变化即失配）")

    print("[2d] 剧本元步骤已收敛（investigation/runtime-forensics 不再有 checkpoint 阶段）")

    print("[3] 子代理委派纳入审批链 OK")

    catalog = ctx.marketplace.catalog()
    assert catalog and all("root" in item for item in catalog)
    print(f"[4] catalog root 字段 OK（{len(catalog)} 条）")

    async def no_worktree() -> None:
        await ctx.orc.prepare({"id": "t_smoke_nwt", "budget_usd": 0})

    asyncio.run(no_worktree())
    emitted = [e["event"] for e in ctx.bus.history("t_smoke_nwt")]
    assert "worktree" not in emitted, emitted
    print("[5] 无 worktree 不再误发事件 OK")

    from app import create_app  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415

    client = TestClient(create_app())
    endpoints = [
        "/api/health", "/api/bootstrap", "/api/capabilities", "/api/modes",
        "/api/plugins", "/api/marketplace/catalog", "/api/tools",
        "/api/brain/notes", "/api/brain/checkup", "/api/orders/mise",
        "/api/cost/summary", "/api/sessions", "/api/workspaces", "/",
    ]
    for path in endpoints:
        resp = client.get(path)
        assert resp.status_code == 200, (path, resp.status_code, resp.text[:200])
    print(f"[6] {len(endpoints)} 个端点 + 首页全部 200 OK")

    stats = ctx.capabilities.stats()
    by_kind = stats.get("by_kind", {})
    assert by_kind.get("skill", 0) >= 90, stats
    assert by_kind.get("playbook", 0) >= 20, stats
    print(f"[7] 资产完整：{by_kind}")
    print("ALL PASS")


if __name__ == "__main__":
    main()
