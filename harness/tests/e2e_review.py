#!/usr/bin/env python3
"""Reviewer C · 端到端联调与前端审查脚本（一次性验证用，可重复执行）。

用法（在 harness/ 下）：
    ../venv/bin/python tests/e2e_review.py            # 全量：真实起服务 + 真实 chat
    ../venv/bin/python tests/e2e_review.py --quick    # 跳过真实 chat（省成本），只做插件/进程内/静态审查

覆盖：
  A. 真实起 3080 服务（httpx）：
     - bootstrap 能力清单计数（≥22 剧本 / ≥95 技能）
     - Claude plugin 闭环：造临时插件 → reload → skill/agent/mcp 出现 → 删除 → reload → 清理
     - 真实 chat 全链路：建会话 → POST /api/chat（standard, budget 0.2, builtin__list_files）
       → httpx 流式读 SSE → 打印事件序列 + 校验 tool_call/tool_result 字段
  B. 进程内（服务停掉后）：
     - worktree 落点（.runtime/worktrees/<tid>）真实 git 仓库验证
     - 审批闸门：stub LLM 强制 write_file，denied 不执行 / approved 执行
     - capabilities.render 传「名字」是否能命中（缺陷复现/复验）
     - capabilities.steps 剧本步骤抽取
  C. 静态：web/app.js ↔ api/routes.py 路径/方法核对
本脚本不修改产品代码；测试产物（临时插件、临时文件、临时仓库）一律清理。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent          # harness/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PY = sys.executable
BASE = "http://127.0.0.1:3080"
PLUGINS_DIR = ROOT.parent / "workspace" / "plugins"   # brigade/workspace/plugins
TMP_PLUGIN = "review-c-demo"

FAILS: list[str] = []
NOTES: list[str] = []


def ok(cond: bool, msg: str) -> bool:
    print(("  [PASS] " if cond else "  [FAIL] ") + msg)
    if not cond:
        FAILS.append(msg)
    return cond


def note(msg: str) -> None:
    print("  [note] " + msg)
    NOTES.append(msg)


# ============================================================ A. 服务端测试
def wait_health(client: httpx.Client, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            r = client.get(BASE + "/api/health", timeout=2)
            if r.status_code == 200:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.4)
    return False


def make_tmp_plugin() -> Path:
    root = PLUGINS_DIR / TMP_PLUGIN
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "skills" / "demo").mkdir(parents=True)
    (root / "agents").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": TMP_PLUGIN, "version": "0.1.0", "description": "审查用临时 Claude plugin",
        "author": "Reviewer C",
        "skills": ["./skills/demo/SKILL.md"],
        "agents": ["./agents/helper.md"],
        "mcp": ["./.mcp.json"],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 审查用演示技能\n---\n\n# When to Use\n- 审查联调时。\n\n# Instructions\n1. 演示。\n",
        encoding="utf-8")
    (root / "agents" / "helper.md").write_text(
        "---\nname: helper\ndescription: 审查用演示 agent\n---\n\n你是演示子代理。\n", encoding="utf-8")
    (root / ".mcp.json").write_text(json.dumps({
        "mcpServers": {"reviewprobe": {"command": "python3", "args": ["-c", "print('{}')"]}}
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


def server_tests(client: httpx.Client, run_chat: bool) -> dict:
    print("\n== A1. bootstrap 能力清单 ==")
    b = client.get(BASE + "/api/bootstrap", timeout=20).json()
    stats = b.get("stats") or {}
    bk = stats.get("by_kind") or {}
    ok(bool(b.get("config")), "bootstrap 返回 config")
    ok(isinstance(b.get("sessions"), list), "bootstrap 返回 sessions 列表")
    ok(isinstance(b.get("modes"), list) and len(b["modes"]) >= 4, "bootstrap 返回 ≥4 个 mode")
    ok(isinstance(b.get("workspaces"), list) and len(b["workspaces"]) >= 1, "bootstrap 返回 workspaces")
    ok(bk.get("playbook", 0) >= 22, f"剧本数 {bk.get('playbook')} ≥ 22")
    ok(bk.get("skill", 0) >= 95, f"技能数 {bk.get('skill')} ≥ 95")
    note(f"baseline by_kind={bk}")

    print("\n== A2. Claude plugin 闭环（验收 #2） ==")
    plugins_before = client.get(BASE + "/api/plugins").json()
    ok(not any(p.get("id") == f"plugin:{TMP_PLUGIN}" for p in plugins_before),
       "测试前不存在同名插件（基线干净）")
    make_tmp_plugin()
    client.post(BASE + "/api/capabilities/reload", timeout=30)
    skills = client.get(BASE + "/api/capabilities", params={"kind": "skill"}, timeout=20).json()
    agents = client.get(BASE + "/api/capabilities", params={"kind": "agent"}, timeout=20).json()
    mcps = client.get(BASE + "/api/capabilities", params={"kind": "mcp"}, timeout=20).json()
    plugins = client.get(BASE + "/api/plugins", timeout=20).json()
    mcp_servers = client.get(BASE + "/api/mcp/servers", timeout=20).json()

    demo = next((s for s in skills if s.get("name") == "demo" and s.get("id", "").startswith(f"plugin:{TMP_PLUGIN}/")), None)
    helper = next((a for a in agents if a.get("name") == "helper"), None)
    probe = next((m for m in mcps if m.get("name") == "reviewprobe"), None)
    pinfo = next((p for p in plugins if p.get("id") == f"plugin:{TMP_PLUGIN}"), None)
    probe_srv = next((s for s in mcp_servers if s.get("name") == "reviewprobe"), None)

    ok(demo is not None, "reload 后 /api/capabilities?kind=skill 出现新技能 demo（id 带 plugin 前缀）")
    ok(helper is not None, "reload 后出现新 agent helper")
    ok(probe is not None, "reload 后 .mcp.json 被拆为 kind=mcp 的 reviewprobe")
    ok(pinfo is not None, "/api/plugins 出现 plugin:review-c-demo 记录")
    if pinfo:
        comp = pinfo.get("components") or {}
        ok("demo" in (comp.get("skills") or []), "PluginInfo.components.skills 含 demo")
        ok("reviewprobe" in (comp.get("mcp") or []), "PluginInfo.components.mcp 含 reviewprobe")
    ok(probe_srv is not None and str(probe_srv.get("source", "")).startswith("plugin:"),
       "/api/mcp/servers 出现插件来源的 reviewprobe（已并入工具发现通道）")

    # 清理：删除临时插件 → reload → 断言消失
    shutil.rmtree(PLUGINS_DIR / TMP_PLUGIN, ignore_errors=True)
    client.post(BASE + "/api/capabilities/reload", timeout=30)
    skills2 = client.get(BASE + "/api/capabilities", params={"kind": "skill"}, timeout=20).json()
    plugins2 = client.get(BASE + "/api/plugins", timeout=20).json()
    ok(not any(s.get("name") == "demo" and s.get("id", "").startswith(f"plugin:{TMP_PLUGIN}/") for s in skills2),
       "删除临时插件后 demo 技能消失")
    ok(not any(p.get("id") == f"plugin:{TMP_PLUGIN}" for p in plugins2),
       "删除临时插件后 /api/plugins 不再有记录（清理干净）")

    result: dict = {"chat_events": None}

    if not run_chat:
        return result

    print("\n== A3. 真实 chat 全链路（验收 #3） ==")
    sess = client.post(BASE + "/api/sessions", json={"title": "e2e-review", "mode": "standard"}, timeout=20).json()
    ok(bool(sess.get("id")), "POST /api/sessions 建会话成功")
    prompt = ("请只调用 builtin__list_files 工具列出当前目录（depth=1）的内容，然后一句话概括有哪些条目；"
              "不要调用任何其它工具，也不要写文件。")
    body = {
        "session_id": sess["id"], "prompt": prompt, "mode": "standard",
        "workspace": str(ROOT.parent / "workspace"), "budget_usd": 0.2, "skills": [],
    }
    task = client.post(BASE + "/api/chat", json=body, timeout=30).json()
    tid = task.get("id")
    ok(bool(tid) and task.get("session_id") == sess["id"], "POST /api/chat 返回 task(id/session_id)")

    events: list[str] = []
    tool_call_data = None
    tool_result_data = None
    stream_url = f"{BASE}/api/tasks/{tid}/stream?after_seq=0"
    deadline = time.time() + 180
    with client.stream("GET", stream_url, timeout=200) as resp:
        for line in resp.iter_lines():
            if time.time() > deadline:
                note("SSE 读取超时（180s）"); break
            if not line or not line.startswith("data: "):
                continue
            try:
                ev = json.loads(line[6:])
            except Exception:  # noqa: BLE001
                continue
            name = ev.get("event")
            events.append(name)
            if name == "tool_call" and tool_call_data is None:
                tool_call_data = ev.get("data")
            if name == "tool_result" and tool_result_data is None:
                tool_result_data = ev.get("data")
            if name in ("task_done", "error", "cancelled"):
                break

    print("  SSE 事件序列: " + " -> ".join(events))
    for need in ("task_start", "round_start", "tool_call", "tool_result", "task_done"):
        ok(need in events, f"事件序列包含 {need}")
    if tool_call_data is not None:
        keys = {"id", "name", "arguments", "origin", "inputSchema", "round", "step"}
        ok(keys.issubset(tool_call_data.keys()), f"tool_call.data 字段齐全 {sorted(keys)}")
    if tool_result_data is not None:
        keys = {"id", "name", "content", "is_error", "duration_ms", "started_at", "origin"}
        ok(keys.issubset(tool_result_data.keys()), f"tool_result.data 字段齐全 {sorted(keys)}")

    # 任务详情：plan / status / final；成本有账
    detail = client.get(BASE + f"/api/tasks/{tid}", timeout=20).json()
    ok(isinstance(detail.get("plan"), list) and len(detail["plan"]) >= 1, "任务 plan 已落盘（Plan 面板数据）")
    ok(detail.get("status") in ("completed", "failed"), f"任务终态 status={detail.get('status')}")
    cost = client.get(BASE + "/api/cost/summary", timeout=20).json()
    ok(isinstance(cost, dict) and "total_usd" in cost, "成本汇总有账（total_usd）")
    plan_panel = client.get(BASE + f"/api/tasks/{tid}/plan", timeout=20).json()
    ok(isinstance(plan_panel, list), "GET /api/tasks/{tid}/plan 可用")

    result["chat_events"] = events
    result["chat_final_status"] = detail.get("status")
    return result


# ============================================================ B. 进程内测试
class StubBrain:
    def inject(self, *_a, **_k): return ""
    def principles(self, *_a, **_k): return ""
    async def reflect(self, *_a, **_k): return ""


class StubLLM:
    """chat() 供 route 用（返回 none）；chat_with_usage() 首次强制 write_file，见工具结果即收尾。"""

    def __init__(self, tool_name: str, args: dict):
        self.tool_name = tool_name
        self.args = args

    async def chat(self, messages, tools=None):
        return {"role": "assistant", "content": "none"}

    async def chat_with_usage(self, messages, tools=None):
        usage = {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}
        if messages and messages[-1].get("role") == "tool":
            return {"role": "assistant", "content": "已完成"}, usage
        return ({
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call_probe", "type": "function",
                "function": {"name": self.tool_name, "arguments": json.dumps(self.args)},
            }],
        }, usage)

    async def health(self): return {"reachable": True}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def inprocess_tests() -> None:
    import app as app_mod  # noqa: N813  导入会额外 build 一次 context；此处再建一份专用 ctx
    ctx = app_mod.build_context()

    print("\n== B1. worktree 落点（任务 #6） ==")
    repo = Path(tempfile.mkdtemp(prefix="wtprobe_"))
    try:
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "probe@example.com")
        _git(repo, "config", "user.name", "probe")
        (repo / "README.md").write_text("probe\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "init")
        res = asyncio.run(ctx.orc.prepare({"id": "t_wtprobe", "worktree_project": str(repo), "budget_usd": 0.0}))
        wt = str(res.get("worktree_path") or "")
        expect = str(Path(ctx.runtime_dir) / "worktrees")
        ok(bool(wt) and wt.startswith(expect),
           f"worktree 落在 .runtime/worktrees/ 下（实际={wt or res.get('error')}，期望前缀={expect}）")
        ok(Path(wt).is_dir() if wt else False, "worktree 目录已创建")
        asyncio.run(ctx.orc.cleanup_worktree("t_wtprobe"))
        ok(not (Path(expect) / "t_wtprobe").exists(), "cleanup 后 worktree 目录已移除")
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        try:
            asyncio.run(ctx.orc.cleanup_worktree("t_wtprobe"))
        except Exception:  # noqa: BLE001
            pass

    print("\n== B2. render 传「名字」是否命中（缺陷复现/复验） ==")
    skill_caps = ctx.capabilities.list("skill")
    if skill_caps:
        sk = skill_caps[0]
        by_id = ctx.capabilities.render([sk["id"]])
        by_name = ctx.capabilities.render([sk["name"]])
        ok(bool(by_id), f"render([id]) 命中技能 {sk['name']}")
        ok(bool(by_name), f"render([name]) 命中技能 {sk['name']}（前端正是按 name 传 skills）")
        if not by_name:
            note("render 只认 id，不认 name —— 前端选中技能不会注入 prompt（真实缺陷）")
    else:
        note("无技能可测 render")

    print("\n== B3. steps 剧本步骤抽取 ==")
    pbs = ctx.capabilities.list("playbook")
    if pbs:
        steps = ctx.capabilities.steps(pbs[0]["name"])
        ok(isinstance(steps, list) and len(steps) >= 1, f"steps('{pbs[0]['name']}') 返回 {len(steps)} 步")
    else:
        note("无剧本可测 steps")

    print("\n== B4. 审批闸门（验收 #4：批准后才执行 / 拒绝安全跳过） ==")
    probe_dir = Path(tempfile.mkdtemp(prefix="approval_probe_"))
    real_llm, real_brain = ctx.llm, ctx.brain
    try:
        ctx.brain = StubBrain()
        sess = ctx.sessions.create({"title": "approval-probe", "workspace": str(probe_dir), "mode": "standard"})

        def run_case(decision: str) -> tuple[bool, bool]:
            ctx.llm = StubLLM("builtin__write_file", {"path": "APPROVAL_PROBE.txt", "content": "probe"})
            task = ctx.sessions.create_task({
                "session_id": sess["id"], "prompt": "写个探针文件", "mode": "standard",
                "workspace": str(probe_dir), "budget_usd": 0.0,
            })
            tid = task["id"]
            target = probe_dir / "APPROVAL_PROBE.txt"

            async def drive() -> None:
                runner = asyncio.create_task(ctx.loop.run(tid))
                pend: list = []
                for _ in range(200):
                    pend = ctx.sessions.pending_approvals(tid)
                    if pend:
                        break
                    await asyncio.sleep(0.03)
                if not pend:
                    runner.cancel()
                    return
                ctx.sessions.resolve_approval(pend[0]["id"], decision)
                await runner

            asyncio.run(drive())
            hist = ctx.bus.history(tid)
            names = [e["event"] for e in hist]
            wrote = target.exists()
            tr = next((e["data"] for e in hist if e["event"] == "tool_result"), {})
            if decision == "denied":
                ok("approval_required" in names, "拒绝用例：出现 approval_required 浮层事件")
                ok(not wrote, "拒绝用例：写文件工具未被真正执行（安全跳过）")
                ok(bool(tr.get("is_error")) and "拒绝" in str(tr.get("content", "")),
                   "拒绝用例：tool_result 标记 is_error 且内容为「用户拒绝执行」")
            else:
                ok(wrote, "批准用例：批准后写文件工具真正执行")
            if wrote:
                target.unlink(missing_ok=True)
            return wrote, "approval_required" in names

        run_case("denied")
        run_case("approved")
    finally:
        ctx.llm, ctx.brain = real_llm, real_brain
        shutil.rmtree(probe_dir, ignore_errors=True)


# ============================================================ C. 静态核对
FRONTEND_USES: list[tuple[str, str]] = [
    ("GET", "/api/bootstrap"),
    ("GET", "/api/sessions"), ("POST", "/api/sessions"),
    ("GET", "/api/sessions/{sid}"), ("PATCH", "/api/sessions/{sid}"), ("DELETE", "/api/sessions/{sid}"),
    ("GET", "/api/capabilities"), ("POST", "/api/capabilities/reload"),
    ("POST", "/api/chat"),
    ("GET", "/api/tasks/{tid}"), ("POST", "/api/tasks/{tid}/resume"),
    ("POST", "/api/tasks/{tid}/cancel"), ("GET", "/api/tasks/{tid}/stream"),
    ("POST", "/api/approvals/{aid}"),
    ("GET", "/api/config"), ("POST", "/api/config"),
    ("GET", "/api/workspaces"), ("POST", "/api/workspaces"), ("DELETE", "/api/workspaces/{wid}"),
    ("GET", "/api/brain/checkup"), ("GET", "/api/brain/notes"), ("GET", "/api/brain/note"),
    ("GET", "/api/marketplaces"), ("POST", "/api/marketplaces"), ("DELETE", "/api/marketplaces/{mid}"),
    ("GET", "/api/marketplace/catalog"), ("POST", "/api/marketplace/install"),
    ("GET", "/api/plugins"), ("POST", "/api/plugins/{pid}/toggle"), ("DELETE", "/api/plugins/{pid}"),
]


def static_frontend_audit() -> None:
    print("\n== C. 前端 API 路径 ↔ routes.py 核对 ==")
    routes_src = (ROOT / "api" / "routes.py").read_text(encoding="utf-8")
    declarations: set[tuple[str, str]] = set()
    for m in re.finditer(r'@api\.(get|post|put|patch|delete)\("([^"]+)"\)', routes_src):
        method = m.group(1).upper()
        path = "/api" + m.group(2)  # 路由带 APIRouter(prefix="/api")
        path = re.sub(r"\{[^}]+\}", "{}", path)
        declarations.add((method, path))

    missing = []
    for method, raw in FRONTEND_USES:
        norm = re.sub(r"\{[^}]+\}", "{}", raw.split("?")[0])
        if (method, norm) not in declarations:
            missing.append(f"{method} {raw}")
    ok(not missing, "前端使用的全部 API 路径在 routes.py 中存在且方法一致" + ("" if not missing else f"；缺失/不匹配：{missing}"))

    # 字段级：catalog 不返回 root（前端 install 传 root:undefined，但 source 可定位）
    catalog_fields = {"id", "name", "description", "version", "author", "marketplace", "source", "installed"}
    app_src = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    if "root: it.root" in app_src and "root" not in catalog_fields:
        note("字段错配(轻微)：catalog 不返回 root，前端 installPlugin 传 root=undefined；"
             "但 source(相对路径)+marketplace 仍能让 marketplace._resolve_install_root 定位，安装可用")


# ============================================================ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="跳过真实 chat（省成本）")
    args = ap.parse_args()

    proc = None
    try:
        print("== 启动服务: python app.py（3080） ==")
        log = tempfile.NamedTemporaryFile(prefix="harness_srv_", suffix=".log", delete=False)
        proc = subprocess.Popen([PY, "app.py"], cwd=str(ROOT),
                                stdout=log, stderr=subprocess.STDOUT)
        with httpx.Client(timeout=30) as client:
            if not wait_health(client, proc):
                print("  [FAIL] 服务未能在 30s 内就绪，见日志:", log.name)
                tail = Path(log.name).read_text(errors="replace")[-1500:]
                print(tail)
                return 1
            print("  服务已就绪:", BASE)
            server_tests(client, run_chat=not args.quick)
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            print("\n== 服务已停止 ==")
        # 兜底：确保临时插件被清理（避免污染 workspace/plugins）
        stray = PLUGINS_DIR / TMP_PLUGIN
        if stray.exists():
            shutil.rmtree(stray, ignore_errors=True)
            print("  (兜底) 已清理残留临时插件目录")

    # 进程内（服务已停，避免共享 .runtime 冲突）
    inprocess_tests()
    static_frontend_audit()

    print("\n== 汇总 ==")
    if FAILS:
        print(f"  失败项 {len(FAILS)}:")
        for f in FAILS:
            print("   - " + f)
        return 1
    print("  全部检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
