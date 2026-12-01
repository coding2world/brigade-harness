"""Reviewer D 只读审查实验脚本：Agent 主循环 / 子代理并行 / 记忆。

严格隔离：每个 case 用 tempfile.mkdtemp() 建独立 runtime 与 workspace，
EventBus(Path(tmp))；不使用真实 .runtime/，不调用 3080 服务，stub 掉 LLM（0 额度）。

运行：../venv/bin/python tests/review_d.py [case ...]
case: t1..t17（默认全跑）
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

HARNESS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HARNESS))

from core import util  # noqa: E402
from core.context import Context  # noqa: E402
from core.events import EventBus  # noqa: E402
from modules.brain import create as mk_brain  # noqa: E402
from modules.loop import create as mk_loop  # noqa: E402
from modules.loop import _common  # noqa: E402
from modules.orchestration import create as mk_orc  # noqa: E402
from modules.sessions import create as mk_sessions  # noqa: E402
from modules.tools import create as mk_tools  # noqa: E402

BASE_CFG: dict[str, Any] = {
    "llm": {"base_url": "https://stub.local/v1", "api_key": "sk-test-000000000000",
            "model": "deepseek-flash", "temperature": 0.3, "max_tokens": 1024},
    "server": {"host": "127.0.0.1", "port": 3080},
    "execution": {"mode": "auto", "max_steps": 25, "max_rounds": 6,
                  "max_concurrency": 3, "budget_usd": 0.0, "approval": "never"},
    "paths": {"skills": "skills", "playbooks": "playbooks", "agents": "agents",
              "commands": "commands", "hooks": "hooks", "mcp": "mcp",
              "plugins": "plugins", "brain": "brain", "projects": "projects"},
    "ui": {"theme": "light"},
}

USAGE = {"prompt_tokens": 100, "completion_tokens": 50, "model": "deepseek-flash"}


# --------------------------------------------------------------------- stubs
class StubCaps:
    """能力库 stub：playbook 步骤可控，route 直接返回 None，agent 体可配。"""

    def __init__(self, steps: list[str] | None = None, agents: dict[str, str] | None = None) -> None:
        self._steps = steps or []
        self._agents = agents or {}

    def list(self, kind: str | None = None, *, enabled_only: bool = True, query: str = "") -> list[dict[str, Any]]:
        return []

    def get(self, capability_id: str) -> dict[str, Any] | None:
        return None

    def by_name(self, kind: str, name: str) -> dict[str, Any] | None:
        if kind == "agent" and name in self._agents:
            return {"name": name, "body": self._agents[name]}
        return None

    def render(self, ids: list[str]) -> str:
        return ""

    def steps(self, playbook: str) -> list[str]:
        return list(self._steps)

    async def route(self, prompt: str) -> str | None:
        return None

    async def reload(self) -> dict[str, Any]:
        return {}

    def plugins(self) -> list[dict[str, Any]]:
        return []

    def stats(self) -> dict[str, Any]:
        return {}

    def write(self, kind: str, name: str, description: str, body: str) -> dict[str, Any]:
        return {}

    def delete(self, kind: str, name: str) -> bool:
        return False


class StubBrain:
    """记忆 stub：记录 inject/reflect 调用次数，reflect 可选延时。"""

    def __init__(self, reflect_delay: float = 0.0) -> None:
        self.inject_calls = 0
        self.reflect_calls = 0
        self.reflect_delay = reflect_delay
        self.reflect_entered = asyncio.Event()

    def inject(self, workspace: str = "", prompt: str = "") -> str:
        self.inject_calls += 1
        return ""

    async def reflect(self, task: dict[str, Any], final: str) -> str:
        self.reflect_calls += 1
        self.reflect_entered.set()
        if self.reflect_delay:
            await asyncio.sleep(self.reflect_delay)
        return "reflections/stub.md"

    def notes(self, scope: str = "all") -> list[dict[str, Any]]:
        return []

    def read(self, path: str) -> str | None:
        return None

    def write(self, path: str, content: str) -> bool:
        return True

    def delete(self, path: str) -> bool:
        return False

    def principles(self, text: str) -> str:
        return ""

    def checkup(self, scope: str = "all") -> dict[str, Any]:
        return {}

    def index(self) -> dict[str, Any]:
        return {}


def tc(name: str, args: dict[str, Any], cid: str | None = None) -> dict[str, Any]:
    """构造一个 OpenAI tool_call。"""
    return {
        "id": cid or util.uid("call_"),
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def m(content: str = "", calls: list[dict[str, Any]] | None = None,
      delay: float = 0.0, usage: dict[str, Any] | None = None,
      raise_error: bool = False) -> dict[str, Any]:
    return {"content": content, "calls": calls or [], "delay": delay,
            "usage": usage or USAGE, "raise": raise_error}


class ScriptLLM:
    """按提示词分脚本的 stub LLM；父/子调用分开排队，并记录进出时间。"""

    def __init__(self) -> None:
        self.parent: dict[str, deque[dict[str, Any]]] = {}
        self.sub: dict[str, deque[dict[str, Any]]] = {}
        self.log: list[dict[str, Any]] = []
        self.parent_calls: dict[str, int] = {}
        self.sub_calls: dict[str, int] = {}
        self.sub_messages: dict[str, list[list[dict[str, Any]]]] = {}
        self.parent_messages: dict[str, list[list[dict[str, Any]]]] = {}
        self._seq = 0

    def script(self, key: str, *responses: dict[str, Any]) -> "ScriptLLM":
        self.parent[key] = deque(responses)
        return self

    def sub_script(self, key: str, *responses: dict[str, Any]) -> "ScriptLLM":
        self.sub[key] = deque(responses)
        return self

    async def chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        message, _ = await self.chat_with_usage(messages)
        return message

    async def chat_with_usage(self, messages: list[dict[str, Any]],
                              tools: list[dict[str, Any]] | None = None):
        system = str((messages[0] or {}).get("content") or "")
        self._seq += 1
        sid = self._seq
        is_sub = "子代理" in system
        key = ""
        if is_sub:
            user_text = "\n".join(str(x.get("content") or "") for x in messages if x.get("role") == "user")
            for candidate in self.sub:
                if candidate in user_text:
                    key = candidate
                    break
            key = key or "__default__"
            self.sub_calls[key] = self.sub_calls.get(key, 0) + 1
            self.sub_messages.setdefault(key, []).append([dict(x) for x in messages])
            queue = self.sub.get(key) or deque()
        else:
            prompt = str(messages[1].get("content") or "") if len(messages) > 1 else ""
            for candidate in self.parent:
                if candidate in prompt:
                    key = candidate
                    break
            self.parent_calls[key] = self.parent_calls.get(key, 0) + 1
            self.parent_messages.setdefault(key, []).append([dict(x) for x in messages])
            queue = self.parent.get(key) or deque()

        item = queue.popleft() if queue else m("默认回答")
        self.log.append({"kind": "sub" if is_sub else "parent", "key": key, "seq": sid,
                         "phase": "enter", "t": time.perf_counter()})
        if item.get("raise"):
            self.log.append({"kind": "sub" if is_sub else "parent", "key": key, "seq": sid,
                             "phase": "exit", "t": time.perf_counter()})
            raise RuntimeError("stub LLM 故障")
        if item["delay"]:
            await asyncio.sleep(item["delay"])
        self.log.append({"kind": "sub" if is_sub else "parent", "key": key, "seq": sid,
                         "phase": "exit", "t": time.perf_counter()})
        message: dict[str, Any] = {"role": "assistant", "content": item["content"]}
        if item["calls"]:
            message["tool_calls"] = item["calls"]
        return message, item["usage"]

    async def health(self) -> dict[str, Any]:
        return {"ok": True}

    # 统计子代理最大并发
    def sub_peak(self) -> int:
        cur = peak = 0
        for row in sorted((x for x in self.log if x["kind"] == "sub"), key=lambda x: x["t"]):
            cur += 1 if row["phase"] == "enter" else -1
            peak = max(peak, cur)
        return peak

    def sub_span(self) -> float:
        rows = [x for x in self.log if x["kind"] == "sub"]
        if not rows:
            return 0.0
        return max(x["t"] for x in rows) - min(x["t"] for x in rows)


class RecordingTools:
    """真实工具注册表的代理：记录每次 execute 的时间，用于证明取消后仍执行工具。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.executed: list[dict[str, Any]] = []

    def definitions(self, mode: str = "standard") -> list[dict[str, Any]]:
        return self.inner.definitions(mode)

    async def discover(self) -> list[dict[str, Any]]:
        return await self.inner.discover()

    async def execute(self, call: dict[str, Any], *, root: str | None = None) -> dict[str, Any]:
        self.executed.append({"name": call.get("name"), "root": root, "t": time.perf_counter()})
        return await self.inner.execute(call, root=root)

    def sensitive(self, name: str) -> bool:
        return self.inner.sensitive(name)

    def servers(self) -> list[dict[str, Any]]:
        return self.inner.servers()

    def save_server(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        return self.inner.save_server(name, cfg)

    def delete_server(self, file_name: str) -> bool:
        return self.inner.delete_server(file_name)


def make_ctx(cfg_patch: dict[str, Any] | None = None, steps: list[str] | None = None,
             llm: Any = None, brain: Any = None, agents: dict[str, str] | None = None,
             record_tools: bool = False):
    """构造完全隔离的 ctx（真实 sessions / orc / tools，stub llm/brain/caps）。"""
    tmp = Path(tempfile.mkdtemp(prefix="review_d_"))
    workspace = tmp / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(json.dumps(BASE_CFG))
    for section, patch in (cfg_patch or {}).items():
        if isinstance(patch, dict):
            cfg[section].update(patch)
        else:
            cfg[section] = patch
    bus = EventBus(tmp / "runtime")
    ctx = Context(cfg, bus, llm or ScriptLLM())
    ctx.runtime_dir = tmp / "runtime"
    ctx.workspace = workspace
    ctx.config = lambda: cfg  # 不读真实 settings.json
    ctx.capabilities = StubCaps(steps, agents)
    ctx.brain = brain or StubBrain()
    ctx.sessions = mk_sessions(ctx)
    ctx.orc = mk_orc(ctx)
    real_tools = mk_tools(ctx)
    ctx.tools = RecordingTools(real_tools) if record_tools else real_tools
    ctx.loop = mk_loop(ctx)
    return ctx, tmp, workspace


def new_task(ctx: Context, prompt: str, **extra: Any) -> dict[str, Any]:
    sess = ctx.sessions.create({"title": prompt[:20], "workspace": str(ctx.workspace)})
    return ctx.sessions.create_task({**extra, "session_id": sess["id"], "prompt": prompt,
                                     "workspace": str(ctx.workspace)})


RESULTS: list[tuple[str, bool, str]] = []


def emit(case: str, ok: bool, evidence: str) -> None:
    RESULTS.append((case, ok, evidence))
    print(f"[{'PASS' if ok else 'BUG '}] {case}: {evidence}")


def info(case: str, text: str) -> None:
    print(f"[INFO] {case}: {text}")


async def run_loop(ctx: Context, tid: str) -> None:
    await ctx.loop.run(tid)


# ===================================================================== t1
async def t1_delegate_parallel():
    """一轮多个 subagent__delegate 是否真并行（gather + 子代理 llm 重叠）。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm)
    prompt = "并行委派测试"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"agent": "", "task": "SUBA"}),
                        tc("subagent__delegate", {"agent": "", "task": "SUBB"})]),
               m("父任务完成"))
    llm.sub_script("SUBA", m("报告A", delay=0.6))
    llm.sub_script("SUBB", m("报告B", delay=0.6))
    task = new_task(ctx, prompt)
    t0 = time.perf_counter()
    await ctx.loop.run(task["id"])
    wall = time.perf_counter() - t0
    peak = llm.sub_peak()
    span = llm.sub_span()
    ev = ctx.bus.history(task["id"])
    starts = [e for e in ev if e["event"] == "subagent_start"]
    emit("t1_delegate_parallel", peak >= 2,
         f"子代理 llm 峰值并发={peak}，子代理总跨度={span:.2f}s，父任务总耗时={wall:.2f}s，"
         f"subagent_start={len(starts)} 个（同 task_id={starts[0]['task_id'] if starts else '-'}）")


# ===================================================================== t2
async def t2_subagent_bypass_semaphore():
    """max_concurrency=1 时子代理是否仍并行（绕过全局闸门）。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never", "max_concurrency": 1}}, llm=llm)
    prompt = "并发闸门测试"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "SUBA"}),
                        tc("subagent__delegate", {"task": "SUBB"})]),
               m("完成"))
    llm.sub_script("SUBA", m("A", delay=0.5))
    llm.sub_script("SUBB", m("B", delay=0.5))
    task = new_task(ctx, prompt)
    await ctx.loop.run(task["id"])
    peak = llm.sub_peak()
    emit("t2_subagent_bypass_semaphore", peak >= 2,
         f"execution.max_concurrency=1，但子代理 llm 峰值并发={peak}（semaphore 只在 AgentLoop.run 外层各取 1 个）")


# ===================================================================== t3
async def t3_semaphore_global():
    """两个父任务并行时，semaphore 是否全局共享（同一 AgentLoop 实例）。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never", "max_concurrency": 1}}, llm=llm)
    llm.script("任务A", m("A 完成", delay=0.5))
    llm.script("任务B", m("B 完成", delay=0.1))
    ta = new_task(ctx, "任务A")
    tb = new_task(ctx, "任务B")
    t0 = time.perf_counter()
    await asyncio.gather(ctx.loop.run(ta["id"]), ctx.loop.run(tb["id"]))
    wall = time.perf_counter() - t0

    def first_start(tid: str) -> float:
        for e in ctx.bus.history(tid):
            if e["event"] == "task_start":
                return e["seq"] and time.perf_counter()  # 占位
        return 0.0

    # 用 task 文件的 started_at 粗判先后不精确，这里用总耗时证明串行
    emit("t3_semaphore_global", wall >= 0.55,
         f"max_concurrency=1 两个父任务总耗时={wall:.2f}s（≈0.5+0.1 串行）；"
         f"sem 为 AgentLoop 实例属性，单例 ctx.loop 下全局共享")


# ===================================================================== t4
async def t4_nested_delegate_blocked():
    """子代理尝试再派生孙代理：是否被过滤、是否递归。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm)
    prompt = "嵌套测试"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "SUB1"})]),
               m("父完成"))
    llm.sub_script("SUB1", m("想派生", calls=[tc("subagent__delegate", {"task": "GRAND"})]))
    llm.sub_script("GRAND", m("不应被调用"))
    task = new_task(ctx, prompt)
    await ctx.loop.run(task["id"])
    ev = ctx.bus.history(task["id"])
    starts = [e for e in ev if e["event"] == "subagent_start"]
    grand = llm.sub_calls.get("GRAND", 0)
    emit("t4_nested_delegate_blocked", grand == 0 and len(starts) == 1,
         f"孙代理调用次数={grand}，subagent_start={len(starts)}；SUB1 LLM 次数={llm.sub_calls.get('SUB1', 0)}"
         f"（delegate 被 subagent.py:164-167 过滤，无深度参数、无递归）")


# ===================================================================== t5
async def t5_subagent_failure_continue():
    """子代理 LLM 抛异常/空报告时父任务是否继续。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm)
    prompt = "子代理失败"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "SUBFAIL"})]),
               m("父任务仍然完成"))
    llm.sub_script("SUBFAIL", m(raise_error=True))
    task = new_task(ctx, prompt)
    await ctx.loop.run(task["id"])
    final = ctx.sessions.get_task(task["id"])
    ev = ctx.bus.history(task["id"])
    done = any(e["event"] == "task_done" for e in ev)
    result_ev = [e for e in ev if e["event"] == "tool_result"]
    report = str(result_ev[0]["data"]["content"]) if result_ev else ""
    emit("t5_subagent_failure_continue", done and final.get("status") == "completed",
         f"子代理 LLM 抛异常 => 报告={report!r}；父 status={final.get('status')}，task_done={done}，"
         f"delegate tool_result.is_error={result_ev[0]['data']['is_error'] if result_ev else '-'}"
         f"（失败被包装成正常结果，UI 无法区分）")


# ===================================================================== t6
async def t6_cancel_during_subagent():
    """父 cancel 时正在跑的子代理是否被取消；取消后是否仍执行工具。"""
    llm = ScriptLLM()
    ctx, _, ws = make_ctx({"execution": {"approval": "never"}}, llm=llm, record_tools=True)
    (ws / "seed.txt").write_text("seed", encoding="utf-8")
    prompt = "取消子代理"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "SUBSLOW"})]),
               m("父完成"))
    # 子代理先睡 1.0s，再调用 read_file
    llm.sub_script("SUBSLOW",
                   m("思考", delay=1.0,
                     calls=[tc("builtin__read_file", {"path": "seed.txt"})]),
                   m("子报告"))
    task = new_task(ctx, prompt)
    job = asyncio.create_task(ctx.loop.run(task["id"]))
    await asyncio.sleep(0.3)
    t_cancel = time.perf_counter()
    ok = ctx.loop.cancel(task["id"])
    alive_after_cancel = not job.done()
    await asyncio.wait_for(job, timeout=5)
    ev = ctx.bus.history(task["id"])
    cancelled_at = next((e["seq"] for e in ev if e["event"] == "cancelled"), None)
    tools = ctx.tools.executed
    tools_after = [x for x in tools if x["t"] > t_cancel]
    status = ctx.sessions.get_task(task["id"]).get("status")
    emit("t6_cancel_during_subagent", bool(ok) and alive_after_cancel,
         f"cancel() 返回={ok}，调用后 run 协程仍存活={alive_after_cancel}；"
         f"cancelled seq={cancelled_at}，取消后仍执行工具 {len(tools_after)} 次 {[x['name'] for x in tools_after]}；"
         f"最终 status={status}")


# ===================================================================== t7
async def t7_cancel_during_llm():
    """await LLM 期间 cancel：是否 Task.cancel 掉协程、取消延迟多大。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm)
    prompt = "LLM 等待取消"
    llm.script(prompt, m("慢回答", delay=1.2), m("不应到达"))
    task = new_task(ctx, prompt)
    job = asyncio.create_task(ctx.loop.run(task["id"]))
    await asyncio.sleep(0.2)
    t0 = time.perf_counter()
    ctx.loop.cancel(task["id"])
    t_return = time.perf_counter() - t0
    done_now = job.done()
    await asyncio.wait_for(job, timeout=5)
    t_finish = time.perf_counter() - t0
    status = ctx.sessions.get_task(task["id"]).get("status")
    emit("t7_cancel_during_llm", done_now,
         f"cancel() 耗时 {t_return*1000:.1f}ms 后 run 协程已完成={done_now}，"
         f"实际停止耗时 {t_finish:.2f}s（≈LLM 剩余等待）；status={status}；"
         f"runner.py:202-214 只置 flag，无 Task.cancel()")


# ===================================================================== t8
async def t8_cancel_during_approval():
    """审批挂起期间 cancel 是否释放等待、且不执行工具。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "sensitive"}}, llm=llm, record_tools=True)
    prompt = "审批取消"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "SUBAPPROVE"})]),
               m("父完成"))
    llm.sub_script("SUBAPPROVE", m("子完成"))
    task = new_task(ctx, prompt)
    job = asyncio.create_task(ctx.loop.run(task["id"]))
    await asyncio.sleep(0.5)  # 等审批挂起
    pending = ctx.sessions.pending_approvals(task["id"])
    ctx.loop.cancel(task["id"])
    await asyncio.wait_for(job, timeout=5)
    ev = ctx.bus.history(task["id"])
    resolved = [e for e in ev if e["event"] == "approval_resolved"]
    emit("t8_cancel_during_approval", len(pending) >= 1 and len(resolved) >= 1
         and not ctx.tools.executed,
         f"挂起审批={len(pending)}，approval_resolved={len(resolved)}"
         f"（status={resolved[-1]['data']['status'] if resolved else '-'}），"
         f"取消后工具执行次数={len(ctx.tools.executed)}，子代理 LLM 调用={llm.sub_calls}")


# ===================================================================== t9
async def t9_cancel_lost_in_tail():
    """收尾 reflect 阶段 cancel：是否被 completed/task_done 覆盖（取消丢失）。"""
    brain = StubBrain(reflect_delay=0.6)
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm, brain=brain)
    prompt = "收尾取消"
    llm.script(prompt, m("步骤完成"))
    task = new_task(ctx, prompt)
    job = asyncio.create_task(ctx.loop.run(task["id"]))
    await asyncio.wait_for(brain.reflect_entered.wait(), timeout=5)
    ok = ctx.loop.cancel(task["id"])
    await asyncio.wait_for(job, timeout=5)
    ev = ctx.bus.history(task["id"])
    names = [e["event"] for e in ev]
    status = ctx.sessions.get_task(task["id"]).get("status")
    emit("t9_cancel_lost_in_tail", status == "cancelled",
         f"cancel()={ok}（reflect 进行中），事件尾部={names[-5:]}，最终 status={status}"
         f"（cancelled 后仍 emit memory/task_done 且状态被 completed 覆盖）")


# ===================================================================== t10
async def t10_resume():
    """supervised 暂停后 resume：步骤接续、计划保留、计费不重置、上下文是否续接。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"mode": "supervised", "approval": "never"}},
                         steps=["第一步", "第二步"], llm=llm)
    prompt = "恢复测试"
    llm.script(prompt, m("第一步结果"), m("第二步结果"))
    task = new_task(ctx, prompt, playbook="two-step")
    await ctx.loop.run(task["id"])
    paused = ctx.sessions.get_task(task["id"])
    plan_paused = [s["status"] for s in paused["plan"]]
    cost1 = [c for c in ctx.orc.cost_tasks() if c["task_id"] == task["id"]][0]

    ok = await ctx.loop.resume(task["id"])
    await asyncio.sleep(0.1)
    for _ in range(100):
        t = ctx.sessions.get_task(task["id"])
        if t.get("status") in ("completed", "failed", "cancelled"):
            break
        await asyncio.sleep(0.02)
    final = ctx.sessions.get_task(task["id"])
    cost2 = [c for c in ctx.orc.cost_tasks() if c["task_id"] == task["id"]][0]
    ev = ctx.bus.history(task["id"])
    resumed_steps = [e["data"]["index"] for e in ev if e["event"] == "step_start"]
    msgs = llm.parent_messages.get(prompt) or []
    last_user = "\n".join(str(x.get("content") or "") for x in (msgs[-1] if msgs else []) if x.get("role") == "user")
    context_carried = "第一步结果" in last_user
    emit("t10_resume", ok and final.get("status") == "completed" and paused["paused_at_step"] == 1,
         f"暂停时 status={paused['status']} paused_at_step={paused['paused_at_step']} plan={plan_paused}；"
         f"resume()={ok}；step_start 序列={resumed_steps}；最终 status={final.get('status')}；"
         f"calls {cost1['calls']}→{cost2['calls']}，usd {cost1['usd']:.6f}→{cost2['usd']:.6f}（累加不重置）；"
         f"计划 output 保留={[s['output'] for s in final['plan']]}；"
         f"resume 后 LLM 消息数={len(msgs[-1]) if msgs else 0}，含上一步输出={context_carried}")


# ===================================================================== t11
async def t11_budget():
    """超预算：emit error、停止、不反思、不 task_done、状态 failed。"""
    brain = StubBrain()
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm, brain=brain)
    prompt = "预算超限"
    llm.script(prompt, m("第一次回答", delay=0.05), m("不应到达"))
    task = new_task(ctx, prompt, budget_usd=0.000001)
    await ctx.loop.run(task["id"])
    t = ctx.sessions.get_task(task["id"])
    ev = ctx.bus.history(task["id"])
    errors = [e["data"].get("message") for e in ev if e["event"] == "error"]
    done = any(e["event"] == "task_done" for e in ev)
    emit("t11_budget", t.get("status") == "failed" and bool(errors) and not done
         and brain.reflect_calls == 0,
         f"status={t.get('status')} error={errors} task_done={done} reflect_calls={brain.reflect_calls} "
         f"calls={[c for c in ctx.orc.cost_tasks() if c['task_id']==task['id']][0]['calls']}")


# ===================================================================== t12
WHITELIST: dict[str, set[str]] = {
    "task_start": {"id", "title", "mode", "playbook"},
    "round_start": {"round", "step", "total_steps"},
    "step_start": {"index", "total", "title"},
    "assistant_delta": {"text"},
    "assistant_message": {"content", "round"},
    "tool_call": {"id", "name", "arguments", "origin", "inputSchema", "round", "step"},
    "tool_result": {"id", "name", "content", "is_error", "duration_ms", "started_at", "origin"},
    "approval_required": {"id", "tool", "arguments", "reason"},
    "approval_resolved": {"id", "status"},
    "plan": {"steps"},
    "stage_done": {"index", "title", "output"},
    "subagent_start": {"agent", "task"},
    "subagent_done": {"agent", "report"},
    "worktree": {"path", "reused"},
    "paused": {"step", "next", "reason"},
    "cancelled": {"id"},
    "cost": set(),
    "memory": {"path"},
    "tools_ready": {"count", "names"},
    "task_done": {"id", "steps", "final"},
    "error": {"message"},
    "heartbeat": set(),
}


async def t12_event_contract():
    """事件名白名单 / 字段完整性 / SSE 终态关流。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never"}}, llm=llm)
    prompt = "事件契约"
    llm.script(prompt, m("带工具", calls=[tc("builtin__read_file", {"path": "missing.txt"})]), m("完成"))
    task = new_task(ctx, prompt)
    await ctx.loop.run(task["id"])
    ev = ctx.bus.history(task["id"])
    problems: list[str] = []
    for e in ev:
        name, data = e["event"], e["data"]
        if name not in WHITELIST:
            problems.append(f"非白名单 {name}")
            continue
        missing = WHITELIST[name] - set(data)
        if missing:
            problems.append(f"{name} 缺字段 {sorted(missing)}")
        if not isinstance(e.get("task_id"), str) or not isinstance(e.get("seq"), int):
            problems.append(f"{name} 缺 task_id/seq")
    # SSE：终态后必须关流
    got: list[str] = []
    try:
        async def consume():
            async for item in ctx.bus.stream(task["id"], 0):
                got.append(item["event"])
        await asyncio.wait_for(consume(), timeout=3)
        closed = got[-1] == "task_done"
    except asyncio.TimeoutError:
        closed = False
    terms = [e["event"] for e in ev if e["event"] in ("task_done", "error", "paused", "cancelled")]
    emit("t12_event_contract", not problems and closed and len(terms) == 1,
         f"事件数={len(ev)}，问题={problems or '无'}；终态序列={terms}；SSE 最后事件={got[-1] if got else '-'}，关流={closed}；"
         f"names={sorted(set(e['event'] for e in ev))}")


# ===================================================================== t13
def t13_dsml():
    """DSML 剥离：全角/半角混合、正文含字面量是否误删。"""
    cases = {
        "半角块": "前文<tool_call>read_file</tool_call>后文",
        "全角块": "前文<｜｜DSML｜｜ calls> x </｜｜DSML｜｜ calls>后文",
        "混合零散": "A<|DSML|>B<｜｜DSML｜｜tool_calls>C</｜｜DSML｜｜ tool_calls>D",
        "正文讨论标签": "文档里写 <tool_call> 会被误删吗？再看 <function_calls> 示例",
        "代码块": "示例：\n```xml\n<tool_call>\n{name: read}\n</tool_call>\n```\n以上是错误写法",
        "正常文本": "普通中文回答，没有任何标记。",
    }
    out = {k: _common.strip_dsml(v) for k, v in cases.items()}
    literal_lost = "会被误删吗" not in out["正文讨论标签"]
    code_lost = "{name: read}" not in out["代码块"]
    normal_ok = out["正常文本"] == cases["正常文本"]
    fullwidth_stripped = "DSML" not in out["全角块"]
    halfwidth_stripped = "tool_call" not in out["半角块"]
    emit("t13_dsml", normal_ok and not literal_lost and not code_lost and fullwidth_stripped,
         f"正常文本保留={normal_ok}；半角块已剥离={halfwidth_stripped}；全角块已剥离={fullwidth_stripped}；"
         f"正文标签讨论被删={literal_lost}；代码块内容被删={code_lost}；结果={out}")


# ===================================================================== t14
async def t14_brain_inject_truncate():
    """inject 8000 截断：中文/UTF-8 是否被切坏、是否切在结构中间。"""
    tmp = Path(tempfile.mkdtemp(prefix="review_d_brain_"))
    ws = tmp / "workspace"
    (ws / "brain" / "principles").mkdir(parents=True)
    (ws / "brain" / "reflections").mkdir(parents=True)
    (ws / "brain" / "projects" / "proj").mkdir(parents=True)
    for i in range(20):
        text = f"---\ntitle: 原则{i}\n---\n" + ("中文原则内容测试。" * 200)
        (ws / "brain" / "principles" / f"p{i:02d}.md").write_text(text, encoding="utf-8")
    for i in range(6):
        text = f"---\ntitle: 反思{i}\n---\n## 教训\n" + ("反思教训中文内容。" * 120)
        (ws / "brain" / "reflections" / f"r{i}.md").write_text(text, encoding="utf-8")
    for i in range(6):
        text = f"---\ntitle: 项目{i}\n---\n" + ("项目笔记中文内容。" * 100)
        (ws / "brain" / "projects" / "proj" / f"n{i}.md").write_text(text, encoding="utf-8")
    bus = EventBus(tmp / "runtime")
    ctx = Context(BASE_CFG, bus, ScriptLLM())
    ctx.runtime_dir = tmp / "runtime"
    ctx.workspace = ws
    ctx.config = lambda: BASE_CFG
    brain = mk_brain(ctx)
    text = brain.inject(str(ws / "projects" / "proj"), "测试")
    ok_utf8 = True
    try:
        text.encode("utf-8").decode("utf-8")
    except UnicodeError:
        ok_utf8 = False
    broken_char = "\ufffd" in text
    tail = text[-30:]
    emit("t14_brain_inject_truncate", len(text) <= 8000 and ok_utf8 and not broken_char,
         f"长度={len(text)}（上限 8000），UTF-8 可编解码={ok_utf8}，含替换符={broken_char}，"
         f"末尾 30 字={tail!r}（切点可能落在 ###/wikilink 中间）")


# ===================================================================== t15
async def t15_brain_reflect_and_path():
    """reflect LLM 失败降级 + 路径穿越拦截 + index.json 落盘。"""
    tmp = Path(tempfile.mkdtemp(prefix="review_d_brain2_"))
    ws = tmp / "workspace"
    (ws / "brain" / "principles").mkdir(parents=True)
    (ws / "brain" / "principles" / "fix-root-causes.md").write_text(
        "---\ntitle: 修根因\n---\n先复现再修。", encoding="utf-8")

    class BoomLLM:
        async def chat(self, messages):
            raise RuntimeError("stub down")

        async def chat_with_usage(self, messages, tools=None):
            raise RuntimeError("stub down")

        async def health(self):
            return {"ok": False}

    bus = EventBus(tmp / "runtime")
    ctx = Context(BASE_CFG, bus, BoomLLM())
    ctx.runtime_dir = tmp / "runtime"
    ctx.workspace = ws
    ctx.config = lambda: BASE_CFG
    brain = mk_brain(ctx)
    task = {"id": "t_x", "title": "修 bug", "prompt": "修复失败", "plan": [{"index": 1}]}
    rel = await brain.reflect(task, "已修复")
    body = brain.read(rel) if rel else None
    index_ok = (tmp / "runtime" / "brain" / "index.json").exists()
    safety = {
        "..": brain.read("../etc/passwd"),
        "绝对": brain.read("/etc/passwd"),
        "写穿越": brain.write("../x.md", "x"),
        "盘符": brain.write("C:/x.md", "x"),
        "空段": brain.write("a//b.md", "x"),
    }
    blocked = all(v in (None, False) for v in safety.values())
    emit("t15_brain_reflect_and_path", bool(rel) and body is not None
         and "## 教训" in body and blocked and index_ok,
         f"reflect 返回={rel}，降级文件含「## 教训」={'## 教训' in (body or '')}，"
         f"index.json={index_ok}，路径穿越全拦截={blocked} 明细={safety}")


# ===================================================================== t16
async def t16_llm_and_redaction():
    """LLM 客户端静态事实 + 事件日志脱敏。"""
    import inspect

    from core.llm import LLMClient
    src = inspect.getsource(LLMClient)
    has_retry = "retry" in src.lower()
    has_timeout = "timeout=180" in src.replace(" ", "")
    stream_used_in_loop = "chat_stream" in (HARNESS / "modules/loop/runner.py").read_text(encoding="utf-8")

    tmp = Path(tempfile.mkdtemp(prefix="review_d_redact_"))
    bus = EventBus(tmp)
    bus.emit("t1", "assistant_message", {"content": "key=sk-abcdefghijklmnopqrstuvwxyz"})
    bus.emit("t1", "tool_call", {"id": "c", "name": "n", "arguments": {"api_key": "sk-real-key"},
                                 "origin": "builtin", "inputSchema": {}, "round": 1, "step": 1})
    bus.emit("t1", "error", {"message": "Authorization: Bearer sk-zzzzzzzzzzzzzzzz"})
    lines = (tmp / "events" / f"{util.now()[:10]}.ndjson").read_text(encoding="utf-8").splitlines()
    blob = "\n".join(lines)
    leaked = "sk-abcdefghijklmnopqrstuvwxyz" in blob or "sk-real-key" in blob or "sk-zzzzzzzzzzzzzzzz" in blob
    emit("t16_llm_and_redaction", (not has_retry) and has_timeout and (not stream_used_in_loop) and not leaked,
         f"LLM 有重试={has_retry}，固定 timeout=180={has_timeout}，loop 使用 chat_stream={stream_used_in_loop}；"
         f"NDJSON 明文泄漏={leaked}（脱敏按 key 名与 sk- 正则，content 内 sk- 前缀 7 字符保留）")


# ===================================================================== t17
async def t17_same_file_write_race():
    """两个子代理并发写同一文件：是否有冲突检测/锁。"""
    llm = ScriptLLM()
    ctx, _, ws = make_ctx({"execution": {"approval": "never"}}, llm=llm)
    prompt = "写冲突"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "W1"}),
                        tc("subagent__delegate", {"task": "W2"})]),
               m("完成"))
    llm.sub_script("W1",
                   m(delay=0.0, calls=[tc("builtin__write_file", {"path": "shared.txt", "content": "AAAA"})]),
                   m("W1 done"))
    llm.sub_script("W2",
                   m(delay=0.0, calls=[tc("builtin__write_file", {"path": "shared.txt", "content": "BBBB"})]),
                   m("W2 done"))
    task = new_task(ctx, prompt)
    await ctx.loop.run(task["id"])
    content = (ws / "shared.txt").read_text(encoding="utf-8") if (ws / "shared.txt").exists() else ""
    ev = ctx.bus.history(task["id"])
    results = [e["data"] for e in ev if e["event"] == "tool_result"]
    emit("t17_same_file_write_race", content in ("AAAA", "BBBB"),
         f"两子代理同 root={ws} 写 shared.txt，最终内容={content!r}（后写覆盖，无锁/无冲突检测）；"
         f"delegate 结果条目={len(results)}，均 is_error={[r['is_error'] for r in results]}")


async def t18_parallel_delegate_approvals():
    """approval=sensitive 时两个并行 delegate 是否同时挂起两条审批（需人工各点一次）。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "sensitive"}}, llm=llm)
    prompt = "并行审批"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "P1"}),
                        tc("subagent__delegate", {"task": "P2"})]),
               m("完成"))
    llm.sub_script("P1", m("P1 报告"))
    llm.sub_script("P2", m("P2 报告"))
    task = new_task(ctx, prompt)
    job = asyncio.create_task(ctx.loop.run(task["id"]))
    await asyncio.sleep(0.6)
    pending = ctx.sessions.pending_approvals(task["id"])
    tools_pending = [p["tool"] for p in pending]
    for item in pending:  # 模拟人工各批一次
        ctx.sessions.resolve_approval(item["id"], "approved")
    await asyncio.wait_for(job, timeout=5)
    ev = ctx.bus.history(task["id"])
    starts = [e for e in ev if e["event"] == "subagent_start"]
    emit("t18_parallel_delegate_approvals", len(pending) >= 2,
         f"同一轮两条 delegate 同时挂起审批={len(pending)} 条 {tools_pending}；"
         f"全部批准后 subagent_start={len(starts)}，父任务 status={ctx.sessions.get_task(task['id']).get('status')}"
         f"（tools.registry.py:269 sensitive(delegate)=True，并发即并发弹窗）")


async def t19_double_resume():
    """同一 paused 任务连续两次 resume：是否双开、重复计费、重复 task_done。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"mode": "supervised", "approval": "never"}},
                         steps=["s1", "s2"], llm=llm)
    prompt = "双resume"
    llm.script(prompt, m("r1"), m("r2"), m("r3"))
    task = new_task(ctx, prompt, playbook="pb")
    await ctx.loop.run(task["id"])
    a = await ctx.loop.resume(task["id"])
    b = await ctx.loop.resume(task["id"])
    await asyncio.sleep(0.6)
    tk = ctx.sessions.get_task(task["id"])
    ev = ctx.bus.history(task["id"])
    done_count = sum(1 for e in ev if e["event"] == "task_done")
    steps = [e["data"]["index"] for e in ev if e["event"] == "step_start"]
    cost = [c for c in ctx.orc.cost_tasks() if c["task_id"] == task["id"]][0]
    emit("t19_double_resume", done_count <= 1,
         f"两次 resume 返回 {a}/{b}，step_start 序列={steps}，task_done 次数={done_count}，"
         f"LLM 调用={cost['calls']} 次（第二步被跑两遍 r2/r3），status={tk['status']}；"
         f"runner.py:216-228 无「已在运行」互斥")


async def t20_subagent_overspend():
    """子代理是否受父预算约束（子代理 4 轮均不 budget_check）。"""
    llm = ScriptLLM()
    ctx, _, _ = make_ctx({"execution": {"approval": "never", "max_rounds": 6}}, llm=llm)
    prompt = "预算穿透"
    llm.script(prompt,
               m(calls=[tc("subagent__delegate", {"task": "BURN"})]),
               m("父完成"))
    calls = [tc("builtin__read_file", {"path": "no.txt"}) for _ in range(4)]
    llm.sub_script("BURN", *[m("burn", calls=[c]) for c in calls])
    budget = 0.000035
    task = new_task(ctx, prompt, budget_usd=budget)
    await ctx.loop.run(task["id"])
    row = [c for c in ctx.orc.cost_tasks() if c["task_id"] == task["id"]][0]
    ev = ctx.bus.history(task["id"])
    errors = [e["data"]["message"] for e in ev if e["event"] == "error"]
    emit("t20_subagent_overspend", row["usd"] <= budget,
         f"预算={budget:.6f} USD，实际={row['usd']:.6f} USD（{row['calls']} 次调用，超出 {row['usd']/budget:.1f}x），"
         f"exceeded={row['exceeded']}，error={errors}；subagent.py 全程无 record 后的 budget_check")


CASES = {
    "t1": t1_delegate_parallel,
    "t2": t2_subagent_bypass_semaphore,
    "t3": t3_semaphore_global,
    "t4": t4_nested_delegate_blocked,
    "t5": t5_subagent_failure_continue,
    "t6": t6_cancel_during_subagent,
    "t7": t7_cancel_during_llm,
    "t8": t8_cancel_during_approval,
    "t9": t9_cancel_lost_in_tail,
    "t10": t10_resume,
    "t11": t11_budget,
    "t12": t12_event_contract,
    "t13": t13_dsml,
    "t14": t14_brain_inject_truncate,
    "t15": t15_brain_reflect_and_path,
    "t16": t16_llm_and_redaction,
    "t17": t17_same_file_write_race,
    "t18": t18_parallel_delegate_approvals,
    "t19": t19_double_resume,
    "t20": t20_subagent_overspend,
}


async def main(selected: list[str]) -> int:
    names = selected or list(CASES)
    for name in names:
        fn = CASES[name]
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            emit(name, False, f"实验异常：{type(exc).__name__}: {exc}")
    bad = [r for r in RESULTS if not r[1]]
    print(f"\n汇总：{len(RESULTS)} 例，PASS {len(RESULTS)-len(bad)}，异常/风险 {len(bad)}")
    for case, ok, _ in RESULTS:
        if not ok:
            print(f"  - {case}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
