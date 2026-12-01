"""剧本 CRUD + 定时任务 端到端冒烟测试（对运行中的 3080 服务）。"""
import json
import time
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:3080"
WS = Path(__file__).resolve().parent.parent.parent / "workspace"
PB_NAME = "smoke-pb-test"
PB_FILE = WS / "playbooks" / f"{PB_NAME}.md"
BODY = """# 冒烟测试剧本

- [ ] 第一步：读取项目结构
- [ ] 第二步：定位风险点
- [ ] 第三步：输出结论
"""


def main() -> None:
    created_sid = None
    with httpx.Client(timeout=120) as c:
        print("=== 1. 剧本 CRUD ===")
        # 先清理历史残留
        if PB_FILE.exists():
            c.delete(f"{BASE}/api/capabilities/playbook:{PB_NAME}")

        r = c.post(
            f"{BASE}/api/capabilities",
            json={
                "kind": "playbook",
                "name": PB_NAME,
                "description": "冒烟测试用剧本",
                "body": BODY,
            },
        )
        assert r.status_code == 200, r.text
        cap = r.json()
        assert cap.get("name") == PB_NAME and cap.get("kind") == "playbook", cap
        assert PB_FILE.exists(), "剧本文件未落盘"
        print("  create ->", cap["id"], "| 文件已写入")

        lst = c.get(f"{BASE}/api/capabilities", params={"kind": "playbook", "query": PB_NAME}).json()
        assert any(x["name"] == PB_NAME for x in lst), "列表查不到新剧本"
        print("  list   -> 命中", len(lst), "条")

        st = c.get(f"{BASE}/api/playbooks/{PB_NAME}/steps")
        assert st.status_code == 200, st.text
        steps = st.json()["steps"]
        assert len(steps) == 3, steps
        print("  steps  ->", steps)

        detail = c.get(f"{BASE}/api/capabilities/playbook:{PB_NAME}").json()
        assert "第一步" in detail["body"], "详情 body 缺失"
        print("  get    -> body 长度", len(detail["body"]))

        # 人为加一个额外 frontmatter 字段，验证编辑不丢元数据
        text = PB_FILE.read_text(encoding="utf-8")
        text = text.replace("description:", "tags: [smoke, test]\ndescription:", 1)
        PB_FILE.write_text(text, encoding="utf-8")
        r = c.put(
            f"{BASE}/api/capabilities",
            json={
                "kind": "playbook",
                "name": PB_NAME,
                "description": "冒烟测试用剧本（已改描述）",
                "body": BODY,
            },
        )
        assert r.status_code == 200, r.text
        new_text = PB_FILE.read_text(encoding="utf-8")
        assert "tags:" in new_text, "编辑后 frontmatter 其它字段被丢弃"
        assert "已改描述" in new_text, "描述未更新"
        print("  update -> 描述已改，tags 元数据保留")

        r = c.delete(f"{BASE}/api/capabilities/playbook:{PB_NAME}")
        assert r.json().get("ok") is True, r.text
        assert not PB_FILE.exists(), "删除后文件仍在"
        print("  delete -> 文件已删除")

        print("=== 2. 定时任务 ===")
        status = c.get(f"{BASE}/api/schedules/status").json()
        assert status["running"] is True, status
        print("  status ->", status["running"], "tick", status["tick_seconds"], "s")

        payload = {
            "name": "冒烟测试-定时",
            "enabled": False,  # 不自动触发，只用 run_now 验证
            "trigger": {"type": "interval", "seconds": 3600},
            "action": {
                "prompt": "用一句话说明什么是 git worktree",
                "mode": "chat",
                "playbook": "",
                "skills": [],
                "budget_usd": 0.1,
                "workspace": "",
            },
        }
        r = c.post(f"{BASE}/api/schedules", json=payload)
        assert r.status_code == 200, r.text
        sch = r.json()
        assert sch.get("id") and not sch.get("ok") is False, sch
        created_sid = sch["id"]
        print("  create ->", created_sid, "|", sch["trigger_text"], "| next", sch["next_run_at"])

        items = c.get(f"{BASE}/api/schedules").json()
        assert any(x["id"] == created_sid for x in items)
        print("  list   ->", len(items), "条")

        upd = c.put(
            f"{BASE}/api/schedules",
            json={**payload, "id": created_sid, "name": "冒烟测试-定时（改名）"},
        ).json()
        assert upd.get("name") == "冒烟测试-定时（改名）", upd
        print("  update -> 改名成功")

        tg = c.post(f"{BASE}/api/schedules/{created_sid}/toggle", json={"enabled": True}).json()
        assert tg["enabled"] is True
        tg = c.post(f"{BASE}/api/schedules/{created_sid}/toggle", json={"enabled": False}).json()
        assert tg["enabled"] is False
        print("  toggle -> True/False 均成功")

        run = c.post(f"{BASE}/api/schedules/{created_sid}/run")
        assert run.status_code == 200, run.text
        rj = run.json()
        assert rj.get("ok") and rj.get("task_id"), rj
        tid = rj["task_id"]
        print("  run_now-> task", tid)

        deadline = time.time() + 90
        final = {}
        while time.time() < deadline:
            final = c.get(f"{BASE}/api/tasks/{tid}").json()
            if final.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(1)
        print("  task status ->", final.get("status"), "| final:", (final.get("final") or "")[:80])
        assert final.get("status") == "completed", final

        hist = c.get(f"{BASE}/api/schedules/{created_sid}/history").json()
        print("  history ->", json.dumps(hist[:2], ensure_ascii=False)[:220])
        assert hist, "运行历史为空"

        r = c.delete(f"{BASE}/api/schedules/{created_sid}")
        assert r.json().get("ok") is True, r.text
        created_sid = None
        print("  delete -> 已清理")

    print("ALL PASS")


if __name__ == "__main__":
    try:
        main()
    finally:
        if PB_FILE.exists():
            PB_FILE.unlink(missing_ok=True)
