"""验证市场双分支：默认插件分支、切到剧本分支、已装列表标题同步。"""

from __future__ import annotations

import sys

sys.path.insert(0, ".")

from playwright.sync_api import sync_playwright  # noqa: E402

URL = "http://127.0.0.1:3080/"
RESULT: list[bool] = []


def ck(ok: bool, label: str) -> None:
    RESULT.append(bool(ok))
    print(("OK   " if ok else "FAIL ") + label)


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(URL, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(900)
        page.evaluate("""() => {
          const b = document.querySelector('#nav button[data-view="market"]');
          if (b) b.click();
        }""")
        page.wait_for_timeout(900)

        # 默认：插件分支
        active = page.evaluate("() => { const b = document.querySelector('#market-kind-filter .segment.active'); return b ? b.getAttribute('data-kind') : null; }")
        ck(active == "plugin", f"默认分支 = {active}")
        badges = page.locator("#catalog-grid .kind-badge").all_inner_texts()
        ck(len(badges) > 0 and all(b == "插件" for b in badges), f"插件分支只显示插件：{badges}")
        title = page.evaluate("() => { const e = document.getElementById('installed-title'); return e ? e.textContent : null; }")
        ck(title == "已安装插件", f"右侧标题 = {title}")
        pb_count = page.evaluate("() => { const e = document.getElementById('branch-playbook-count'); return e ? e.textContent : null; }")
        ck(pb_count not in (None, "0"), f"剧本分支角标 = {pb_count}")
        page.screenshot(path="screenshots/12-市场-插件分支.png")

        # 切到剧本分支
        page.evaluate("""() => {
          const b = document.querySelector('#market-kind-filter [data-kind="playbook"]');
          if (b) b.click();
        }""")
        page.wait_for_timeout(700)
        badges2 = page.locator("#catalog-grid .kind-badge").all_inner_texts()
        ck(len(badges2) > 0 and all(b == "剧本" for b in badges2), f"剧本分支只显示剧本：{badges2}")
        title2 = page.evaluate("() => { const e = document.getElementById('installed-title'); return e ? e.textContent : null; }")
        ck(title2 == "已添加剧本", f"右侧标题切换 = {title2}")
        page.screenshot(path="screenshots/13-市场-剧本分支.png")

        # 手机视口
        mob = browser.new_context(viewport={"width": 390, "height": 844})
        mp = mob.new_page()
        merr: list[str] = []
        mp.on("pageerror", lambda e: merr.append(str(e)))
        mp.goto(URL, wait_until="networkidle", timeout=30000)
        mp.wait_for_timeout(900)
        mp.evaluate("""() => {
          const b = document.querySelector('#nav button[data-view="market"]');
          if (b) b.click();
        }""")
        mp.wait_for_timeout(700)
        mp.screenshot(path="screenshots/14-手机-市场分支.png")
        width = mp.evaluate("document.documentElement.scrollWidth")
        ck(width == 390, f"手机无横向溢出 scrollW={width}")

        ck(not errors and not merr, f"JS 报错 = {len(errors) + len(merr)}")
        browser.close()

    ok = sum(1 for x in RESULT if x)
    print(f"\n==== {ok}/{len(RESULT)} 通过 ====")
    if ok != len(RESULT):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
