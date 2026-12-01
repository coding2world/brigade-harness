"""用 headless Chromium 给 Harness 抓界面截图（桌面 / 手机 / 抽屉 / 对话态）。"""
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parent.parent / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)
URL = "http://127.0.0.1:3080/"


def new_context(browser, w, h, mobile=False):
    return browser.new_context(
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


def shoot(page, name, note=""):
    path = OUT / name
    page.screenshot(path=str(path), full_page=False)
    print(f"[OK] {name}  {path.stat().st_size // 1024} KB  {note}")


def open_page(ctx):
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(URL, wait_until="networkidle", timeout=30000)
    page.wait_for_timeout(1500)
    return page, errors


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])

        # 1. 桌面主界面
        ctx = new_context(browser, 1440, 900)
        page, errs = open_page(ctx)
        shoot(page, "1-桌面-主界面.png", f"js_errors={len(errs)}")
        ctx.close()

        # 2. 手机主界面（修复后）
        ctx = new_context(browser, 390, 844, mobile=True)
        page, errs = open_page(ctx)
        shoot(page, "2-手机-主界面.png", f"js_errors={len(errs)}")
        # 3. 手机抽屉展开
        page.click("#btn-menu")
        page.wait_for_timeout(400)
        shoot(page, "3-手机-侧栏抽屉.png")
        ctx.close()

        # 4. 桌面对话态：选默认工作区 + 发一条 chat 消息
        ctx = new_context(browser, 1440, 900)
        page, errs = open_page(ctx)
        try:
            page.click("#btn-use-default-ws", timeout=5000)
            page.wait_for_timeout(900)
            select = page.query_selector('#mode-select')
            if select:
                select.select_option('chat')
                page.wait_for_timeout(300)
            box = page.query_selector("#input")
            if box:
                box.fill("用一句话说明什么是 git worktree")
                page.click("#btn-send")
                page.wait_for_timeout(12000)
            shoot(page, "4-桌面-对话运行态.png", f"js_errors={len(errs)}")
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 对话态截图跳过: {exc}")
        ctx.close()

        browser.close()


if __name__ == "__main__":
    main()
