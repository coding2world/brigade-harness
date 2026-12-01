"""Review E · 前端交互 / 渲染 / 契约对齐 只读审查脚本。

只读生产代码；仅通过 API + 浏览器驱动验证。
产生的会话 / 剧本 / 笔记 / 定时任务全部在最后清理。
运行：../venv/bin/python tests/review_e.py
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:3080"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SHOT = ROOT / "screenshots"

R: dict = {
    "pageerrors": [],
    "console_errors": [],
    "api_4xx": [],
    "xss": {},
    "sse": {},
    "race": {},
    "mobile": [],
    "schedules": [],
    "playbooks": {},
    "notes": [],
}


def http(method: str, path: str, body: dict | None = None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- 静态端点对齐
def route_table() -> list[tuple[str, str]]:
    src = (ROOT / "api" / "routes.py").read_text(encoding="utf-8")
    out = []
    for m in re.finditer(r'@api\.(get|post|put|patch|delete)\("([^"]+)"\)', src):
        out.append((m.group(1).upper(), "/api" + m.group(2)))
    return out


def route_regex(path: str) -> re.Pattern:
    p = re.escape(path)
    p = re.sub(r"\\\{[^}]+?\\\}", "[^/]+", p)
    p = p.replace("\\{cid\\:path\\}", ".+")
    return re.compile("^" + p + "$")


JS_CALLS: list[tuple[str, str, str]] = [
    # (method, path, 文件:行/说明)
    ("GET", "/api/bootstrap", "app.js:182"),
    ("GET", "/api/sessions", "app.js:243"),
    ("POST", "/api/sessions", "app.js:251"),
    ("PATCH", "/api/sessions/{id}", "app.js:385"),
    ("PATCH", "/api/sessions/{id}", "app.js:483"),
    ("PATCH", "/api/sessions/{id}", "app.js:540"),
    ("DELETE", "/api/sessions/{id}", "app.js:400"),
    ("GET", "/api/capabilities?kind=playbook", "app.js:562"),
    ("GET", "/api/capabilities?kind=skill", "app.js:563"),
    ("POST", "/api/chat", "app.js:1194"),
    ("GET", "/api/tasks/{tid}", "app.js:307"),
    ("GET", "/api/tasks/{tid}/stream", "app.js:739"),
    ("POST", "/api/tasks/{tid}/resume", "app.js:970"),
    ("POST", "/api/tasks/{tid}/cancel", "app.js:1241"),
    ("POST", "/api/approvals/{aid}", "app.js:1047"),
    ("POST", "/api/config", "app.js:1327"),
    ("GET", "/api/workspaces", "app.js:1364"),
    ("POST", "/api/workspaces", "app.js:1363"),
    ("DELETE", "/api/workspaces/{id}", "app.js:1378"),
    ("GET", "/api/brain/checkup", "app.js:1397"),
    ("GET", "/api/brain/notes", "app.js:1398"),
    ("GET", "/api/brain/note", "app.js:1526"),
    ("GET", "/api/marketplaces", "app.js:1538"),
    ("GET", "/api/marketplace/catalog", "app.js:1539"),
    ("GET", "/api/plugins", "app.js:1540"),
    ("POST", "/api/marketplace/install", "app.js:1654"),
    ("POST", "/api/plugins/{id}/toggle", "app.js:1667"),
    ("DELETE", "/api/plugins/{id}", "app.js:1679"),
    ("DELETE", "/api/marketplaces/{id}", "app.js:1707"),
    ("GET", "/api/capabilities?kind=playbook", "playbooks.js:108"),
    ("GET", "/api/capabilities/{cid}", "playbooks.js:239"),
    ("POST", "/api/capabilities", "playbooks.js:270"),
    ("PUT", "/api/capabilities", "playbooks.js:271"),
    ("DELETE", "/api/capabilities/{cid}", "playbooks.js:294"),
    ("POST", "/api/capabilities/reload", "playbooks.js:306"),
    ("GET", "/api/schedules", "schedules.js:72"),
    ("GET", "/api/schedules/status", "schedules.js:86"),
    ("GET", "/api/capabilities?kind=playbook", "schedules.js:97"),
    ("POST", "/api/schedules/{id}/toggle", "schedules.js:308"),
    ("POST", "/api/schedules/{id}/run", "schedules.js:320"),
    ("DELETE", "/api/schedules/{id}", "schedules.js:332"),
    ("POST", "/api/schedules", "schedules.js:533"),
    ("PUT", "/api/schedules", "schedules.js:534"),
]


def check_endpoints() -> list[dict]:
    table = route_table()
    rows = []
    for method, path, where in JS_CALLS:
        path_no_q = path.split("?")[0]
        hit = []
        for rm, rp in table:
            if rm != method:
                continue
            try:
                if route_regex(rp).match(path_no_q):
                    hit.append(rp)
            except re.error:
                continue
        rows.append({"method": method, "path": path, "where": where, "match": hit})
    return rows


# ---------------------------------------------------------------- 页面工具
def attach(page, tag):
    page.on("pageerror", lambda e: R["pageerrors"].append(f"[{tag}] {e}"))
    page.on(
        "console",
        lambda m: R["console_errors"].append(f"[{tag}] {m.text}")
        if m.type == "error"
        else None,
    )

    def on_resp(r):
        try:
            u = r.url
            if "/api/" in u and r.status >= 400:
                R["api_4xx"].append((r.status, r.request.method, u.replace(BASE, "")))
        except Exception:
            pass

    page.on("response", on_resp)


ES_INIT = """
window.__eslog = {opened: [], closed: []};
(function(){
  var O = window.EventSource;
  window.EventSource = function(url){
    var es = new O(url);
    window.__eslog.opened.push(String(url));
    var c = es.close.bind(es);
    es.close = function(){ window.__eslog.closed.push(String(url)); c(); };
    return es;
  };
  window.EventSource.CLOSED = 2;
  window.EventSource.OPEN = 1;
  window.EventSource.CONNECTING = 0;
})();
window.__uncaught = [];
window.addEventListener('error', function(e){ window.__uncaught.push(String(e.message)); });
"""


def new_page(browser, width=1440, height=900, mobile=False, init=True):
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        is_mobile=mobile,
        has_touch=mobile,
    )
    page = ctx.new_page()
    if init:
        page.add_init_script(ES_INIT)
    return ctx, page


def wait_idle(page, ms=400):
    page.wait_for_timeout(ms)


def open_playbooks(page) -> None:
    """剧本管理已并入插件市场：进市场 → 切「剧本」分支（右栏即我的剧本）。"""
    page.click('#nav button[data-view="market"]')
    wait_idle(page, 500)
    page.click('#market-kind-filter button[data-kind="playbook"]')
    wait_idle(page, 900)


# ---------------------------------------------------------------- 测试主体
def make_fixtures() -> dict:
    fx = {"sessions": [], "playbook": None, "note": None, "schedules": []}
    payload = '<img src=x onerror="window.__xss1=1">'
    st, sess = http(
        "POST",
        "/api/sessions",
        {"title": "RVW-E " + payload, "workspace": "", "mode": "chat"},
    )
    if st == 200 and sess:
        fx["sessions"].append(sess["id"])
    st, sess2 = http(
        "POST",
        "/api/sessions",
        {"title": "RVW-E 普通会话", "workspace": "", "mode": "chat"},
    )
    if st == 200 and sess2:
        fx["sessions"].append(sess2["id"])

    body = (
        "### 目标\n\n"
        "- [ ] <img src=x onerror=\"window.__xss2=1\">\n"
        "- [ ] <script>window.__xss3=1</script>\n"
        "1. 正常步骤\n"
    )
    st, pb = http(
        "POST",
        "/api/capabilities",
        {
            "kind": "playbook",
            "name": "rvw-e-xss",
            "description": '<img src=x onerror="window.__xss4=1">',
            "body": body,
        },
    )
    if st == 200 and pb and (pb.get("id") or pb.get("name")):
        fx["playbook"] = pb.get("id") or "playbook:rvw-e-xss"

    st, note = http(
        "POST",
        "/api/brain/note",
        {
            "path": "review-e-xss.md",
            "content": "# T\n\n<img src=x onerror=\"window.__xss5=1\">\n\n**bold**\n",
        },
    )
    if st == 200 and note and note.get("ok"):
        fx["note"] = "review-e-xss.md"

    st, sch = http(
        "POST",
        "/api/schedules",
        {
            "name": 'RVW-E <img src=x onerror="window.__xss6=1">',
            "enabled": False,
            "trigger": {"type": "interval", "seconds": 600},
            "action": {"prompt": 'ping <script>window.__xss7=1</script>', "mode": "auto"},
        },
    )
    if st == 200 and isinstance(sch, dict) and sch.get("id"):
        fx["schedules"].append(sch["id"])
    return fx


def test_render_xss(page) -> None:
    wait_idle(page, 900)
    res = page.evaluate(
        """() => {
      const out = {};
      out.flags = ['__xss1','__xss2','__xss3','__xss4','__xss5','__xss6','__xss7']
        .map(k => [k, window[k] === 1]);
      out.imgs = document.querySelectorAll('img[src="x"]').length;
      out.scripts = Array.from(document.scripts).filter(s => (s.textContent||'').includes('__xss')).length;
      out.sessionText = (document.getElementById('session-list')||{}).textContent || '';
      out.md = DSH.renderMarkdown('<img src=x onerror="window.__m=1">');
      out.mdCode = DSH.renderMarkdown('```\\n<img src=x>\\n```');
      out.json = DSH.jsonHighlight({a:'<img src=x onerror="x">'});
      out.esc = DSH.escapeHtml('<b>"x"</b>');
      return out;
    }"""
    )
    R["xss"]["render"] = {
        "flags": res["flags"],
        "imgTagsInjected": res["imgs"],
        "scriptTags": res["scripts"],
        "sessionListShowsLiteral": '<img src=x' in res["sessionText"],
        "markdownEscaped": "&lt;img" in res["md"] and "<img" not in res["md"],
        "codeEscaped": "&lt;img" in res["mdCode"],
        "jsonEscaped": "&lt;img" in res["json"],
        "escapeHtml": res["esc"],
    }

    # 剧本页：步骤预览 / 描述
    open_playbooks(page)
    wait_idle(page, 1000)
    pb = page.evaluate(
        """() => {
      const cards = Array.from(document.querySelectorAll('.pb-card'));
      const c = cards.find(x => (x.textContent||'').includes('rvw-e-xss'));
      if (!c) return null;
      return {
        stepsText: (c.querySelector('.pb-meta-item')||{}).textContent || '',
        descHTML: (c.querySelector('.pb-desc')||{}).innerHTML || '',
        total: cards.length,
      };
    }"""
    )
    R["playbooks"]["xssCard"] = pb
    page.click('button[data-view="chat"]')
    wait_idle(page)


def test_playbook_ui(page) -> None:
    open_playbooks(page)
    wait_idle(page, 800)
    before = page.evaluate("() => document.querySelectorAll('.pb-card').length")

    # 搜索
    page.fill("#pb-search", "rvw-e")
    wait_idle(page, 250)
    filtered = page.evaluate("() => document.querySelectorAll('.pb-card').length")
    page.fill("#pb-search", "")
    wait_idle(page, 200)

    # 新建 + 实时步骤预览
    page.click("#btn-pb-new")
    wait_idle(page, 200)
    page.fill("#pb-f-name", "rvw-e-ui")
    page.fill("#pb-f-desc", "临时审查剧本")
    page.fill("#pb-f-body", "### 目标\n\n- [ ] 甲\n- [ ] 乙\n1. 丙\n")
    wait_idle(page, 200)
    preview = page.evaluate(
        """() => ({
      steps: document.querySelectorAll('#pb-step-preview .pb-step').length,
      count: (document.getElementById('pb-step-count')||{}).textContent,
    })"""
    )
    page.click("#pb-modal-save")
    wait_idle(page, 1200)
    after = page.evaluate("() => document.querySelectorAll('.pb-card').length")
    created = page.evaluate(
        """() => Array.from(document.querySelectorAll('.pb-card'))
      .some(c => (c.textContent||'').includes('rvw-e-ui'))"""
    )

    # 编辑（描述）→ 校验 PUT 生效
    if created:
        page.evaluate(
            """() => {
          const c = Array.from(document.querySelectorAll('.pb-card'))
            .find(x => (x.textContent||'').includes('rvw-e-ui'));
          const btn = Array.from(c.querySelectorAll('button')).find(b => b.textContent.trim() === '编辑');
          if (btn) btn.click();
        }"""
        )
        wait_idle(page, 400)
        ro = page.evaluate("() => (document.getElementById('pb-f-name')||{}).readOnly")
        page.fill("#pb-f-desc", "临时审查剧本-已改")
        page.click("#pb-modal-save")
        wait_idle(page, 1200)
        edited = page.evaluate(
            """() => Array.from(document.querySelectorAll('.pb-card'))
          .some(c => (c.textContent||'').includes('已改'))"""
        )
    else:
        ro, edited = None, False

    # 试跑
    page.evaluate(
        """() => {
      const c = Array.from(document.querySelectorAll('.pb-card'))
        .find(x => (x.textContent||'').includes('rvw-e-ui'));
      if (!c) return;
      const btn = Array.from(c.querySelectorAll('button')).find(b => b.textContent.trim() === '试跑');
      if (btn) btn.click();
    }"""
    )
    wait_idle(page, 500)
    tryrun = page.evaluate(
        """() => ({
      chatActive: !!document.querySelector('#view-chat.active'),
      picked: (document.getElementById('playbook-select')||{}).value,
    })"""
    )
    page.evaluate("() => { const s=document.getElementById('playbook-select'); if(s) s.value=''; }")

    # 删除（二次确认）
    open_playbooks(page)
    wait_idle(page, 900)
    page.evaluate(
        """() => {
      const c = Array.from(document.querySelectorAll('.pb-card'))
        .find(x => (x.textContent||'').includes('rvw-e-ui'));
      if (!c) return;
      const btn = Array.from(c.querySelectorAll('button')).find(b => b.textContent.trim() === '删除');
      if (btn) btn.click();
    }"""
    )
    wait_idle(page, 300)
    confirmShown = page.evaluate("() => !document.getElementById('confirm-modal').hidden")
    page.click("#confirm-ok")
    wait_idle(page, 1200)
    gone = page.evaluate(
        """() => !Array.from(document.querySelectorAll('.pb-card'))
      .some(c => (c.textContent||'').includes('rvw-e-ui'))"""
    )
    R["playbooks"].update(
        {
            "before": before,
            "searchFiltered": filtered,
            "preview": preview,
            "after": after,
            "created": created,
            "editReadonlyName": ro,
            "edited": edited,
            "tryRun": tryrun,
            "confirmShown": confirmShown,
            "deleted": gone,
        }
    )
    page.click('button[data-view="chat"]')
    wait_idle(page, 300)


def test_schedules_ui(page, fx) -> None:
    page.click('button[data-view="schedules"]')
    wait_idle(page, 1200)
    status = page.evaluate(
        "() => (document.getElementById('sch-status')||{}).textContent || ''"
    )
    cards = page.evaluate("() => document.querySelectorAll('.sch-card').length")

    cases = [
        ("rvw-e-daily", "daily", {"time": "08:15"}),
        ("rvw-e-weekly", "weekly", {"time": "07:30", "days": ["1", "3", "5"]}),
        ("rvw-e-interval", "interval", {"mins": "2"}),
        ("rvw-e-cron", "cron", {"expr": "*/5 * * * *"}),
        ("rvw-e-once", "once", {"at": "2030-01-02T10:30"}),
    ]
    made = []
    for name, kind, vals in cases:
        page.click("#btn-sch-new")
        wait_idle(page, 300)
        page.fill("#sch-f-name", name)
        page.select_option("#sch-f-trigger-type", kind)
        page.dispatch_event("#sch-f-trigger-type", "change")
        wait_idle(page, 150)
        if kind in ("daily", "weekly"):
            page.fill("#sch-f-time", vals["time"])
        if kind == "weekly":
            page.evaluate(
                """(days) => {
              document.querySelectorAll('#sch-f-weekdays input').forEach(cb => {
                cb.checked = days.includes(cb.value);
              });
            }""",
                vals["days"],
            )
        if kind == "interval":
            page.fill("#sch-f-interval", vals["mins"])
        if kind == "cron":
            page.fill("#sch-f-cron", vals["expr"])
        if kind == "once":
            page.fill("#sch-f-once", vals["at"])
        page.fill("#sch-f-prompt", "ping")
        page.click("#sch-modal-save")
        wait_idle(page, 1100)
        made.append(name)

    st, lst = http("GET", "/api/schedules")
    rows = {r["name"]: r for r in (lst or []) if isinstance(r, dict)}
    for name in made:
        r = rows.get(name)
        if not r:
            R["schedules"].append({"name": name, "created": False})
            fx["schedules"].append(None)
            continue
        fx["schedules"].append(r["id"])
        R["schedules"].append(
            {
                "name": name,
                "created": True,
                "trigger": r.get("trigger"),
                "trigger_text": r.get("trigger_text"),
                "next_run_at": r.get("next_run_at"),
                "mode": (r.get("action") or {}).get("mode"),
            }
        )

    # 编辑回填：5 种触发类型的 roundtrip
    roundtrip = {}
    for name in made:
        page.evaluate(
            """(name) => {
          const c = Array.from(document.querySelectorAll('.sch-card'))
            .find(x => (x.querySelector('.sch-name')||{}).textContent === name);
          if (!c) return;
          const btn = Array.from(c.querySelectorAll('button')).find(b => b.textContent.trim() === '编辑');
          if (btn) btn.click();
        }""",
            name,
        )
        wait_idle(page, 350)
        roundtrip[name] = page.evaluate(
            """() => ({
          type: (document.getElementById('sch-f-trigger-type')||{}).value,
          time: (document.getElementById('sch-f-time')||{}).value,
          interval: (document.getElementById('sch-f-interval')||{}).value,
          once: (document.getElementById('sch-f-once')||{}).value,
          cron: (document.getElementById('sch-f-cron')||{}).value,
          weekdays: Array.from(document.querySelectorAll('#sch-f-weekdays input:checked')).map(x => x.value),
          visibleTime: !document.getElementById('sch-f-time-wrap').hidden,
          visibleWeek: !document.getElementById('sch-f-week-wrap').hidden,
          visibleInterval: !document.getElementById('sch-f-interval-wrap').hidden,
          visibleOnce: !document.getElementById('sch-f-once-wrap').hidden,
          visibleCron: !document.getElementById('sch-f-cron-wrap').hidden,
        })"""
        )
        page.click("#sch-modal-cancel")
        wait_idle(page, 250)
    R["race"]["triggerRoundtrip"] = roundtrip

    # 启停 / 编辑回填 / 立即运行 / 历史
    target = next((r for r in R["schedules"] if r.get("created")), None)
    toggle_ok = edit_fill = run_ok = history_ok = None
    if target:
        page.click('button[data-view="schedules"]')
        wait_idle(page, 1200)
        page.evaluate(
            """(name) => {
          const c = Array.from(document.querySelectorAll('.sch-card'))
            .find(x => (x.querySelector('.sch-name')||{}).textContent === name);
          if (c) c.querySelector('.switch').click();
        }""",
            target["name"],
        )
        wait_idle(page, 1000)
        st, lst2 = http("GET", "/api/schedules")
        cur = next((r for r in (lst2 or []) if r.get("name") == target["name"]), None)
        toggle_ok = cur is not None and cur.get("enabled") is False

        # 编辑回填
        page.evaluate(
            """(name) => {
          const c = Array.from(document.querySelectorAll('.sch-card'))
            .find(x => (x.querySelector('.sch-name')||{}).textContent === name);
          if (!c) return;
          const btn = Array.from(c.querySelectorAll('button')).find(b => b.textContent.trim() === '编辑');
          if (btn) btn.click();
        }""",
            target["name"],
        )
        wait_idle(page, 400)
        edit_fill = page.evaluate(
            """() => ({
          type: (document.getElementById('sch-f-trigger-type')||{}).value,
          prompt: (document.getElementById('sch-f-prompt')||{}).value,
          budget: (document.getElementById('sch-f-budget')||{}).value,
          name: (document.getElementById('sch-f-name')||{}).value,
        })"""
        )
        page.click("#sch-modal-cancel")
        wait_idle(page, 200)

        # 立即运行
        page.evaluate(
            """(name) => {
          const c = Array.from(document.querySelectorAll('.sch-card'))
            .find(x => (x.querySelector('.sch-name')||{}).textContent === name);
          if (!c) return;
          const btn = Array.from(c.querySelectorAll('button')).find(b => b.textContent.trim() === '立即运行');
          if (btn) btn.click();
        }""",
            target["name"],
        )
        wait_idle(page, 1200)
        run_toasts = page.evaluate(
            "() => Array.from(document.querySelectorAll('.toast')).map(t => t.textContent)"
        )
        wait_idle(page, 14000)
        st, lst3 = http("GET", "/api/schedules")
        cur3 = next((r for r in (lst3 or []) if r.get("name") == target["name"]), None)
        hist = (cur3 or {}).get("history") or []
        run_ok = cur3 is not None and len(hist) > 0
        history_ok = page.evaluate(
            "() => document.querySelectorAll('.sch-h-row').length"
        )
        R["race"]["scheduleRunToast"] = run_toasts
        R["race"]["scheduleRunHistory"] = [
            {"status": h.get("status"), "task": h.get("task_id"), "error": h.get("error")}
            for h in hist
        ]

    # 表单校验：空名称 / 空提示词 / 周未选 / cron 字段错
    validation = {}
    page.click("#btn-sch-new")
    wait_idle(page, 300)
    page.click("#sch-modal-save")
    wait_idle(page, 300)
    validation["emptyName"] = page.evaluate(
        "() => (document.getElementById('sch-modal-hint')||{}).textContent"
    )
    page.fill("#sch-f-name", "rvw-e-invalid")
    page.fill("#sch-f-prompt", "")
    page.click("#sch-modal-save")
    wait_idle(page, 300)
    validation["emptyPrompt"] = page.evaluate(
        "() => (document.getElementById('sch-modal-hint')||{}).textContent"
    )
    page.select_option("#sch-f-trigger-type", "weekly")
    page.dispatch_event("#sch-f-trigger-type", "change")
    page.fill("#sch-f-prompt", "x")
    page.evaluate(
        "() => document.querySelectorAll('#sch-f-weekdays input').forEach(cb => cb.checked = false)"
    )
    page.click("#sch-modal-save")
    wait_idle(page, 300)
    validation["noWeekday"] = page.evaluate(
        "() => (document.getElementById('sch-modal-hint')||{}).textContent"
    )
    page.select_option("#sch-f-trigger-type", "cron")
    page.dispatch_event("#sch-f-trigger-type", "change")
    page.fill("#sch-f-cron", "0 9 *")
    page.click("#sch-modal-save")
    wait_idle(page, 300)
    validation["badCron"] = page.evaluate(
        "() => (document.getElementById('sch-modal-hint')||{}).textContent"
    )
    page.click("#sch-modal-cancel")

    R["schedules"].append(
        {
            "ui": {
                "statusText": status[:80],
                "cards": cards,
                "toggle": toggle_ok,
                "editFill": edit_fill,
                "runNow": run_ok,
                "historyRows": history_ok,
                "validation": validation,
            }
        }
    )
    page.click('button[data-view="chat"]')
    wait_idle(page, 300)


def collect_sched_sessions() -> list[str]:
    st, lst = http("GET", "/api/sessions")
    out = []
    for s in lst or []:
        if str(s.get("title", "")).startswith("⏰"):
            out.append(s["id"])
    return out


STUB_ES = """
window.__eslog = {opened: [], closed: []};
window.EventSource = function(url){
  this.url = String(url); this.readyState = 0;
  window.__eslog.opened.push(this.url);
  var self = this;
  this.close = function(){ self.readyState = 2; window.__eslog.closed.push(self.url); };
};
window.EventSource.CONNECTING = 0; window.EventSource.OPEN = 1; window.EventSource.CLOSED = 2;
"""


def test_sse_lifecycle(browser, fx) -> None:
    """用桩 EventSource 精确观察 open/close 次数（不依赖真实长任务）。"""
    sid = fx["sessions"][1]
    other = fx["sessions"][0]
    ctx, page = new_page(browser)
    attach(page, "sse")
    page.add_init_script(STUB_ES)
    page.route(
        "**/api/chat",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": "t_rvwe_life", "session_id": sid, "status": "queued"}),
        ),
    )
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1400)
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        sid,
    )
    wait_idle(page, 300)
    page.evaluate(
        """() => {
          const sel = document.getElementById('workspace-select');
          if (sel && sel.options.length > 1) { sel.value = sel.options[1].value; sel.dispatchEvent(new Event('change')); }
        }"""
    )
    page.fill("#input", "life")
    page.click("#btn-send")
    wait_idle(page, 800)
    after_send = page.evaluate("() => window.__eslog")

    # 切到别的会话：旧流是否关闭？
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        other,
    )
    wait_idle(page, 700)
    after_switch = page.evaluate("() => window.__eslog")

    # 切回原会话：是否重复开流？
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        sid,
    )
    wait_idle(page, 700)
    after_back = page.evaluate("() => window.__eslog")

    # 删除当前会话：应关闭其流
    page.evaluate(
        """() => {
          const sid = window.Brigade.state.currentSid;
          const el = document.querySelector('.session-item[data-sid="'+sid+'"] .si-del');
          if (el) el.click();
        }"""
    )
    wait_idle(page, 300)
    page.click("#confirm-ok")
    wait_idle(page, 900)
    after_delete = page.evaluate("() => window.__eslog")

    R["sse"].update(
        {
            "afterSend": {"opened": len(after_send["opened"]), "closed": len(after_send["closed"])},
            "afterSwitch": {
                "opened": len(after_switch["opened"]),
                "closed": len(after_switch["closed"]),
                "stillOpen": len(after_switch["opened"]) - len(after_switch["closed"]),
            },
            "afterBack": {"opened": len(after_back["opened"]), "closed": len(after_back["closed"])},
            "afterDelete": {"opened": len(after_delete["opened"]), "closed": len(after_delete["closed"])},
        }
    )
    ctx.close()


def test_sse_dedupe(browser, fx) -> None:
    """首包无终态 → 触发重连，校验 after_seq 续传不重复渲染。"""
    sid = fx["sessions"][1]
    ctx, page = new_page(browser)
    attach(page, "sse2")
    page.route(
        "**/api/chat",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": "t_rvwe_dedup", "session_id": sid, "status": "queued"}),
        ),
    )
    hits: list[str] = []

    def stream(route):
        hits.append(route.request.url)
        if len(hits) == 1:
            body = (
                'data: {"event":"task_start","data":{"id":"t_rvwe_dedup","title":"d"},"task_id":"t_rvwe_dedup","seq":1}\n\n'
                'data: {"event":"assistant_delta","data":{"text":"AAA"},"task_id":"t_rvwe_dedup","seq":2}\n\n'
            )
        else:
            body = (
                'data: {"event":"assistant_delta","data":{"text":"BBB"},"task_id":"t_rvwe_dedup","seq":3}\n\n'
                'data: {"event":"task_done","data":{"id":"t_rvwe_dedup","final":"AAABBB"},"task_id":"t_rvwe_dedup","seq":4}\n\n'
            )
        route.fulfill(status=200, content_type="text/event-stream", body=body)

    page.route("**/api/tasks/t_rvwe_dedup/stream*", stream)
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1400)
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        sid,
    )
    wait_idle(page, 300)
    page.evaluate(
        """() => {
          const sel = document.getElementById('workspace-select');
          if (sel && sel.options.length > 1) { sel.value = sel.options[1].value; sel.dispatchEvent(new Event('change')); }
        }"""
    )
    page.fill("#input", "dedup")
    page.click("#btn-send")
    wait_idle(page, 4500)
    txt = page.evaluate(
        """(sid) => {
      const s = window.Brigade.state.perSession[sid];
      return s ? s.streamEl.textContent : '';
    }""",
        sid,
    )
    R["sse"]["dedupe"] = {
        "requests": [h.split("/stream")[-1] for h in hits],
        "secondHasAfterSeq": len(hits) > 1 and "after_seq=2" in hits[1],
        "text": txt.strip()[-80:],
        "duplicated": txt.count("AAA") > 1,
    }
    ctx.close()


def test_session_restore(page, fx) -> None:
    """会话的 skills / playbook / workspace 是否在选中时回填。"""
    st, sess = http(
        "POST",
        "/api/sessions",
        {
            "title": "RVW-E 恢复",
            "workspace": "/tmp/rvw-e-not-registered",
            "mode": "plan",
            "skills": ["bug-fix"],
            "playbook": "bug-fix",
        },
    )
    if st != 200 or not sess:
        R["race"]["sessionRestore"] = {"error": st}
        return
    fx["sessions"].append(sess["id"])
    page.reload(wait_until="domcontentloaded")
    wait_idle(page, 1600)
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        sess["id"],
    )
    wait_idle(page, 500)
    R["race"]["sessionRestore"] = page.evaluate(
        """() => ({
      skillsSelected: window.Brigade.state.selectedSkills.slice(),
      skillsCountText: (document.getElementById('skills-count')||{}).textContent,
      playbookSelect: (document.getElementById('playbook-select')||{}).value,
      inputDisabled: (document.getElementById('input')||{}).disabled,
      workspaceValue: (document.getElementById('workspace-select')||{}).value,
      modeBadge: (document.getElementById('mode-badge')||{}).textContent,
    })"""
    )


def test_history_restore(page) -> None:
    """刷新后恢复会话：应还原全部历史消息与用户提问。"""
    st, lst = http("GET", "/api/sessions")
    st, tasks = http("GET", "/api/tasks")
    by_id = {t["id"]: t for t in (tasks or [])}
    pick = None
    # 优先：多条任务；其次：末条任务有 final（便于观察恢复结果）
    for s in lst or []:
        ids = s.get("task_ids") or []
        if len(ids) >= 2:
            pick = s
            break
    if not pick:
        for s in lst or []:
            ids = s.get("task_ids") or []
            t = by_id.get(ids[-1]) if ids else None
            if t and (t.get("final") or "").strip():
                pick = s
                break
    if not pick:
        R["race"]["historyRestore"] = {"error": "no session with tasks"}
        return
    page.reload(wait_until="domcontentloaded")
    wait_idle(page, 1600)
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        pick["id"],
    )
    wait_idle(page, 1800)
    R["race"]["historyRestore"] = page.evaluate(
        """([sid, tasks]) => {
      const s = window.Brigade.state.perSession[sid];
      if (!s) return {missing: true};
      return {
        tasksInSession: tasks,
        userBubbles: s.streamEl.querySelectorAll('.msg-user').length,
        assistantBubbles: s.streamEl.querySelectorAll('.msg-assistant').length,
        textLen: s.streamEl.textContent.length,
      };
    }""",
        [pick["id"], len(pick.get("task_ids") or [])],
    )
    R["race"]["historyRestore"]["sid"] = pick["id"]


def test_race(browser, fx) -> None:
    sid = fx["sessions"][1] if len(fx["sessions"]) > 1 else fx["sessions"][0]
    ctx, page = new_page(browser)
    attach(page, "race")

    fake_task = {"id": "t_rvwe_fake", "session_id": sid, "title": "rvw", "status": "queued"}
    page.route(
        "**/api/chat",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(fake_task)
        ),
    )
    sse = (
        'data: {"event":"task_start","data":{"id":"t_rvwe_fake","title":"rvw","mode":"chat"},"task_id":"t_rvwe_fake","seq":1}\n\n'
        'data: {"event":"assistant_delta","data":{"text":"hi"},"task_id":"t_rvwe_fake","seq":2}\n\n'
        'data: {"event":"assistant_message","data":{"content":"hi there"},"task_id":"t_rvwe_fake","seq":3}\n\n'
        'data: {"event":"task_done","data":{"id":"t_rvwe_fake","final":"hi there"},"task_id":"t_rvwe_fake","seq":4}\n\n'
    )
    page.route(
        "**/api/tasks/t_rvwe_fake/stream*",
        lambda route: route.fulfill(status=200, content_type="text/event-stream", body=sse),
    )
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1500)

    # 选中目标会话并选工作区
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        sid,
    )
    wait_idle(page, 400)
    page.evaluate(
        """() => {
          const sel = document.getElementById('workspace-select');
          if (sel && sel.options.length > 1) { sel.value = sel.options[1].value; sel.dispatchEvent(new Event('change')); }
        }"""
    )
    page.fill("#input", "race-1")
    # 同一 JS turn 内：点击发送 + 立刻切到另一个会话
    page.evaluate(
        """() => {
          document.getElementById('btn-send').click();
          const other = Array.from(document.querySelectorAll('.session-item'))
            .find(x => x.dataset.sid !== window.Brigade.state.currentSid);
          if (other) other.click();
        }"""
    )
    wait_idle(page, 1500)
    R["race"]["sendThenSwitch"] = page.evaluate(
        """() => ({
      currentSid: window.Brigade.state.currentSid,
      userMsgsInTarget: (window.Brigade.state.perSession['""" + sid + """'] ?
          window.Brigade.state.perSession['""" + sid + """'].streamEl.querySelectorAll('.msg-user').length : -1),
      errors: window.__uncaught.slice(),
      sending: window.Brigade.state.sending,
    })"""
    )

    # 新建会话后立刻发送（双建会话风险）
    st, before_list = http("GET", "/api/sessions")
    before_ids = {s["id"] for s in (before_list or [])}
    page.evaluate(
        """() => {
          document.getElementById('btn-new-session').click();
          const inp = document.getElementById('input');
          inp.value = 'race-2';
          document.getElementById('btn-send').click();
        }"""
    )
    wait_idle(page, 2000)
    st, after_list = http("GET", "/api/sessions")
    new_ids = [s["id"] for s in (after_list or []) if s["id"] not in before_ids]
    for nid in new_ids:
        fx["sessions"].append(nid)
    R["race"]["newThenSendCreated"] = len(new_ids)

    # 快速连点切换会话
    page.evaluate(
        """async () => {
          const items = Array.from(document.querySelectorAll('.session-item'));
          for (let i = 0; i < Math.min(6, items.length * 2); i++) {
            items[i % items.length].click();
          }
        }"""
    )
    wait_idle(page, 1000)
    R["race"]["rapidSwitchErrors"] = page.evaluate("() => window.__uncaught.slice()")
    ctx.close()


def test_approval_trap(browser, fx) -> None:
    sid = fx["sessions"][0]
    ctx, page = new_page(browser)
    attach(page, "approval")
    page.route(
        "**/api/chat",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": "t_rvwe_ap", "session_id": sid, "status": "queued"}),
        ),
    )
    sse = (
        'data: {"event":"task_start","data":{"id":"t_rvwe_ap","title":"ap"},"task_id":"t_rvwe_ap","seq":1}\n\n'
        'data: {"event":"approval_required","data":{"id":"a_rvwe","tool":"shell","arguments":{"cmd":"rm -rf /tmp/x"},"reason":"敏感"},"task_id":"t_rvwe_ap","seq":2}\n\n'
        'data: {"event":"task_done","data":{"id":"t_rvwe_ap","final":"done"},"task_id":"t_rvwe_ap","seq":3}\n\n'
    )
    page.route(
        "**/api/tasks/t_rvwe_ap/stream*",
        lambda route: route.fulfill(status=200, content_type="text/event-stream", body=sse),
    )
    page.route(
        "**/api/approvals/a_rvwe",
        lambda route: route.fulfill(
            status=404, content_type="application/json", body='{"detail":"审批不存在"}'
        ),
    )
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1400)
    page.evaluate(
        """(sid) => {
          const el = document.querySelector('.session-item[data-sid="'+sid+'"]');
          if (el) el.click();
        }""",
        sid,
    )
    wait_idle(page, 400)
    page.evaluate(
        """() => {
          const sel = document.getElementById('workspace-select');
          if (sel && sel.options.length > 1) { sel.value = sel.options[1].value; sel.dispatchEvent(new Event('change')); }
        }"""
    )
    page.fill("#input", "approve me")
    page.click("#btn-send")
    wait_idle(page, 1200)
    state1 = page.evaluate(
        """() => ({
      modal: !document.getElementById('approval-modal').hidden,
      tool: (document.getElementById('ap-tool')||{}).textContent,
      args: (document.getElementById('ap-args')||{}).textContent,
      cancelHidden: (document.getElementById('btn-cancel-task')||{}).hidden,
      taskDone: Array.from(document.querySelectorAll('.msg-assistant')).length,
    })"""
    )
    # 任务已结束，审批项已失效：点击拒绝（404）
    page.click("#ap-deny")
    wait_idle(page, 900)
    page.keyboard.press("Escape")
    wait_idle(page, 200)
    state2 = page.evaluate(
        """() => ({
      modalStillOpen: !document.getElementById('approval-modal').hidden,
      buttonsEnabled: !document.getElementById('ap-deny').disabled,
      toasts: Array.from(document.querySelectorAll('.toast')).map(t => t.textContent),
    })"""
    )
    R["race"]["approvalAfterTaskDone"] = {"before": state1, "after404": state2}
    ctx.close()


def test_boot_failure(browser) -> None:
    ctx, page = new_page(browser)
    attach(page, "bootfail")
    page.route(
        "**/api/bootstrap",
        lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"detail":"boom"}'
        ),
    )
    errs_before = len(R["pageerrors"])
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1200)
    res = page.evaluate(
        """() => ({
      bootError: !!document.querySelector('.boot-error'),
      text: (document.querySelector('.boot-error')||{}).textContent || '',
      connOffline: (document.getElementById('conn-status')||{}).className,
      bodyText: (document.body.innerText||'').length,
      canType: !document.getElementById('input').disabled,
    })"""
    )
    res["newPageErrors"] = len(R["pageerrors"]) - errs_before
    R["race"]["bootFailure"] = res
    ctx.close()


def test_mobile(browser, fx) -> None:
    ctx, page = new_page(browser, 390, 844, mobile=True)
    attach(page, "mobile")
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1500)
    views = ["chat", "memory", "market", "schedules"]
    for v in views:
        page.evaluate(
            """(v) => {
          const btn = document.querySelector('#nav button[data-view="'+v+'"]');
          if (btn) btn.click();
        }""",
            v,
        )
        wait_idle(page, 1200)
        m = page.evaluate(
            """(v) => {
          const view = document.getElementById('view-'+v);
          const r = view ? view.getBoundingClientRect() : {width:0};
          return {
            view: v,
            docScrollW: document.documentElement.scrollWidth,
            bodyScrollW: document.body.scrollWidth,
            clientW: document.documentElement.clientWidth,
            viewScrollW: view ? view.scrollWidth : -1,
            viewClientW: view ? view.clientWidth : -1,
            overflowing: view ? Array.from(view.querySelectorAll('*'))
              .filter(el => el.getBoundingClientRect().right > document.documentElement.clientWidth + 1)
              .slice(0,4).map(el => el.className || el.tagName) : [],
          };
        }""",
            v,
        )
        m["overflowX"] = m["docScrollW"] > m["clientW"] + 1
        R["mobile"].append(m)
        page.screenshot(path=str(SHOT / f"review_e_mobile_{v}.png"), full_page=False)

    # 设置抽屉
    page.evaluate("() => document.getElementById('btn-open-settings').click()")
    wait_idle(page, 500)
    drawer = page.evaluate(
        """() => {
      const d = document.getElementById('settings-drawer');
      const r = d.getBoundingClientRect();
      return {left: r.left, right: r.right, width: r.width,
              docScrollW: document.documentElement.scrollWidth,
              clientW: document.documentElement.clientWidth};
    }"""
    )
    drawer["overflowX"] = drawer["docScrollW"] > drawer["clientW"] + 1
    R["mobile"].append({"view": "settings-drawer", **drawer})
    page.screenshot(path=str(SHOT / "review_e_mobile_settings.png"))
    ctx.close()


def test_desktop_views(browser) -> None:
    ctx, page = new_page(browser)
    attach(page, "desktop")
    page.goto(BASE + "/", wait_until="domcontentloaded")
    wait_idle(page, 1500)
    for v in ["chat", "memory", "market", "schedules"]:
        page.evaluate(
            """(v) => {
          const btn = document.querySelector('#nav button[data-view="'+v+'"]');
          if (btn) btn.click();
        }""",
            v,
        )
        wait_idle(page, 1100)
        page.screenshot(path=str(SHOT / f"review_e_desktop_{v}.png"))
    page.evaluate("() => document.getElementById('btn-open-settings').click()")
    wait_idle(page, 400)
    page.screenshot(path=str(SHOT / "review_e_desktop_settings.png"))
    ctx.close()


def cleanup(fx) -> None:
    for sid in fx["sessions"]:
        if sid:
            http("DELETE", "/api/sessions/" + urllib.parse.quote(sid, safe=""))
    for sid in collect_sched_sessions():
        http("DELETE", "/api/sessions/" + urllib.parse.quote(sid, safe=""))
    if fx["playbook"]:
        http("DELETE", "/api/capabilities/" + urllib.parse.quote(fx["playbook"], safe=""))
    if fx["note"]:
        http("DELETE", "/api/brain/note?path=" + urllib.parse.quote(fx["note"], safe=""))
    for sid in fx["schedules"]:
        if sid:
            http("DELETE", "/api/schedules/" + urllib.parse.quote(sid, safe=""))
    # 兜底：删除名字以 RVW-E 开头的残留剧本/定时任务
    st, lst = http("GET", "/api/capabilities?kind=playbook")
    for p in lst or []:
        if str(p.get("name", "")).startswith("rvw-e"):
            http("DELETE", "/api/capabilities/" + urllib.parse.quote(p["id"], safe=""))
    st, lst = http("GET", "/api/schedules")
    for s in lst or []:
        if str(s.get("name", "")).startswith("rvw-e") or "RVW-E" in str(s.get("name", "")):
            http("DELETE", "/api/schedules/" + urllib.parse.quote(s["id"], safe=""))


def main() -> None:
    if not SHOT.exists():
        SHOT.mkdir()
    rows = check_endpoints()
    missing = [r for r in rows if not r["match"]]
    print("== 端点对齐 ==")
    print(f"JS 调用点 {len(rows)}，未匹配 {len(missing)}")
    for r in missing:
        print("  MISS", r["method"], r["path"], r["where"])

    fx = make_fixtures()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx, page = new_page(browser)
            attach(page, "main")
            page.goto(BASE + "/", wait_until="domcontentloaded")
            wait_idle(page, 1600)
            test_render_xss(page)
            test_session_restore(page, fx)
            test_history_restore(page)
            test_playbook_ui(page)
            test_schedules_ui(page, fx)
            ctx.close()

            test_race(browser, fx)
            test_approval_trap(browser, fx)
            test_sse_dedupe(browser, fx)
            test_sse_lifecycle(browser, fx)
            test_boot_failure(browser)
            if "--mobile" in sys.argv or True:
                test_mobile(browser, fx)
            test_desktop_views(browser)
            browser.close()
    finally:
        cleanup(fx)

    out = {"endpoints_missing": missing, **R}
    (HERE / "review_e_report.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
