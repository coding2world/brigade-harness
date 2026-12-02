"""AgentLoop：Brigade Harness v2 的主循环（系统心脏）。

严格实现 ``core.protocols.LoopRunner`` 的 ``run / cancel / resume / is_cancelled``。
运行期依赖一律经 ``ctx`` 取得（capabilities / brain / orc / tools / sessions / llm / bus / emit），
只 import ``core`` 与标准库，不 import 任何其它 ``modules.*``。
"""
from __future__ import annotations

import asyncio
import difflib
import json
import re
from pathlib import Path
from typing import Any, Callable

from core import answer_cache, undo as undo_store, util
from core.context import Context
from core.protocols import LoopRunner

from . import _common
from .subagent import run_subagent

# 后台任务强引用，防止 resume 派生的协程被 GC 提前回收
_KEEP_ALIVE: set = set()


def _strip_process_meta(text: str) -> str:
    """去掉步骤输出里的过程话术（“按 playbooks/… 第 N 步执行”、throughput checkpoint）。"""
    lines = str(text or "").splitlines()
    kept = [
        line for line in lines
        if not re.match(r"^\s*(按 .*playbooks/.*第 \d+ 步执行|throughput checkpoint\s*[:：])", line)
    ]
    return "\n".join(kept).strip()


def _assemble_final(outputs: list[str], last_title: str = "") -> str:
    """拼最终答复：过滤过程话术；末步是润色/改写，或本身是完整交付时只用它。"""
    clean = [_strip_process_meta(o) for o in outputs if str(o or "").strip()]
    clean = [o for o in clean if o]
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    last = clean[-1]
    if re.search(r"unslop|rewrite|polish|润色|改写|重写", last_title or "", re.I):
        return last
    if len(last) >= 240:
        return last
    return "\n\n".join(clean)


def _clean_title(text: Any, limit: int = 80) -> str:
    """计划标题：去 Markdown 标记、压空白、截断，避免把整段 prompt 塞进右栏。"""
    raw = str(text or "")
    raw = re.sub(r"```.*?```", " ", raw, flags=re.S)
    raw = re.sub(r"[`*_>#\[\]]+", "", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    if len(raw) > limit:
        return raw[:limit].rstrip() + "…"
    return raw


def _parse_titles(text: str) -> list[str]:
    """从模型回复里取第一段 JSON 字符串数组；失败返回 []。"""
    raw = text or ""
    start = raw.find("[")
    end = raw.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(raw[start : end + 1])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item).strip() for item in data if str(item).strip()]


class AgentLoop(LoopRunner):
    """任务主循环：上下文组装 → 计划 → 逐步骤多轮工具调用 → 收尾，全程事件驱动。"""

    def __init__(self, ctx: Context) -> None:
        self.ctx: Context = ctx
        self._cancelled: set[str] = set()
        self._sem: asyncio.Semaphore | None = None
        # task_id -> 正在运行的协程。cancel 时真正 cancel 掉，
        # 否则主循环仍会在 await LLM / await 审批里空转，返回后还继续执行工具。
        self._jobs: dict[str, asyncio.Task] = {}
        # 子代理共享同一 root 并行时的写互斥：写类工具串行，读类不受影响。
        self._write_lock = asyncio.Lock()
        # 子代理并发闸门（独立于主任务闸门），防止子代理绕过 max_concurrency 无限并发。
        self._sub_sem = asyncio.Semaphore(4)

    # ------------------------------------------------------------------ 基础设施
    def _emit(self, task_id: str, event: str, data: dict[str, Any]) -> None:
        """发事件；事件总线异常绝不影响主流程。"""
        try:
            self.ctx.emit(task_id, event, data)
        except Exception:  # noqa: BLE001
            pass

    def _emit_once(self, task_id: str, event: str, data: dict[str, Any]) -> None:
        """补发一次事件：若依赖方（如 orc.prepare / brain.reflect）已发出同样的事件则跳过。

        既保证任务书要求的事件一定存在，也避免兄弟模块自 emit 造成重复刷新。
        """
        try:
            for past in self.ctx.bus.history(task_id):
                if past.get("event") == event and past.get("data") == data:
                    return
        except Exception:  # noqa: BLE001
            pass
        self._emit(task_id, event, data)

    def _save(self, task: dict[str, Any]) -> None:
        """保存 Task；存储故障不阻断循环。"""
        try:
            self.ctx.sessions.save_task(task)
        except Exception:  # noqa: BLE001
            pass

    def _mark_status(self, task_id: str, status: str, error: str = "") -> None:
        """兜底时强制回写任务状态。"""
        try:
            task = self.ctx.sessions.get_task(task_id)
            if task:
                task["status"] = status
                if error:
                    task["error"] = error
                self._save(task)
        except Exception:  # noqa: BLE001
            pass

    def _semaphore(self) -> asyncio.Semaphore:
        """延迟创建并发闸门：run 全程 async with，限制同时运行的任务数。"""
        if self._sem is None:
            try:
                limit = int((self.ctx.config().get("execution") or {}).get("max_concurrency") or 3)
            except (TypeError, ValueError):
                limit = 3
            self._sem = asyncio.Semaphore(max(1, limit))
        return self._sem

    @staticmethod
    def _safe_str(fn: Callable[[], Any]) -> str:
        """调用同步能力方法并只接受 str；异常降级为空串。"""
        try:
            value = fn()
            return value if isinstance(value, str) else ""
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _safe_list(fn: Callable[[], Any]) -> list[dict[str, Any]]:
        """调用同步能力方法并只接受 dict 列表；异常降级为空列表。"""
        try:
            value = fn()
            return [dict(x) for x in value if isinstance(x, dict)] if isinstance(value, list) else []
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def _safe_titles(fn: Callable[[], Any]) -> list[str]:
        """调用 ``capabilities.steps``（契约返回 ``list[str]``），异常降级为空列表。"""
        try:
            value = fn()
            if not isinstance(value, list):
                return []
            return [str(t) for t in value if isinstance(t, (str, int, float))]
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def _build_system(playbook_ctx: str, skill_ctx: str, brain_ctx: str, principles: str) -> str:
        """组装 system 前缀，顺序固定：角色 → 剧本 → 技能 → 记忆 → 原则。"""
        blocks = [
            "你是 Brigade Harness 的自主 Agent。围绕目标自主使用工具推进，"
            "可逆操作自行完成，不可逆或高风险操作才请求确认；结论要可验证、简洁。"
            "工具调用只能通过标准 tool_calls 返回，严禁在正文里写 <|DSML|>、<｜｜DSML｜｜、"
            "<tool_call> 等伪标记；无需调用工具时直接用纯文本回答。",
        ]
        if playbook_ctx:
            blocks.append("## 剧本上下文\n" + playbook_ctx)
        if skill_ctx:
            blocks.append("## 技能上下文\n" + skill_ctx)
        if brain_ctx:
            blocks.append("## 记忆注入\n" + brain_ctx)
        if principles:
            blocks.append(principles)
        return "\n\n".join(blocks)

    def _playbook_skills(self, playbook: str) -> list[str]:
        """剧本正文里点名的技能名（按技能清单做整词匹配），最多取 4 个。"""
        try:
            cap = self.ctx.capabilities.by_name("playbook", playbook)
            body = str((cap or {}).get("body") or "")
            if not body:
                return []
            names = []
            for item in self.ctx.capabilities.list("skill") or []:
                name = str(item.get("name") or "")
                if not name:
                    continue
                escaped = re.escape(name)
                # 只认显式引用：**name** / `name` / "name skill"，
                # 避免正文里普通的 Plan / Feature 等词误注入技能
                patterns = (
                    r"\*\*`?" + escaped + r"`?\*\*",
                    r"`" + escaped + r"`",
                    r"(?<![A-Za-z0-9_-])" + escaped + r"\s+skill",
                )
                if any(re.search(pattern, body, re.I) for pattern in patterns):
                    names.append(name)
            return names[:4]
        except Exception:  # noqa: BLE001
            return []

    async def _tailored_titles(self, playbook: str, prompt: str, base: list[str]) -> list[str]:
        """用一次轻量 LLM 调用，把剧本步骤改写成贴合用户目标的阶段标题。

        失败/超时/数量对不上就回退原始步骤，绝不阻塞任务。
        """
        if not base:
            return base
        try:
            lines = "\n".join(f"{i + 1}. {title}" for i, title in enumerate(base))
            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是任务规划器。保留给定剧本的步骤顺序和数量，把用户目标写进每个阶段标题；"
                        "标题要具体、可执行、中文、不超过 40 字，不要照抄原句，不要解释。"
                        '只输出一个 JSON 数组，例如 ["...", "..."]。'
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"用户目标：{prompt[:500]}\n\n剧本步骤：\n{lines}\n\n"
                        f"输出 {len(base)} 个标题的 JSON 数组："
                    ),
                },
            ]
            resp = await asyncio.wait_for(self.ctx.llm.chat(messages), timeout=20)
            titles = _parse_titles(_common.content_of(resp))
            if len(titles) == len(base):
                return [title[:80] for title in titles]
        except Exception:  # noqa: BLE001  规划失败用原步骤
            pass
        return base

    def _sync_plan(self, task: dict[str, Any], task_id: str, plan: list[dict[str, Any]]) -> None:
        """把内存 Plan 同步到 Task 与 sessions.set_plan。"""
        task["plan"] = [dict(s) for s in plan]
        self._save(task)
        try:
            self.ctx.sessions.set_plan(task_id, [dict(s) for s in plan])
        except Exception:  # noqa: BLE001
            pass

    def _set_step(
        self,
        task: dict[str, Any],
        task_id: str,
        plan: list[dict[str, Any]],
        index: int,
        status: str,
        output: str = "",
    ) -> None:
        """标记某步骤 running / done 并持久化。"""
        plan[index]["status"] = status
        if output:
            plan[index]["output"] = output
        self._sync_plan(task, task_id, plan)

    def _always_allow(self, session_id: str) -> set[str]:
        """读取会话级 always_allow（审批状态为 always 时加入）。"""
        if not session_id:
            return set()
        try:
            sess = self.ctx.sessions.get(session_id) or {}
            return {str(x) for x in (sess.get("always_allow") or [])}
        except Exception:  # noqa: BLE001
            return set()

    def _remember_always(self, session_id: str, name: str) -> None:
        """把工具写入会话 always_allow，后续同类调用免审批。"""
        if not session_id:
            return
        try:
            sess = self.ctx.sessions.get(session_id) or {}
            allow = [str(x) for x in (sess.get("always_allow") or [])]
            if name not in allow:
                allow.append(name)
                self.ctx.sessions.update(session_id, {"always_allow": allow})
        except Exception:  # noqa: BLE001
            pass

    def _task_cost(self, task_id: str) -> dict[str, Any]:
        """取该任务的成本段（cost_tasks 里匹配），退化为全局 cost_summary。"""
        try:
            for row in self.ctx.orc.cost_tasks() or []:
                if isinstance(row, dict) and str(row.get("task_id") or "") == task_id:
                    return dict(row)
        except Exception:  # noqa: BLE001
            pass
        try:
            return dict(self.ctx.orc.cost_summary() or {})
        except Exception:  # noqa: BLE001
            return {}

    # ------------------------------------------------------------------ Protocol
    async def run(self, task_id: str, resume: bool = False) -> None:
        """``app.py`` 已用 ``asyncio.create_task`` 调用本方法，此处绝不再套 create_task。"""
        current = asyncio.current_task()
        if current is not None:
            self._jobs[task_id] = current
        try:
            async with self._semaphore():
                try:
                    await self._execute(task_id, resume)
                except asyncio.CancelledError:
                    # 外部取消（cancel 已 cancel 本协程）：收敛为 cancelled 终态，绝不向外抛
                    self._cancelled.add(task_id)
                    self._mark_status(task_id, "cancelled")
                    self._emit(task_id, "cancelled", {"id": task_id})
                except Exception as exc:  # noqa: BLE001  任何未捕获异常都收敛为 failed + error
                    self._mark_status(task_id, "failed", str(exc))
                    self._emit(task_id, "error", {"message": f"{type(exc).__name__}: {exc}"})
        finally:
            self._jobs.pop(task_id, None)

    def cancel(self, task_id: str) -> bool:
        """置取消标记并**真正取消**运行中的协程，避免只置状态后仍继续执行工具。"""
        try:
            task = self.ctx.sessions.get_task(task_id)
        except Exception:  # noqa: BLE001
            task = None
        if not task or str(task.get("status") or "") in ("completed", "failed", "cancelled"):
            return False
        self._cancelled.add(task_id)
        task["status"] = "cancelled"
        self._save(task)
        job = self._jobs.get(task_id)
        if job is not None and not job.done():
            # 打断 await LLM / await 审批；cancelled 事件由 run 的 CancelledError 分支统一发出
            job.cancel()
        else:
            self._emit(task_id, "cancelled", {"id": task_id})
        return True

    async def resume(self, task_id: str) -> bool:
        """仅 paused 任务可继续；同一任务已在运行时拒绝，避免双开导致步骤重跑与重复计费。"""
        try:
            task = self.ctx.sessions.get_task(task_id)
        except Exception:  # noqa: BLE001
            task = None
        if not task or str(task.get("status") or "") != "paused":
            return False
        existing = self._jobs.get(task_id)
        if existing is not None and not existing.done():
            return False
        self._cancelled.discard(task_id)
        job = asyncio.create_task(self.run(task_id, resume=True))
        self._jobs[task_id] = job  # 立即占位，堵住 create_task 到 run 登记之间的双开窗口
        _KEEP_ALIVE.add(job)
        job.add_done_callback(_KEEP_ALIVE.discard)
        return True

    def is_cancelled(self, task_id: str) -> bool:
        """查取消集合。"""
        return task_id in self._cancelled

    # ------------------------------------------------------------------ 主流程
    async def _execute(self, task_id: str, resume: bool) -> None:
        """任务书 02-E-loop.md 的 10 个步骤，异常由 ``run`` 统一兜底。"""
        task = self.ctx.sessions.get_task(task_id)
        if not task:
            self._emit(task_id, "error", {"message": "任务不存在"})
            return
        tid = str(task.get("id") or task_id)
        cfg = self.ctx.config()
        exec_cfg = cfg.get("execution") or {}
        mode = str(task.get("mode") or "standard")
        approval_policy = str(exec_cfg.get("approval") or "sensitive")
        exec_mode = str(exec_cfg.get("mode") or "auto")
        try:
            max_rounds = max(1, int(exec_cfg.get("max_rounds") or 12))
        except (TypeError, ValueError):
            max_rounds = 12

        # 1) status=running + task_start
        task["status"] = "running"
        if not resume or not task.get("started_at"):
            task["started_at"] = util.now()
        self._save(task)
        self._emit(tid, "task_start", {
            "id": tid,
            "title": str(task.get("title") or ""),
            "mode": mode,
            "playbook": task.get("playbook"),
        })

        # 3) manual 模式：直接暂停等待人工
        if exec_mode == "manual" and not resume:
            task["status"] = "paused"
            task["pause_reason"] = "manual"
            self._save(task)
            self._emit(tid, "paused", {"step": 0, "next": 1, "reason": "manual"})
            return

        # 3b) 答案缓存：同 prompt + 同 workspace + 同 git HEAD/dirty 指纹
        #     直接复用上次完成的 final，不再调模型；/fresh 或“重新调查”跳过。
        workspace = str(task.get("workspace") or self.ctx.workspace or "")
        prompt_text = str(task.get("prompt") or "")
        if (
            not resume
            and not task.get("fresh")
            and not task.get("worktree_project")
            and mode != "chat"
            and len(answer_cache.normalize_prompt(prompt_text)) >= 8
        ):
            fingerprint = answer_cache.workspace_fingerprint(workspace)
            if fingerprint:
                cache_key = answer_cache.make_key(prompt_text, workspace, mode, fingerprint)
                task["cache_fingerprint"] = fingerprint
                task["cache_key"] = cache_key
                self._save(task)
                entry = answer_cache.load(self.ctx.runtime_dir, cache_key)
                if (
                    entry
                    and entry.get("fingerprint") == fingerprint
                    and entry.get("workspace") == workspace
                    and entry.get("mode") == mode
                ):
                    await self._finish_cache_hit(task, tid, entry, cache_key, fingerprint)
                    return

        # 4) 上下文组装：自动匹配（剧本 + 技能）→ render / inject / principles → system 前缀
        #
        # 「自动匹配」只在用户没有显式指定时发生：
        # * 下拉选「自动」（playbook 空串）→ 路由剧本；选「不用」→ 发 __none__，不路由
        # * 技能空数组 = 自动，["__none__"] = 明确不用；非空数组 = 手动指定
        # * chat 模式不路由：纯对话不该被套上多阶段计划
        playbook = str(task.get("playbook") or "")
        explicit_none_pb = playbook == "__none__"
        if explicit_none_pb:
            playbook = ""
        skills = [str(s) for s in (task.get("skills") or []) if s]
        explicit_none_skills = "__none__" in skills
        if explicit_none_skills:
            skills = [s for s in skills if s != "__none__"]
        auto_pb = not playbook and not explicit_none_pb and mode != "chat"
        auto_sk = not skills and not explicit_none_skills and mode != "chat"
        if auto_pb or auto_sk:
            try:
                routed = await self.ctx.capabilities.route_plan(
                    str(task.get("prompt") or ""),
                    need_playbook=auto_pb,
                    need_skills=auto_sk,
                )
            except Exception:  # noqa: BLE001  路由失败不影响主链路
                routed = {"playbook": None, "skills": [], "source": "fallback"}
            if auto_pb:
                playbook = str(routed.get("playbook") or "")
            if auto_sk:
                skills = [str(s) for s in (routed.get("skills") or [])]
            task["skills"] = skills
            self._emit(tid, "route", {
                "playbook": playbook or None,
                "skills": skills,
                "auto": True,
                "auto_playbook": auto_pb,
                "auto_skills": auto_sk,
                "source": routed.get("source") or "fallback",
            })
        task["playbook"] = playbook or None
        task["skills"] = skills
        self._save(task)

        # 剧本正文里点名的技能（如 investigation 第 4 步的 unslop、why、architect）
        # 自动并进本次技能上下文；否则模型只能看到「Apply the unslop skill」却拿不到它的说明。
        if playbook and not explicit_none_skills:
            referenced = self._playbook_skills(playbook)
            added = [name for name in referenced if name not in skills]
            if added:
                skills.extend(added)
                task["skills"] = skills
                self._save(task)
                self._emit(tid, "route", {
                    "playbook": playbook or None,
                    "skills": skills,
                    "auto": False,
                    "auto_playbook": auto_pb,
                    "auto_skills": False,
                    "source": "playbook",
                })

        playbook_ctx = self._safe_str(
            lambda: self.ctx.capabilities.render([playbook])
        ) if playbook else ""
        skill_ctx = self._safe_str(lambda: self.ctx.capabilities.render(list(skills)))
        brain_ctx = ""
        mem_meta: dict[str, Any] = {}
        try:
            detail = getattr(self.ctx.brain, "inject_detail", None)
            if callable(detail):
                brain_ctx, mem_meta = detail(str(task.get("workspace") or ""), str(task.get("prompt") or ""))
            else:
                brain_ctx = self.ctx.brain.inject(
                    str(task.get("workspace") or ""), str(task.get("prompt") or "")
                )
        except Exception:  # noqa: BLE001  记忆故障不影响任务
            brain_ctx = ""
        if not isinstance(brain_ctx, str):
            brain_ctx = ""
        relevant = (mem_meta or {}).get("relevant") if isinstance(mem_meta, dict) else None
        paths = (mem_meta or {}).get("paths") if isinstance(mem_meta, dict) else None
        if isinstance(relevant, list) and relevant:
            path_list = [str(x) for x in (paths or []) if isinstance(x, str)]
            # 记忆不是“知道就行”：给模型完整记录路径，要求先读再复用
            brain_ctx += (
                "\n\n## 记忆使用\n"
                "本次命中与目标相关的历史反思。完整记录如下，先用 read_file 读取最相关的一条，"
                "再判断能否复用；不要只凭摘要就说“以前查过”：\n"
                + "".join(f"- `{p}`\n" for p in path_list[:5])
            )
            self._emit(tid, "memory_used", {
                "count": len(relevant),
                "titles": [str(x) for x in relevant[:5]],
                "paths": path_list[:5],
            })
        principles = self._safe_str(lambda: self.ctx.brain.principles(str(task.get("prompt") or "")))
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._build_system(playbook_ctx, skill_ctx, brain_ctx, principles)},
            {"role": "user", "content": str(task.get("prompt") or "")},
        ]

        # 5) Plan：steps(playbook) 或单步 prompt；set_plan + emit plan
        prompt_text = str(task.get("prompt") or "")
        step_titles = self._safe_titles(lambda: self.ctx.capabilities.steps(str(playbook))) if playbook else []
        if step_titles and playbook and not resume:
            # 把「剧本框架」和「用户这次的目标」融合成可读的阶段标题，
            # 而不是把剧本步骤原样抄进 TodoList
            step_titles = await self._tailored_titles(playbook, prompt_text, step_titles)
        if resume and isinstance(task.get("plan"), list) and len(task["plan"]) == len(step_titles):
            # 续跑沿用上次已经展示过的标题，避免计划面板文字跳变
            step_titles = [
                str(step.get("title") or base)
                for step, base in zip(task["plan"], step_titles)
            ]
        if not step_titles:
            step_titles = [_clean_title(prompt_text, 40) or "执行任务"]
        step_titles = [_clean_title(title, 80) for title in step_titles]
        plan: list[dict[str, Any]] = [
            {"index": i + 1, "title": str(t), "status": "pending", "output": ""}
            for i, t in enumerate(step_titles)
        ]
        # resume 时保留已完成步骤的状态/输出，避免计划面板与进度回退为 pending
        if resume:
            prior = {
                int(p.get("index")): p
                for p in (task.get("plan") or [])
                if isinstance(p, dict) and isinstance(p.get("index"), int)
            }
            for step in plan:
                old = prior.get(int(step["index"]))
                if old and str(old.get("status") or "") in ("done", "failed", "skipped"):
                    step["status"] = str(old["status"])
                    step["output"] = str(old.get("output") or "")
        self._sync_plan(task, tid, plan)
        # _sync_plan 经 sessions.set_plan 已 emit plan；这里用 _emit_once 兜底且避免重复
        self._emit_once(tid, "plan", {"steps": [dict(s) for s in plan]})

        # 6) orc.prepare：worktree 就绪 + 成本账本初始化
        try:
            prep = await self.ctx.orc.prepare(task) or {}
        except Exception:  # noqa: BLE001  prepare 失败不阻断（成本/隔离均降级）
            prep = {}
        task_root = str(prep.get("worktree_path") or task.get("workspace") or "")
        if prep.get("worktree_path"):
            self._emit_once(tid, "worktree", {
                "path": prep.get("worktree_path"),
                "reused": bool(prep.get("reused")),
            })
            task["worktree_path"] = prep.get("worktree_path")
            self._save(task)

        # 7) 工具面：definitions + discover + subagent__delegate；emit tools_ready
        raw_tools: list[dict[str, Any]] = []
        raw_tools.extend(self._safe_list(lambda: self.ctx.tools.definitions(mode)))
        try:
            raw_tools.extend(await self.ctx.tools.discover() or [])
        except Exception:  # noqa: BLE001  discover 失败不影响
            pass
        raw_tools.append(dict(_common.DELEGATE_TOOL))
        tools = _common.dedup_tools(raw_tools)
        by_name = {str(t.get("name") or ""): t for t in tools}
        self._emit(tid, "tools_ready", {
            "count": len(tools),
            "names": [str(t.get("name") or "") for t in tools],
        })
        # chat 定义为「纯对话不使用工具」：工具面事件照发，但不把工具交给模型
        openai_tools = [] if mode == "chat" else _common.to_openai_tools(tools)
        always_allow = self._always_allow(str(task.get("session_id") or ""))

        # 8) 逐步骤执行
        total = len(plan)
        try:
            start = int(task.get("paused_at_step") or 0) if resume else 0
        except (TypeError, ValueError):
            start = 0
        start = max(0, min(start, total))
        results: list[dict[str, Any]] = [
            dict(r) for r in (task.get("results") or []) if isinstance(r, dict)
        ]
        final_outputs: list[str] = [
            str(r.get("output") or "") for r in results if r.get("output")
        ]

        for idx in range(start, total):
            if self.is_cancelled(tid):
                return
            step = plan[idx]
            index = int(step["index"])
            title = str(step["title"])
            self._emit(tid, "step_start", {"index": index, "total": total, "title": title})
            self._set_step(task, tid, plan, idx, "running")
            task["current_step"] = index
            self._save(task)
            if total > 1:
                goal_hint = prompt_text[:120]
                rewrite_hint = ""
                if re.search(r"unslop|rewrite|polish|润色|改写|重写", title, re.I):
                    rewrite_hint = "这是改写/润色步骤：只输出改写后的完整正文，不要输出修改说明、差异清单或客套。"
                messages.append({
                    "role": "user",
                    "content": (
                        f"当前步骤 {index}/{total}：{title}。"
                        f"请围绕用户目标「{goal_hint}」完成该步骤；"
                        f"直接产出这一阶段的可交付结果，不要复述步骤指令或输出过程说明。{rewrite_hint}"
                    ),
                })

            step_text = ""
            exhausted = False
            for round_no in range(1, max_rounds + 1):
                if self.is_cancelled(tid):
                    return
                self._emit(tid, "round_start", {
                    "round": round_no, "step": index, "total_steps": total,
                })
                try:
                    message, usage = await self.ctx.llm.chat_with_usage(messages, openai_tools or None)
                except Exception as exc:  # noqa: BLE001  LLM 失败：emit error 并退出
                    task["status"] = "failed"
                    task["error"] = f"LLM 调用失败：{exc}"
                    task["final"] = step_text
                    self._save(task)
                    self._emit(tid, "error", {"message": f"LLM 调用失败：{exc}"})
                    return

                # 取消竞态：LLM 返回瞬间已被取消则立即收敛，避免 cancelled 终态后
                # 仍补发 cost / tool_call / tool_result（取消后不应再继续执行工具）。
                if self.is_cancelled(tid):
                    return

                # 成本：每次 LLM 后记账，再做预算闸门
                try:
                    self.ctx.orc.record_cost(tid, usage or {})
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.ctx.orc.budget_check(tid)
                except Exception:  # noqa: BLE001  超预算：cancel（标记集合）+ emit error 退出
                    self._cancelled.add(tid)
                    task["status"] = "failed"
                    task["error"] = "预算超限"
                    task["final"] = step_text
                    self._save(task)
                    self._emit(tid, "error", {"message": "预算超限"})
                    return

                # 正文：剥离 DSML 伪标记，只认 message["tool_calls"] 为真实工具调用
                raw_content = _common.content_of(message)
                content = _strip_process_meta(_common.strip_dsml(raw_content))
                calls = _common.normalize_calls(message)
                # 模型把工具调用写进正文（DeepSeek 全角 DSML）导致无可读文本时，
                # 追加一条「禁止工具标记」的提示重试一次，尽量拿到纯文本回答。
                if not content and not calls and _common.looks_like_dsml(raw_content):
                    try:
                        retry_messages = list(messages) + [{
                            "role": "user",
                            "content": "请直接用纯文本回答上面的问题，不要输出任何工具调用、"
                                       "DSML 标记或 XML 标签。",
                        }]
                        m2, u2 = await self.ctx.llm.chat_with_usage(retry_messages, None)
                        try:
                            self.ctx.orc.record_cost(tid, u2 or {})
                        except Exception:  # noqa: BLE001
                            pass
                        content = _common.strip_dsml(_common.content_of(m2))
                    except Exception:  # noqa: BLE001  重试失败则保留空文本兜底
                        content = ""
                assistant = dict(message) if isinstance(message, dict) else {"role": "assistant", "content": content}
                assistant["role"] = "assistant"
                assistant["content"] = content
                if calls:
                    assistant["tool_calls"] = _common.as_openai_tool_calls(calls)
                else:
                    assistant.pop("tool_calls", None)
                messages.append(assistant)
                if content:
                    self._emit(tid, "assistant_message", {"content": content, "round": round_no})
                    step_text = content
                if not calls:
                    break  # 该步完成

                # 同一轮多个 tool_call 并行执行，结果按 tool_call_id 回填
                round_results = await self._execute_calls(
                    tid, calls, by_name, task_root, mode, approval_policy,
                    str(task.get("session_id") or ""), always_allow, index, round_no,
                )
                for call, result in zip(calls, round_results):
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": str(result.get("content") or ""),
                    })
            else:
                exhausted = True

            if exhausted:
                # 达到最大轮次：emit error，但把已有 content 作为结果保存
                output = step_text or "(达到最大轮次，无文本输出)"
                results.append({"step": index, "title": title, "output": output})
                task["results"] = results
                task["final"] = _assemble_final(final_outputs + [output], step_titles[-1] if step_titles else "")
                task["status"] = "failed"
                task["error"] = "达到最大轮次"
                self._save(task)
                self._emit(tid, "error", {"message": "达到最大轮次"})
                return

            output = step_text or "(无文本输出)"
            self._emit(tid, "stage_done", {"index": index, "title": title, "output": output})
            self._set_step(task, tid, plan, idx, "done", output)
            results.append({"step": index, "title": title, "output": output})
            final_outputs.append(output)
            task["results"] = results
            self._save(task)

            # supervised：还有后续步骤时暂停等人工确认
            if exec_mode == "supervised" and idx + 1 < total:
                task["status"] = "paused"
                task["paused_at_step"] = idx + 1
                task["pause_reason"] = "supervised"
                self._save(task)
                self._emit(tid, "paused", {
                    "step": index,
                    "next": idx + 2,
                    "reason": "supervised",
                })
                return

        # 9) 全部完成：reflect(memory) → cost → task_done → orc.finish
        # 取消竞态：reflect 是 await LLM 的慢操作，期间可能被 cancel。每步前检查，
        # 避免 cancelled 之后仍写 completed、补发 cost/task_done（会把终态覆盖回去）。
        if self.is_cancelled(tid):
            return
        final = _assemble_final(final_outputs, step_titles[-1] if step_titles else "")
        try:
            note = await self.ctx.brain.reflect(task, final)
        except Exception:  # noqa: BLE001
            note = ""
        if self.is_cancelled(tid):
            return
        self._emit_once(tid, "memory", {"path": str(note or "")})

        task["status"] = "completed"
        task["completed_at"] = util.now()
        task["final"] = final
        self._save(task)
        self._cache_save(task, final)
        self._emit(tid, "cost", self._task_cost(tid))
        self._emit(tid, "task_done", {"id": tid, "steps": total, "final": final})
        try:
            await self.ctx.orc.finish(task)
        except Exception:  # noqa: BLE001
            pass

    async def _finish_cache_hit(
        self,
        task: dict[str, Any],
        tid: str,
        entry: dict[str, Any],
        cache_key: str,
        fingerprint: str,
    ) -> None:
        """命中缓存：不调模型，直接写 final/plan 并发终态事件。"""
        final = str(entry.get("final") or "")
        head = fingerprint.split(":")[1][:8] if fingerprint.count(":") >= 2 else ""
        plan = [{"index": 1, "title": "复用上次结论", "status": "done", "output": final}]
        task.update({
            "status": "completed",
            "completed_at": util.now(),
            "final": final,
            "plan": plan,
            "results": [{"step": 1, "title": "复用上次结论", "output": final}],
            "cached_from": str(entry.get("task_id") or ""),
            "cache_key": cache_key,
            "cache_fingerprint": fingerprint,
            "error": "",
        })
        self._save(task)
        self._emit(tid, "cache_hit", {
            "from_task_id": str(entry.get("task_id") or ""),
            "title": str(entry.get("title") or ""),
            "saved_at": str(entry.get("saved_at") or ""),
            "head": head,
        })
        self._emit(tid, "plan", {"steps": plan})
        self._emit(tid, "assistant_message", {"content": final, "round": 0, "cached": True})
        self._emit(tid, "cost", {
            "budget_usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "usd": 0.0, "calls": 0, "exceeded": False,
        })
        self._emit(tid, "task_done", {"id": tid, "steps": 1, "final": final})
        try:
            await self.ctx.orc.finish(task)
        except Exception:  # noqa: BLE001
            pass

    def _cache_save(self, task: dict[str, Any], final: str) -> None:
        """任务完成后写缓存；指纹用任务开始时的快照，避免把已改过的仓库当成旧状态。"""
        try:
            if not final or len(final.strip()) < 20:
                return
            if task.get("worktree_project") or str(task.get("mode") or "") == "chat":
                return
            workspace = str(task.get("workspace") or self.ctx.workspace or "")
            prompt_text = str(task.get("prompt") or "")
            fingerprint = str(task.get("cache_fingerprint") or "")
            if not fingerprint:
                fingerprint = answer_cache.workspace_fingerprint(workspace)
            if not fingerprint:
                return
            key = str(task.get("cache_key") or "")
            if not key:
                key = answer_cache.make_key(prompt_text, workspace, str(task.get("mode") or ""), fingerprint)
            answer_cache.save(self.ctx.runtime_dir, key, {
                "task_id": str(task.get("id") or ""),
                "title": str(task.get("title") or ""),
                "prompt": prompt_text,
                "workspace": workspace,
                "mode": str(task.get("mode") or ""),
                "fingerprint": fingerprint,
                "saved_at": util.now(),
                "final": final,
            })
        except Exception:  # noqa: BLE001  缓存失败不影响任务
            pass

    def _snapshot_write(self, task_root: str, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """write_file 执行前读取原内容；越界/过大/非文本则放弃撤销。"""
        if name != "builtin__write_file":
            return None
        rel = str(arguments.get("path") or "").strip()
        if not rel:
            return None
        try:
            base = Path(task_root or self.ctx.workspace).resolve()
            target = (base / rel).resolve()
            if not util.within(target, base):
                return None
            if target.is_file() and target.stat().st_size > 2_000_000:
                return None
            before = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
            return {
                "path": target.relative_to(base).as_posix(),
                "before": before,
                "base": str(base),
                "abs_path": str(target),
            }
        except Exception:  # noqa: BLE001
            return None

    def _attach_undo(self, task_id: str, result: dict[str, Any], snapshot: dict[str, Any]) -> None:
        """写入成功后生成 diff + 撤销记录，挂在 tool_result 上。"""
        try:
            base = Path(snapshot["base"])
            rel = str(snapshot["path"])
            target = (base / rel).resolve()
            if not util.within(target, base):
                return
            after = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            before = snapshot.get("before")
            if before == after:
                return
            diff = "\n".join(difflib.unified_diff(
                (before or "").splitlines(),
                after.splitlines(),
                fromfile="a/" + rel,
                tofile="b/" + rel,
                lineterm="",
            ))
            truncated = len(diff) > 16000
            if truncated:
                diff = diff[:16000] + "\n… diff 已截断"
            added = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
            removed = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---"))
            undo_id = undo_store.save(self.ctx.runtime_dir, task_id, {
                "task_id": task_id,
                "path": rel,
                "abs_path": str(target),
                "before": before,
                "after": after,
                "call_id": str(result.get("call_id") or ""),
                "tool": str(result.get("name") or ""),
                "created_at": util.now(),
            })
            result["undo"] = {
                "id": undo_id,
                "path": rel,
                "diff": diff,
                "added": added,
                "removed": removed,
                "truncated": truncated,
                "existed": before is not None,
            }
        except Exception:  # noqa: BLE001  撤销记录失败不影响写入
            pass

    # ------------------------------------------------------------------ 工具执行
    async def _execute_calls(
        self,
        task_id: str,
        calls: list[dict[str, Any]],
        by_name: dict[str, dict[str, Any]],
        task_root: str,
        mode: str,
        approval_policy: str,
        session_id: str,
        always_allow: set[str],
        index: int,
        round_no: int,
    ) -> list[dict[str, Any]]:
        """同一轮的多个 tool_call 用 ``asyncio.gather`` 并行，结果按原顺序返回。"""
        async def one(call: dict[str, Any]) -> dict[str, Any]:
            name = str(call.get("name") or "")
            call_id = str(call.get("id") or util.uid("call_"))
            arguments = dict(call.get("arguments") or {})
            definition = by_name.get(name) or {}
            origin = str(definition.get("origin") or _common.origin_of(name))
            schema = _common.schema_of(name, by_name)
            started_at = util.now()

            # 审批：敏感工具且策略为 sensitive / always；always_allow 命中则放行
            try:
                sensitive = bool(self.ctx.tools.sensitive(name))
            except Exception:  # noqa: BLE001
                sensitive = False
            needs_approval = (
                sensitive
                and approval_policy in ("sensitive", "always")
                and name not in always_allow
            )
            approved = True
            if needs_approval:
                request = {
                    "id": util.uid("a_"),
                    "task_id": task_id,
                    "session_id": session_id,
                    "tool": name,
                    "arguments": dict(arguments),
                    "reason": f"敏感工具 {name} 需要人工确认",
                    "status": "pending",
                    "created_at": util.now(),
                    "resolved_at": "",
                }
                try:
                    decision = await self.ctx.sessions.request_approval(request) or {}
                except Exception:  # noqa: BLE001  审批通道故障按拒绝处理，避免误执行
                    decision = {"status": "denied"}
                status = str(decision.get("status") or "denied")
                if status == "always":
                    self._remember_always(session_id, name)
                    always_allow.add(name)
                    status = "approved"
                approved = status != "denied"

            self._emit(task_id, "tool_call", {
                "id": call_id,
                "name": name,
                "arguments": dict(arguments),
                "origin": origin,
                "inputSchema": schema,
                "round": round_no,
                "step": index,
            })

            if not approved:
                # 拒绝：不执行工具，直接回填 is_error=True 结果
                result: dict[str, Any] = {
                    "call_id": call_id,
                    "name": name,
                    "content": "用户拒绝执行",
                    "is_error": True,
                    "duration_ms": 0,
                    "started_at": started_at,
                    "origin": origin,
                    "arguments": dict(arguments),
                }
            elif name == _common.DELEGATE_NAME:
                # 子代理：独立并发闸门 + 超时 + 预算 + 写锁，失败不炸主循环
                report, sub_error = await self._run_subagent_guarded(
                    task_id, arguments, list(by_name.values()), task_root, mode,
                    session_id, always_allow,
                )
                result = {
                    "call_id": call_id,
                    "name": name,
                    "content": str(report or ""),
                    "is_error": bool(sub_error),
                    "duration_ms": 0,
                    "started_at": started_at,
                    "origin": "builtin",
                    "arguments": dict(arguments),
                }
            else:
                undo_before = self._snapshot_write(task_root, name, arguments)
                payload = {"id": call_id, "name": name, "arguments": dict(arguments)}
                try:
                    raw = await self.ctx.tools.execute(payload, root=task_root or None)
                except Exception as exc:  # noqa: BLE001  执行异常转成 is_error 结果
                    raw = {
                        "call_id": call_id,
                        "name": name,
                        "content": f"{type(exc).__name__}: {exc}",
                        "is_error": True,
                        "duration_ms": 0,
                        "started_at": started_at,
                        "origin": origin,
                        "arguments": dict(arguments),
                    }
                result = _common.normalize_result(raw, call_id, name, origin, arguments)
                if undo_before is not None and not result.get("is_error"):
                    self._attach_undo(task_id, result, undo_before)

            # tool_result 事件字段严格按契约 §2：id（=call_id）/name/content/...
            result_event = {
                "id": str(result.get("call_id") or call_id),
                "name": str(result.get("name") or name),
                "content": str(result.get("content") or ""),
                "is_error": bool(result.get("is_error")),
                "duration_ms": int(result.get("duration_ms") or 0),
                "started_at": str(result.get("started_at") or started_at),
                "origin": str(result.get("origin") or origin),
            }
            if isinstance(result.get("undo"), dict):
                result_event["undo"] = result["undo"]
            self._emit(task_id, "tool_result", result_event)
            return result

        return list(await asyncio.gather(*(one(call) for call in calls)))

    async def _run_subagent_guarded(
        self,
        task_id: str,
        arguments: dict[str, Any],
        tools: list[dict[str, Any]],
        task_root: str,
        mode: str,
        session_id: str,
        always_allow: set[str],
    ) -> tuple[str, bool]:
        """执行一个子代理，返回 ``(报告, 是否出错)``。

        - 同轮多个 delegate 调用经 ``_execute_calls`` 的 gather 并行进入这里；
        - ``_sub_sem`` 限流，防止子代理绕过主任务 ``max_concurrency``；
        - ``wait_for`` 超时兜底，避免单个子代理卡死拖住整轮；
        - 失败/超时收敛为错误报告（``is_error=True``），不影响父任务继续。
        """
        exec_cfg = self.ctx.config().get("execution") or {}
        try:
            timeout = float(exec_cfg.get("subagent_timeout") or 180)
        except (TypeError, ValueError):
            timeout = 180.0
        try:
            rounds = max(1, int(arguments.get("rounds") or exec_cfg.get("subagent_rounds") or 4))
        except (TypeError, ValueError):
            rounds = 4
        try:
            budget = float(arguments.get("budget_usd") or exec_cfg.get("subagent_budget_usd") or 0)
        except (TypeError, ValueError):
            budget = 0.0

        try:
            async with self._sub_sem:
                report = await asyncio.wait_for(
                    run_subagent(
                        self.ctx, task_id, arguments, tools, task_root, mode,
                        approval={
                            "task_id": task_id,
                            "session_id": session_id,
                            "policy": str(exec_cfg.get("approval") or "sensitive"),
                            "always_allow": always_allow,
                        },
                        rounds=rounds,
                        budget_usd=budget,
                        write_lock=self._write_lock,
                    ),
                    timeout=timeout,
                )
            return str(report or ""), False
        except asyncio.TimeoutError:
            return f"子代理执行超时（{timeout:.0f}s），已终止。", True
        except asyncio.CancelledError:
            raise  # 父任务被取消时，子代理随之取消
        except Exception as exc:  # noqa: BLE001
            return f"子代理执行失败：{type(exc).__name__}: {exc}", True
