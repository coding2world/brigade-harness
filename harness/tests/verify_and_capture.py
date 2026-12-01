"""验证 DSML 修复 + 重截剧本/定时任务页面（桌面与手机）。"""
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:3080"
OUT = Path(__file__).resolve().parent.parent / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)


def real_chat_check() -> None:
    with httpx.Client(timeout=120) as c:
        s = c.post(f"{BASE}/api/sessions", json={"title": "DSML 修复验证", "mode": "chat"}).json()
        t = c.post(
            f"{BASE}/api/chat",
            json={
                "session_id": s["id"],
                "prompt": "用一句话说明什么是 git worktree",
                "mode": "chat",
                "budget_usd": 0.15,
            },
        ).json()
        import time

        final = {}
        for _ in range(90):
            final = c.get(f"{BASE}/api/tasks/{t['id']}").json()
            if final.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(1)
        text = final.get("final") or ""
        print("status =", final.get("status"))
        print("final  =", text[:180])
        assert final.get("status") == "completed", final
        assert "DSML" not in text and "<｜｜" not in text, "回答仍有 DSML 标记"
        assert text.strip() and "无文本输出" not in text, "回答为空"
        c.delete(f"{BASE}/api/sessions/{s['id']}")
    print("CHAT CLEAN PASS")


def shoot_pages() -> None:
    with httpx.Client(timeout=30) as c:
        # 造一个演示任务让页面有内容，截完删掉
        demo = c.post(
            f"{BASE}/api/schedules",
            json={
                "name": "每日晨间代码巡检",
                "enabled": False,
                "trigger": {"type": "cron", "expr": "0 9 * * 1-5"},
                "action": {
                    "prompt": "检查昨日提交，列出风险点与待办",
                    "mode": "auto",
                    "playbook": "",
                    "skills": [],
                    "budget_usd": 1.0,
                    "workspace": "",
                },
            },
        ).json()
        sid = demo.get("id")
        print("demo schedule =", sid, "|", demo.get("trigger_text"))

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            for name, w, h, mobile in [
                ("5-剧本管理页.png", 1440, 900, False),
                ("6-定时任务页.png", 1440, 900, False),
                ("7-手机-定时任务页.png", 390, 844, True),
            ]:
                ctx = browser.new_context(
                    viewport={"width": w, "height": h},
                    device_scale_factor=2 if mobile else 1,
                    is_mobile=mobile,
                    has_touch=mobile,
                    user_agent=(
                        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
                        if mobile else None
                    ),
                )
                page = ctx.new_page()
                errs = []
                page.on("pageerror", lambda e: errs.append(str(e)))
                page.goto(BASE + "/", wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(1200)
                view = "schedules" if "定时" in name else "playbooks"
                if mobile:
                    page.click("#btn-menu")
                    page.wait_for_timeout(300)
                page.click(f'#nav button[data-view="{view}"]')
                page.wait_for_timeout(1000)
                path = OUT / name
                page.screenshot(path=str(path))
                overflow = page.evaluate(
                    "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                )
                print(f"[OK] {name} {path.stat().st_size // 1024}KB errors={len(errs)} overflow={overflow}")
                assert not errs, errs
                assert not overflow, name
                ctx.close()
            browser.close()
    finally:
        if sid:
            with httpx.Client(timeout=30) as c:
                c.delete(f"{BASE}/api/schedules/{sid}")
            print("demo schedule cleaned")


if __name__ == "__main__":
    real_chat_check()
    shoot_pages()
    print("ALL PASS")
