#!/usr/bin/env python3
"""Brigade Harness v2 · 装配入口。

按依赖倒置原则统一装配：各模块只依赖 core，通过 Context 互相可见。
某个模块加载失败不会拖垮整体（降级为 503），便于并行开发与热替换。
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config, events, llm  # noqa: E402
from core.context import Context  # noqa: E402

# 装配顺序：无依赖 → 有依赖
MODULE_ORDER = [
    ("capabilities", "capabilities"),
    ("brain", "brain"),
    ("tools", "tools"),
    ("orchestration", "orc"),
    ("marketplace", "marketplace"),
    ("sessions", "sessions"),
    ("loop", "loop"),
    ("scheduling", "scheduler"),
]


def build_context() -> Context:
    cfg = config.load()
    bus = events.EventBus(config.RUNTIME_DIR)
    ctx = Context(cfg, bus, None)  # type: ignore[arg-type]
    ctx.llm = llm.LLMClient(ctx)

    for module_name, attr in MODULE_ORDER:
        try:
            module = __import__(f"modules.{module_name}", fromlist=["create"])
            instance = module.create(ctx)
            setattr(ctx, attr, instance)
            print(f"[harness] 模块已加载: {module_name}")
        except Exception as exc:  # noqa: BLE001
            print(f"[harness] 模块加载失败: {module_name} -> {exc}")
            traceback.print_exc()
    return ctx


def create_app():
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from fastapi.staticfiles import StaticFiles

    from api import build_router

    ctx = build_context()

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        """服务启动时拉起调度循环，关闭时优雅停止。"""
        sched = getattr(ctx, "scheduler", None)
        if sched is not None:
            await sched.start()
        try:
            yield
        finally:
            if sched is not None:
                await sched.stop()

    app = FastAPI(title="Brigade Harness", version="2.0.0", lifespan=lifespan)
    app.include_router(build_router(ctx))

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):  # noqa: ANN001
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})

    web_root = ROOT / "web"
    if web_root.exists():
        app.mount("/", StaticFiles(directory=str(web_root), html=True), name="web")
    return app


app = create_app()


if __name__ == "__main__":
    import os
    import uvicorn

    cfg = config.load()
    # 默认只监听本机；设置 HARNESS_HOST=0.0.0.0 才对局域网开放（供手机访问）
    host = os.environ.get("HARNESS_HOST") or cfg["server"].get("host", "127.0.0.1")
    port = int(os.environ.get("HARNESS_PORT") or cfg["server"].get("port", 3080))
    print(f"[harness] http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")
