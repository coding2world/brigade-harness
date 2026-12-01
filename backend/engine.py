"""执行引擎：任务队列、剧本匹配、stage 流水线与事件总线。"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

import asyncio

from assets import get_asset, list_assets
from builtin_tools import call_builtin, set_task_root, tool_definitions
from config import ROOT, load_config, workspace_path
from cost import BudgetExceeded, get as get_cost, record as record_cost, start_task as start_cost
from hooks import emit_all
from llm import chat, chat_stream, chat_with_usage, tools_to_openai
from mcp_client import call_tool, discover_tools
from memory import append_reflection, inject_context
from principles import context_for as principle_context
from subagents import delegate as delegate_subagent
from subagents import tool_definitions as subagent_tools

TASKS_DIR = ROOT / ".runtime" / "tasks"
TASKS_DIR.mkdir(parents=True, exist_ok=True)


class EventBus:
    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue]] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._seq: dict[str, int] = {}
        self._max_history = 500

    def subscribe(self, task_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._queues.setdefault(task_id, []).append(q)
        return q

    def unsubscribe(self, task_id: str, q: asyncio.Queue) -> None:
        qs = self._queues.get(task_id, [])
        if q in qs:
            qs.remove(q)

    def emit(self, task_id: str, event: str, data: Any) -> None:
        seq = self._seq.get(task_id, 0) + 1
        self._seq[task_id] = seq
        message = {
            "event": event,
            "data": data,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "seq": seq,
        }
        history = self._history.setdefault(task_id, [])
        history.append(message)
        if len(history) > self._max_history:
            del history[: len(history) - self._max_history]
        for q in list(self._queues.get(task_id, [])):
            q.put_nowait(message)
        # NDJSON 事件日志（fire-and-forget，不阻塞主流程）
        try:
            asyncio.create_task(emit_all({**message, "task_id": task_id}))
        except RuntimeError:
            pass  # 无事件循环时忽略

    def history(self, task_id: str) -> list[dict[str, Any]]:
        return self._history.get(task_id, [])


bus = EventBus()
_cancelled: set[str] = set()
_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        limit = int(load_config()["execution"].get("max_concurrency", 3))
        _semaphore = asyncio.Semaphore(max(1, limit))
    return _semaphore


async def _run_with_limit(task_id: str, resume: bool = False) -> None:
    """带并发上限地执行任务。"""
    async with _get_semaphore():
        await execute_task(task_id, resume)


def cancel_task(task_id: str) -> bool:
    """标记任务取消。执行循环会在下一步开始前检查。"""
    task = get_task(task_id)
    if not task or task["status"] not in ("queued", "running", "paused"):
        return False
    _cancelled.add(task_id)
    task["status"] = "cancelled"
    task["cancelled_at"] = datetime.now().isoformat(timespec="seconds")
    save_task(task)
    bus.emit(task_id, "cancelled", {"id": task_id})
    return True


def delete_task(task_id: str) -> bool:
    path = _task_path(task_id)
    if path.exists():
        _cancelled.add(task_id)
        path.unlink()
        return True
    return False


def is_cancelled(task_id: str) -> bool:
    return task_id in _cancelled


def _task_path(task_id: str) -> Path:
    return TASKS_DIR / f"{task_id}.json"


def save_task(task: dict[str, Any]) -> None:
    _task_path(task["id"]).write_text(
        json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def get_task(task_id: str) -> dict[str, Any] | None:
    path = _task_path(task_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_tasks() -> list[dict[str, Any]]:
    tasks = []
    for path in sorted(TASKS_DIR.glob("*.json"), reverse=True):
        try:
            tasks.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return tasks


async def match_playbook_async(prompt: str) -> str | None:
    playbooks = list_assets("playbook")
    if not playbooks:
        return None
    catalog = "\n".join(f"- {p.name}: {p.description}" for p in playbooks)
    try:
        result = await chat(
            [
                {
                    "role": "system",
                    "content": "你是路由器。根据用户请求从下列剧本中选一个最合适的名字。只输出剧本名，不要解释。若无合适选项输出 none。",
                },
                {"role": "user", "content": f"可选剧本:\n{catalog}\n\n用户请求:\n{prompt}"},
            ]
        )
        name = str(result.get("content", "")).strip().lower().replace("`", "")
        for p in playbooks:
            if p.name.lower() == name or name.startswith(p.name.lower()):
                return p.name
        if name == "none":
            return None
    except Exception:  # noqa: BLE001
        pass
    lowered = prompt.lower()
    if any(k in lowered for k in ("bug", "报错", "修复", "错误")):
        return "bug-fix" if get_asset("playbook", "bug-fix") else playbooks[0].name
    if any(k in lowered for k in ("为什么", "调查", "怎么工作")):
        return "investigation" if get_asset("playbook", "investigation") else playbooks[0].name
    return playbooks[0].name


def _extract_steps(body: str) -> list[str]:
    """从剧本正文抽取编号步骤。"""
    steps: list[str] = []
    for line in body.splitlines():
        m = re.match(r"^\s*\d+[\.\)]\s*\*{0,2}(.+?)\*{0,2}\s*$", line)
        if m:
            step = re.sub(r"\*+", "", m.group(1)).strip()
            if len(step) > 3:
                steps.append(step)
    return steps[: load_config()["execution"]["max_steps"]]


async def _run_stage(task: dict[str, Any], stage: dict[str, Any], tools: list[dict[str, Any]]) -> str:
    """执行一个 stage：LLM 判断 + 工具调用循环。"""
    task_id = task["id"]
    bus.emit(task_id, "stage_start", {"name": stage["name"]})
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": stage["system"]},
        {"role": "user", "content": stage["prompt"]},
    ]
    final = ""
    all_tools = [t for t in tools if not t.get("_error")] + subagent_tools()
    openai_tools = tools_to_openai(all_tools)

    for round_index in range(8):  # 最多 8 轮工具调用
        # 无工具的第一轮用流式，给用户实时反馈；有工具时用普通调用（需要 tool_calls）
        if not openai_tools and round_index == 0:
            try:
                chunks = []
                async for delta_text in chat_stream(messages):
                    chunks.append(delta_text)
                    bus.emit(task_id, "delta", {"text": "".join(chunks), "chunk": delta_text})
                final = "".join(chunks)
                bus.emit(task_id, "stage_done", {"name": stage["name"], "output": final[:2000]})
                return final
            except Exception:  # noqa: BLE001
                # 流式失败则退回普通调用
                pass
        try:
            assistant, usage = await chat_with_usage(messages, openai_tools if openai_tools else None)
        except Exception as exc:  # noqa: BLE001
            bus.emit(task_id, "error", {"message": f"LLM 调用失败: {exc}"})
            return f"LLM 调用失败: {exc}"
        # 记账失败与 LLM 调用失败分开处理，不能混淆
        try:
            record_cost(task_id, usage)
        except BudgetExceeded as exc:
            bus.emit(task_id, "error", {"message": str(exc)})
            cancel_task(task_id)
            return f"预算超限：{exc}"
        except Exception as exc:  # noqa: BLE001
            bus.emit(task_id, "cost_error", {"message": f"成本记录失败: {exc}"})
        content = assistant.get("content") or ""
        if content:
            final = content
            bus.emit(task_id, "delta", {"text": content})
        tool_calls = assistant.get("tool_calls") or []
        if not tool_calls:
            break
        messages.append(assistant)
        for call in tool_calls:
            fn = call.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:  # noqa: BLE001
                args = {}
            bus.emit(task_id, "tool_call", {"name": name, "arguments": args})
            try:
                if name.startswith("subagent__"):
                    bus.emit(task_id, "subagent_start", {"agent": args.get("agent"), "task": str(args.get("task", ""))[:100]})
                    result = await delegate_subagent(
                        args.get("agent", "poteto-agent"),
                        str(args.get("task", "")),
                        str(args.get("context", "")),
                    )
                    bus.emit(task_id, "subagent_done", {"agent": args.get("agent"), "report": str(result)[:1000]})
                elif name.startswith("builtin__"):
                    result = await call_builtin(name, args)
                else:
                    result = await call_tool(name, args)
            except Exception as exc:  # noqa: BLE001
                result = f"工具调用失败: {exc}"
            bus.emit(task_id, "tool_result", {"name": name, "result": str(result)[:2000]})
            messages.append(
                {"role": "tool", "tool_call_id": call.get("id"), "content": str(result)}
            )
    bus.emit(task_id, "stage_done", {"name": stage["name"], "output": final[:2000]})
    return final


def _steps_for(task: dict[str, Any]) -> list[str]:
    playbook = get_asset("playbook", task["playbook"]) if task.get("playbook") else None
    return _extract_steps(playbook.body) if playbook else [task["prompt"]]


def _skill_context(task: dict[str, Any]) -> str:
    context = ""
    for skill_name in task.get("skills", []):
        skill = get_asset("skill", skill_name)
        if skill:
            context += f"\n\n## 技能 {skill.name}\n{skill.body}"
    return context


async def execute_task(task_id: str, resume: bool = False) -> None:
    """后台执行任务。resume=True 时从 paused_at_step 之后继续。"""
    task = get_task(task_id)
    if not task:
        return
    task["status"] = "running"
    if not resume:
        task["started_at"] = datetime.now().isoformat(timespec="seconds")
    save_task(task)
    if not resume:
        bus.emit(task_id, "task_start", {"id": task_id, "title": task["title"]})

    # 成本追踪
    start_cost(task_id, float(task.get("budget_usd") or 0))

    # manual 模式：创建后暂停，等待人工确认才开始
    mode = load_config()["execution"]["mode"]
    if mode == "manual" and not resume:
        task["status"] = "paused"
        task["paused_at_step"] = 0
        task["pause_reason"] = "manual"
        save_task(task)
        bus.emit(task_id, "paused", {"step": 0, "next": "(等待人工确认开始)", "reason": "manual"})
        return

    try:
        # 若指定了项目，创建独立 worktree
        if task.get("worktree_project") and not task.get("worktree_path"):
            from worktree import create as create_worktree
            wt = await create_worktree(task_id, task["worktree_project"])
            task["worktree_path"] = wt["path"]
            save_task(task)
            bus.emit(task_id, "worktree", {"path": wt["path"], "reused": wt["reused"]})

        tools = tool_definitions() + await discover_tools()
        bus.emit(task_id, "tools", {"count": len([t for t in tools if not t.get("_error")])})

        steps = _steps_for(task)
        skill_context = _skill_context(task)
        # 记忆闭环：把 brain 的长期约定、原则和最近教训注入上下文
        brain_context = inject_context()
        if brain_context:
            skill_context += "\n\n## 来自记忆（brain vault）\n" + brain_context
        # 按任务内容自动引用原则（pstack 机制）
        auto_principles = principle_context(task["prompt"] + " " + " ".join(_steps_for(task)))
        if auto_principles:
            skill_context += "\n\n" + auto_principles
        results = [r["output"] for r in task.get("results", [])]
        start = task.get("paused_at_step", 0) if resume else 0

        for index in range(start + 1, len(steps) + 1):
            if is_cancelled(task_id):
                return
            step = steps[index - 1]
            # 全部历史结论都带上；超过长度时保留首尾，中间截断
            history = "\n\n".join(results)
            if len(history) > 8000:
                history = history[:4000] + "\n\n...(中间省略)...\n\n" + history[-4000:]
            stage = {
                "name": f"step-{index}",
                "system": (
                    "你是一个严谨的工程 agent。按给定剧本步骤工作。"
                    "每条结论给出证据或标注为推测。拒绝不可验证的猜测。"
                    "可用工具通过 function calling 调用；没有工具就直接基于给定信息分析。"
                    + skill_context
                ),
                "prompt": f"任务: {task['prompt']}\n\n当前步骤 ({index}/{len(steps)}): {step}\n\n前面步骤的结论:\n" + (history or "(无)"),
            }
            task["current_step"] = index
            save_task(task)
            # 若任务绑定了 worktree，把工具的文件操作限制在该目录内
            task_root = task.get("worktree_path")
            set_task_root(Path(task_root) if task_root else None)
            output = await _run_stage(task, stage, tools)
            set_task_root(None)
            results.append(output)
            task["results"].append({"step": index, "title": step, "output": output})
            save_task(task)

            if mode == "supervised" and index < len(steps):
                task["status"] = "paused"
                task["paused_at_step"] = index
                save_task(task)
                bus.emit(task_id, "paused", {"step": index, "next": steps[index]})
                return

        final_result = "\n\n".join(results)
        note_path = await append_reflection(task, final_result)
        bus.emit(task_id, "memory", {"path": note_path})
        task["status"] = "completed"
        task["completed_at"] = datetime.now().isoformat(timespec="seconds")
        task["final"] = final_result
        save_task(task)
        cost_info = get_cost(task_id)
        if cost_info:
            bus.emit(task_id, "cost", cost_info)
        bus.emit(task_id, "task_done", {"id": task_id, "steps": len(steps)})
        _cancelled.discard(task_id)
    except Exception as exc:  # noqa: BLE001
        if is_cancelled(task_id):
            _cancelled.discard(task_id)
            return
        task["status"] = "failed"
        task["error"] = str(exc)
        save_task(task)
        bus.emit(task_id, "error", {"message": str(exc)})


async def resume_task(task_id: str) -> bool:
    task = get_task(task_id)
    if not task or task["status"] != "paused":
        return False
    asyncio.create_task(_run_with_limit(task_id, resume=True))
    return True


async def create_task(
    prompt: str,
    playbook: str | None = None,
    skills: list[str] | None = None,
    worktree_project: str | None = None,
    budget_usd: float = 0.0,
) -> dict[str, Any]:
    task_id = uuid.uuid4().hex[:12]
    matched = playbook or await match_playbook_async(prompt)
    task: dict[str, Any] = {
        "id": task_id,
        "title": prompt[:60],
        "prompt": prompt,
        "playbook": matched,
        "skills": skills or [],
        "worktree_project": worktree_project,
        "worktree_path": None,
        "budget_usd": budget_usd,
        "status": "queued",
        "current_step": 0,
        "results": [],
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_task(task)
    asyncio.create_task(_run_with_limit(task_id))
    return task


async def stream_events(task_id: str, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
    """SSE 事件流：先订阅再回放历史（按 seq 去重），避免竞态丢失。"""
    q = bus.subscribe(task_id)
    try:
        # 回放历史中 seq 大于客户端已有序号的事件
        for event in bus.history(task_id):
            if event.get("seq", 0) > after_seq:
                yield event
        while True:
            try:
                event = await asyncio.wait_for(q.get(), timeout=25)
                if event.get("seq", 0) <= after_seq:
                    continue  # 跳过历史中已回放的
                after_seq = event.get("seq", after_seq)
                yield event
                if event["event"] in ("task_done", "error", "paused", "cancelled"):
                    break
            except asyncio.TimeoutError:
                yield {"event": "heartbeat", "data": {}, "ts": datetime.now().isoformat(), "seq": after_seq}
    finally:
        bus.unsubscribe(task_id, q)
