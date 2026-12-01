"""定时任务全面回归：cron 边界 / 校验 / CRUD / 真实触发 / history / 清理。"""

from __future__ import annotations

import datetime as dt
import sys
import time

sys.path.insert(0, ".")

import httpx  # noqa: E402

from modules.scheduling.cron import matches, next_after  # noqa: E402

B = "http://127.0.0.1:3080"
RESULTS: list[bool] = []


def ck(ok: bool, label: str) -> None:
    RESULTS.append(bool(ok))
    print(("OK   " if ok else "FAIL ") + label)


def wait_ready() -> None:
    for _ in range(60):
        try:
            resp = httpx.get(B + "/api/health", timeout=2)
            if resp.status_code == 200:
                data = resp.json()
                # S0 起 health 带 exposure 字段；没有说明 3080 上跑的是旧进程，
                # 继续测只会得到「旧代码通过」的假绿。
                if "exposure" not in data:
                    raise SystemExit(
                        "3080 上运行的是旧代码（health 无 exposure 字段），请先重启到当前版本再跑回归"
                    )
                return
        except SystemExit:
            raise
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    raise SystemExit("服务未就绪：3080 无响应（回归脚本会尝试临时启动一个实例）")


def test_cron() -> None:
    cases = [
        ("0 9 * * 1-5", dt.datetime(2026, 12, 1, 9, 0), True),    # 周二 09:00
        ("0 9 * * 1-5", dt.datetime(2026, 12, 6, 9, 0), False),   # 周日
        ("*/15 * * * *", dt.datetime(2026, 12, 1, 9, 30), True),
        ("*/15 * * * *", dt.datetime(2026, 12, 1, 9, 31), False),
        ("0 0 1 * *", dt.datetime(2026, 12, 1, 0, 0), True),
        ("0 0 * * 0", dt.datetime(2026, 12, 6, 0, 0), True),      # 0=周日
        ("0 0 * * 7", dt.datetime(2026, 12, 6, 0, 0), True),      # 7=周日
        ("30 8 1,15 * *", dt.datetime(2026, 12, 15, 8, 30), True),
        ("30 8 1,15 * *", dt.datetime(2026, 12, 14, 8, 30), False),
        ("0 */2 * * *", dt.datetime(2026, 12, 1, 10, 0), True),
        ("0 */2 * * *", dt.datetime(2026, 12, 1, 11, 0), False),
        ("0 9-17/2 * * *", dt.datetime(2026, 12, 1, 13, 0), True),
        ("0 9-17/2 * * *", dt.datetime(2026, 12, 1, 14, 0), False),
    ]
    for expr, when, expect in cases:
        got = bool(matches(expr, when))
        ck(got == expect, f"cron [{expr}] @ {when:%m-%d %H:%M} = {got}")

    nxt = next_after("0 9 * * *", dt.datetime(2026, 12, 1, 10, 30))
    ck(nxt.strftime("%m-%d %H:%M") == "12-02 09:00", f"next_after 次日 09:00 -> {nxt}")


def test_api() -> None:
    with httpx.Client(timeout=90) as c:
        st = c.get(B + "/api/schedules/status").json()
        ck(st.get("running") is True, f"调度器运行中 tick={st.get('tick_seconds')}s")

        # 校验
        ck(c.post(B + "/api/schedules", json={
            "name": "", "trigger": {"type": "cron", "expr": "0 9 * * *"},
            "action": {"prompt": "x"}}).json().get("ok") is False, "空名被拒")
        ck(c.post(B + "/api/schedules", json={
            "name": "bad-cron", "trigger": {"type": "cron", "expr": "99 * * * *"},
            "action": {"prompt": "x"}}).json().get("ok") is False, "非法 cron 被拒")
        ck(c.post(B + "/api/schedules", json={
            "name": "no-prompt", "trigger": {"type": "interval", "seconds": 60},
            "action": {}}).json().get("ok") is False, "缺 prompt 被拒")
        ck(c.post(B + "/api/schedules", json={
            "name": "too-short", "trigger": {"type": "interval", "seconds": 10},
            "action": {"prompt": "x"}}).json().get("ok") is False, "间隔 <60s 被拒")

        # 创建（一次性，1 小时后）
        at = (dt.datetime.now() + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        s = c.post(B + "/api/schedules", json={
            "name": "回归-定时检查", "enabled": True,
            "trigger": {"type": "once", "at": at},
            "action": {"prompt": "用一句话说明什么是 cron 表达式", "mode": "chat", "budget_usd": 0.1},
        }).json()
        sid = s.get("id")
        ck(bool(sid), f"创建成功 id={sid} trigger_text={s.get('trigger_text')}")
        ck(bool(s.get("next_run_at")), f"next_run_at={s.get('next_run_at')}")

        lst = c.get(B + "/api/schedules").json()
        ck(any(x["id"] == sid for x in lst), f"列表含新任务（共 {len(lst)}）")

        # 编辑：改名 + 改 cron
        u = c.put(B + "/api/schedules", json={
            "id": sid, "name": "回归-改名",
            "trigger": {"type": "cron", "expr": "0 8 * * 1-5"},
            "action": {"prompt": "用一句话说明 HTTP 状态码 404", "mode": "chat", "budget_usd": 0.1},
        }).json()
        ck(u.get("name") == "回归-改名" and bool(u.get("next_run_at")),
           f"编辑后 trigger_text={u.get('trigger_text')} next={u.get('next_run_at')}")

        # 启停
        ck(c.post(B + f"/api/schedules/{sid}/toggle", json={"enabled": False}).json().get("enabled") is False,
           "toggle 停用")
        ck(c.post(B + f"/api/schedules/{sid}/toggle", json={"enabled": True}).json().get("enabled") is True,
           "toggle 启用")

        # 立即运行（真实跑一次 chat）
        run = c.post(B + f"/api/schedules/{sid}/run").json()
        tid = run.get("task_id")
        ck(run.get("ok") is True and bool(tid), f"立即运行 task_id={tid}")
        status = ""
        for _ in range(90):
            time.sleep(1)
            status = (c.get(B + f"/api/tasks/{tid}").json().get("status") or "")
            if status in ("completed", "failed", "cancelled"):
                break
        ck(status == "completed", f"触发任务最终状态={status}")

        hist = c.get(B + f"/api/schedules/{sid}/history").json()
        ck(isinstance(hist, list) and len(hist) >= 1, f"history {len(hist)} 条")

        sessions = c.get(B + "/api/sessions").json()
        hit = [x for x in sessions if "⏰" in (x.get("title") or "")]
        ck(bool(hit), f"触发生成 ⏰ 会话（{len(hit)} 个）")

        # 清理
        ck(c.delete(B + f"/api/schedules/{sid}").json().get("ok") is True, "删除成功")
        ck(not any(x["id"] == sid for x in c.get(B + "/api/schedules").json()), "删除后列表不含")
        for x in hit:
            if "回归" in (x.get("title") or "") or "定时检查" in (x.get("title") or ""):
                c.delete(B + "/api/sessions/" + x["id"])


def main() -> None:
    wait_ready()
    test_cron()
    test_api()
    ok = sum(1 for x in RESULTS if x)
    print(f"\n==== {ok}/{len(RESULTS)} 通过 ====")
    if ok != len(RESULTS):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
