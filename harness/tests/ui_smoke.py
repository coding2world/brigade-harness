"""界面冒烟：导航 / 双接口设置 / 审批风险 / 会话搜索 / 暗色 / 移动端。

依赖 Playwright（brigade/venv 已装）。没有 Playwright 或无 3080 实例时**跳过并退出 0**，
避免在没装浏览器的机器上把回归搞红；有浏览器时逐项断言。
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

try:
    import httpx
    from playwright.sync_api import sync_playwright
except Exception as exc:  # noqa: BLE001
    print(f"SKIP：缺少 httpx / playwright（{exc}）")
    raise SystemExit(0)

BASE = "http://127.0.0.1:3080"
RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    RESULTS.append((bool(ok), label))
    print(("OK   " if ok else "FAIL ") + label + (f" | {detail}" if detail else ""))


def main() -> int:
    try:
        if httpx.get(BASE + "/api/health", timeout=3).status_code != 200:
            print("SKIP：3080 上没有实例")
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"SKIP：3080 不可达（{exc}）")
        return 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append("pageerror:" + str(e)))
        page.on("console", lambda m: errors.append("console:" + m.text) if m.type == "error" else None)
        page.goto(BASE + "/", wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1200)

        # 1) 导航：剧本入口已并入市场，不再出现在侧栏
        nav = page.eval_on_selector_all("#nav button", "els => els.map(e => e.textContent.trim())")
        check(nav == ["对话", "记忆", "市场", "定时任务", "设置"], "侧栏导航 5 项且无「剧本」", str(nav))

        # 2) 顶栏模型接口徽章
        badge = (page.text_content("#provider-badge") or "").strip()
        check(("OpenAI" in badge or "Anthropic" in badge) and "·" in badge, "顶栏显示接口与模型", badge)

        # 2b) 输入区：模式在底部；剧本/技能不占位（用 / 指定）
        if page.eval_on_selector("#input", "el => el.disabled"):
            page.evaluate("""() => { const s = document.getElementById('workspace-select');
              if (s && s.options.length > 1) { s.selectedIndex = 1; s.dispatchEvent(new Event('change')); } }""")
            page.wait_for_timeout(300)
        mode = page.input_value("#mode-select")
        check(mode == "standard", "默认模式下拉为 Standard", mode)
        check(not page.evaluate("() => !!document.getElementById('playbook-select')"), "不再显示剧本下拉")
        check(not page.evaluate("() => !!document.getElementById('btn-skills')"), "不再显示技能下拉")
        placeholder = page.get_attribute("#input", "placeholder") or ""
        check("输入 /" in placeholder, "占位符提示 / 指定剧本或技能", placeholder)

        # 2c) / 命令：剧本/技能/选项清单，Esc 关闭，插入 token
        page.fill("#input", "/")
        page.wait_for_timeout(400)
        slash_items = page.eval_on_selector_all("#slash-menu .slash-item", "els => els.length")
        kinds = page.eval_on_selector_all("#slash-menu .slash-kind", "els => els.map(e => e.textContent.trim())")
        check(page.is_visible("#slash-menu") and slash_items > 0, "/ 弹出剧本/技能菜单", f"{slash_items} 项")
        check("剧本" in kinds and "技能" in kinds and "选项" in kinds, "菜单同时含剧本/技能/选项", str(set(kinds)))
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        check(not page.is_visible("#slash-menu"), "Esc 关闭 / 菜单")
        page.fill("#input", "/no")
        page.wait_for_timeout(300)
        page.click("#slash-menu .slash-item")
        page.wait_for_timeout(200)
        check(page.input_value("#input").startswith("/no-playbook"), "可插入「不用剧本」token", page.input_value("#input"))
        page.fill("#input", "")
        page.wait_for_timeout(100)

        # 3) 审批风险分层（纯函数，暴露在 window.Brigade）
        risk_high = page.evaluate("() => window.Brigade.approvalRisk({tool:'builtin__run_command',arguments:{command:'rm -rf build'}}).level")
        risk_mid = page.evaluate("() => window.Brigade.approvalRisk({tool:'builtin__run_command',arguments:{command:'ls -la'}}).level")
        risk_low = page.evaluate("() => window.Brigade.approvalRisk({tool:'builtin__read_file',arguments:{path:'a.txt'}}).level")
        check(risk_high == "high", "rm 判定为高风险", risk_high)
        check(risk_mid == "mid", "普通命令判定为中风险", risk_mid)
        check(risk_low == "low", "只读工具判定为低风险", risk_low)

        # 4) 设置：双接口卡片 + 切换后地址/模型跟着变
        page.click("#btn-open-settings")
        page.wait_for_timeout(400)
        cards = page.eval_on_selector_all(".provider-card", "els => els.map(e => e.dataset.provider)")
        check(cards == ["openai", "anthropic"], "设置里有 OpenAI / Anthropic 两张卡", str(cards))
        page.click('.provider-card[data-provider="anthropic"]')
        page.wait_for_timeout(250)
        base_url = page.input_value("#cfg-base-url")
        model = page.input_value("#cfg-model")
        check("anthropic.com" in base_url and model.startswith("claude"), "切 Anthropic 后地址/模型默认值正确",
              f"{base_url} | {model}")
        page.click('.provider-card[data-provider="openai"]')
        page.wait_for_timeout(200)
        check("anthropic.com" not in page.input_value("#cfg-base-url"), "切回 OpenAI 恢复该接口地址")
        page.click("#btn-close-drawer")
        page.wait_for_timeout(250)
        if page.is_visible("#confirm-modal"):
            page.click("#confirm-ok")
            page.wait_for_timeout(300)

        # 5) 市场 → 剧本分支：我的剧本可见且有卡片
        page.click('#nav button[data-view="market"]')
        page.wait_for_timeout(700)
        page.click('#market-kind-filter button[data-kind="playbook"]')
        page.wait_for_timeout(1200)
        check(page.is_visible("#market-mine"), "剧本分支显示「我的剧本」")
        count = page.eval_on_selector_all("#pb-list .pb-card", "els => els.length")
        check(count > 0, "我的剧本有卡片", f"{count} 张")

        # 6) 会话搜索过滤
        page.click('#nav button[data-view="chat"]')
        page.wait_for_timeout(300)
        page.fill("#session-search", "zzz-not-exist")
        page.wait_for_timeout(300)
        check(page.eval_on_selector_all("#session-list .session-item", "els => els.length") == 0,
              "搜索无结果时列表为空")
        page.fill("#session-search", "")
        page.wait_for_timeout(200)

        # 7) 暗色主题
        page.click("#btn-theme")
        page.wait_for_timeout(300)
        check(page.eval_on_selector("html", "el => el.dataset.theme") == "dark", "可切到暗色主题")
        page.click("#btn-theme")
        page.wait_for_timeout(200)

        check(not errors, "无 JS 控制台错误", "; ".join(errors[:3]))
        ctx.close()

        # 8) 移动端无横向溢出
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        page = ctx.new_page()
        page.goto(BASE + "/", wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1000)
        overflow = page.evaluate("() => document.documentElement.scrollWidth > document.documentElement.clientWidth + 1")
        check(not overflow, "移动端无横向溢出")
        ctx.close()
        browser.close()

    passed = sum(1 for ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 68)
    for ok, label in RESULTS:
        if not ok:
            print(f"FAIL {label}")
    print(f"==== UI：{passed}/{total} 通过 ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
