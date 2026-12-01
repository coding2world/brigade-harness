"""截取能力市场页（插件 + 剧本）验证前端渲染。"""

from __future__ import annotations

import sys

sys.path.insert(0, ".")

from playwright.sync_api import sync_playwright  # noqa: E402

OUT = "screenshots"
SHOTS = [
    ("8-市场-全部", 1440, 900, None),
    ("9-市场-剧本", 1440, 900, "playbook"),
    ("10-手机-市场", 390, 844, None),
]


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        for name, w, h, kind in SHOTS:
            ctx = browser.new_context(viewport={"width": w, "height": h})
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto("http://127.0.0.1:3080/", wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(900)
            # 窄屏导航在抽屉内，用 JS 触发避免可见性限制
            page.evaluate("""() => {
              const b = document.querySelector('#nav button[data-view="market"]');
              if (b) b.click();
            }""")
            page.wait_for_timeout(700)
            if kind:
                page.evaluate("""(kind) => {
                  const b = document.querySelector('#market-kind-filter [data-kind="' + kind + '"]');
                  if (b) b.click();
                }""", kind)
                page.wait_for_timeout(500)
            cards = page.locator("#catalog-grid .catalog-card").count()
            badges = page.locator("#catalog-grid .kind-badge").count()
            width = page.evaluate("document.documentElement.scrollWidth")
            page.screenshot(path=f"{OUT}/{name}.png")
            print(f"{name}: 卡片={cards} 徽章={badges} scrollW={width} 报错={len(errors)}")
            if errors:
                print("  ERRORS:", errors[:3])
            ctx.close()
        browser.close()


if __name__ == "__main__":
    main()
