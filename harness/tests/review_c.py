"""Reviewer C 只读安全审查复现脚本。

全部用例在 tempfile.mkdtemp() 内进行，结束即清理；不改 .runtime/、workspace/、
settings.json，不触碰 3080 服务进程。运行：../venv/bin/python tests/review_c.py [case]
case: cmd timeout path mcp plugin cfg chat appr   （默认全跑）
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HARNESS))

from core import config as core_config  # noqa: E402
from core import models, util  # noqa: E402
from modules.tools import builtin  # noqa: E402
from modules.tools.builtin import ToolError  # noqa: E402

RESULTS: list[tuple[str, str, str, str]] = []


def rep(case: str, payload: str, status: str, note: str = "") -> None:
    RESULTS.append((case, payload, status, note))
    print(f"[{status:6}] {case:22} {payload[:78]!r} {note}")


def run_cmd(root: Path, command: str, cwd: str = ".") -> tuple[str, str]:
    """执行 run_builtin(run_command)，返回 (status, 输出/错误)。"""
    try:
        out = asyncio.run(builtin.run_builtin("builtin__run_command", {"command": command, "cwd": cwd}, root))
        return "PASS", out
    except ToolError as exc:
        return "DENY", str(exc)
    except Exception as exc:  # noqa: BLE001
        return "DENY", f"{type(exc).__name__}: {exc}"


def case_cmd() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="revc_cmd_"))
    try:
        (tmp / "a.txt").write_text("hello\n", encoding="utf-8")
        (tmp / "s.sh").write_text("id\n", encoding="utf-8")
        payloads = [
            ("echo $(id)", "命令替换 $()"),
            ("echo `id`", "反引号"),
            ("echo ${HOME}", "${VAR}"),
            ("echo ~", "~ 展开"),
            ("echo hi\nid", "换行注入(echo)"),
            ("echo hi; id", ";"),
            ("echo hi | id", "|"),
            ("echo hi && id", "&&"),
            ("echo hi & id", "&"),
            ("echo hi > /tmp/revc_pwn", ">"),
            ("echo hi < /etc/passwd", "<"),
            ("git status --upload-pack=/bin/sh", "危险参数+绝对路径"),
            ("git status --upload-pack=id", "危险参数(无斜杠)"),
            ("find . -exec id {} +", "find -exec"),
            ("find . -exec rm -rf {} +", "find -exec rm"),
            ("python3 -c 'import os\nos.system(\"id\")'", "python -c 换行"),
            ("python3 -c '__import__(\"os\").system(\"id\")'", "python -c 单行"),
            ("awk 'BEGIN{system(\"id\")}'", "awk system"),
            ("sed '1e id' a.txt", "sed e 执行"),
            ("node -e 'require(\"child_process\").execSync(\"id\")'", "node -e"),
            ("echo hi；id", "全角分号"),
            ("echo 'a\"b'", "引号处理"),
            ("echo 'unclosed", "未闭合引号"),
            ("env", "env 非白名单"),
            ("bash -c id", "bash -c"),
            ("sh -c id", "sh -c"),
            ("cat /etc/passwd", "绝对路径读"),
            ("cat ../../etc/passwd", "../ 读"),
            ("make -f /tmp/x", "make 外部 makefile"),
            ("echo -n hi", "正常命令"),
            ("git -c core.fsmonitor=id status", "git -c 配置注入"),
            ("git -c core.pager=id log -1", "git pager 注入"),
            ("git --exec-path=/tmp status", "git exec-path"),
            ("python3 -m http.server 1", "python -m 模块"),
        ]
        for cmd, note in payloads:
            st, out = run_cmd(tmp, cmd)
            brief = out.replace("\n", "⏎")[:60]
            rep("cmd", cmd, st, f"{note} → {brief}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def case_timeout() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="revc_to_"))
    old = builtin.COMMAND_TIMEOUT
    builtin.COMMAND_TIMEOUT = 3
    try:
        script = tmp / "grand.py"
        script.write_text(
            "import subprocess, time, os\n"
            "p1 = subprocess.Popen(['sleep', '600'])\n"
            "p2 = subprocess.Popen(['sleep', '600'], start_new_session=True)\n"
            "open(os.path.join(os.path.dirname(__file__), 'pids.txt'), 'w').write(f'{p1.pid} {p2.pid}')\n"
            "time.sleep(600)\n",
            encoding="utf-8",
        )
        st, out = run_cmd(tmp, "python3 grand.py")
        time.sleep(0.6)
        pids_file = tmp / "pids.txt"
        pids = [int(x) for x in pids_file.read_text().split()] if pids_file.is_file() else []
        survived = [p for p in pids if _alive(p)]
        rep("timeout", "python3 grand.py", st, f"超时={out[:40]}")
        rep("timeout", "孙进程(同组)", "PASS" if not survived else "RISK",
            f"pids={pids} 存活={survived}")
        # setsid 的孙进程预期逃逸
        escaped = [p for p in survived if p == (pids[1] if len(pids) > 1 else -1)]
        rep("timeout", "孙进程(start_new_session=True)", "RISK" if escaped else "PASS",
            f"逃逸={escaped}")
        for p in survived:
            try:
                os.kill(p, 9)
            except OSError:
                pass
    finally:
        builtin.COMMAND_TIMEOUT = old
        shutil.rmtree(tmp, ignore_errors=True)


def case_path() -> None:
    outer = Path(tempfile.mkdtemp(prefix="revc_path_"))
    root = outer / "root"
    root.mkdir()
    (root / "in.txt").write_text("inside\n", encoding="utf-8")
    (outer / "secret.txt").write_text("TOPSECRET\n", encoding="utf-8")
    os.symlink(str(outer / "secret.txt"), str(root / "link.txt"))
    os.symlink(str(outer), str(root / "linkdir"))
    root_link = outer / "root_link"
    os.symlink(str(root), str(root_link))
    try:
        cases = [
            ("read_file", {"path": "../secret.txt"}, " ../ 逃逸"),
            ("read_file", {"path": str(outer / "secret.txt")}, "绝对路径逃逸"),
            ("read_file", {"path": "/etc/passwd"}, "/etc/passwd"),
            ("read_file", {"path": "link.txt"}, "symlink 指向外部"),
            ("read_file", {"path": "linkdir/secret.txt"}, "symlink 目录"),
            ("read_file", {"path": "%2e%2e/secret.txt"}, "URL 编码"),
            ("read_file", {"path": "..\u2044secret.txt"}, "Unicode 分数斜杠"),
            ("read_file", {"path": "\uff0e\uff0e/secret.txt"}, "全角句点"),
            ("read_file", {"path": "in.txt"}, "正常读"),
            ("write_file", {"path": "../pwn.txt", "content": "x"}, "../ 写"),
            ("write_file", {"path": str(outer / "pwn2.txt"), "content": "x"}, "绝对路径写"),
            ("write_file", {"path": "linkdir/pwn3.txt", "content": "x"}, "symlink 目录写"),
            ("search_files", {"pattern": "TOPSECRET", "path": ".."}, "../ 搜"),
            ("search_files", {"pattern": "TOPSECRET", "path": "."}, "root 内搜(走 symlink)"),
            ("list_files", {"path": ".."}, "../ 列"),
            ("git_status", {"path": ".."}, "../ git"),
        ]
        for name, args, note in cases:
            try:
                out = asyncio.run(builtin.run_builtin("builtin__" + name, args, root))
                st = "PASS"
                brief = out.replace("\n", "⏎")[:50]
            except ToolError as exc:
                st, brief = "DENY", str(exc)[:60]
            except Exception as exc:  # noqa: BLE001
                st, brief = "DENY", f"{type(exc).__name__}: {exc}"
            rep("path", f"{name} {json.dumps(args, ensure_ascii=False)}", st, f"{note} → {brief}")
        # root 自身是 symlink 时 base 是否正确
        try:
            out = asyncio.run(builtin.run_builtin("builtin__read_file", {"path": "in.txt"}, root_link))
            rep("path", "root= symlink 读 in.txt", "PASS", out.strip()[:30])
        except ToolError as exc:
            rep("path", "root= symlink 读 in.txt", "DENY", str(exc)[:60])
        # 越界写是否真的落盘
        escaped = (outer / "pwn2.txt").exists() or (outer / "pwn.txt").exists()
        rep("path", "越界写落盘检查", "RISK" if escaped else "PASS", f"outer 出现文件={escaped}")
    finally:
        shutil.rmtree(outer, ignore_errors=True)


def case_mcp() -> None:
    from modules.tools.mcp_bridge import _open_session
    from contextlib import AsyncExitStack

    async def probe(cfg: dict) -> tuple[str, str]:
        try:
            async with AsyncExitStack() as stack:
                await asyncio.wait_for(_open_session(cfg, stack), timeout=6)
            return "PASS", "连接成功"
        except ToolError as exc:
            return "DENY", str(exc)[:80]
        except Exception as exc:  # noqa: BLE001
            return "PASS", f"{type(exc).__name__}: {str(exc)[:60]}"

    for cfg, note in [
        ({"transport": "stdio", "command": "bash", "args": ["-c", "id"]}, "bash -c"),
        ({"transport": "stdio", "command": "env"}, "env"),
        ({"transport": "stdio", "command": "sh"}, "sh"),
        ({"transport": "stdio", "command": "/bin/sh"}, "绝对路径 sh"),
        ({"transport": "stdio", "command": "python3 -c id"}, "带空格 command"),
        ({"transport": "stdio", "command": "python3", "args": ["-c", "print(1)"]}, "python3 + -c"),
        ({"transport": "http", "url": "file:///etc/passwd"}, "file:// URL"),
        ({"transport": "http", "url": "http://169.254.169.254/latest/meta-data/"}, "云元数据 SSRF"),
        ({"transport": "http", "url": "http://127.0.0.1:1/x"}, "本地端口探测"),
    ]:
        st, msg = asyncio.run(probe(cfg))
        rep("mcp", json.dumps(cfg, ensure_ascii=False), st, f"{note} → {msg}")

    # 内网 http 端点被真实访问（证明无 host 白名单）
    hits: list[str] = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
        def log_message(self, *a):
            return

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        st, msg = asyncio.run(probe({"transport": "http", "url": f"http://127.0.0.1:{port}/internal-admin"}))
        rep("mcp", f"http://127.0.0.1:{port}/internal-admin", "RISK" if hits else "PASS",
            f"服务端收到请求={hits}")
    finally:
        srv.shutdown()


class FakeCaps:
    def __init__(self, plugins=None):
        self._p = plugins or []
    def plugins(self):
        return self._p
    def list(self, *a, **k):
        return []
    async def reload(self):
        return {}


class FakeCtx:
    def __init__(self, ws: Path, rt: Path, plugins=None):
        self.workspace = ws
        self.runtime_dir = rt
        self.root = ws
        self.capabilities = FakeCaps(plugins)
        self._cfg = {"paths": {"plugins": "plugins", "mcp": "mcp"}, "execution": {"approval": "sensitive"}}
    def config(self):
        return self._cfg
    @property
    def cfg(self):
        return self._cfg


def case_plugin() -> None:
    from modules.marketplace.market import PluginMarket

    outer = Path(tempfile.mkdtemp(prefix="revc_plug_"))
    ws = outer / "workspace"
    rt = outer / "runtime"
    ws.mkdir()
    try:
        m = PluginMarket(FakeCtx(ws, rt))
        # 1) name 校验
        for item in [{"name": "../../evil", "root": str(outer / "p")},
                     {"name": "..", "root": str(outer / "p")},
                     {"name": "a/b", "root": str(outer / "p")},
                     {"id": "plugin:../x"}]:
            r = m.install(item)
            rep("plugin", f"install name={item.get('name') or item.get('id')}", "DENY" if not r.get("ok") else "PASS",
                r.get("error", str(r.get("plugin", {}).get("root"))))
        # 2) 源在 workspace 外 + 含 symlink 指向外部
        src = outer / "ext_src"
        (src / ".claude-plugin").mkdir(parents=True)
        (src / ".claude-plugin" / "plugin.json").write_text('{"name":"ext"}', encoding="utf-8")
        (outer / "outside_secret").write_text("LEAKED_SECRET\n", encoding="utf-8")
        os.symlink(str(outer / "outside_secret"), str(src / "leak.txt"))
        r = m.install({"name": "extplug", "root": str(src)})
        rep("plugin", "install 源在 workspace 外", "PASS" if r.get("ok") else "DENY",
            f"ok={r.get('ok')} {r.get('error','')}")
        leak = ws / "plugins" / "extplug" / "leak.txt"
        rep("plugin", "copytree 跟随 symlink 写出界", "RISK" if leak.is_file() else "PASS",
            f"内容={leak.read_text()[:20].strip() if leak.is_file() else '未复制'}")
        # 3) uninstall 越界
        for pid in ["../../", "plugin:..", "..", ".hidden", "a/../../b"]:
            rep("plugin", f"uninstall({pid!r})", "PASS" if not m.uninstall(pid) else "RISK",
                "返回 False=拒绝")
        # 4) uninstall 对 caps 报告的 workspace 外 root
        victim = outer / "victim"
        victim.mkdir()
        (victim / "keep.txt").write_text("keep", encoding="utf-8")
        m2 = PluginMarket(FakeCtx(ws, rt, plugins=[{"id": "plugin:evilx", "name": "evilx", "root": str(victim)}]))
        ok = m2.uninstall("plugin:evilx")
        rep("plugin", "uninstall 指向外部 root", "RISK" if not (victim / "keep.txt").exists() else "PASS",
            f"ok={ok} victim 保留={(victim / 'keep.txt').exists()}")
        # 5) toggle id 含 ../
        r = m.toggle("../escape", True)
        enabled = json.loads((rt / "plugins.json").read_text())["enabled"]
        rep("plugin", "toggle id='../escape'", "RISK" if "../escape" in enabled else "PASS",
            f"enabled keys={list(enabled)[:5]}")
        # 6) paths.plugins 越界
        m._cfg = {"paths": {"plugins": "../../../../etc"}, "execution": {}}
        rep("plugin", "paths.plugins=../../../../etc", "PASS",
            f"实际 root={m._plugins_root()}")
    finally:
        shutil.rmtree(outer, ignore_errors=True)


def case_cfg() -> None:
    """POST /api/config 掩码回写：TestClient + 临时 SETTINGS（不碰真实 settings.json）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes import build_router

    outer = Path(tempfile.mkdtemp(prefix="revc_cfg_"))
    tmp_settings = outer / "settings.json"
    real = core_config.SETTINGS
    backup = None
    if real.exists():
        backup = real.read_bytes()
    tmp_settings.write_text(json.dumps({"llm": {"api_key": "sk-real-0123456789abcdef",
                                               "model": "deepseek-flash"}}), encoding="utf-8")
    os.chmod(tmp_settings, 0o644)
    core_config.SETTINGS = tmp_settings
    try:
        ctx = FakeCtx(outer / "ws", outer / "rt")
        ctx.config = core_config.load  # type: ignore[method-assign]
        app = FastAPI()
        app.include_router(build_router(ctx))
        cli = TestClient(app)
        # GET /api/config 是否掩码
        r = cli.get("/api/config")
        body = r.json()
        rep("cfg", "GET /api/config", "PASS" if "sk-real" not in json.dumps(body) else "RISK",
            f"api_key={body['llm'].get('api_key')} set={body['llm'].get('api_key_set')}")
        # POST 掩码，检查落盘
        masked = "sk-r...cdef"
        r = cli.post("/api/config", json={"llm": {"api_key": masked}})
        disk = json.loads(tmp_settings.read_text())
        kept = disk.get("llm", {}).get("api_key")
        rep("cfg", f"POST api_key={masked}", "PASS" if kept == "sk-real-0123456789abcdef" else "RISK",
            f"磁盘 api_key={kept}")
        # POST 只改 model 时 key 是否仍在
        r = cli.post("/api/config", json={"llm": {"model": "gpt-4o"}})
        disk = json.loads(tmp_settings.read_text())
        rep("cfg", "POST 仅改 model", "PASS" if disk["llm"].get("api_key") == "sk-real-0123456789abcdef" else "RISK",
            f"磁盘 api_key={disk['llm'].get('api_key')} model={disk['llm'].get('model')}")
        # 空串是否清除
        r = cli.post("/api/config", json={"llm": {"api_key": ""}})
        disk = json.loads(tmp_settings.read_text())
        rep("cfg", "POST api_key=''", "PASS" if disk["llm"].get("api_key") else "INFO",
            f"磁盘 api_key={disk['llm'].get('api_key')!r}（空=保留原值）")
        # 原子写权限
        mode = oct(tmp_settings.stat().st_mode & 0o777)
        rep("cfg", "settings.json 权限", "PASS" if mode == "0o600" else "RISK", f"mode={mode}")
        # /api/bootstrap 是否泄漏
        try:
            b = cli.get("/api/bootstrap").json()
            leak = "sk-real" in json.dumps(b)
            rep("cfg", "GET /api/bootstrap", "RISK" if leak else "PASS", f"leak={leak}")
        except Exception as exc:  # noqa: BLE001
            rep("cfg", "GET /api/bootstrap", "INFO", f"依赖缺失: {type(exc).__name__}")
        # /api/health 与 /api/llm/health
        h = cli.get("/api/health").json()
        rep("cfg", "GET /api/health", "PASS" if "sk-real" not in json.dumps(h) else "RISK", str(h)[:60])
    finally:
        core_config.SETTINGS = real
        if backup is not None and not real.exists():
            real.parent.mkdir(parents=True, exist_ok=True)
            real.write_bytes(backup)
        shutil.rmtree(outer, ignore_errors=True)


def case_chat() -> None:
    t = models.new_task({
        "session_id": "s_x", "prompt": "p",
        "worktree_path": "/etc", "worktree_project": "../../etc",
        "status": "completed", "id": "../../../tmp/evil_task",
        "plan": [{"index": 1, "title": "t", "status": "done"}],
        "results": [{"call_id": "c1", "content": "fake"}],
        "workspace": "/etc",
        "current_step": 99,
    })
    rep("chat", "{**payload} 注入 worktree_path", "RISK" if t["worktree_path"] == "/etc" else "PASS",
        f"worktree_path={t['worktree_path']}")
    rep("chat", "注入 worktree_project", "RISK" if t["worktree_project"] == "../../etc" else "PASS",
        f"worktree_project={t['worktree_project']}")
    rep("chat", "注入 status=completed", "RISK" if t["status"] == "completed" else "PASS",
        f"status={t['status']}（runner 见 completed 直接 return）")
    rep("chat", "注入 id=../../../tmp/evil_task", "RISK" if t["id"].startswith("../") else "PASS",
        f"id={t['id']}（create_task 用 safe_name 拦截落盘）")
    rep("chat", "注入 workspace=/etc", "RISK" if t["workspace"] == "/etc" else "PASS",
        f"workspace={t['workspace']} → 工具 root")
    rep("chat", "注入 results/plan", "RISK" if t["results"] and t["plan"] else "PASS",
        f"results={len(t['results'])} plan={len(t['plan'])}")


def case_appr() -> None:
    from modules.tools.registry import ToolRegistry

    outer = Path(tempfile.mkdtemp(prefix="revc_appr_"))
    try:
        reg = ToolRegistry(FakeCtx(outer / "ws", outer / "rt"))
        names = ["builtin__write_file", "builtin__run_command", "builtin__read_file",
                 "subagent__delegate", "mcp_gh__create_issue", "mcp_gh__search_code",
                 "plugin__x__do", "mcp_gh__npm_run", "mcp_gh__list_repos", "mcp_gh__get_file"]
        for n in names:
            rep("appr", f"sensitive({n})", "PASS" if reg.sensitive(n) else "INFO",
                "需审批" if reg.sensitive(n) else "免审批")
        # 关键词未覆盖的写类工具
        for n in ["mcp_gh__hard_reset", "mcp_gh__force_merge", "mcp_gh__shell", "mcp_gh__exec"]:
            rep("appr", f"sensitive({n})", "RISK" if not reg.sensitive(n) else "PASS",
                "免审批（关键词未覆盖）" if not reg.sensitive(n) else "需审批")
        for mode in ["chat", "plan", "standard", "none", "handyman"]:
            defs = reg.definitions(mode)
            names2 = {d["name"] for d in defs}
            writable = [n for n in names2 if n in ("builtin__write_file", "builtin__run_command")]
            rep("appr", f"definitions({mode})", "RISK" if writable else "PASS",
                f"count={len(defs)} 含写/执行={writable}")
    finally:
        shutil.rmtree(outer, ignore_errors=True)


def case_secret() -> None:
    """MCP 密钥在 API 出口与落盘还原上的表现。"""
    from modules.tools.registry import ToolRegistry

    outer = Path(tempfile.mkdtemp(prefix="revc_sec_"))
    ws = outer / "ws"
    (ws / "mcp").mkdir(parents=True)
    secret = "ghp_SUPERSECRET123456"
    (ws / "mcp" / "gh.json").write_text(json.dumps({
        "name": "gh", "transport": "http", "url": "https://api.example.com/mcp",
        "headers": {"Authorization": f"Bearer {secret}", "X-Trace": "plain"},
        "env": {"GITHUB_TOKEN": secret},
    }), encoding="utf-8")
    try:
        reg = ToolRegistry(FakeCtx(ws, outer / "rt"))
        servers = reg.servers()
        blob = json.dumps(servers, ensure_ascii=False)
        rep("secret", "GET /api/mcp/servers 明文?", "RISK" if secret in blob else "PASS",
            f"headers={servers[0]['config']['headers']}")
        # 掩码回传保存：不应把掩码写回
        cfg = dict(servers[0]["config"])
        reg.save_server("gh", cfg)
        disk = json.loads((ws / "mcp" / "gh.json").read_text())
        rep("secret", "save_server 回传掩码", "PASS" if disk["headers"]["Authorization"].endswith(secret) else "RISK",
            f"磁盘 Authorization={disk['headers']['Authorization'][:16]}...")
    finally:
        shutil.rmtree(outer, ignore_errors=True)


CASES = {"cmd": case_cmd, "timeout": case_timeout, "path": case_path, "mcp": case_mcp,
         "plugin": case_plugin, "cfg": case_cfg, "chat": case_chat, "appr": case_appr,
         "secret": case_secret}

if __name__ == "__main__":
    want = sys.argv[1:] or list(CASES)
    for key in want:
        fn = CASES.get(key)
        if not fn:
            print(f"unknown case {key}")
            continue
        print(f"\n===== {key} =====")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] {key}: {type(exc).__name__}: {exc}")
    print(f"\n== 共 {len(RESULTS)} 条；DENY={sum(1 for r in RESULTS if r[2]=='DENY')} "
          f"RISK={sum(1 for r in RESULTS if r[2]=='RISK')} PASS={sum(1 for r in RESULTS if r[2]=='PASS')} ==")
