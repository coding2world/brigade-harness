"""REST + SSE 路由聚合层。

只调用各模块的公开接口（ctx.capabilities / brain / tools / orc / sessions / marketplace / loop），
不 import 任何 modules.*，保证解耦。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import StreamingResponse

from core import config as core_config
from core import undo as undo_store
from core import util
from core.context import Context


def build_router(ctx: Context) -> APIRouter:
    api = APIRouter(prefix="/api")
    background: set[asyncio.Task] = set()

    def spawn(coro: Any) -> None:
        """持有后台任务强引用，避免被 GC 提前回收。"""
        job = asyncio.create_task(coro)
        background.add(job)
        job.add_done_callback(background.discard)

    def need(obj: Any, name: str) -> Any:
        if obj is None:
            raise HTTPException(503, f"模块 {name} 未加载")
        return obj

    # ---------------------------------------------------------------- 基础
    @api.get("/health")
    async def health() -> dict[str, Any]:
        """健康自检：同时暴露「监听在哪、是否对外、解释器开没开」。

        前端用 exposure 字段渲染「仅本机 / 局域网可访问」徽章；
        管理员一眼就能看出这台实例是不是正敞在同网段上。
        """
        bind = dict(getattr(ctx, "server_bind", {}) or {})
        lan = bool(bind.get("lan"))
        return {
            "ok": True,
            "service": "brigade-harness",
            "version": "2.0.0",
            "root": str(ctx.root),
            "server": bind,
            "exposure": {
                "lan": lan,
                "label": "局域网可访问" if lan else "仅本机",
                "warning": "未启用鉴权，同网段任何设备均可访问" if lan else "",
            },
            "execution": {"allow_interpreters": core_config.allow_interpreters()},
        }

    @api.get("/bootstrap")
    async def bootstrap() -> dict[str, Any]:
        cfg = ctx.config()
        caps = ctx.capabilities
        sess = ctx.sessions
        return {
            "config": core_config.safe_config(cfg),
            "stats": caps.stats() if caps else {},
            "sessions": sess.list() if sess else [],
            "modes": sess.modes() if sess else [],
            "workspaces": sess.workspaces() if sess else [],
            "plugins": caps.plugins() if caps else [],
            "mcp": ctx.tools.servers() if ctx.tools else [],
            "tools_count": len(ctx.tools.definitions()) if ctx.tools else 0,
            "llm": {"model": cfg["llm"]["model"], "api_key_set": bool(cfg["llm"]["api_key"])},
        }

    @api.get("/config")
    async def get_config() -> dict[str, Any]:
        return core_config.safe_config(ctx.config())

    @api.post("/config")
    async def post_config(patch: dict[str, Any] = Body(...)) -> dict[str, Any]:
        llm = patch.get("llm")
        if isinstance(llm, dict):
            key = llm.get("api_key")
            # 掩码/空值表示「不修改」，绝不能把掩码写回
            if key is None or key == "" or (isinstance(key, str) and ("..." in key or set(key) == {"*"})):
                llm.pop("api_key", None)
            if not llm:
                patch.pop("llm", None)
        core_config.save(patch)
        return core_config.safe_config(ctx.config())

    @api.get("/llm/health")
    async def llm_health() -> dict[str, Any]:
        return await ctx.llm.health()

    @api.post("/llm/health")
    async def llm_health_test(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """按设置页当前表单值试连（不写配置）；空字段回落到已保存配置。"""
        override: dict[str, Any] = {}
        for key in ("provider", "base_url", "api_key", "model"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                override[key] = value.strip()
        if override.get("provider") not in (None, "openai", "anthropic"):
            override.pop("provider", None)
        return await ctx.llm.health(override)

    @api.get("/modes")
    async def modes() -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").modes()

    # ------------------------------------------------------------ workspaces
    @api.get("/workspaces")
    async def workspaces() -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").workspaces()

    @api.post("/workspaces")
    async def add_workspace(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        path = (payload.get("path") or "").strip()
        if not path:
            raise HTTPException(400, "path 不能为空")
        try:
            return need(ctx.sessions, "sessions").add_workspace(path, payload.get("name", ""))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, str(exc))

    @api.delete("/workspaces/{wid}")
    async def remove_workspace(wid: str) -> dict[str, Any]:
        return {"ok": need(ctx.sessions, "sessions").remove_workspace(wid)}

    # ---------------------------------------------------------- capabilities
    @api.get("/capabilities")
    async def list_capabilities(kind: str | None = None, query: str = "") -> list[dict[str, Any]]:
        return need(ctx.capabilities, "capabilities").list(kind, query=query)

    @api.post("/capabilities/reload")
    async def reload_capabilities() -> dict[str, Any]:
        return await need(ctx.capabilities, "capabilities").reload()

    @api.post("/capabilities")
    async def create_capability(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        kind = payload.get("kind", "skill")
        name = (payload.get("name") or "").strip()
        if not util.safe_name(name):
            raise HTTPException(400, "名称非法")
        return need(ctx.capabilities, "capabilities").write(
            kind, name, payload.get("description", ""), payload.get("body", "")
        )

    @api.put("/capabilities")
    async def update_capability(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return await create_capability(payload)

    @api.delete("/capabilities/{cid:path}")
    async def delete_capability(cid: str) -> dict[str, Any]:
        if ":" not in cid:
            raise HTTPException(400, "id 格式应为 kind:name")
        kind, name = cid.split(":", 1)
        return {"ok": need(ctx.capabilities, "capabilities").delete(kind, name)}

    @api.get("/capabilities/{cid:path}")
    async def get_capability(cid: str) -> dict[str, Any]:
        cap = need(ctx.capabilities, "capabilities").get(cid)
        if not cap:
            raise HTTPException(404, "能力不存在")
        return cap

    @api.get("/plugins")
    async def plugins() -> list[dict[str, Any]]:
        return need(ctx.capabilities, "capabilities").plugins()

    # ----------------------------------------------------------- marketplace
    @api.get("/marketplaces")
    async def marketplaces() -> list[dict[str, Any]]:
        return need(ctx.marketplace, "marketplace").list_marketplaces()

    @api.post("/marketplaces")
    async def add_marketplace(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        source = (payload.get("source") or "").strip()
        if not source:
            raise HTTPException(400, "source 不能为空")
        return need(ctx.marketplace, "marketplace").add_marketplace(source)

    @api.delete("/marketplaces/{mid}")
    async def remove_marketplace(mid: str) -> dict[str, Any]:
        return {"ok": need(ctx.marketplace, "marketplace").remove_marketplace(mid)}

    @api.get("/marketplace/catalog")
    async def catalog(query: str = "", marketplace: str = "") -> list[dict[str, Any]]:
        return need(ctx.marketplace, "marketplace").catalog(query, marketplace)

    @api.post("/marketplace/install")
    async def install(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return need(ctx.marketplace, "marketplace").install(payload)

    @api.post("/plugins/{pid:path}/toggle")
    async def toggle_plugin(pid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        return need(ctx.marketplace, "marketplace").toggle(pid, bool(payload.get("enabled", True)))

    @api.delete("/plugins/{pid:path}")
    async def uninstall_plugin(pid: str) -> dict[str, Any]:
        return {"ok": need(ctx.marketplace, "marketplace").uninstall(pid)}

    # ------------------------------------------------------------------ tools
    @api.get("/tools")
    async def tools(mode: str = "standard") -> list[dict[str, Any]]:
        executor = need(ctx.tools, "tools")
        return executor.definitions(mode) + await executor.discover()

    @api.get("/mcp/servers")
    async def mcp_servers() -> list[dict[str, Any]]:
        return need(ctx.tools, "tools").servers()

    @api.post("/mcp/servers")
    async def save_mcp_server(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        name = (payload.get("name") or "").strip()
        if not util.safe_name(name):
            raise HTTPException(400, "名称非法")
        return need(ctx.tools, "tools").save_server(name, payload.get("config") or {})

    @api.delete("/mcp/servers/{file_name}")
    async def delete_mcp_server(file_name: str) -> dict[str, Any]:
        return {"ok": need(ctx.tools, "tools").delete_server(file_name)}

    # ------------------------------------------------------------------ brain
    @api.get("/brain/notes")
    async def brain_notes(scope: str = "all") -> list[dict[str, Any]]:
        return need(ctx.brain, "brain").notes(scope)

    @api.get("/brain/note")
    async def brain_note(path: str) -> dict[str, Any]:
        content = need(ctx.brain, "brain").read(path)
        if content is None:
            raise HTTPException(404, "笔记不存在")
        return {"path": path, "content": content}

    @api.post("/brain/note")
    async def write_brain_note(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        ok = need(ctx.brain, "brain").write(payload.get("path", ""), payload.get("content", ""))
        return {"ok": ok}

    @api.delete("/brain/note")
    async def delete_brain_note(path: str) -> dict[str, Any]:
        return {"ok": need(ctx.brain, "brain").delete(path)}

    @api.post("/brain/reflect")
    async def reflect(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        tid = payload.get("task_id", "")
        task = need(ctx.sessions, "sessions").get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        path = await need(ctx.brain, "brain").reflect(task, task.get("final") or "")
        return {"path": path}

    @api.get("/brain/checkup")
    async def checkup(scope: str = "all") -> dict[str, Any]:
        return need(ctx.brain, "brain").checkup(scope)

    @api.get("/brain/index")
    async def brain_index() -> dict[str, Any]:
        return need(ctx.brain, "brain").index()

    # --------------------------------------------------------------- sessions
    @api.get("/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").list()

    @api.post("/sessions")
    async def create_session(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        return need(ctx.sessions, "sessions").create(payload or {})

    @api.get("/sessions/{sid}")
    async def get_session(sid: str) -> dict[str, Any]:
        sess = need(ctx.sessions, "sessions").get(sid)
        if not sess:
            raise HTTPException(404, "会话不存在")
        return sess

    @api.patch("/sessions/{sid}")
    async def update_session(sid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        sess = need(ctx.sessions, "sessions").update(sid, payload)
        if not sess:
            raise HTTPException(404, "会话不存在")
        return sess

    @api.delete("/sessions/{sid}")
    async def delete_session(sid: str) -> dict[str, Any]:
        return {"ok": need(ctx.sessions, "sessions").delete(sid)}

    @api.get("/sessions/{sid}/tasks")
    async def session_tasks(sid: str) -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").list_tasks(sid)

    # ------------------------------------------------------------------ tasks
    @api.post("/chat")
    async def chat(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        prompt = str(payload.get("prompt") or "").strip()
        if not prompt:
            raise HTTPException(400, "prompt 不能为空")
        sessions = need(ctx.sessions, "sessions")

        # 只接受白名单字段：避免客户端注入 status/plan/results/worktree_path 等内部状态
        allowed = {
            "mode", "playbook", "skills", "budget_usd", "worktree_project",
            "max_rounds", "max_concurrency", "approval", "title", "workspace", "fresh",
        }
        extra: dict[str, Any] = {key: payload[key] for key in allowed if key in payload}

        sid = str(payload.get("session_id") or "").strip()
        if sid:
            if sessions.get(sid) is None:
                raise HTTPException(404, "会话不存在")
        else:
            sess = sessions.create(
                {
                    "title": str(extra.pop("title", "") or prompt[:30])[:60],
                    "workspace": extra.pop("workspace", ""),
                    "mode": extra.get("mode", "standard"),
                    "playbook": extra.get("playbook"),
                    "skills": extra.get("skills", []),
                }
            )
            sid = sess["id"]
        # workspace 只用于新建会话决定 root，不进 task（防止注入任意目录）
        extra.pop("workspace", None)

        task = sessions.create_task({**extra, "session_id": sid, "prompt": prompt})
        loop = need(ctx.loop, "loop")
        spawn(loop.run(task["id"]))
        return task

    @api.get("/tasks")
    async def list_tasks(session_id: str | None = None) -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").list_tasks(session_id)

    @api.get("/tasks/{tid}")
    async def get_task(tid: str) -> dict[str, Any]:
        task = need(ctx.sessions, "sessions").get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        return task

    @api.post("/tasks/{tid}/resume")
    async def resume_task(tid: str) -> dict[str, Any]:
        ok = await need(ctx.loop, "loop").resume(tid)
        if not ok:
            raise HTTPException(400, "任务不存在或不在暂停状态")
        return {"ok": True}

    @api.post("/tasks/{tid}/cancel")
    async def cancel_task(tid: str) -> dict[str, Any]:
        ok = need(ctx.loop, "loop").cancel(tid)
        if not ok:
            raise HTTPException(400, "任务不存在或已结束")
        return {"ok": True}

    @api.delete("/tasks/{tid}")
    async def delete_task(tid: str) -> dict[str, Any]:
        return {"ok": need(ctx.sessions, "sessions").delete_task(tid)}

    @api.get("/tasks/{tid}/plan")
    async def task_plan(tid: str) -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").plan(tid)

    @api.get("/tasks/{tid}/events")
    async def task_events(tid: str, limit: int = 2000) -> list[dict[str, Any]]:
        """历史事件：刷新后回放工具卡、多轮回复（redacted NDJSON）。"""
        return ctx.bus.read_task_events(tid, limit=limit)

    @api.post("/tasks/{tid}/undo/{uid}")
    async def undo_write(tid: str, uid: str, force: bool = False) -> dict[str, Any]:
        """把一次 write_file 恢复到写入前；文件已变化时需 force=1。"""
        task = need(ctx.sessions, "sessions").get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        root = str(task.get("worktree_path") or task.get("workspace") or ctx.workspace)
        try:
            return undo_store.restore(ctx.runtime_dir, tid, uid, root, force=force)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/tasks/{tid}/stream")
    async def task_stream(tid: str, after_seq: int = 0) -> StreamingResponse:
        if not ctx.sessions or not ctx.sessions.get_task(tid):
            raise HTTPException(404, "任务不存在")

        async def generate():
            async for event in ctx.bus.stream(tid, after_seq):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    # -------------------------------------------------------------- approvals
    @api.get("/approvals")
    async def approvals(task_id: str | None = None) -> list[dict[str, Any]]:
        return need(ctx.sessions, "sessions").pending_approvals(task_id)

    @api.post("/approvals/{aid}")
    async def resolve_approval(aid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        status = payload.get("status", "approved")
        if status not in ("approved", "denied", "always"):
            raise HTTPException(400, "status 只能是 approved/denied/always")
        return need(ctx.sessions, "sessions").resolve_approval(
            aid, status, remember=bool(payload.get("remember", False))
        )

    # ----------------------------------------------------------------- orders
    @api.get("/orders")
    async def list_orders() -> list[dict[str, Any]]:
        return need(ctx.orc, "orchestration").list_orders()

    @api.post("/orders")
    async def create_order(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return need(ctx.orc, "orchestration").create_order(payload)

    @api.get("/orders/mise")
    async def mise() -> dict[str, Any]:
        sessions = need(ctx.sessions, "sessions")
        return need(ctx.orc, "orchestration").mise(sessions.list_tasks())

    @api.get("/orders/{oid}")
    async def get_order(oid: str) -> dict[str, Any]:
        order = need(ctx.orc, "orchestration").get_order(oid)
        if not order:
            raise HTTPException(404, "order 不存在")
        return order

    @api.post("/orders/{oid}/advance")
    async def advance_order(oid: str) -> dict[str, Any]:
        return need(ctx.orc, "orchestration").advance(oid)

    # ------------------------------------------------------------------- cost
    @api.get("/cost/summary")
    async def cost_summary() -> dict[str, Any]:
        return need(ctx.orc, "orchestration").cost_summary()

    @api.get("/cost/tasks")
    async def cost_tasks() -> list[dict[str, Any]]:
        return need(ctx.orc, "orchestration").cost_tasks()

    # --------------------------------------------------------------- worktree
    @api.get("/worktree/projects")
    async def worktree_projects() -> list[dict[str, Any]]:
        return need(ctx.orc, "orchestration").worktree_projects()

    @api.get("/worktree/{tid}")
    async def worktree_status(tid: str) -> dict[str, Any]:
        return await need(ctx.orc, "orchestration").status_worktree(tid)

    @api.post("/worktree/{tid}/merge")
    async def worktree_merge(tid: str, message: str = "") -> dict[str, Any]:
        return await need(ctx.orc, "orchestration").merge_worktree(tid, message)

    @api.delete("/worktree/{tid}")
    async def worktree_cleanup(tid: str) -> dict[str, Any]:
        return {"ok": await need(ctx.orc, "orchestration").cleanup_worktree(tid)}

    # ------------------------------------------------------------- playbooks
    @api.get("/playbooks/{name}/steps")
    async def playbook_steps(name: str) -> dict[str, Any]:
        caps = need(ctx.capabilities, "capabilities")
        cap = caps.by_name("playbook", name)
        if not cap:
            raise HTTPException(404, "剧本不存在")
        return {"name": name, "steps": caps.steps(cap["id"])}

    # ------------------------------------------------------------- schedules
    @api.get("/schedules/status")
    async def schedules_status() -> dict[str, Any]:
        return need(ctx.scheduler, "scheduling").status()

    @api.get("/schedules")
    async def list_schedules() -> list[dict[str, Any]]:
        return need(ctx.scheduler, "scheduling").list()

    @api.post("/schedules")
    async def create_schedule(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return need(ctx.scheduler, "scheduling").create(payload)

    @api.put("/schedules")
    async def update_schedule(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        sid = (payload.get("id") or "").strip()
        if not sid:
            raise HTTPException(400, "缺少 id")
        return need(ctx.scheduler, "scheduling").update(sid, payload)

    @api.post("/schedules/{sid}/toggle")
    async def toggle_schedule(sid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return need(ctx.scheduler, "scheduling").toggle(sid, bool(payload.get("enabled")))

    @api.post("/schedules/{sid}/run")
    async def run_schedule(sid: str) -> dict[str, Any]:
        return await need(ctx.scheduler, "scheduling").run_now(sid)

    @api.get("/schedules/{sid}/history")
    async def schedule_history(sid: str) -> list[dict[str, Any]]:
        return need(ctx.scheduler, "scheduling").history(sid)

    @api.delete("/schedules/{sid}")
    async def delete_schedule(sid: str) -> dict[str, Any]:
        return {"ok": need(ctx.scheduler, "scheduling").delete(sid)}

    # ----------------------------------------------------------------- events
    @api.get("/events/ndjson")
    async def ndjson(day: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return ctx.bus.read_ndjson(day, limit)

    return api
