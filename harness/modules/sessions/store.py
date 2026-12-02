"""sessions 模块核心：会话 / 模式 / 工作区 / 任务 / Plan / 审批闸门。

:class:`SessionStore` 实现 ``core.protocols.SessionManager`` 的全部 20 个方法，
仅依赖 ``core`` 与标准库，不 import 任何其它 ``modules.*``。所有会话态真相源
均落在 ``ctx.runtime_dir`` 下：

* ``sessions.json``            -> ``{"sessions": [Session...]}``
* ``workspaces.json``          -> ``{"workspaces": [{id,name,path,added_at}...]}``
* ``tasks/<task_id>.json``     -> 单个 Task dict
* ``approvals/<task_id>.json`` -> 该任务的审批列表（见 :mod:`approvals`）

所有写盘走 ``core.util.atomic_write_json``，删除只用 ``Path.unlink``。
"""
from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core import models, util

from .approvals import ApprovalStore

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["SessionStore", "MODES"]

# 黄金契约 §5 的四种模式定义（前端直接渲染选择器）
MODES: list[dict[str, Any]] = [
    {
        "id": "standard",
        "name": "Standard 标准",
        "description": "完整编码 agent：文件、shell、搜索、技能、规划、子代理",
        "tools": "*",
        "approval": "sensitive",
    },
    {
        "id": "handyman",
        "name": "Handyman 全能",
        "description": "标准 + 插件命令 + 全部 MCP",
        "tools": "*",
        "approval": "sensitive",
    },
    {
        "id": "plan",
        "name": "Plan 规划",
        "description": "只读分析，先出计划不执行写操作",
        "tools": "*",
        "approval": "readonly",
    },
    {
        "id": "chat",
        "name": "Chat 轻聊",
        "description": "不使用工具，纯对话",
        "tools": "none",
        "approval": "never",
    },
]

# PATCH /api/sessions 允许改的字段（其余字段只由服务端维护）
_UPDATABLE: frozenset[str] = frozenset(
    {"title", "workspace", "mode", "model", "playbook", "skills", "budget_usd", "always_allow"}
)

# 审批超时：到期按「拒绝」处理（PRD FR-07），避免任务永久挂住
_APPROVAL_TIMEOUT = 300.0

# 终态任务不再接受审批写入
_TERMINAL_TASK_STATUS: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

# 审批等待的轮询间隔（秒）
_APPROVAL_POLL = 0.25


# ---------------------------------------------------------------------------
# 工作区路径白名单校验（FR-06 的 H0 部分）
#
# agent 的文件工具全部以工作区为根、用 ``within(root)`` 约束。若允许把 ``/Users``
# 或 ``~`` 加成工作区，等于把整个主目录交给 agent；把 ``/`` 加成工作区，则
# ``within(root)`` 恒为真，路径约束直接失效。所以在入口处拒绝这些「范围过大」的路径。
# 根目录与系统目录：一旦成为工作区根，路径约束等于不存在。
# macOS 上 /etc /tmp /bin 等都是符号链接（→ /private/etc 等），
# 所以比较前必须把这份名单也规范化，否则 resolve 之后能绕过。
_RAW_FORBIDDEN = (
    "/", "/Users", "/Volumes", "/etc", "/private", "/System", "/Library",
    "/Applications", "/usr", "/bin", "/sbin", "/var", "/opt", "/tmp",
    "/home", "/root", "/dev", "/proc", "/sys", "/data", "/mnt", "/srv",
)


def _normalized_forbidden() -> frozenset[str]:
    out: set[str] = set()
    for item in _RAW_FORBIDDEN:
        out.add(item)
        try:
            out.add(str(Path(item).resolve()))
        except (OSError, RuntimeError):
            continue
    return frozenset(out)


FORBIDDEN_ROOTS: frozenset[str] = _normalized_forbidden()

# 目录名级别的拒绝：出现在任意层级都说明范围过大（如 /Users/xxx 的家目录本身）。
FORBIDDEN_NAMES: frozenset[str] = frozenset({".", ".."})


def validate_workspace_path(path: str) -> Path:
    """校验并返回 resolve 后的工作区路径；不合规抛 ``ValueError``（路由转 400）。

    规则：
    * 必须存在且是目录；
    * 不能是根目录、一级目录、系统目录、``~`` 或用户主目录本身；
    * 不能是家目录的上级（如 ``/Users``）。
    """
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("工作区路径不能为空")
    candidate = Path(raw).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(f"工作区目录不存在或无法解析: {raw}") from None
    if not resolved.is_dir():
        raise ValueError(f"工作区必须是目录: {resolved}")

    str_path = str(resolved)
    # 一级目录（/Users、/etc、/tmp…）一律拒绝：agent 的工作区根越靠上，
    # within(root) 的实际约束力越弱，这些位置没有「项目」语义。
    if str_path in FORBIDDEN_ROOTS or resolved.name in FORBIDDEN_NAMES or len(resolved.parts) <= 2:
        raise ValueError(
            f"该路径范围过大，不能作为工作区: {str_path}。"
            "请选择具体的项目目录（例如 ~/Work/my-project）。"
        )

    home = Path.home().resolve()
    if resolved == home:
        raise ValueError("不能把用户主目录本身作为工作区，请选择其下的具体项目目录。")
    if resolved in home.parents:
        raise ValueError(
            f"该路径包含你的主目录，范围过大，不能作为工作区: {str_path}。"
            "请选择主目录下的具体项目目录。"
        )
    return resolved


class SessionStore:
    """会话态真相源，实现 ``SessionManager`` 全部方法。"""

    def __init__(self, ctx: "Context") -> None:
        """绑定 Context 并准备运行时目录（不做任何跨模块调用）。"""
        self.ctx = ctx
        self.runtime = Path(ctx.runtime_dir)
        self.runtime.mkdir(parents=True, exist_ok=True)

        self.sessions_path = self.runtime / "sessions.json"
        self.workspaces_path = self.runtime / "workspaces.json"
        self.tasks_dir = self.runtime / "tasks"
        self.approvals_dir = self.runtime / "approvals"
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.approvals_dir.mkdir(parents=True, exist_ok=True)

        self._approvals = ApprovalStore(self.approvals_dir)

        # 保护 sessions.json / workspaces.json 的读-改-写（多任务并发防丢更新）
        self._lock = threading.RLock()

        self.approval_timeout = _APPROVAL_TIMEOUT

    # ================================================================ 归属
    def _owner_id(self) -> str:
        """当前写入归属：有 auth 模块时用管理员 id，否则退回本机常量。

        S2 接入票据后，这里会变成「当前登录用户」；现在只有一个部署口令，
        新建对象一律记到管理员名下（迁移也是这么补存量数据的）。
        """
        auth = getattr(self.ctx, "auth", None)
        return str(getattr(auth, "admin_id", "") or models.LOCAL_OWNER_ID)

    # ================================================================ 内部
    def _emit(self, task_id: str, event: str, data: dict[str, Any]) -> None:
        """安全发事件：任何失败都不得影响主流程。"""
        if not task_id:
            return
        try:
            self.ctx.emit(task_id, event, data)
        except Exception:  # noqa: BLE001
            return

    def _load_sessions(self) -> dict[str, Any]:
        """安全读取 sessions.json；损坏时从最近快照恢复（保留 .corrupt.<ts>）。"""
        data = util.read_json_recover(self.sessions_path, {"sessions": []})
        if not isinstance(data, dict):
            return {"sessions": []}
        if not isinstance(data.get("sessions"), list):
            data["sessions"] = []
        data["sessions"] = [s for s in data["sessions"] if isinstance(s, dict)]
        return data

    def _save_sessions(self, store: dict[str, Any]) -> None:
        """原子写回 sessions.json；写前滚动 20 份快照（FR-17）。"""
        util.atomic_write_json(self.sessions_path, store, snapshot=True)

    def _load_workspaces(self) -> dict[str, Any]:
        """安全读取 workspaces.json；损坏时从最近快照恢复。"""
        data = util.read_json_recover(self.workspaces_path, {"workspaces": []})
        if not isinstance(data, dict):
            return {"workspaces": []}
        if not isinstance(data.get("workspaces"), list):
            data["workspaces"] = []
        data["workspaces"] = [w for w in data["workspaces"] if isinstance(w, dict)]
        return data

    def _save_workspaces(self, store: dict[str, Any]) -> None:
        """原子写回 workspaces.json；写前滚动快照。"""
        util.atomic_write_json(self.workspaces_path, store, snapshot=True)

    def _task_path(self, tid: str) -> Path | None:
        """由 task_id 得到任务文件路径；文件名不安全时返回 ``None``。"""
        if not util.safe_name(str(tid or "")):
            return None
        return self.tasks_dir / f"{tid}.json"

    @staticmethod
    def _clean(data: dict[str, Any] | None) -> dict[str, Any]:
        """丢弃值为 ``None`` 的键，交给 pydantic 用契约默认值补齐。"""
        return {k: v for k, v in (data or {}).items() if v is not None}

    def _touch_session(self, sid: str) -> None:
        """刷新某会话的 ``updated_at``（任务变更时同步会话活跃时间）。"""
        if not sid:
            return
        with self._lock:
            store = self._load_sessions()
            for session in store["sessions"]:
                if session.get("id") == sid:
                    session["updated_at"] = util.now()
                    self._save_sessions(store)
                    break

    def _add_always_allow(self, sid: str, tool: str) -> None:
        """把工具名去重写入会话 ``always_allow``（remember / always 时调用）。"""
        if not sid or not tool:
            return
        with self._lock:
            store = self._load_sessions()
            for session in store["sessions"]:
                if session.get("id") != sid:
                    continue
                allow: list[str] = [str(x) for x in (session.get("always_allow") or [])]
                if tool not in allow:
                    allow.append(tool)
                    session["always_allow"] = allow
                    session["updated_at"] = util.now()
                    self._save_sessions(store)
                break

    # ================================================================ 会话
    def list(self) -> list[dict[str, Any]]:
        """按 ``updated_at`` 倒序返回全部会话副本，附带任务数/最后答复预览。"""
        sessions = [dict(s) for s in self._load_sessions()["sessions"]]
        sessions.sort(key=lambda s: str(s.get("updated_at") or ""), reverse=True)
        for session in sessions:
            task_ids = [str(x) for x in (session.get("task_ids") or [])]
            session["task_count"] = len(task_ids)
            if not task_ids:
                session["preview"] = ""
                continue
            task = self.get_task(task_ids[-1]) or {}
            text = str(task.get("final") or task.get("prompt") or "").strip()
            text = re.sub(r"```[\s\S]*?```", " ", text)
            text = re.sub(r"[#*`>|]+", " ", text)
            text = re.sub(r"\s+", " ", text).strip()
            session["preview"] = text[:90]
        return sessions

    def get(self, sid: str) -> dict[str, Any] | None:
        """按 id 取会话副本；不存在返回 ``None``。"""
        for session in self._load_sessions()["sessions"]:
            if session.get("id") == sid:
                return dict(session)
        return None

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        """新建会话：用 ``core.models.new_session`` 补齐全部字段并落盘。

        S1 起每个会话都带 ``owner_id``；当前写入管理员 id，S2 换成登录用户。
        """
        raw = self._clean(data)
        if not raw.get("title"):
            raw["title"] = "新会话"
        if not raw.get("mode"):
            raw["mode"] = "standard"
        if not raw.get("owner_id"):
            raw["owner_id"] = self._owner_id()

        session = models.new_session(raw)
        with self._lock:
            store = self._load_sessions()
            store["sessions"].append(session)
            self._save_sessions(store)
        return dict(session)

    def update(self, sid: str, patch: dict[str, Any]) -> dict[str, Any]:
        """白名单更新会话字段并刷新 ``updated_at``；找不到返回空 dict。"""
        with self._lock:
            store = self._load_sessions()
            for session in store["sessions"]:
                if session.get("id") != sid:
                    continue
                for key, value in (patch or {}).items():
                    if key in _UPDATABLE:
                        session[key] = value
                session["updated_at"] = util.now()
                self._save_sessions(store)
                return dict(session)
        return {}

    def delete(self, sid: str) -> bool:
        """删除会话及其所有任务文件、审批文件；会话不存在返回 ``False``。"""
        with self._lock:
            store = self._load_sessions()
            sessions = store["sessions"]
            target = next((s for s in sessions if s.get("id") == sid), None)
            if target is None:
                return False

            # 会话里登记的 task_ids + 磁盘上 session_id 匹配的任务，合并去重
            tids = {str(t) for t in (target.get("task_ids") or []) if t}
            for task_file in self.tasks_dir.glob("*.json"):
                task = util.read_json(task_file, {})
                if not isinstance(task, dict) or task.get("session_id") != sid:
                    continue
                tids.add(str(task.get("id") or task_file.stem))

            for tid in tids:
                task_path = self._task_path(tid)
                if task_path is not None and task_path.exists():
                    task_path.unlink()
                self._approvals.delete_for_task(tid)

            store["sessions"] = [s for s in sessions if s.get("id") != sid]
            self._save_sessions(store)
        return True

# ============================================================ 模式/工作区
    def modes(self) -> list[dict[str, Any]]:
        """返回契约 §5 的四种模式完整定义（每次返回副本，避免被外部改写）。"""
        return [dict(mode) for mode in MODES]

    def workspaces(self) -> list[dict[str, Any]]:
        """返回工作区列表：隐式 default 项 + 用户添加的项。"""
        default: dict[str, Any] = {
            "id": "default",
            "name": "Brigade 工作区",
            "path": str(self.ctx.workspace),
            "added_at": "",
            "added_by": "system",
            "shared": True,
        }
        added = [dict(w) for w in self._load_workspaces()["workspaces"]]
        return [default, *added]

    def add_workspace(self, path: str, name: str = "", added_by: str = "") -> dict[str, Any]:
        """添加工作区：先过路径白名单，再按 resolve 后的路径去重。

        ``added_by`` 记真实 user_id（S1 起为管理员 id；``system`` 保留给隐式 default）。
        共享可见性由 ``shared`` 决定，S2 接登录后再按成员过滤（PRD FR-06）。
        """
        resolved = validate_workspace_path(path)
        str_path = str(resolved)
        owner = str(added_by or "").strip() or self._owner_id()

        with self._lock:
            store = self._load_workspaces()
            # 去重：用户已添加的 + 隐式 default
            for existing in self.workspaces():
                if str(existing.get("path") or "") == str_path:
                    return dict(existing)

            workspace: dict[str, Any] = {
                "id": util.uid("w_"),
                "name": str(name or resolved.name),
                "path": str_path,
                "added_at": util.now(),
                "added_by": owner,
                "shared": True,
            }
            store["workspaces"].append(workspace)
            self._save_workspaces(store)
            return dict(workspace)

    def remove_workspace(self, wid: str) -> bool:
        """移除用户工作区；``default`` 不可删，返回 ``False``。"""
        if wid == "default":
            return False
        with self._lock:
            store = self._load_workspaces()
            before = len(store["workspaces"])
            store["workspaces"] = [w for w in store["workspaces"] if w.get("id") != wid]
            if len(store["workspaces"]) == before:
                return False
            self._save_workspaces(store)
            return True

    # ================================================================= 任务
    def create_task(self, data: dict[str, Any]) -> dict[str, Any]:
        """新建任务：用 ``core.models.new_task`` 补齐全部 23 个字段并落盘。"""
        raw = self._clean(data)
        sid = str(raw.get("session_id") or "")
        if not sid:
            raise ValueError("session_id 必填")
        if not raw.get("title"):
            raw["title"] = str(raw.get("prompt") or "")[:60]

        task = models.new_task(raw)
        tid = str(task["id"])
        task_path = self._task_path(tid)
        if task_path is None:
            raise ValueError(f"非法的任务 id: {tid}")
        # 任务文件写入 + sessions.json 的 task_ids 追加必须原子化，
        # 否则并发 create_task 会用旧快照覆盖，丢掉其它任务刚追加的 tid。
        with self._lock:
            util.atomic_write_json(task_path, task)
            store = self._load_sessions()
            for session in store["sessions"]:
                if session.get("id") == sid:
                    task_ids: list[str] = [str(x) for x in (session.get("task_ids") or [])]
                    if tid not in task_ids:
                        task_ids.append(tid)
                        session["task_ids"] = task_ids
                    session["updated_at"] = util.now()
                    self._save_sessions(store)
                    break
        return dict(task)

    def get_task(self, tid: str) -> dict[str, Any] | None:
        """按 id 读取任务文件；不存在或 id 不安全返回 ``None``。"""
        path = self._task_path(tid)
        if path is None or not path.exists():
            return None
        task = util.read_json(path, None)
        return dict(task) if isinstance(task, dict) else None

    def list_tasks(self, sid: str | None = None) -> list[dict[str, Any]]:
        """扫描任务目录，按 ``created_at`` 倒序返回；可按 session_id 过滤。"""
        tasks: list[dict[str, Any]] = []
        for task_file in self.tasks_dir.glob("*.json"):
            task = util.read_json(task_file, None)
            if not isinstance(task, dict):
                continue
            if sid is not None and task.get("session_id") != sid:
                continue
            tasks.append(dict(task))
        tasks.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
        return tasks

    def save_task(self, task: dict[str, Any]) -> None:
        """原子保存任务，并同步刷新所属会话的 ``updated_at``。"""
        tid = str((task or {}).get("id") or "")
        path = self._task_path(tid)
        if path is None:
            return
        with self._lock:
            util.atomic_write_json(path, dict(task))
            self._touch_session(str(task.get("session_id") or ""))

    def delete_task(self, tid: str) -> bool:
        """删除任务文件 + 其审批文件，并从会话 ``task_ids`` 中移除。"""
        with self._lock:
            path = self._task_path(tid)
            if path is None or not path.exists():
                return False
            task = util.read_json(path, None)
            path.unlink()
            self._approvals.delete_for_task(tid)

            sid = str(task.get("session_id") or "") if isinstance(task, dict) else ""
            if sid:
                store = self._load_sessions()
                changed = False
                for session in store["sessions"]:
                    if session.get("id") != sid:
                        continue
                    task_ids = [str(x) for x in (session.get("task_ids") or [])]
                    if tid in task_ids:
                        session["task_ids"] = [x for x in task_ids if x != tid]
                        session["updated_at"] = util.now()
                        changed = True
                    break
                if changed:
                    self._save_sessions(store)
            return True

    # ================================================================= Plan
    @staticmethod
    def _normalize_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """规整 PlanStep：补齐 ``index/title/status/output`` 四个契约字段。"""
        normalized: list[dict[str, Any]] = []
        for position, raw in enumerate(steps or [], start=1):
            step = raw if isinstance(raw, dict) else {}
            try:
                index = int(step.get("index", position))
            except (TypeError, ValueError):
                index = position
            normalized.append(
                {
                    "index": index,
                    "title": str(step.get("title") or ""),
                    "status": str(step.get("status") or "pending"),
                    "output": str(step.get("output") or ""),
                }
            )
        return normalized

    def set_plan(self, tid: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
        """写入任务计划并返回 ``{"task_id", "steps"}``，同时 emit ``plan`` 刷新面板。"""
        normalized = self._normalize_steps(steps)
        with self._lock:
            task = self.get_task(tid)
            if task is None:
                return {"task_id": tid, "steps": []}
            task["plan"] = normalized
            self.save_task(task)
        self._emit(tid, "plan", {"steps": normalized})
        return {"task_id": tid, "steps": normalized}

    def plan(self, tid: str) -> list[dict[str, Any]]:
        """返回任务的 PlanStep 列表；无计划返回 ``[]``。"""
        task = self.get_task(tid)
        if task is None:
            return []
        plan = task.get("plan")
        return [dict(step) for step in plan if isinstance(step, dict)] if isinstance(plan, list) else []

    # ================================================================= 审批
    def pending_approvals(self, tid: str | None = None) -> list[dict[str, Any]]:
        """扫描审批文件，返回 ``status=="pending"`` 的记录。"""
        return self._approvals.pending(tid)

    def get_approval(self, aid: str) -> dict[str, Any] | None:
        """按 id 取审批记录；扫描文件实现，重启后依然可读。"""
        return self._approvals.get(aid)

    async def request_approval(self, data: dict[str, Any]) -> dict[str, Any]:
        """申请敏感工具审批：命中 ``always_allow`` 直返，否则阻塞等待人工裁决。

        流程：查会话白名单 -> 生成 ApprovalRequest 落盘 -> emit ``approval_required``
        -> 等待人工裁决（超时 300s 视为 denied）。``resolve_approval`` 会 ``set()``
        同一事件唤醒本协程。等待期间周期性检查任务是否已进入终态 / 本协程是否被
        取消，一旦任务结束就把文件里的 pending 收敛为 denied 并 emit，避免前端
        审批浮层永久挂起。
        """
        raw: dict[str, Any] = dict(data or {})
        tool = str(raw.get("tool") or "")
        sid = str(raw.get("session_id") or "")
        tid = str(raw.get("task_id") or "")
        arguments: dict[str, Any] = (
            raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {}
        )

        # 1) 会话级「始终允许」命中：不生成待审批，直接放行
        session = self.get(sid)
        if session and tool and tool in [str(x) for x in (session.get("always_allow") or [])]:
            return {"status": "always", "auto": True}

        # 2) 生成审批请求并落盘
        approval = models.ApprovalRequest(
            task_id=tid,
            session_id=sid,
            tool=tool,
            arguments=arguments,
            reason=str(raw.get("reason") or ""),
        ).model_dump()
        aid = str(approval["id"])
        if not self._approvals.append(approval):
            # task_id 不安全：不落盘、不挂起，直接降级为拒绝
            return {"status": "denied", "auto": True, "error": "非法的 task_id"}

        event = self._approvals.new_waiter(aid)
        self._emit(
            tid,
            "approval_required",
            {"id": aid, "tool": tool, "arguments": arguments, "reason": approval["reason"]},
        )

        # 3) 阻塞等待（超时 300s）。期间周期性检查任务是否已进入终态：
        #    cancel / failed / completed 时无需再挂起审批，立即收敛为拒绝，
        #    避免任务已结束而前端审批浮层仍一直等待。
        outcome = "resolved"
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.approval_timeout
            while True:
                if event.is_set():
                    outcome = "resolved"
                    break
                current = self.get_task(tid)
                if current and str(current.get("status") or "") in _TERMINAL_TASK_STATUS:
                    outcome = "aborted"
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    outcome = "timeout"
                    break
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(_APPROVAL_POLL, remaining))
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            # loop 异常退出 / run Task 被取消：Event 与内存 waiter 都会消失，
            # 必须把文件里的 pending 收敛为终态并 emit，否则前端永久挂起。
            settled = self._approvals.settle_if_pending(aid, "denied", "task_cancelled")
            self._emit(
                tid,
                "approval_resolved",
                {"id": aid, "status": (settled or {}).get("status", "denied")},
            )
            raise
        finally:
            self._approvals.drop(aid)

        if outcome == "resolved":
            # 被 resolve_approval 唤醒：以文件里的最终状态为准
            final = self._approvals.get(aid)
            return dict(final) if final is not None else dict(approval)

        # 4) 超时 / 任务终止：pending 收敛为 denied；若期间已被人工裁决则尊重结果
        reason = "timeout" if outcome == "timeout" else "task_terminated"
        settled = self._approvals.settle_if_pending(aid, "denied", reason)
        result = dict(settled) if settled is not None else dict(approval)
        result["auto"] = True
        if outcome == "timeout":
            result["timeout"] = True
        self._emit(tid, "approval_resolved", {"id": aid, "status": result.get("status")})
        return result

    def resolve_approval(
        self, aid: str, status: str, *, remember: bool = False
    ) -> dict[str, Any]:
        """裁决审批：更新状态、处理 remember/always、唤醒 waiter、emit ``approval_resolved``。

        ``status ∈ approved|denied|always``。重启后无内存 waiter 时只更新文件，
        ``wake`` 静默跳过，不抛异常。
        """
        if status not in ("approved", "denied", "always"):
            status = "denied"
        # 定位-改状态-写回在 ApprovalStore 同一把锁内完成，避免覆盖并发 append
        record = self._approvals.mutate(aid, {"status": status, "resolved_at": util.now()})
        if record is None:
            return {"id": aid, "status": status, "error": f"审批记录不存在: {aid}"}

        if remember or status == "always":
            self._add_always_allow(str(record.get("session_id") or ""), str(record.get("tool") or ""))

        self._approvals.wake(aid)
        self._emit(
            str(record.get("task_id") or ""),
            "approval_resolved",
            {"id": aid, "status": status},
        )
        return dict(record)
