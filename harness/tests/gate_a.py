"""Gate A（H0 止血）验收断言：Sprint 0 的四道开关必须真生效。

对应 PRD 与路线图 §5.1 的出口标准，逐条给出可重复执行的断言：

1. 解释器执行默认关闭，且拒绝话术里带开启路径；探测式调用与只读命令不受影响。
2. 非回环监听未经显式确认必须拒绝启动（进程级，非函数级）。
3. 工作区拒绝范围过大的路径（/、/Users、/etc、~），并且走 API 时返回 400。
4. 已有实例持锁时，第二个进程必须拒绝启动并说明是谁占着。
5. 存量数据完整：`sessions.json` / `workspaces.json` 可读，且归属字段与 schema 版本一致
   （v1 无 owner_id，v2 每条都有）。

本套件的锁测试在一次性临时 runtime 上跑（`HARNESS_RUNTIME_DIR`），
因此本机同时跑着一个真实实例时也能执行；存量数据检查仍读真实的 `harness/.runtime`。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

# 本套件要起子进程抢单实例锁，又不能和「本机正在跑的真实实例」抢同一份 .runtime。
# 用 HARNESS_RUNTIME_DIR 指向一次性临时目录：断言的是锁与暴露面本身，与真实数据无关。
REAL_RUNTIME = ROOT / ".runtime"
if not os.environ.get("HARNESS_RUNTIME_DIR"):
    os.environ["HARNESS_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="gate_a_runtime_")

from core import config  # noqa: E402
from core.lock import InstanceLock  # noqa: E402
from modules.sessions import store as session_store  # noqa: E402
from modules.tools import builtin  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    RESULTS.append((bool(ok), label))
    mark = "OK  " if ok else "FAIL"
    print(f"{mark} {label}" + (f" | {detail}" if detail else ""))


class _Root:
    """给 run_command 一个临时工作根，避免测试读真实工作区。"""

    def __enter__(self) -> Path:
        self._tmp = tempfile.TemporaryDirectory()
        return Path(self._tmp.name)

    def __exit__(self, *exc: object) -> None:
        self._tmp.cleanup()


# ---------------------------------------------------------------- 1. 解释器闸门
def test_interpreter_gate() -> None:
    print("\n[1] 解释器执行默认关闭")
    with _Root() as root:
        denied = [
            ("python3 x.py", "脚本文件"),
            ("python3 setup.py install", "安装脚本"),
            ("pytest", "测试运行器"),
            ("node x.js", "node 脚本"),
            ("npm test", "包脚本"),
        ]
        for cmd, why in denied:
            try:
                builtin_run(cmd, root, None)
                check(False, f"拒绝 {cmd}（{why}）", "实际被执行")
            except builtin.ToolError as exc:
                msg = str(exc)
                ok = "解释器执行已关闭" in msg and "allow_interpreters" in msg
                check(ok, f"拒绝 {cmd}（{why}）", msg.splitlines()[0][:38])

        # 拒绝话术必须可操作：告诉用户怎么开
        try:
            builtin_run("python3 x.py", root, None)
        except builtin.ToolError as exc:
            msg = str(exc)
            check("设置" in msg and "开启" in msg, "拒绝话术含开启路径")
            check("只读命令" in msg, "拒绝话术说明只读命令不受影响")

        # 探测式调用放行（不执行脚本）
        try:
            out = builtin_run("python3 --version", root, None)
            check("Python" in out, "放行 python3 --version（探测）", out.strip()[:30])
        except builtin.ToolError as exc:
            check(False, "放行 python3 --version（探测）", str(exc)[:50])

        # 只读命令不受影响
        for cmd in ("ls", "echo hi"):
            try:
                builtin_run(cmd, root, None)
                check(True, f"只读命令仍然可用：{cmd}")
            except builtin.ToolError as exc:
                check(False, f"只读命令仍然可用：{cmd}", str(exc)[:50])

    # 显式开启后放行（此时由审批链兜底，不在本断言范围）
    with _Root() as root:
        try:
            builtin_run("python3 -c 'pass'", root, {"allow_interpreters": True})
            check(False, "开启后仍拦截内联 -c", "被执行")
        except builtin.ToolError as exc:
            check("不允许参数" in str(exc), "开启后仍拦截内联 -c（白名单先于开闸）")
        try:
            out = builtin_run("python3 no_such_file.py", root, {"allow_interpreters": True})
            # 真去跑了：python3 报「打不开文件」，说明闸门已放行
            ok = "No such file" in out or "can't open file" in out or "退出码" in out
            check(ok, "开启后放行脚本执行（真去跑了）", out.strip().splitlines()[-1][:44])
        except builtin.ToolError as exc:
            check(False, "开启后放行脚本执行（真去跑了）", str(exc)[:50])


def builtin_run(cmd: str, root: Path, options: dict | None) -> str:
    import asyncio

    return asyncio.run(
        builtin.run_builtin("builtin__run_command", {"command": cmd}, root, options)
    )


# ---------------------------------------------------------------- 2. 暴露面守卫
def test_exposure_guard() -> None:
    print("\n[2] 非回环监听必须显式确认")
    env = {**os.environ, "HARNESS_HOST": "0.0.0.0", "HARNESS_PORT": "3291"}
    env.pop("HARNESS_LAN_OK", None)
    proc = subprocess.run(
        [sys.executable, "app.py"], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=60,
    )
    check(proc.returncode == 2, "未确认时拒绝启动", f"退出码 {proc.returncode}")
    check("拒绝启动" in proc.stderr and "HARNESS_LAN_OK" in proc.stderr,
          "拒绝理由说明了确认方式")

    # 只验守卫函数本身：带确认时不抛（不真起服务，避免抢占端口）
    import app as app_mod

    os.environ["HARNESS_LAN_OK"] = "1"
    try:
        app_mod.verify_exposure("0.0.0.0")
        check(True, "带 HARNESS_LAN_OK=1 时放行非回环监听")
    except SystemExit:
        check(False, "带 HARNESS_LAN_OK=1 时放行非回环监听", "仍然拒绝")
    finally:
        os.environ.pop("HARNESS_LAN_OK", None)
    app_mod.verify_exposure("127.0.0.1")
    check(True, "回环监听无需确认")


# ---------------------------------------------------------------- 3. 工作区白名单
def test_workspace_paths() -> None:
    print("\n[3] 工作区拒绝范围过大的路径")
    bad = ["/", "/Users", "/etc", "/tmp", os.path.expanduser("~")]
    for path in bad:
        try:
            session_store.validate_workspace_path(path)
            check(False, f"拒绝 {path}", "被允许")
        except ValueError as exc:
            check("范围过大" in str(exc) or "主目录" in str(exc), f"拒绝 {path}", str(exc)[:34])

    good = str(HERE.parent / "modules")
    try:
        resolved = session_store.validate_workspace_path(good)
        check(resolved.is_dir(), "放行正常项目目录", str(resolved)[-28:])
    except ValueError as exc:
        check(False, "放行正常项目目录", str(exc)[:50])

    # 走 API 时必须映射成 400（而不是 500）
    from fastapi.testclient import TestClient

    import app as app_mod

    client = TestClient(app_mod.app)
    resp = client.post("/api/workspaces", json={"path": "/Users"})
    check(resp.status_code == 400, "API POST /api/workspaces /Users -> 400", f"实际 {resp.status_code}")
    check("范围过大" in resp.text, "400 响应含可操作提示")


# ---------------------------------------------------------------- 4. 单实例锁
def test_single_instance() -> None:
    print("\n[4] 双实例必须拒绝启动")
    holder_code = (
        "import sys, time, json; sys.path.insert(0,'.')\n"
        "from core import config\n"
        "from core.lock import InstanceLock\n"
        "lock = InstanceLock(config.RUNTIME_DIR)\n"
        "lock.acquire({'host':'127.0.0.1','port':3292,'started_at':'test','root':'.'})\n"
        "print('READY', flush=True)\n"
        "time.sleep(25)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code], cwd=str(ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        line = holder.stdout.readline().strip() if holder.stdout else ""
        if line != "READY":
            err = holder.stderr.read() if holder.stderr else ""
            check(False, "占位进程已持锁", (line or err.strip().splitlines()[-1:] or ["(无输出)"])[0][:60])
        else:
            check(True, "占位进程已持锁", f"pid {holder.pid}")

        env = {**os.environ, "HARNESS_PORT": "3293"}
        env.pop("HARNESS_LAN_OK", None)
        proc = subprocess.run(
            [sys.executable, "app.py"], cwd=str(ROOT), env=env,
            capture_output=True, text=True, timeout=60,
        )
        check(proc.returncode == 2, "第二个实例拒绝启动", f"退出码 {proc.returncode}")
        combined = proc.stdout + proc.stderr
        check("已有 Harness 实例在运行" in combined, "拒绝理由指出占用者")
        check(str(holder.pid) in combined, "拒绝理由包含占用进程 pid", f"期望 {holder.pid}")
        check("sessions.json" in combined, "拒绝理由说明数据风险")
    finally:
        holder.terminate()
        try:
            holder.wait(timeout=5)
        except subprocess.TimeoutExpired:
            holder.kill()

    # 占位进程退出后，锁应可被重新获取（flock 随进程释放）
    time.sleep(0.4)
    probe = InstanceLock(config.RUNTIME_DIR)
    try:
        probe.acquire({"host": "127.0.0.1", "port": 3294, "started_at": "probe", "root": "."})
        check(True, "持有者退出后锁自动释放（无陈旧锁）")
    except Exception as exc:  # noqa: BLE001
        check(False, "持有者退出后锁自动释放（无陈旧锁）", str(exc)[:50])
    finally:
        probe.release()


# ---------------------------------------------------------------- 5. 存量数据
def test_existing_data_intact() -> None:
    print("\n[5] 存量数据完整，归属字段与 schema 版本一致")
    sessions_path = REAL_RUNTIME / "sessions.json"
    data = json.loads(sessions_path.read_text(encoding="utf-8")) if sessions_path.exists() else {}
    items = data.get("sessions") or []
    check(isinstance(items, list), "sessions.json 可正常解析", f"{len(items)} 条会话")

    # S1 之前存量没有 owner_id；迁移（schema v2）之后每条都必须有。
    # 两种情况都合法，但「版本说迁了、数据却没有」必须报出来。
    version = 1
    schema_path = REAL_RUNTIME / "schema_version.json"
    if schema_path.exists():
        try:
            version = int(json.loads(schema_path.read_text(encoding="utf-8")).get("version") or 1)
        except (OSError, ValueError, TypeError):
            version = 1
    if version >= 2:
        check(all(str(s.get("owner_id") or "").strip() for s in items),
              "schema v2：每条会话都有 owner_id")
    else:
        check(all("owner_id" not in s for s in items),
              "schema v1：存量尚未写入 owner_id（迁移会补）")

    workspaces_path = REAL_RUNTIME / "workspaces.json"
    ws = json.loads(workspaces_path.read_text(encoding="utf-8")) if workspaces_path.exists() else {}
    entries = ws.get("workspaces") or []
    check(isinstance(entries, list), "workspaces.json 可正常解析", f"{len(entries)} 条工作区")
    check(all(w.get("added_by") for w in entries if isinstance(w, dict)),
          "每条工作区都有 added_by（schema v2 起为真实 user_id）")


def main() -> int:
    print("=" * 68)
    print("Gate A · H0 止血验收")
    print("=" * 68)
    test_interpreter_gate()
    # 必须在 import app 之前跑：create_app() 会让「本测试进程」成为锁持有者，
    # 之后再起占位进程就会被自己挡住（flock 是文件描述符级互斥）。
    test_single_instance()
    test_exposure_guard()
    test_workspace_paths()
    test_existing_data_intact()

    passed = sum(1 for ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 68)
    for ok, label in RESULTS:
        if not ok:
            print(f"FAIL {label}")
    print(f"==== Gate A：{passed}/{total} 通过 ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
