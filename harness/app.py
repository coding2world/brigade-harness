#!/usr/bin/env python3
"""Brigade Harness v2 · 装配入口。

按依赖倒置原则统一装配：各模块只依赖 core，通过 Context 互相可见。
某个模块加载失败不会拖垮整体（降级为 503），便于并行开发与热替换。

启动期三条硬保护（对应 PRD FR-11 / FR-17）：
1. 单实例互斥锁 —— 两个进程不得写同一份 ``.runtime/``。
2. 暴露面守卫 —— 非回环监听必须显式确认（``HARNESS_LAN_OK=1``），否则拒绝启动。
3. 启动横幅 —— 把「谁能访问、成员几个、解释器开没开」直接打在终端上。
"""
from __future__ import annotations

import atexit
import os
import socket
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config, events, llm  # noqa: E402
from core.context import Context  # noqa: E402
from core.lock import InstanceLock, InstanceLockError  # noqa: E402

# 装配顺序：无依赖 → 有依赖（auth 放最前：迁移与 owner 缺省值都引用管理员 id）
MODULE_ORDER = [
    ("auth", "auth"),
    ("capabilities", "capabilities"),
    ("brain", "brain"),
    ("tools", "tools"),
    ("orchestration", "orc"),
    ("marketplace", "marketplace"),
    ("sessions", "sessions"),
    ("loop", "loop"),
    ("scheduling", "scheduler"),
]

_LOCK: InstanceLock | None = None


# ============================================================== 启动期保护
def resolve_bind() -> tuple[str, int]:
    """解析监听地址：环境变量 > 配置 > 默认值。"""
    cfg = config.load()
    host = os.environ.get("HARNESS_HOST") or cfg["server"].get("host", "127.0.0.1")
    port = int(os.environ.get("HARNESS_PORT") or cfg["server"].get("port", 3080))
    return str(host), port


def is_loopback(host: str) -> bool:
    """是否只监听本机。"""
    return host in {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"} or host.startswith("127.")


def lan_addresses(port: int) -> list[str]:
    """尽力列出本机局域网地址，供横幅直接给出可点的链接。"""
    out: list[str] = []
    for iface in ("en0", "en1"):
        try:
            import subprocess

            ip = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True, text=True, timeout=2,
            ).stdout.strip()
        except Exception:  # noqa: BLE001  非 macOS / 命令缺失时静默跳过
            ip = ""
        if ip:
            out.append(f"http://{ip}:{port}/")
    if not out:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("192.0.2.1", 9))  # 不实际发包，只为拿到出口网卡地址
                out.append(f"http://{sock.getsockname()[0]}:{port}/")
        except OSError:
            pass
    return out


def verify_exposure(host: str) -> None:
    """非回环监听必须显式确认，否则拒绝启动（FR-11）。

    没有这一步，任何一次「为了手机能打开」而改 ``HARNESS_HOST=0.0.0.0``
    都会把零鉴权的 71 个端点直接暴露给同网段所有人。
    """
    if is_loopback(host):
        return
    if config.env_flag("HARNESS_LAN_OK"):
        return
    print(
        "\n[harness] 拒绝启动：不允许在未确认的情况下监听非回环地址 " + host + "\n"
        "          当前版本没有任何鉴权，任何能访问该端口的人都能读写你的文件、执行工具。\n"
        "          确实需要给其他设备访问时，请用：\n"
        "              ./启动Harness.sh lan\n"
        "          （该方式会设置 HARNESS_LAN_OK=1，并在终端打印暴露范围与收回提醒）\n"
        "          仅本机使用请直接运行：./启动Harness.sh\n",
        file=sys.stderr,
    )
    raise SystemExit(2)


def print_banner(host: str, port: int, ctx: Context | None = None) -> None:
    """启动横幅：把「谁能访问、成员几个、口令设没设、解释器开没开」说清楚。"""
    cfg = config.load()
    lan = not is_loopback(host)
    interp = config.allow_interpreters(cfg.get("execution"))
    urls = lan_addresses(port) if lan else [f"http://{host}:{port}/"]

    auth = getattr(ctx, "auth", None) if ctx is not None else None
    members = len(auth.members()) if auth is not None else 1
    password_set = bool(auth.has_password()) if auth is not None else False

    scope = "局域网可访问（同网段任何设备都能打开）" if lan else "仅本机（其他设备打不开）"
    bar = "=" * 64
    print(f"\n{bar}\n Brigade Harness v2 已启动\n{bar}")
    for url in urls:
        print(f"   访问地址    {url}")
    print(f"   监听        {host}:{port}")
    print(f"   暴露范围    {scope}")
    print(f"   成员        {members}（管理员 id: {getattr(auth, 'admin_id', 'u_admin')}）")
    print(f"   访问口令    {'已设置' if password_set else '未设置（设置入口在 S2 登录页）'}")
    print(f"   解释器执行  {'已开启（每次仍需审批）' if interp else '已关闭'}")
    print(f"   运行数据    {config.RUNTIME_DIR}")
    if lan:
        print(f"\n   注意：本实例没有登录校验，拿到链接的人即拥有全部权限。")
        print(f"         用完请 Ctrl+C 停止，或改回 ./启动Harness.sh（仅本机）。")
        print(f"   提示：解释器执行关闭时，agent 无法跑 python3 脚本；确需开启请到设置页调整。")
    print(f"{bar}\n")


def acquire_instance_lock(host: str, port: int) -> None:
    """拿单实例锁；拿不到就带原因退出。

    同一进程内可能装配多次（测试里 ``from app import create_app`` 会先触发模块级
    ``create_app()``），而 ``flock`` 是「每个打开的文件描述符」互斥，第二个 fd
    会和自己冲突。这里用进程内标记做幂等，保证「跨进程互斥」而不是「自己拦自己」。
    """
    global _LOCK
    if _LOCK is not None:
        return
    lock = InstanceLock(config.RUNTIME_DIR)
    try:
        lock.acquire({"host": host, "port": port, "started_at": _now(), "root": str(ROOT)})
    except InstanceLockError as exc:
        print(f"\n[harness] 拒绝启动：\n{exc}\n", file=sys.stderr)
        raise SystemExit(2) from None
    _LOCK = lock
    atexit.register(lock.release)


def _now() -> str:
    from core import util

    return util.now()


# ============================================================== 装配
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

    host, port = resolve_bind()
    verify_exposure(host)
    acquire_instance_lock(host, port)

    ctx = build_context()
    ctx.server_bind = {"host": host, "port": port, "lan": not is_loopback(host)}  # type: ignore[attr-defined]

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
    app.state.ctx = ctx  # 供启动横幅/测试读取装配结果（含 auth 成员数）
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
    import uvicorn

    host, port = resolve_bind()
    print_banner(host, port, getattr(app.state, "ctx", None))
    uvicorn.run(app, host=host, port=port, log_level="info")
