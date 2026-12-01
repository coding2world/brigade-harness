"""Reviewer A 独立复现/验证脚本（会话 / 能力数据一致性与持久化）。

严格隔离：每个 case 用 tempfile.mkdtemp() 建独立 runtime，ctx.runtime_dir 指向 tmp，
EventBus(Path(tmp))；capabilities 的 workspace 也指向 tmp 内的目录。绝不触碰真实
.runtime/ 与 3080 服务。运行：../venv/bin/python tests/review_a.py [case ...]

case 名： t1 t2 t3 t4 t5 t6 t7 t8 t9 （默认全跑）
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HARNESS))

from core.context import Context  # noqa: E402
from core.events import EventBus  # noqa: E402
from core import models, util  # noqa: E402
from modules.sessions import create as mk_sessions  # noqa: E402
from modules.capabilities import create as mk_caps  # noqa: E402

CFG = {
    "execution": {"max_steps": 25, "mode": "auto", "max_rounds": 12,
                  "max_concurrency": 3, "approval": "sensitive"},
    "paths": {"skills": "skills", "playbooks": "playbooks", "agents": "agents",
              "commands": "commands", "hooks": "hooks", "mcp": "mcp",
              "plugins": "plugins", "brain": "brain", "projects": "projects"},
}


class DummyLLM:
    async def chat(self, messages):
        return "none"

    async def chat_with_usage(self, messages, tools=None):
        return {"content": "none", "tool_calls": []}, {}

    async def health(self):
        return {"ok": True}


def make_ctx():
    """构造完全隔离的 ctx：EventBus(Path(tmp))，runtime_dir=tmp，workspace=tmp/workspace。"""
    tmp = Path(tempfile.mkdtemp(prefix="review_a_"))
    workspace = tmp / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    bus = EventBus(Path(tmp))
    ctx = Context({}, bus, DummyLLM())
    ctx.runtime_dir = Path(tmp)          # 指向 tmp
    ctx.workspace = workspace            # 隔离 capabilities 写盘
    ctx.config = lambda: CFG             # 避免读真实 settings.json
    return ctx, tmp, workspace


RESULTS: list[tuple[str, bool, str]] = []


def emit(case: str, ok: bool, evidence: str) -> None:
    RESULTS.append((case, ok, evidence))
    print(f"[{'PASS' if ok else 'BUG '}] {case}: {evidence}")


def info(case: str, text: str) -> None:
    print(f"[INFO] {case}: {text}")


# ==================================================================== 清单 1
async def t1_concurrent_writes():
    """30 并发 create_task / save_task / set_plan：sessions.json 与 tasks 是否原子写、是否丢数据。"""
    ctx, tmp, _ = make_ctx()
    s = mk_sessions(ctx)
    sids = [s.create({"title": f"sess{i}"})["id"] for i in range(3)]

    loop = asyncio.get_running_loop()
    barrier = threading.Barrier(30)

    def work(i):
        barrier.wait()
        return s.create_task({"session_id": sids[i % 3], "prompt": f"p{i}"})

    with ThreadPoolExecutor(max_workers=30) as ex:
        made = await asyncio.gather(
            *[loop.run_in_executor(ex, work, i) for i in range(30)]
        )

    files = len(list((tmp / "tasks").glob("*.json")))
    counts = []
    for sid in sids:
        got = s.get(sid)
        counts.append(len(got["task_ids"]) if got else -1)
    total_ids = sum(c for c in counts if c > 0)
    on_disk = json.loads((tmp / "sessions.json").read_text(encoding="utf-8"))["sessions"]
    emit("t1/30并发create_task",
         files == 30 and total_ids == 30 and all(c == 10 for c in counts) and len(on_disk) == 3,
         f"tasks文件={files} 各session.task_ids={counts} 期望=[10,10,10] sessions条目={len(on_disk)}")

    # 并发 save_task 到不同 task：不得丢 sessions.json 里的其它 session / task_ids
    tasks = [s.get_task(m["id"]) for m in made]

    def save_work(t):
        barrier2.wait()
        t["current_step"] = 7
        s.save_task(t)

    barrier2 = threading.Barrier(30)
    with ThreadPoolExecutor(max_workers=30) as ex:
        await asyncio.gather(*[loop.run_in_executor(ex, save_work, t) for t in tasks])
    after = json.loads((tmp / "sessions.json").read_text(encoding="utf-8"))["sessions"]
    id_counts2 = [len(x.get("task_ids") or []) for x in after]
    emit("t1/30并发save_task",
         len(after) == 3 and sorted(id_counts2) == [10, 10, 10],
         f"并发save后 sessions条目={len(after)} task_ids分布={sorted(id_counts2)}")

    # 审批文件并发 append 到同一 task 不丢记录
    tid0 = made[0]["id"]
    barrier3 = threading.Barrier(30)

    def appr_work(i):
        barrier3.wait()
        s._approvals.append({"id": f"a_{i}", "task_id": tid0, "status": "pending"})

    with ThreadPoolExecutor(max_workers=30) as ex:
        await asyncio.gather(*[loop.run_in_executor(ex, appr_work, i) for i in range(30)])
    recs = json.loads((tmp / "approvals" / f"{tid0}.json").read_text(encoding="utf-8"))
    emit("t1/30并发append审批不丢记录", len(recs) == 30, f"审批文件记录数={len(recs)}/30")


# ==================================================================== 清单 2
async def t2_restart_recovery():
    """新实例 create(ctx) 后 pending approvals / always_allow / tasks 恢复；无 waiter 时 resolve 只改文件。"""
    ctx, tmp, _ = make_ctx()
    a = mk_sessions(ctx)
    sess = a.create({"title": "持久会话"})
    sid = sess["id"]
    a.update(sid, {"always_allow": ["builtin__shell"]})
    tids = [a.create_task({"session_id": sid, "prompt": f"p{i}"})["id"] for i in range(3)]
    a.set_plan(tids[0], [{"index": 1, "title": "step1"}])

    # 造一条 pending 审批文件记录（模拟进程崩溃前已落盘但 waiter 丢失）
    appr = models.ApprovalRequest(task_id=tids[0], session_id=sid, tool="builtin__shell").model_dump()
    a._approvals.append(appr)
    aid = appr["id"]

    # 模拟重启：全新 SessionStore 实例（_waiters 为空）
    b = mk_sessions(ctx)
    pend = b.pending_approvals()
    got = b.get(sid)
    tasks = b.list_tasks(sid)
    plan_ok = len(b.plan(tids[0])) == 1
    emit("t2/重启恢复",
         len(tasks) == 3 and "builtin__shell" in (got or {}).get("always_allow", [])
         and any(p["id"] == aid for p in pend) and plan_ok,
         f"tasks={len(tasks)} always_allow={(got or {}).get('always_allow')} "
         f"pending含目标={any(p['id'] == aid for p in pend)} plan={plan_ok}")

    # 无 waiter 时 resolve_approval：只更新文件、不报错
    try:
        res = b.resolve_approval(aid, "approved")
        no_raise = True
    except Exception as exc:  # noqa: BLE001
        res, no_raise = {}, False
    rec = b.get_approval(aid)
    emit("t2/无waiter resolve",
         no_raise and rec is not None and rec["status"] == "approved" and not b.pending_approvals(),
         f"不抛异常={no_raise} 文件status={rec and rec['status']} pending清空={not b.pending_approvals()}")


# ==================================================================== 清单 3
async def _wait_waiter(store, n=1, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if len(store._approvals._waiters) >= n:
            return list(store._approvals._waiters.keys())
        await asyncio.sleep(0.01)
    return list(store._approvals._waiters.keys())


async def t3_approval_lifecycle():
    ctx, tmp, _ = make_ctx()
    s = mk_sessions(ctx)
    sess = s.create({"title": "生命周期"})
    sid = sess["id"]
    tid = s.create_task({"session_id": sid, "prompt": "p"})["id"]
    req = {"task_id": tid, "session_id": sid, "tool": "builtin__shell", "reason": "r"}

    # 3a 超时一致性
    s.approval_timeout = 0.08
    res = await s.request_approval(dict(req))
    aid = res.get("id")
    rec = s.get_approval(aid) if aid else None
    pend = s.pending_approvals()
    waiter_left = aid in s._approvals._waiters if aid else True
    emit("t3/超时300s一致性(缩放到0.08s)",
         res.get("status") == "denied" and rec is not None
         and rec["status"] != "pending" and not any(p["id"] == aid for p in pend) and not waiter_left,
         f"返回status={res.get('status')} 文件status={rec and rec['status']} "
         f"pending残留={any(p['id'] == aid for p in pend)} waiter残留={waiter_left}")

    # 3b 重点：协程被取消（loop 异常退出 / 服务取消 run Task）时 pending 是否永久挂起
    s.approval_timeout = 30.0
    job = asyncio.create_task(s.request_approval(dict(req)))
    aids = await _wait_waiter(s)
    aid2 = aids[0] if aids else ""
    job.cancel()
    try:
        await job
    except asyncio.CancelledError:
        pass
    rec2 = s.get_approval(aid2) if aid2 else None
    pend2 = s.pending_approvals()
    hung = rec2 is not None and rec2.get("status") == "pending" and any(p["id"] == aid2 for p in pend2)
    emit("t3/CancelledError后pending不挂起",
         not hung,
         f"取消后文件status={rec2 and rec2.get('status')} pending残留={any(p['id'] == aid2 for p in pend2)} "
         f"(期望非pending、pending列表不含它)")

    # 3c 重点：任务被 cancel（loop 写 status=cancelled）时，审批是否还挂 300s
    s.approval_timeout = 10.0
    job2 = asyncio.create_task(s.request_approval(dict(req)))
    aids2 = await _wait_waiter(s)
    aid3 = aids2[0] if aids2 else ""
    task = s.get_task(tid)
    task["status"] = "cancelled"      # 模拟 loop.cancel 写盘
    s.save_task(task)
    try:
        res3 = await asyncio.wait_for(job2, timeout=3.0)
        settled = True
    except asyncio.TimeoutError:
        job2.cancel()
        res3, settled = {}, False
    rec3 = s.get_approval(aid3) if aid3 else None
    emit("t3/cancel后审批及时收敛",
         settled and rec3 is not None and rec3.get("status") != "pending",
         f"3s内返回={settled} 返回status={res3.get('status')} 文件status={rec3 and rec3.get('status')}")

    # 3d delete(sid) 连带清理
    s2 = mk_sessions(ctx)
    sess2 = s2.create({"title": "待删"})
    sid2 = sess2["id"]
    tid2 = s2.create_task({"session_id": sid2, "prompt": "p"})["id"]
    s2._approvals.append(models.ApprovalRequest(task_id=tid2, session_id=sid2, tool="t").model_dump())
    ok = s2.delete(sid2)
    left_tasks = [f for f in (tmp / "tasks").glob("*.json")
                  if (json.loads(f.read_text(encoding="utf-8")).get("session_id") == sid2)]
    left_appr = (tmp / "approvals" / f"{tid2}.json").exists()
    in_sessions = any(x["id"] == sid2 for x in json.loads((tmp / "sessions.json").read_text(encoding="utf-8"))["sessions"])
    emit("t3/delete连带清理",
         ok and not left_tasks and not left_appr and not in_sessions,
         f"delete={ok} 残留任务文件={len(left_tasks)} 残留审批文件={left_appr} sessions残留={in_sessions}")

    # 3e 回归：正常批准闭环（另一协程 resolve 后 request_approval 返回 approved）+ remember
    s3 = mk_sessions(ctx)
    sid3 = s3.create({"title": "正常审批"})["id"]
    tid3 = s3.create_task({"session_id": sid3, "prompt": "p"})["id"]
    s3.approval_timeout = 5.0
    job3 = asyncio.create_task(
        s3.request_approval({"task_id": tid3, "session_id": sid3, "tool": "rm"}))
    a3 = await _wait_waiter(s3)
    s3.resolve_approval(a3[0], "approved", remember=True)
    res_ok = await asyncio.wait_for(job3, timeout=3.0)
    allow_ok = "rm" in (s3.get(sid3) or {}).get("always_allow", [])
    emit("t3/正常resolve+remember闭环",
         res_ok.get("status") == "approved" and allow_ok,
         f"返回status={res_ok.get('status')} always_allow含rm={allow_ok}")

    # 3f always_allow 命中直返、不生成 pending
    before = len(s3.pending_approvals())
    auto = await s3.request_approval({"task_id": tid3, "session_id": sid3, "tool": "rm"})
    emit("t3/always_allow命中直返",
         auto.get("status") == "always" and auto.get("auto") is True
         and len(s3.pending_approvals()) == before,
         f"返回={auto} pending数不变={len(s3.pending_approvals()) == before}")


# ==================================================================== 清单 4
def t4_id_conflicts():
    # 高并发 / 同毫秒 uid 唯一性（10 万次）
    ids = {util.uid("t_") for _ in range(100000)}
    emit("t4/uid唯一性10万次", len(ids) == 100000, f"唯一数={len(ids)}/100000")

    ctx, tmp, _ = make_ctx()
    s = mk_sessions(ctx)
    sid = s.create({"title": "x"})["id"]
    t1 = s.create_task({"session_id": sid, "prompt": "p"})["id"]
    s.delete_task(t1)
    t2 = s.create_task({"session_id": sid, "prompt": "p"})["id"]
    emit("t4/删除后新建不复用旧id", t1 != t2, f"旧id={t1} 新id={t2}")


# ==================================================================== 清单 5
async def t5_frontmatter_safety():
    ctx, tmp, ws = make_ctx()
    caps = mk_caps(ctx)
    cases = {
        "冒号": "含冒号: 值",
        "引号": "单引号' 双引号\" 混合 `反引号`",
        "换行井号": "第一行\n第二行 # 井号",
        "Unicode": "中文描述 🚀 emoji café",
        "分隔符": "--- 类似分隔符",
        "冒号开头": ": 开头冒号",
        "井号开头": "# 开头井号",
        "yaml隐式类型": "null true 123",
        "列表样式": "- 像列表",
        "多冒号": "a: b: c",
        "回车": "有\r回车符",
    }
    for i, (label, desc) in enumerate(cases.items()):
        name = f"fm{i}"
        r = caps.write("playbook", name, desc, "正文Body - [ ] 步骤")
        cap = caps.get(f"playbook:{name}")
        raw = (ws / "playbooks" / f"{name}.md")
        legal = False
        meta = {}
        if raw.exists():
            try:
                meta, _ = util.parse_frontmatter(raw.read_text(encoding="utf-8"))
                legal = isinstance(meta, dict)
            except Exception:  # noqa: BLE001
                legal = False
        same = cap is not None and cap["description"] == desc and cap["body"] == "正文Body - [ ] 步骤"
        emit(f"t5/YAML[{label}]", bool(r) and legal and same and meta.get("description") == desc,
             f"write返回非空={bool(r)} YAML合法={legal} description读回一致={same} "
             f"meta.desc={meta.get('description')!r}")

    # 控制字符
    r = caps.write("playbook", "fmctrl", "含控制字符\x01结束", "body")
    emit("t5/控制字符不静默失败", bool(r), f"write返回={'非空' if r else '空dict(静默失败)'}")

    # 保留已有字段（tags / author / source / custom）
    pdir = ws / "playbooks"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "keep.md").write_text(
        "---\nname: keep\ndescription: 原描述\ntags:\n  - alpha\n  - beta\n"
        "author: zhangsan\nsource: local\ncustom: 42\n---\n\n旧正文\n",
        encoding="utf-8",
    )
    await caps.reload()
    r2 = caps.write("playbook", "keep", "新描述", "新正文")
    cap2 = caps.get("playbook:keep")
    meta2 = (cap2 or {}).get("metadata", {})
    kept = all(k in meta2 for k in ("tags", "author", "source", "custom"))
    emit("t5/改写保留已有字段",
         kept and meta2.get("tags") == ["alpha", "beta"] and meta2.get("custom") == 42
         and (cap2 or {}).get("description") == "新描述",
         f"write非空={bool(r2)} 保留键={[k for k in ('tags','author','source','custom') if k in meta2]} "
         f"tags={meta2.get('tags')} custom={meta2.get('custom')}")

    # 极端边界：多行 description 含 \n---\n + body 以 --- / frontmatter 样式开头
    tricky_desc = "描述含换行\n---\n还有井号#"
    tricky_body = "---\nname: 假\ndescription: 假\n---\n\n- [ ] 真步骤\n"
    r4 = caps.write("playbook", "fmbody", tricky_desc, tricky_body)
    cap4 = caps.get("playbook:fmbody")
    emit("t5/多行desc+body含---读回完全一致",
         bool(r4) and cap4 is not None
         and cap4["description"] == tricky_desc and cap4["body"] == tricky_body.strip(),
         f"write非空={bool(r4)} desc一致={cap4 and cap4['description'] == tricky_desc} "
         f"body一致={cap4 and cap4['body'] == tricky_body.strip()}")


# ==================================================================== 清单 6
async def t6_id_name_mapping():
    ctx, tmp, ws = make_ctx()
    caps = mk_caps(ctx)
    caps.write("playbook", "foo", "剧本foo", "1. 步骤")
    caps.write("skill", "foo", "技能foo", "技能正文")
    pb = caps.get("playbook:foo")
    sk = caps.get("skill:foo")
    emit("t6/playbook:foo与skill:foo不冲突",
         pb is not None and sk is not None and pb["kind"] == "playbook" and sk["kind"] == "skill",
         f"playbook命中={pb and pb['kind']} skill命中={sk and sk['kind']} 总数={caps.stats()['total']}")
    emit("t6/get找不到返回None", caps.get("playbook:不存在") is None,
         f"get('playbook:不存在')={caps.get('playbook:不存在')}")

    # 插件包内资产应拒绝 delete
    pkg = ws / "plugins" / "pkg"
    (pkg / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (pkg / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "pkg", "version": "1.0"}), encoding="utf-8")
    skilldir = pkg / "skills" / "demo"
    skilldir.mkdir(parents=True, exist_ok=True)
    (skilldir / "SKILL.md").write_text("---\nname: demo\ndescription: 插件技能\n---\n\n插件正文\n", encoding="utf-8")
    await caps.reload()
    cap = caps.by_name("skill", "demo")
    ok = caps.delete("skill", "demo")
    still = (skilldir / "SKILL.md").exists()
    emit("t6/delete拒绝插件包内资产",
         ok is False and still and cap is not None and cap["source"] != "local",
         f"delete返回={ok} 插件文件仍在={still} cap.source={cap and cap['source']}")

    # local 与插件同名 skill 共存：by_name 优先 local，delete 只删 local，不误删插件文件
    caps.write("skill", "demo", "本地demo", "本地正文")
    cap_local = caps.by_name("skill", "demo")
    local_file = ws / "skills" / "demo" / "SKILL.md"
    ok2 = caps.delete("skill", "demo")
    emit("t6/local与插件同名delete只删local",
         cap_local is not None and cap_local["source"] == "local" and ok2
         and not local_file.exists() and (skilldir / "SKILL.md").exists(),
         f"by_name命中={cap_local and cap_local['source']} delete={ok2} "
         f"local已删={not local_file.exists()} 插件仍在={(skilldir / 'SKILL.md').exists()}")


# ==================================================================== 清单 7
def t7_steps_boundaries():
    ctx, tmp, ws = make_ctx()
    caps = mk_caps(ctx)

    def run(name, body):
        caps.write("playbook", name, "d", body)
        return caps.steps(f"playbook:{name}")

    numbered = run("c1", "1. 第一步\n2) 第二步\n3. 第三步")
    emit("t7/编号1.与1)", numbered == ["第一步", "第二步", "第三步"], f"steps={numbered}")

    todos = run("c2", "- [ ] 待办A\n- [x] 完成B\n* [X] 星号C\n+ [ ] 加号D")
    emit("t7/复选框-[ ]-[x]", todos == ["待办A", "完成B", "星号C", "加号D"], f"steps={todos}")

    cn = run("c3", "一、中文一\n（二）中文二\n第一步 中文三")
    info("t7/中文编号(边界)", f"steps={cn}（契约正则仅认阿拉伯数字+.或)）")

    nested = run("c4", "- [ ] 顶层\n  - [ ] 缩进子项\n    - [x] 更深子项")
    info("t7/嵌套列表(边界)", f"steps={nested}")

    code = ("正常步骤：\n1. 真的第一步\n\n```python\n# 示例\n"
            "- [ ] 代码块里的伪步骤\n1. 代码块里的编号\n```\n\n2. 真的第二步\n")
    c5 = run("c5", code)
    emit("t7/代码块内-[]与编号不污染Plan",
         c5 == ["真的第一步", "真的第二步"],
         f"steps={c5} 期望=['真的第一步','真的第二步']")

    bare = run("c6", "- 裸说明\n- 另一条说明\n1. 真步骤")
    emit("t7/裸bullet不污染Plan", bare == ["真步骤"], f"steps={bare}")

    bold = run("c7", "1. **加粗** 强调步骤\n2. 普通步骤")
    info("t7/加粗去星号", f"steps={bold}")


# ==================================================================== 清单 8
async def t8_reload_perf():
    ctx, tmp, ws = make_ctx()
    # 生成 95 skills + 22 playbooks（完全在 tmp 内）
    for i in range(95):
        d = ws / "skills" / f"sk{i:03d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: sk{i:03d}\ndescription: 技能{i}\n---\n\n正文{i}\n", encoding="utf-8")
    pdir = ws / "playbooks"
    pdir.mkdir(parents=True, exist_ok=True)
    for i in range(22):
        (pdir / f"pb{i:02d}.md").write_text(f"---\nname: pb{i:02d}\ndescription: 剧本{i}\n---\n\n1. 步骤一\n2. 步骤二\n", encoding="utf-8")
    # 忽略规则目录
    for ignore in (".git", "node_modules", "__pycache__"):
        d = ws / "skills" / ignore
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: {ignore}bad\n---\n\nx\n", encoding="utf-8")
    # 不误伤 .claude-plugin
    pkg = ws / "plugins" / "pkg"
    (pkg / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (pkg / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "pkg"}), encoding="utf-8")

    t0 = time.time()
    caps = mk_caps(ctx)
    t_create = time.time() - t0

    # 统计 _scan 调用次数，验证 list() 不触发重扫
    calls = {"n": 0}
    orig = caps._scan

    def counted():
        calls["n"] += 1
        return orig()
    caps._scan = counted
    t1 = time.time()
    for _ in range(100):
        caps.list()
    t_list100 = time.time() - t1
    emit("t8/GET capabilities不重扫(100次list)",
         calls["n"] == 0 and t_list100 < 0.5,
         f"_scan调用={calls['n']} 100次list耗时={t_list100:.4f}s create耗时={t_create:.4f}s")

    names = {c["name"] for c in caps.list("skill")}
    bad = [x for x in (".gitbad", "node_modulesbad", "__pycache__bad") if x in names]
    plugins = {p["name"] for p in caps.plugins()}
    emit("t8/忽略规则与claude-plugin",
         not bad and "pkg" in plugins and len(names) == 95,
         f"误收录={bad} skills数={len(names)} 插件含pkg={'pkg' in plugins}")

    # 并发 reload 竞态
    t2 = time.time()
    results = await asyncio.gather(*[caps.reload() for _ in range(10)])
    t_reload = time.time() - t2
    totals = {r["total"] for r in results}
    emit("t8/并发10次reload无竞态",
         len(totals) == 1 and caps.stats()["total"] > 0,
         f"各次total集合={totals} 最终total={caps.stats()['total']} 10次reload耗时={t_reload:.3f}s")
    # 串行化后 10 次并发 reload 应接近 10 次串行扫描（约 1.1s），不得严重退化
    emit("t8/并发reload无GIL退化",
         t_reload < 3.0,
         f"10次并发reload耗时={t_reload:.3f}s（基线：10次串行≈1.1s，退化阈值3s）")


# ==================================================================== 清单 9
def t9_create_task_fields():
    ctx, tmp, _ = make_ctx()
    s = mk_sessions(ctx)
    sid = s.create({"title": "x"})["id"]
    task = s.create_task({"session_id": sid, "prompt": "最小输入"})
    expected = set(models.Task.model_fields.keys())
    missing = expected - set(task.keys())
    on_disk = json.loads((tmp / "tasks" / f"{task['id']}.json").read_text(encoding="utf-8"))
    disk_missing = expected - set(on_disk.keys())
    # 模拟 loop 常见访问，确保不 KeyError
    try:
        _ = (task["plan"], task["results"], task["current_step"], task["status"],
             task["paused_at_step"], task["worktree_path"], task["final"], task["error"],
             task["started_at"], task["completed_at"], task["skills"], task["budget_usd"])
        no_keyerror = True
    except KeyError as exc:
        no_keyerror = False
    emit("t9/create_task用new_task补齐全字段",
         not missing and not disk_missing and no_keyerror,
         f"返回缺字段={sorted(missing)} 落盘缺字段={sorted(disk_missing)} loop访问无KeyError={no_keyerror}")


# ==================================================================== 汇总
ALL = {
    "t1": t1_concurrent_writes, "t2": t2_restart_recovery, "t3": t3_approval_lifecycle,
    "t4": t4_id_conflicts, "t5": t5_frontmatter_safety, "t6": t6_id_name_mapping,
    "t7": t7_steps_boundaries, "t8": t8_reload_perf, "t9": t9_create_task_fields,
}


async def main():
    picked = [a for a in sys.argv[1:] if a in ALL] or list(ALL)
    for name in picked:
        print(f"\n===== {name} =====")
        fn = ALL[name]
        if asyncio.iscoroutinefunction(fn):
            await fn()
        else:
            fn()
    bugs = [c for c, ok, _ in RESULTS if not ok]
    passes = [c for c, ok, _ in RESULTS if ok]
    print("\n================ 汇总 ================")
    print(f"PASS {len(passes)} 项，BUG {len(bugs)} 项")
    if bugs:
        for b in bugs:
            print(f"  BUG -> {b}")
    sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())
