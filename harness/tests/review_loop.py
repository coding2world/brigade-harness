"""主循环与子代理增强回归：真取消 / 真并行 / 超时 / 预算。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, ".")

from core import config, events  # noqa: E402
from core.context import Context  # noqa: E402
from core.models import new_task  # noqa: E402
from modules.loop.runner import AgentLoop  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    RESULTS.append((ok, label))
    print(("OK   " if ok else "FAIL ") + label)


class StubTools:
    def __init__(self) -> None:
        self.calls = 0

    def definitions(self, mode: str = "standard") -> list:
        return []

    async def discover(self) -> list:
        return []

    async def execute(self, call, root=None):
        self.calls += 1
        await asyncio.sleep(0.01)
        return {
            "call_id": call["id"], "name": call["name"], "content": "ok",
            "is_error": False, "duration_ms": 1, "started_at": "", "origin": "builtin",
            "arguments": {},
        }

    def sensitive(self, name: str) -> bool:
        return False


class StubSessions:
    def __init__(self) -> None:
        self.tasks: dict = {}

    def get_task(self, tid):
        return self.tasks.get(tid)

    def save_task(self, t):
        self.tasks[t["id"]] = t

    def set_plan(self, tid, steps):
        t = self.tasks.get(tid)
        if t:
            t["plan"] = steps
        return {"steps": steps}

    def plan(self, tid):
        return self.tasks.get(tid, {}).get("plan", [])

    async def request_approval(self, d):
        return {"status": "approved"}


class StubCaps:
    def route(self, p):
        return None

    def render(self, ids):
        return ""

    def steps(self, name):
        return []

    def list(self, *a, **k):
        return []

    def by_name(self, *a, **k):
        return {}


class StubBrain:
    def inject(self, *a):
        return ""

    def principles(self, *a):
        return ""

    async def reflect(self, task, final):
        return ""


class StubOrc:
    async def prepare(self, task):
        return {}

    def record_cost(self, tid, usage):
        return {}

    def budget_check(self, tid):
        return None

    def cost_summary(self):
        return {}

    async def finish(self, task):
        return None


def make_ctx(execution: dict | None = None) -> tuple[Context, Path]:
    cfg = config.load()
    cfg["execution"] = dict(cfg.get("execution") or {})
    if execution:
        cfg["execution"].update(execution)
    tmp = Path(tempfile.mkdtemp(prefix="loop_test_"))
    bus = events.EventBus(tmp)
    ctx = Context(cfg, bus, None)
    ctx.config = lambda: cfg  # 绕过「每次读盘」，让测试注入的 execution 生效
    ctx.capabilities = StubCaps()
    ctx.brain = StubBrain()
    ctx.orc = StubOrc()
    ctx.tools = StubTools()
    ctx.sessions = StubSessions()
    return ctx, tmp


# ---------------------------------------------------------------- 1) 真取消
async def test_cancel() -> None:
    class SlowLLM:
        async def chat_with_usage(self, messages, tools=None):
            await asyncio.sleep(5)
            return {"role": "assistant", "content": "x"}, {}

    ctx, _ = make_ctx()
    ctx.llm = SlowLLM()
    loop = AgentLoop(ctx)
    ctx.loop = loop
    task = new_task({"session_id": "s1", "prompt": "慢任务", "mode": "chat", "budget_usd": 1})
    ctx.sessions.save_task(task)
    job = asyncio.create_task(loop.run(task["id"]))
    await asyncio.sleep(0.3)  # 让它进入 await LLM
    t0 = time.monotonic()
    loop.cancel(task["id"])
    try:
        await asyncio.wait_for(job, timeout=2.5)
        stopped = True
    except asyncio.TimeoutError:
        stopped = False
    elapsed = time.monotonic() - t0
    status = ctx.sessions.get_task(task["id"])["status"]
    check(stopped and elapsed < 1.0, f"cancel 真打断协程：{elapsed:.2f}s 收敛（阈值 1s）")
    check(status == "cancelled", f"cancel 后状态 = {status}")


# ---------------------------------------------------------------- 3) 子代理并行
async def test_subagent_parallel() -> None:
    class ParLLM:
        async def chat_with_usage(self, messages, tools=None):
            system = str(messages[0].get("content") or "")
            if "子代理" in system:  # 子代理：模拟耗时工作
                await asyncio.sleep(0.4)
                return {"role": "assistant", "content": "子结论"}, {"prompt_tokens": 10, "completion_tokens": 5}
            last = str(messages[-1].get("role") or "")
            if last == "user":  # 父：首轮派发两个子代理
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {
                            "name": "subagent__delegate",
                            "arguments": json.dumps({"agent": "a", "task": "查资料一"})}},
                        {"id": "c2", "type": "function", "function": {
                            "name": "subagent__delegate",
                            "arguments": json.dumps({"agent": "b", "task": "查资料二"})}},
                    ],
                }, {"prompt_tokens": 10, "completion_tokens": 5}
            return {"role": "assistant", "content": "汇总完成"}, {"prompt_tokens": 10, "completion_tokens": 5}

    ctx, _ = make_ctx()
    ctx.llm = ParLLM()
    loop = AgentLoop(ctx)
    ctx.loop = loop
    task = new_task({"session_id": "s2", "prompt": "两路调研", "mode": "standard", "budget_usd": 1})
    ctx.sessions.save_task(task)
    t0 = time.monotonic()
    await loop.run(task["id"])
    elapsed = time.monotonic() - t0

    evs = [e["event"] for e in ctx.bus.history(task["id"])]
    starts = [
        e["data"] for e in ctx.bus.history(task["id"])
        if e["event"] == "subagent_start"
    ]
    sub_ids = {s.get("sub_id") for s in starts}
    # 串行需 ≥0.8s；并行应 ~0.45s
    check(len(starts) == 2, f"派发 2 个子代理（实际 {len(starts)}）")
    check(len(sub_ids) == 2 and None not in sub_ids, f"sub_id 唯一：{sub_ids}")
    check(elapsed < 0.7, f"两个子代理并行耗时 {elapsed:.2f}s（串行应 ≥0.8s）")
    check("task_done" in evs, "父任务正常收尾 task_done")
    check(ctx.sessions.get_task(task["id"])["status"] == "completed", "父任务 completed")


# ---------------------------------------------------------------- 4) 超时
async def test_subagent_timeout() -> None:
    class HangLLM:
        async def chat_with_usage(self, messages, tools=None):
            system = str(messages[0].get("content") or "")
            if "子代理" in system:
                await asyncio.sleep(3)  # 远超 timeout
                return {"role": "assistant", "content": "子结论"}, {}
            last = str(messages[-1].get("role") or "")
            if last == "user":
                return {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": "c1", "type": "function", "function": {
                        "name": "subagent__delegate",
                        "arguments": json.dumps({"agent": "slow", "task": "卡住"})}}],
                }, {}
            return {"role": "assistant", "content": "父继续"}, {}

    ctx, _ = make_ctx({"subagent_timeout": 0.2})
    ctx.llm = HangLLM()
    loop = AgentLoop(ctx)
    ctx.loop = loop
    task = new_task({"session_id": "s3", "prompt": "超时测试", "mode": "standard", "budget_usd": 1})
    ctx.sessions.save_task(task)
    t0 = time.monotonic()
    await loop.run(task["id"])
    elapsed = time.monotonic() - t0
    results = [e["data"] for e in ctx.bus.history(task["id"]) if e["event"] == "tool_result"]
    timed_out = any("超时" in str(r.get("content")) and r.get("is_error") for r in results)
    check(timed_out, "子代理超时被截断且 is_error=True")
    check(elapsed < 1.5, f"超时不拖死父任务：{elapsed:.2f}s")
    check(ctx.sessions.get_task(task["id"])["status"] == "completed", "父任务仍能收尾")


async def main() -> None:
    await test_cancel()
    await test_subagent_parallel()
    await test_subagent_timeout()
    ok = sum(1 for passed, _ in RESULTS if passed)
    print(f"\n==== {ok}/{len(RESULTS)} 通过 ====")
    if ok != len(RESULTS):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
