"""Brigade 后端入口。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))

import assets  # noqa: E402
import builtin_tools  # noqa: E402
import config  # noqa: E402
import cost  # noqa: E402
import engine  # noqa: E402
import hooks  # noqa: E402
import llm  # noqa: E402
import mcp_client  # noqa: E402
import memory  # noqa: E402
import orders  # noqa: E402
import subagents  # noqa: E402
import worktree  # noqa: E402

app = FastAPI(title="Brigade API", version="0.1.0")


class ConfigPatch(BaseModel):
    patch: dict[str, Any]


class ChatRequest(BaseModel):
    prompt: str
    playbook: str | None = None
    skills: list[str] = []
    worktree_project: str | None = None
    budget_usd: float = 0.0


class AssetRequest(BaseModel):
    name: str
    description: str = ""
    body: str


class ServerRequest(BaseModel):
    name: str
    config: dict[str, Any]


class NoteRequest(BaseModel):
    path: str
    content: str


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "brigade", "cwd": str(config.ROOT)}


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


def _safe_config(cfg: dict[str, Any]) -> dict[str, Any]:
    key = cfg["llm"].get("api_key", "")
    cfg["llm"]["api_key_set"] = bool(key)
    cfg["llm"]["api_key"] = _mask_key(key)
    return cfg


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return _safe_config(config.load_config())


@app.post("/api/config")
async def post_config(req: ConfigPatch) -> dict[str, Any]:
    config.save_config(req.patch)
    return _safe_config(config.load_config())


@app.get("/api/llm/health")
async def llm_health() -> dict[str, Any]:
    return await llm.check_health()


@app.get("/api/assets/{kind}")
async def list_assets(kind: str) -> list[dict[str, Any]]:
    if kind not in ("skill", "playbook"):
        raise HTTPException(400, "kind 只能是 skill 或 playbook")
    return [a.to_dict() for a in assets.list_assets(kind)]


@app.post("/api/assets/{kind}")
async def create_asset(kind: str, req: AssetRequest) -> dict[str, Any]:
    if kind not in ("skill", "playbook"):
        raise HTTPException(400, "kind 只能是 skill 或 playbook")
    try:
        asset = assets.write_asset(kind, req.name, req.description, req.body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return asset.to_dict() if asset else {}


@app.put("/api/assets/{kind}/{name}")
async def update_asset(kind: str, name: str, req: AssetRequest) -> dict[str, Any]:
    if kind not in ("skill", "playbook"):
        raise HTTPException(400, "kind 只能是 skill 或 playbook")
    try:
        asset = assets.write_asset(kind, name, req.description, req.body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return asset.to_dict() if asset else {}


@app.delete("/api/assets/{kind}/{name}")
async def remove_asset(kind: str, name: str) -> dict[str, bool]:
    if kind not in ("skill", "playbook"):
        raise HTTPException(400, "kind 只能是 skill 或 playbook")
    return {"ok": assets.delete_asset(kind, name)}


@app.get("/api/cost/summary")
async def cost_summary() -> dict[str, Any]:
    return cost.summary()


@app.get("/api/cost/tasks")
async def cost_tasks() -> list[dict[str, Any]]:
    return cost.get_all()


@app.get("/api/cost/{task_id}")
async def cost_task(task_id: str) -> dict[str, Any]:
    result = cost.get(task_id)
    if not result:
        raise HTTPException(404, "任务成本记录不存在")
    return result


@app.get("/api/events/ndjson")
async def ndjson_events(day: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    return hooks.read_ndjson(day, limit)


@app.get("/api/hooks")
async def hook_files() -> list[dict[str, Any]]:
    return hooks.list_hook_files()


@app.get("/api/orders")
async def list_orders() -> list[dict[str, Any]]:
    return orders.list_orders()


@app.get("/api/orders/mise")
async def mise_context() -> dict[str, Any]:
    return orders.build_mise(engine.list_tasks(), orders.list_orders())


@app.post("/api/orders")
async def create_order(req: dict[str, Any]) -> dict[str, Any]:
    return orders.create_order(
        title=req.get("title", "未命名 order"),
        stages=req.get("stages", []),
        task_id=req.get("task_id"),
        plan=req.get("plan"),
        priority=int(req.get("priority", 0)),
    )


@app.get("/api/orders/{order_id}")
async def get_order(order_id: str) -> dict[str, Any]:
    result = orders.get_order(order_id)
    if not result:
        raise HTTPException(404, "order 不存在")
    return result


@app.post("/api/orders/{order_id}/advance")
async def advance_order(order_id: str) -> dict[str, Any]:
    result = orders.advance_stage(order_id)
    return {"next_stage": result}


@app.get("/api/subagents")
async def list_subagents() -> list[dict[str, Any]]:
    return subagents.list_agents()


@app.post("/api/subagents/delegate")
async def delegate_subagent(req: dict[str, Any]) -> dict[str, Any]:
    report = await subagents.delegate(
        req.get("agent", "poteto-agent"),
        req.get("task", ""),
        req.get("context", ""),
    )
    return {"agent": req.get("agent"), "report": report}


@app.get("/api/worktree/projects")
async def worktree_projects() -> list[dict[str, Any]]:
    return worktree.list_projects()


@app.get("/api/worktree/{task_id}")
async def worktree_status(task_id: str) -> dict[str, Any]:
    return await worktree.status(task_id)


@app.post("/api/worktree/{task_id}/merge")
async def worktree_merge(task_id: str, message: str = "") -> dict[str, Any]:
    return await worktree.merge(task_id, message)


@app.delete("/api/worktree/{task_id}")
async def worktree_cleanup(task_id: str) -> dict[str, bool]:
    return {"ok": await worktree.cleanup(task_id)}


@app.get("/api/mcp/servers")
async def mcp_servers() -> list[dict[str, Any]]:
    return mcp_client.list_servers()


@app.post("/api/mcp/servers")
async def add_mcp_server(req: ServerRequest) -> dict[str, Any]:
    return mcp_client.save_server(req.name, req.config)


@app.delete("/api/mcp/servers/{file_name}")
async def remove_mcp_server(file_name: str) -> dict[str, bool]:
    return {"ok": mcp_client.delete_server(file_name)}


@app.get("/api/mcp/tools")
async def mcp_tools() -> list[dict[str, Any]]:
    return builtin_tools.tool_definitions() + await mcp_client.discover_tools()


@app.get("/api/brain/notes")
async def brain_notes() -> list[dict[str, Any]]:
    return memory.list_notes()


@app.get("/api/brain/note")
async def read_note(path: str) -> dict[str, Any]:
    content = memory.read_note(path)
    if content is None:
        raise HTTPException(404, "笔记不存在")
    return {"path": path, "content": content}


@app.post("/api/brain/note")
async def write_note(req: NoteRequest) -> dict[str, bool]:
    return {"ok": memory.write_note(req.path, req.content)}


@app.delete("/api/brain/note")
async def remove_note(path: str) -> dict[str, bool]:
    return {"ok": memory.delete_note(path)}


@app.post("/api/chat")
async def chat(req: ChatRequest) -> dict[str, Any]:
    if not req.prompt.strip():
        raise HTTPException(400, "prompt 不能为空")
    return await engine.create_task(
        req.prompt, req.playbook, req.skills, req.worktree_project, req.budget_usd
    )


@app.get("/api/tasks")
async def tasks() -> list[dict[str, Any]]:
    return engine.list_tasks()


@app.get("/api/tasks/{task_id}")
async def task_detail(task_id: str) -> dict[str, Any]:
    task = engine.get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


@app.post("/api/tasks/{task_id}/resume")
async def resume_task(task_id: str) -> dict[str, Any]:
    ok = await engine.resume_task(task_id)
    if not ok:
        raise HTTPException(400, "任务不存在或不在暂停状态")
    return {"ok": True}


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> dict[str, Any]:
    ok = engine.cancel_task(task_id)
    if not ok:
        raise HTTPException(400, "任务不存在或已结束")
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
async def remove_task(task_id: str) -> dict[str, bool]:
    return {"ok": engine.delete_task(task_id)}


@app.get("/api/tasks/{task_id}/stream")
async def task_stream(task_id: str, after_seq: int = 0) -> StreamingResponse:
    if not engine.get_task(task_id):
        raise HTTPException(404, "任务不存在")

    async def generate():
        async for event in engine.stream_events(task_id, after_seq):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


WEB_ROOT = Path(__file__).resolve().parent.parent / "web"
if WEB_ROOT.exists():
    app.mount("/", StaticFiles(directory=str(WEB_ROOT), html=True), name="web")
