"""Reviewer B 隔离复现 / 复验脚本（调度 / 订单 / 成本 / worktree 数据层）。

用法（在 harness/ 目录下，使用带依赖的 venv）：
    ../venv/bin/python tests/review_b.py            # 全量断言，任一失败退出码 1
    ../venv/bin/python tests/review_b.py cron       # 只跑某一节

严格隔离：所有 runtime 目录由 tempfile.mkdtemp() 创建；不 import app.py；
不写真实 .runtime/；worktree 测试在 tmp 里自建 git 仓库；不触碰 3080 服务。
每条断言期望的是「正确行为」，修复前失败（复现证据）、修复后变绿（复验）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import util  # noqa: E402
from core.context import Context  # noqa: E402
from core.events import EventBus  # noqa: E402
from modules.orchestration import create as create_orc  # noqa: E402
from modules.orchestration.cost import BudgetExceeded, CostLedger  # noqa: E402
from modules.orchestration.orders import OrdersStore  # noqa: E402
from modules.orchestration.worktree import WorktreeManager  # noqa: E402
from modules.scheduling import create as create_sched  # noqa: E402
from modules.scheduling import cron  # noqa: E402
from modules.scheduling.store import FMT, ScheduleStore  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(section: str, name: str, ok: bool, detail: str = "") -> None:
    ok = bool(ok)
    RESULTS.append((section, ok, f"{name} | {detail}"))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} | {detail}")


def ctx_for(tmp: str) -> Context:
    """构造隔离 Context：runtime_dir / workspace 全部指向 tmp。"""
    cfg = {
        "execution": {"budget_usd": 0.0},
        "llm": {"model": "deepseek-flash"},
        "paths": {"projects": "projects"},
    }
    ctx = Context(cfg, EventBus(Path(tmp)), None)
    ctx.runtime_dir = Path(tmp)
    ctx.workspace = Path(tmp) / "workspace"
    # 隔离 config()，避免读取 / 写入真实的 settings.json 与 config.yaml
    ctx.config = lambda: {"execution": {"budget_usd": 0.0}, "llm": {"model": "deepseek-flash"}}
    return ctx


class FakeSessions:
    def __init__(self) -> None:
        self.n = 0

    def create(self, data):
        return {"id": "s_fake"}

    def create_task(self, data):
        self.n += 1
        return {"id": f"t_{self.n}"}


class FastLoop:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run(self, tid, resume=False):
        self.calls.append(tid)


class GateLoop:
    """一直不结束的 loop，用于模拟「上次触发尚未完成」。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.gate: asyncio.Event | None = None

    async def run(self, tid, resume=False):
        self.calls.append(tid)
        if self.gate is None:
            self.gate = asyncio.Event()
        await self.gate.wait()


class KeyLoop:
    KEY = "sk-THIS_IS_A_SUPER_SECRET_KEY_1234567890"

    async def run(self, tid, resume=False):
        raise RuntimeError("HTTP 401 unauthorized, Authorization: Bearer " + KeyLoop.KEY)


def sched_ctx(tmp: str, loop) -> Context:
    ctx = ctx_for(tmp)
    ctx.sessions = FakeSessions()
    ctx.loop = loop
    return ctx


def make_schedule(tmp: str, loop, trigger: dict, **extra) -> tuple[Context, object, str]:
    ctx = sched_ctx(tmp, loop)
    s = create_sched(ctx)
    data = {"name": "probe", "enabled": True, "trigger": trigger, "action": {"prompt": "hi"}}
    data.update(extra)
    row = s.create(data)
    assert row.get("id"), row
    return ctx, s, row["id"]


def force_next_past(s, past: str) -> None:
    for row in s._store._rows:
        row["next_run_at"] = past
    s._store._save()


# ===================================================================== 1. cron
def brute_next(expr: str, now: datetime) -> datetime:
    """参照实现：逐分钟暴力搜索，用于交叉校验 next_after 正确性。"""
    c = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    d = c + timedelta(days=366)
    while c <= d:
        if cron.matches(expr, c):
            return c
        c += timedelta(minutes=1)
    raise ValueError("no match")


def section_cron() -> None:
    print("\n=== [1] cron 解析边界 / OR-AND / 非法表达式 ===")
    S = "1-cron"
    # ---------- 合法语法 + 匹配语义（>= 12 例） ----------
    valid = [
        ("* * * * *", datetime(2026, 11, 17, 9, 7), True, "* 任意分钟"),
        ("*/15 * * * *", datetime(2026, 11, 17, 9, 45), True, "*/n 命中 45"),
        ("*/15 * * * *", datetime(2026, 11, 17, 9, 7), False, "*/n 不命中 7"),
        ("0,30 * * * *", datetime(2026, 11, 17, 9, 30), True, "a,b 命中 30"),
        ("0,30 * * * *", datetime(2026, 11, 17, 9, 15), False, "a,b 不命中 15"),
        ("0 9-17 * * 1-5", datetime(2026, 11, 17, 12, 0), True, "a-b 范围 + 工作日"),
        ("0 9-17 * * 1-5", datetime(2026, 11, 17, 18, 0), False, "a-b 上界外"),
        ("0-30/10 * * * *", datetime(2026, 11, 17, 9, 20), True, "a-b/n 命中 20"),
        ("0-30/10 * * * *", datetime(2026, 11, 17, 9, 25), False, "a-b/n 不命中 25"),
        ("0 0 * * 0", datetime(2026, 11, 29, 0, 0), True, "周 0 = 周日"),
        ("0 0 * * 7", datetime(2026, 11, 29, 0, 0), True, "周 7 = 周日"),
        ("0 0 * * 7", datetime(2026, 11, 30, 0, 0), False, "周 7 不命中周一"),
        ("0 0 1 * *", datetime(2026, 12, 1, 0, 0), True, "日字段 = 每月 1 号"),
        ("0 0 29 2 *", datetime(2028, 2, 29, 0, 0), True, "闰年 2/29（月+日 AND）"),
        ("0 0 29 2 *", datetime(2026, 11, 29, 0, 0), False, "非 2 月不匹配（月+日 AND）"),
        ("0 0 25 12 *", datetime(2026, 12, 25, 0, 0), True, "月与日同时指定 = AND"),
        ("0 0 25 12 *", datetime(2026, 11, 25, 0, 0), False, "月不符即不匹配（AND）"),
        ("0 0 13 * 5", datetime(2026, 11, 13, 0, 0), True, "日/周都受限 = OR（13 号周五）"),
        ("0 0 13 * 5", datetime(2026, 11, 6, 0, 0), True, "日/周 OR（周五非 13 号）"),
        ("0 0 13 * 5", datetime(2026, 12, 13, 0, 0), True, "日/周 OR（13 号非周五）"),
        ("0 0 13 * 5", datetime(2026, 11, 14, 0, 0), False, "日/周 OR 两者都不符"),
        ("0 0 */1 * 1", datetime(2026, 11, 16, 0, 0), True, "*/1 DOM 视为 *：仅周一（标准 cron）"),
        ("0 0 */1 * 1", datetime(2026, 11, 17, 0, 0), False, "*/1 DOM 视为 *：周二不命中"),
    ]
    for expr, dt, expect, label in valid:
        got = cron.matches(expr, dt)
        check(S, label, got == expect, f"{expr} @ {dt} -> {got} (期望 {expect})")

    # ---------- 非法表达式：必须干净返回 {"ok":False,"error":...} ----------
    tmp = tempfile.mkdtemp(prefix="rb_cron_invalid_")
    st = ScheduleStore(Path(tmp) / "schedules.json")
    invalid = [
        "60 * * * *",       # 分超范围
        "0 24 * * *",       # 时超范围
        "0 0 32 * *",       # 日超范围
        "0 0 * 13 *",       # 月超范围
        "0 0 * * 8",        # 周超范围
        "0 0 * * -1",       # 负数
        "0 0 * *",          # 字段不足
        "0 0 * * * *",      # 字段过多
        "*/0 * * * *",      # 步长 0
        "1-5/0 * * * *",    # 范围步长 0
        "0 0 * * ,",        # 空片段
        "1,,2 * * * *",     # 空片段
        "0 0 5-1 * *",      # 范围逆序
        "abc * * * *",      # 非数字
        "* * * *",          # 4 字段
        "0 0 * * 1/2/3",    # 多余步长
    ]
    for expr in invalid:
        r = st.create({"name": "x", "trigger": {"type": "cron", "expr": expr},
                       "action": {"prompt": "hi"}})
        ok = isinstance(r, dict) and r.get("ok") is False and isinstance(r.get("error"), str) and r["error"]
        check(S, f"非法表达式干净拒绝 {expr!r}", ok, str(r)[:100])

    # ---------- next_after 正确性 ----------
    cross = [
        ("*/5 * * * *", datetime(2026, 11, 17, 9, 3, 30), datetime(2026, 11, 17, 9, 5), "下一分钟起"),
        ("0 0 1 1 *", datetime(2026, 12, 31, 23, 59), datetime(2027, 1, 1, 0, 0), "跨年"),
        ("0 0 1 * *", datetime(2026, 11, 15, 10, 0), datetime(2026, 12, 1, 0, 0), "跨月"),
        ("0 0 29 2 *", datetime(2027, 3, 1, 0, 1), datetime(2028, 2, 29, 0, 0), "闰年 366 天内"),
        ("30 2 * * 1-5", datetime(2026, 11, 20, 15, 0), datetime(2026, 11, 23, 2, 30), "跨周末"),
    ]
    for expr, now, expect, label in cross:
        got = cron.next_after(expr, now)
        check(S, f"next_after {label}", got == expect, f"{expr} from {now} -> {got} (期望 {expect})")
        # 与暴力实现交叉校验
        check(S, f"next_after 交叉校验 {label}", got == brute_next(expr, now), f"brute={brute_next(expr, now)}")

    # 无匹配：366 天上界必须抛 ValueError（按契约上限）
    try:
        cron.next_after("0 0 29 2 *", datetime(2025, 3, 1, 0, 1))
        check(S, "366 天无匹配抛 ValueError", False, "未抛异常")
    except ValueError as exc:
        check(S, "366 天无匹配抛 ValueError", True, str(exc)[:60])

    # ---------- next_after 性能（最坏情况） ----------
    t0 = time.perf_counter()
    try:
        cron.next_after("0 0 29 2 *", datetime(2025, 3, 1, 0, 1))
    except ValueError:
        pass
    elapsed = time.perf_counter() - t0
    check(S, "最坏情况 next_after < 1s", elapsed < 1.0, f"实测 {elapsed:.4f}s（527041 次逐分钟搜索）")


# ======================================================== 2. 调度循环触发语义
def section_tick() -> None:
    print("\n=== [2] tick 漏触发 / 补跑 / once / update / toggle ===")
    S = "2-tick"
    past = "2020-01-01T00:00:00"

    # 落在两次 tick 之间：now >= next_run_at 依然触发，不漏跑
    async def case_no_miss():
        tmp = tempfile.mkdtemp(prefix="rb_nomiss_")
        loop = FastLoop()
        _, s, sid = make_schedule(tmp, loop, {"type": "interval", "seconds": 60})
        force_next_past(s, past)
        s._tick_once()
        await asyncio.sleep(0.01)
        return loop.calls, s.get(sid)["next_run_at"]
    calls, nxt = asyncio.run(case_no_miss())
    check(S, "next_run_at 落在 tick 之间不漏跑", calls == ["t_1"], f"loop.run calls={calls}")
    check(S, "触发后 next_run_at 推进到未来", datetime.strptime(nxt, FMT) > datetime.now(), f"next_run_at={nxt}")

    # 服务重启后 next_run_at 过期很久：只补一次，不疯狂补跑
    async def case_catchup():
        tmp = tempfile.mkdtemp(prefix="rb_catchup_")
        loop = FastLoop()
        _, s, sid = make_schedule(tmp, loop, {"type": "interval", "seconds": 60})
        force_next_past(s, past)
        for _ in range(5):
            s._tick_once()
            await asyncio.sleep(0)
        return loop.calls, s.get(sid)["next_run_at"]
    calls, nxt = asyncio.run(case_catchup())
    check(S, "过期很久只补跑一次", calls == ["t_1"], f"5 次 tick 后 loop.run calls={calls}")
    check(S, "补跑后 next_run_at 为未来", datetime.strptime(nxt, FMT) > datetime.now(), f"next_run_at={nxt}")

    # once 触发后 enabled=false 且落盘
    tmp = tempfile.mkdtemp(prefix="rb_once_")
    st = ScheduleStore(Path(tmp) / "schedules.json")
    r = st.create({"name": "x", "trigger": {"type": "once", "at": "2020-01-01T09:00"},
                   "action": {"prompt": "hi"}})
    sid = r["id"]
    st.mark_triggered(sid)
    disk = json.loads((Path(tmp) / "schedules.json").read_text())
    on_disk = next(x for x in disk["schedules"] if x["id"] == sid)
    check(S, "once 触发后 enabled=false 落盘", on_disk["enabled"] is False,
          f"disk.enabled={on_disk['enabled']} run_count={on_disk['run_count']}")

    # once 重新启用不得二次触发（一次性语义）
    re_enabled = st.toggle(sid, True)
    check(S, "once 重新启用不再立即补跑",
          datetime.strptime(re_enabled["next_run_at"], FMT) > datetime.now(),
          f"next_run_at={re_enabled['next_run_at']} run_count={re_enabled['run_count']}")

    # update() 改 trigger 后 next_run_at 与 trigger_text 重算
    tmp = tempfile.mkdtemp(prefix="rb_update_")
    st = ScheduleStore(Path(tmp) / "schedules.json")
    r = st.create({"name": "x", "trigger": {"type": "interval", "seconds": 3600},
                   "action": {"prompt": "hi"}})
    sid, before = r["id"], r["next_run_at"]
    u = st.update(sid, {"trigger": {"type": "cron", "expr": "0 9 * * *"}})
    check(S, "update 改 trigger 重算 next_run_at", u.get("next_run_at") != before and "09:00:00" in u["next_run_at"],
          f"before={before} after={u.get('next_run_at')}")
    check(S, "update 改 trigger 重算 trigger_text", "每天" in u.get("trigger_text", ""),
          f"trigger_text={u.get('trigger_text')}")

    # toggle 重新启用时 next_run_at 必须重算到未来（停用期间不补跑）
    tmp = tempfile.mkdtemp(prefix="rb_toggle_")
    st = ScheduleStore(Path(tmp) / "schedules.json")
    r = st.create({"name": "x", "trigger": {"type": "interval", "seconds": 3600},
                   "action": {"prompt": "hi"}})
    sid = r["id"]
    st.toggle(sid, False)
    p = Path(tmp) / "schedules.json"
    data = json.loads(p.read_text())
    data["schedules"][0]["next_run_at"] = past
    p.write_text(json.dumps(data))
    st = ScheduleStore(p)
    t = st.toggle(sid, True)
    check(S, "toggle 重新启用重算 next_run_at", datetime.strptime(t["next_run_at"], FMT) > datetime.now(),
          f"next_run_at={t['next_run_at']} (原为 {past})")


# ============================================================ 3. 并发与 stop
def section_concurrency() -> None:
    print("\n=== [3] 并发重入 / skipped / stop / 强引用 ===")
    S = "3-concurrency"
    past = "2020-01-01T00:00:00"

    # run_now 不得绕过保护导致并发两个 loop
    async def case_run_now():
        tmp = tempfile.mkdtemp(prefix="rb_runnow_")
        loop = GateLoop()
        _, s, sid = make_schedule(tmp, loop, {"type": "interval", "seconds": 60})
        a = await s.run_now(sid)
        await asyncio.sleep(0.01)
        b = await s.run_now(sid)
        out = (a, b, list(loop.calls), len(s._bg))
        if loop.gate:
            loop.gate.set()
        await asyncio.sleep(0.02)
        return out
    a, b, calls, bg = asyncio.run(case_run_now())
    check(S, "run_now 首次成功", a.get("ok") is True, str(a))
    check(S, "run_now 重入被 skipped 拦下", b.get("ok") is False and "跳过" in b.get("error", ""), str(b))
    check(S, "同一 schedule 未并发两个 loop", calls == ["t_1"], f"loop.run calls={calls}")
    check(S, "后台任务强引用 set 防 GC", bg >= 1, f"_bg len={bg}")

    # skipped 时 next_run_at 必须推进，避免每个 tick 洪泛写历史
    async def case_skip_flood():
        tmp = tempfile.mkdtemp(prefix="rb_skip_")
        loop = GateLoop()
        _, s, sid = make_schedule(tmp, loop, {"type": "interval", "seconds": 60})
        await s.run_now(sid)
        await asyncio.sleep(0.01)
        force_next_past(s, past)
        for _ in range(5):
            s._tick_once()
        hist = s.history(sid)
        nxt = s.get(sid)["next_run_at"]
        out = ([x["status"] for x in hist], nxt, list(loop.calls))
        if loop.gate:
            loop.gate.set()
        await asyncio.sleep(0.02)
        return out
    statuses, nxt, calls = asyncio.run(case_skip_flood())
    check(S, "skipped 不洪泛（5 tick 最多 1 条 skipped）", statuses.count("skipped") <= 1,
          f"statuses={statuses}")
    check(S, "skipped 后 next_run_at 跳到未来", datetime.strptime(nxt, FMT) > datetime.now(),
          f"next_run_at={nxt}")
    check(S, "skipped 期间不重复起 loop", calls == ["t_1"], f"loop.run calls={calls}")

    # stop() 必须处理正在跑的后台任务
    async def case_stop():
        tmp = tempfile.mkdtemp(prefix="rb_stop_")
        loop = GateLoop()
        _, s, sid = make_schedule(tmp, loop, {"type": "interval", "seconds": 60})
        await s.start()
        await s.run_now(sid)
        await asyncio.sleep(0.01)
        before = len([t for t in s._bg if not t.done()])
        await s.stop()
        left = [t for t in s._bg if not t.done()]
        running = s.status()["running"]
        return before, len(left), running, loop
    before, left, running, loop = asyncio.run(case_stop())
    check(S, "stop 前确有在跑后台任务", before == 1, f"pending={before}")
    check(S, "stop 后无残留 pending 后台任务", left == 0, f"pending after stop={left}")
    check(S, "stop 后 tick 循环已停", running is False, f"status.running={running}")


# ================================================================= 4. history
def section_history() -> None:
    print("\n=== [4] history 上限 / 顺序 / 字段 / API Key 脱敏 ===")
    S = "4-history"
    tmp = tempfile.mkdtemp(prefix="rb_hist_")
    st = ScheduleStore(Path(tmp) / "schedules.json")
    r = st.create({"name": "x", "trigger": {"type": "interval", "seconds": 60},
                   "action": {"prompt": "hi"}})
    sid = r["id"]
    for i in range(35):
        st.add_history(sid, {"status": "ok", "task_id": f"t_{i}", "error": ""})
    h = st.history(sid)
    check(S, "history 上限 30", len(h) == 30, f"len={len(h)}")
    check(S, "history 新在前", h[0]["task_id"] == "t_34" and h[-1]["task_id"] == "t_5",
          f"first={h[0]['task_id']} last={h[-1]['task_id']}")
    check(S, "history 字段完整", all(set(x) == {"at", "status", "task_id", "error"} for x in h),
          f"keys={sorted(h[0])}")

    # error 不得含明文 API Key
    async def case_key():
        tmp2 = tempfile.mkdtemp(prefix="rb_histkey_")
        _, s, sid2 = make_schedule(tmp2, KeyLoop(), {"type": "interval", "seconds": 60})
        await s.run_now(sid2)
        await asyncio.sleep(0.05)
        return s.history(sid2)[0]["error"]
    err = asyncio.run(case_key())
    check(S, "history.error 不含明文 API Key", KeyLoop.KEY not in err, f"error={err[:120]}")

    # run_now 直接返回给前端的 error 同样不得含明文 API Key
    class KeySessions(FakeSessions):
        def create(self, data):
            raise RuntimeError("auth failed: " + KeyLoop.KEY)

    async def case_resp():
        tmp3 = tempfile.mkdtemp(prefix="rb_respkey_")
        ctx = sched_ctx(tmp3, FastLoop())
        ctx.sessions = KeySessions()
        s = create_sched(ctx)
        r = s.create({"name": "x", "trigger": {"type": "interval", "seconds": 60},
                      "action": {"prompt": "hi"}})
        return await s.run_now(r["id"])
    resp = asyncio.run(case_resp())
    check(S, "run_now 返回 error 不含明文 API Key",
          KeyLoop.KEY not in str(resp.get("error", "")), f"resp={resp}")


# ==================================================================== 5. cost
def section_cost() -> None:
    print("\n=== [5] cost 并发累加 / 预算边界 / 定价 / 损坏降级 ===")
    S = "5-cost"

    # 并发 30 次 record_cost 不丢累加
    tmp = tempfile.mkdtemp(prefix="rb_cost_conc_")
    led = CostLedger(ctx_for(tmp), Path(tmp) / "cost.json")
    with ThreadPoolExecutor(max_workers=30) as ex:
        list(ex.map(lambda i: led.record("t1", {"prompt_tokens": 1, "completion_tokens": 0, "model": "x"}),
                    range(30)))
    d = json.loads((Path(tmp) / "cost.json").read_text())["tasks"]["t1"]
    check(S, "并发 30 次 calls 累加不丢", d["calls"] == 30, f"calls={d['calls']} (期望 30)")
    check(S, "并发 30 次 tokens 累加不丢", d["prompt_tokens"] == 30, f"prompt_tokens={d['prompt_tokens']}")
    check(S, "并发 30 次 usd 累加不丢", abs(d["usd"] - 30 * 0.5 / 1_000_000) < 1e-12, f"usd={d['usd']}")

    # budget_check 恰好等于预算不误判
    tmp2 = tempfile.mkdtemp(prefix="rb_cost_eq_")
    led2 = CostLedger(ctx_for(tmp2), Path(tmp2) / "cost.json")
    led2.start("eq", 0.5)
    p = Path(tmp2) / "cost.json"
    d = json.loads(p.read_text())
    d["tasks"]["eq"]["usd"] = 0.5
    p.write_text(json.dumps(d))
    try:
        led2.check("eq")
        check(S, "恰好等于预算不误判超额", True, "check 未抛 BudgetExceeded")
    except BudgetExceeded as exc:
        check(S, "恰好等于预算不误判超额", False, str(exc))
    d["tasks"]["eq"]["usd"] = 0.5000001
    p.write_text(json.dumps(d))
    try:
        led2.check("eq")
        check(S, "略超预算抛出 BudgetExceeded", False, "未抛异常")
    except BudgetExceeded:
        check(S, "略超预算抛出 BudgetExceeded", True, "BudgetExceeded")

    # 未知模型定价回退
    tmp3 = tempfile.mkdtemp(prefix="rb_cost_price_")
    led3 = CostLedger(ctx_for(tmp3), Path(tmp3) / "cost.json")
    known = led3.record("k", {"prompt_tokens": 1_000_000, "model": "deepseek-flash"})
    unknown = led3.record("u", {"prompt_tokens": 1_000_000, "model": "totally-unknown"})
    check(S, "已知模型定价正确", abs(known["usd"] - 0.14) < 1e-9, f"usd={known['usd']} (期望 0.14)")
    check(S, "未知模型回退默认定价", abs(unknown["usd"] - 0.5) < 1e-9, f"usd={unknown['usd']} (期望 0.5)")

    # cost.json 结构损坏：所有读写入口降级不抛
    tmp4 = tempfile.mkdtemp(prefix="rb_cost_corrupt_")
    p4 = Path(tmp4) / "cost.json"
    p4.write_text(json.dumps({"tasks": {"bad": {"usd": "oops", "total_tokens": "xx",
                                                 "prompt_tokens": None, "calls": "NaN",
                                                 "budget_usd": 1.0, "exceeded": "false"}}}))
    led4 = CostLedger(ctx_for(tmp4), p4)
    for name, fn in [
        ("summary", lambda: led4.summary()),
        ("tasks", lambda: led4.tasks()),
        ("check", lambda: led4.check("bad")),
        ("record", lambda: led4.record("bad", {"prompt_tokens": 1})),
        ("start", lambda: led4.start("bad", 1.0)),
    ]:
        try:
            fn()
            check(S, f"cost.json 损坏 {name} 不抛", True, "正常返回")
        except Exception as exc:  # noqa: BLE001
            check(S, f"cost.json 损坏 {name} 不抛", False, f"{type(exc).__name__}: {exc}")

    # 完全损坏（非法 JSON）也降级
    tmp5 = tempfile.mkdtemp(prefix="rb_cost_broken_")
    p5 = Path(tmp5) / "cost.json"
    p5.write_text("{not json at all")
    led5 = CostLedger(ctx_for(tmp5), p5)
    try:
        led5.record("t", {"prompt_tokens": 1})
        check(S, "cost.json 非法 JSON 降级不抛", True, "record 正常返回")
    except Exception as exc:  # noqa: BLE001
        check(S, "cost.json 非法 JSON 降级不抛", False, f"{type(exc).__name__}: {exc}")


# ================================================================ 6. worktree
def section_worktree() -> None:
    print("\n=== [6] worktree 路径限制 / 符号链接 / 超时 / 失败降级 ===")
    S = "6-worktree"

    # cleanup 路径严格限制在 .runtime/worktrees/<task_id>：不得删任意目录
    tmp = tempfile.mkdtemp(prefix="rb_wt_cleanup_")
    ctx = ctx_for(tmp)
    outside = Path(tmp) / "IMPORTANT"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("do not delete")
    wt_dir = Path(tmp) / "worktrees"
    wt_dir.mkdir(parents=True)
    rec = Path(tmp) / "worktrees.json"
    rec.write_text(json.dumps({"t1": {"path": str(outside), "project": "x",
                                       "branch": "harness/t1", "repo": str(outside)}}))
    wm = WorktreeManager(ctx, rec, wt_dir)
    r = asyncio.run(wm.cleanup("t1"))
    check(S, "cleanup 拒绝越界路径（不删外部目录）", sentinel.exists(),
          f"cleanup returned {r}, sentinel.exists={sentinel.exists()}")

    # status / merge 也不得对越界记录执行 git（防御纵深）
    rec.write_text(json.dumps({"t1": {"path": str(outside), "project": "x",
                                       "branch": "harness/t1", "repo": str(outside)}}))
    wm = WorktreeManager(ctx, rec, wt_dir)
    sres = asyncio.run(wm.status("t1"))
    check(S, "status 拒绝越界路径", bool(sres.get("error")) and sres.get("error") != "worktree 目录不存在",
          f"status={sres}")
    mres = asyncio.run(wm.merge("t1", "msg"))
    check(S, "merge 拒绝越界路径", mres.get("ok") is False and bool(mres.get("error")),
          f"merge={mres}")

    # 合法路径仍可清理（确认未误伤正常流程）
    tmp = tempfile.mkdtemp(prefix="rb_wt_cleanup_ok_")
    ctx = ctx_for(tmp)
    wt_dir = Path(tmp) / "worktrees"
    legit = wt_dir / "t_ok"
    legit.mkdir(parents=True)
    (legit / "file.txt").write_text("x")
    rec = Path(tmp) / "worktrees.json"
    rec.write_text(json.dumps({"t_ok": {"path": str(legit), "project": "x",
                                          "branch": "harness/t_ok", "repo": ""}}))
    wm = WorktreeManager(ctx, rec, wt_dir)
    r = asyncio.run(wm.cleanup("t_ok"))
    check(S, "cleanup 合法路径正常清理", r is True and not legit.exists(),
          f"returned={r} dir.exists={legit.exists()}")

    # projects 扫描不能被符号链接骗出 workspace
    tmp2 = tempfile.mkdtemp(prefix="rb_wt_symlink_")
    ctx2 = ctx_for(tmp2)
    proj_root = ctx2.workspace / "projects"
    proj_root.mkdir(parents=True)
    (proj_root / "real").mkdir()
    subprocess.run(["git", "init", "-q", str(proj_root / "real")], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ext = Path(tmp2) / "external_repo"
    ext.mkdir()
    subprocess.run(["git", "init", "-q", str(ext)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (proj_root / "evil_link").symlink_to(ext, target_is_directory=True)
    wm2 = WorktreeManager(ctx2, Path(tmp2) / "worktrees.json", Path(tmp2) / "worktrees")
    rows = wm2.projects()
    names = [x["name"] for x in rows]
    check(S, "projects 不列出符号链接指向的外部仓库", "evil_link" not in names, f"names={names}")
    check(S, "projects 仍列出合法真实仓库", "real" in names, f"names={names}")
    check(S, "projects 全部路径都在 workspace/projects 内",
          all(util.within(x["path"], proj_root) for x in rows),
          f"paths={[x['path'] for x in rows]}")

    # prepare 失败返回 error 字段不抛
    tmp3 = tempfile.mkdtemp(prefix="rb_wt_fail_")
    orc = create_orc(ctx_for(tmp3))
    try:
        res = asyncio.run(orc.prepare({"id": "t_1", "worktree_project": "nonexistent-project"}))
        ok = isinstance(res, dict) and res.get("worktree_path") is None and bool(res.get("error"))
        check(S, "prepare 失败返回 error 不抛", ok, str(res))
    except Exception as exc:  # noqa: BLE001
        check(S, "prepare 失败返回 error 不抛", False, f"{type(exc).__name__}: {exc}")

    # prepare 复用路径也必须限制在 worktrees/<task_id>（防 task 注入任意路径）
    tmp4 = tempfile.mkdtemp(prefix="rb_wt_reuse_")
    ctx4 = ctx_for(tmp4)
    wt4 = Path(tmp4) / "worktrees"
    wt4.mkdir(parents=True)
    injected = Path(tmp4) / "INJECTED"
    injected.mkdir()
    wm4 = WorktreeManager(ctx4, Path(tmp4) / "worktrees.json", wt4)
    res4 = asyncio.run(wm4.prepare({"id": "t_inj", "worktree_project": "x",
                                    "worktree_path": str(injected)}))
    check(S, "prepare 复用路径拒绝越界注入", res4.get("worktree_path") is None,
          f"result={res4}")

    # git 超时：必须真正杀掉进程组，且不被孙进程拖住（用假 git 模拟）
    def case_timeout():
        tdir = tempfile.mkdtemp(prefix="rb_wt_timeout_")
        fakebin = Path(tdir) / "bin"
        fakebin.mkdir()
        pidfile = Path(tdir) / "child.pid"
        git = fakebin / "git"
        git.write_text('#!/bin/sh\nsleep 3 &\necho $! > "%s"\necho started\nwait\n' % pidfile)
        git.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        old_timeout = getattr(sys.modules["modules.orchestration.worktree"], "GIT_TIMEOUT")
        os.environ["PATH"] = str(fakebin) + os.pathsep + old_path
        sys.modules["modules.orchestration.worktree"].GIT_TIMEOUT = 1
        ctx5 = ctx_for(tdir)
        wm5 = WorktreeManager(ctx5, Path(tdir) / "wt.json", Path(tdir) / "worktrees")

        async def run():
            t0 = time.perf_counter()
            try:
                res = await asyncio.wait_for(wm5._git(Path(tdir), "status"), 8)
            except asyncio.TimeoutError:
                return 99.0, "OUTER-HANG", True
            return time.perf_counter() - t0, res, False
        try:
            elapsed, res, hang = asyncio.run(run())
        finally:
            os.environ["PATH"] = old_path
            sys.modules["modules.orchestration.worktree"].GIT_TIMEOUT = old_timeout
            try:
                pid = int(pidfile.read_text().strip())
                os.kill(pid, 9)
            except Exception:  # noqa: BLE001
                pass
        return elapsed, res, hang
    elapsed, res, hang = case_timeout()
    check(S, "git 超时不抛异常、返回 error 元组",
          isinstance(res, tuple) and res[0] == -1 and "超时" in res[2], f"res={res}")
    check(S, "git 超时真正杀进程组（不被孙进程拖住）", (not hang) and elapsed < 2.0,
          f"elapsed={elapsed:.2f}s (超时=1s, 孙进程 sleep 3s)")

    # 真实 git 仓库 prepare / cleanup 闭环（tmp 内自建，不碰 workspace/projects）
    def case_real_git():
        tdir = tempfile.mkdtemp(prefix="rb_wt_real_")
        ctx6 = ctx_for(tdir)
        proj = ctx6.workspace / "projects" / "demo"
        proj.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(proj)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(proj), "config", "user.email", "a@b.c"], check=True)
        subprocess.run(["git", "-C", str(proj), "config", "user.name", "a"], check=True)
        (proj / "README.md").write_text("hello")
        subprocess.run(["git", "-C", str(proj), "add", "."], check=True)
        subprocess.run(["git", "-C", str(proj), "commit", "-q", "-m", "init"], check=True)
        orc = create_orc(ctx6)
        res = asyncio.run(orc.prepare({"id": "t_demo", "worktree_project": "demo"}))
        ok_prepare = bool(res.get("worktree_path")) and Path(res["worktree_path"]).is_dir()
        cleaned = asyncio.run(orc.cleanup_worktree("t_demo"))
        removed = not Path(res["worktree_path"]).exists() if res.get("worktree_path") else False
        return ok_prepare, cleaned, removed, res
    ok_prepare, cleaned, removed, res = case_real_git()
    check(S, "真实 git 仓库 prepare 建出 worktree", ok_prepare, str(res))
    check(S, "真实 git 仓库 cleanup 返回 True", cleaned is True, f"cleanup={cleaned}")
    check(S, "cleanup 后工作副本已删除", removed, f"path={res.get('worktree_path')}")


# =================================================================== 7. orders
def section_orders() -> None:
    print("\n=== [7] orders advance 越界 / mise 容错 ===")
    S = "7-orders"
    tmp = tempfile.mkdtemp(prefix="rb_ord_")
    o = OrdersStore(Path(tmp) / "orders.json")
    oid = o.create({"title": "x", "stages": [{"name": "a"}, {"name": "b"}]})["id"]
    r1 = o.advance(oid)
    r2 = o.advance(oid)
    check(S, "advance 第一步未完成", r1["done"] is False and r1["order"]["current_stage"] == 1,
          f"done={r1['done']} current_stage={r1['order']['current_stage']}")
    check(S, "advance 最后一步后 done=True", r2["done"] is True and r2["order"]["current_stage"] == 2,
          f"done={r2['done']} current_stage={r2['order']['current_stage']}")
    for _ in range(3):
        o.advance(oid)
    after = o.get(oid)["current_stage"]
    check(S, "越过最后 stage 后继续 advance 幂等钳位", after == 2,
          f"current_stage={after} (期望 2，不应无限增长)")

    # advance 不存在的订单返回 error 不抛
    r = o.advance("nope")
    check(S, "advance 不存在订单返回 error", isinstance(r, dict) and bool(r.get("error")), str(r))

    # mise 对空 / 异常数据容错
    tmp2 = tempfile.mkdtemp(prefix="rb_mise_")
    orc = create_orc(ctx_for(tmp2))
    for label, val in [("None", None), ("[]", []), ("int", 5), ("str", "abc"),
                       ("dict", {"a": 1}), ("weird-list", [None, 1, "x", {}, {"status": "running"}])]:
        try:
            r = orc.mise(val)
            ok = isinstance(r, dict) and "text" in r and isinstance(r.get("tasks"), dict)
            check(S, f"mise 容错 {label}", ok, f"tasks={r.get('tasks')}")
        except Exception as exc:  # noqa: BLE001
            check(S, f"mise 容错 {label}", False, f"{type(exc).__name__}: {exc}")
    # mise 含订单行（rows 结构）
    orc.create_order({"title": "o1", "stages": [{"name": "s1"}]})
    r = orc.mise([])
    check(S, "mise 含 orders 行与 text", len(r["orders"]) == 1 and "## Mise 快照" in r["text"],
          f"orders={r['orders']}")


# ===================================================================== main
SECTIONS = {
    "cron": section_cron,
    "tick": section_tick,
    "concurrency": section_concurrency,
    "history": section_history,
    "cost": section_cost,
    "worktree": section_worktree,
    "orders": section_orders,
}


def main() -> int:
    only = sys.argv[1] if len(sys.argv) > 1 else None
    for key, fn in SECTIONS.items():
        if only and key != only:
            continue
        fn()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = [x for x in RESULTS if not x[1]]
    print("\n" + "=" * 72)
    print(f"总计 {len(RESULTS)} 项：PASS {passed} / FAIL {len(failed)}")
    for sec, _, detail in failed:
        print(f"  FAIL [{sec}] {detail}")
    print("=" * 72)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
