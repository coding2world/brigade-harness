"""定时任务的数据持久化与 trigger 领域逻辑。

``ScheduleStore`` 负责 ``ctx.runtime_dir/schedules.json`` 的内存缓存 + 原子落盘；
模块级函数负责 trigger 的校验规整、中文化描述与 ``next_run_at`` 计算。
所有 ``next_run_at`` 一律是 ``"%Y-%m-%dT%H:%M:%S"`` 格式的本地时间字符串。
"""
from __future__ import annotations

import copy
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from core import models, util

from . import cron

__all__ = [
    "FMT",
    "MAX_HISTORY",
    "ScheduleStore",
    "normalize_trigger",
    "compute_next_run",
    "trigger_text",
]

FMT: str = "%Y-%m-%dT%H:%M:%S"
MAX_HISTORY: int = 30
# once 已执行过又被重新启用时的哨兵：表示「不再有下次运行」，
# 仍是合法 FMT 时间，list()/status()/_tick_once() 都能自然处理。
_NO_MORE_RUN: str = "9999-12-31T23:59:59"


# 历史 error 脱敏：LLM / HTTP 异常栈里常回显 Authorization / api_key 等凭据，
# 直接写进 history 会经 /api/schedules/{sid}/history 明文回传前端
# （违反黄金契约 §1 硬规则 7「API Key 一律 core.util.mask_key」）。
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(sk-[A-Za-z0-9_-]{8,})\b"),
    re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._-]{8,})"),
    re.compile(
        r"(?i)(authorization|api[_-]?key|access[_-]?token|password|secret)"
        r"(\s*[:=]\s*)([^\s,;]+)"
    ),
)


def _redact(text: str) -> str:
    """把异常文本中疑似凭据的内容用 ``util.mask_key`` 掩码后再入库。"""
    out = text or ""
    out = _SECRET_PATTERNS[0].sub(lambda m: util.mask_key(m.group(1)), out)
    out = _SECRET_PATTERNS[1].sub(lambda m: m.group(1) + util.mask_key(m.group(2)), out)
    out = _SECRET_PATTERNS[2].sub(
        lambda m: f"{m.group(1)}{m.group(2)}{util.mask_key(m.group(3))}", out
    )
    return out


# --------------------------------------------------------------------- trigger
def _as_number(value: Any) -> float:
    """把值转成有限浮点数；非法（含 bool / None / NaN / inf）抛 :class:`ValueError`。"""
    if isinstance(value, bool):
        raise ValueError("不是合法数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("不是合法数字")
    if not math.isfinite(number):
        raise ValueError("不是有限数字")
    return number


def _tidy_number(value: float) -> float | int:
    """整数值的浮点数收敛成 int，落盘更干净。"""
    return int(value) if value.is_integer() else value


def _normalize_once_at(raw: Any) -> str:
    """把 once.at 的 ISO 本地时间字符串规整成 :data:`FMT` 格式。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("once.at 不能为空")
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise ValueError("once.at 必须是 ISO 本地时间字符串，如 2026-12-02T09:00")
    return moment.strftime(FMT)


def normalize_trigger(raw: Any) -> dict[str, Any]:
    """校验并规整 trigger（``cron`` / ``interval`` / ``once``），非法抛 :class:`ValueError`。"""
    if not isinstance(raw, dict):
        raise ValueError("trigger 必须是对象")
    kind = str(raw.get("type") or "").strip().lower()
    if kind == "cron":
        expr = str(raw.get("expr") or "").strip()
        if not expr:
            raise ValueError("cron.expr 不能为空")
        cron.validate(expr)
        return {"type": "cron", "expr": expr}
    if kind == "interval":
        seconds = _as_number(raw.get("seconds"))
        if seconds < 60:
            raise ValueError("interval.seconds 必须 >= 60")
        return {"type": "interval", "seconds": _tidy_number(seconds)}
    if kind == "once":
        return {"type": "once", "at": _normalize_once_at(raw.get("at"))}
    raise ValueError("trigger.type 必须是 cron / interval / once")


def compute_next_run(trigger: dict[str, Any], base: datetime | None = None) -> str:
    """按 trigger 从 ``base``（默认本地当前时刻）算出下次运行时间字符串。"""
    moment = base or datetime.now()
    kind = trigger.get("type")
    if kind == "cron":
        return cron.next_after(str(trigger.get("expr") or ""), moment).strftime(FMT)
    if kind == "interval":
        seconds = float(trigger.get("seconds") or 0)
        return (moment + timedelta(seconds=seconds)).strftime(FMT)
    if kind == "once":
        at = str(trigger.get("at") or "").strip()
        if not at:
            raise ValueError("once.at 不能为空")
        return at
    raise ValueError("trigger.type 非法")


def trigger_text(trigger: dict[str, Any]) -> str:
    """生成后端中文化触发描述，前端直接展示；任何异常都回退为可读文本。"""
    kind = trigger.get("type")
    try:
        if kind == "cron":
            return cron.describe(str(trigger.get("expr") or ""))
        if kind == "interval":
            seconds = float(trigger.get("seconds") or 0)
            if seconds >= 3600 and seconds % 3600 == 0:
                return f"每隔 {int(seconds // 3600)} 小时"
            if seconds >= 60 and seconds % 60 == 0:
                return f"每隔 {int(seconds // 60)} 分钟"
            return f"每隔 {seconds:g} 秒"
        if kind == "once":
            raw = str(trigger.get("at") or "")
            return f"{datetime.strptime(raw, FMT).strftime('%Y-%m-%d %H:%M')} 执行一次"
    except Exception:  # noqa: BLE001  描述失败不影响任务本身
        pass
    return "未知触发类型"


def _normalize_action(raw: Any) -> dict[str, Any]:
    """规整 action 并强制 ``prompt`` 非空；mode 定时默认 ``auto``。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("action 必须是对象")
    prompt = str(raw.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("action.prompt 不能为空")
    skills = raw.get("skills")
    if not isinstance(skills, list):
        skills = []
    try:
        budget = float(raw.get("budget_usd") or 0.0)
    except (TypeError, ValueError):
        budget = 0.0
    return {
        "playbook": str(raw.get("playbook") or ""),
        "prompt": prompt,
        "mode": str(raw.get("mode") or "auto"),
        "workspace": str(raw.get("workspace") or ""),
        "skills": [str(item) for item in skills],
        "budget_usd": budget,
    }


# ---------------------------------------------------------------------- store
class ScheduleStore:
    """``schedules.json`` 的持久化领域对象：内存缓存 + :func:`util.atomic_write_json`。"""

    def __init__(self, path: str | Path, owner_id: str = models.LOCAL_OWNER_ID) -> None:
        self.path: Path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 新建定时任务默认记在当前实例所有者名下（S1 为管理员，S2 换登录用户）
        self.owner_id: str = str(owner_id or models.LOCAL_OWNER_ID)
        self._rows: list[dict[str, Any]] = self._load()

    def _load(self) -> list[dict[str, Any]]:
        """安全读取；文件损坏时从最近快照恢复，结构异常降级为空列表。"""
        data = util.read_json_recover(self.path, {"schedules": []})
        if isinstance(data, list):  # 兼容顶层直接是数组的旧格式
            raw_rows: Any = data
        elif isinstance(data, dict):
            raw_rows = data.get("schedules")
        else:
            raw_rows = None
        if not isinstance(raw_rows, list):
            return []
        return [row for row in raw_rows if isinstance(row, dict) and row.get("id")]

    def _save(self) -> None:
        """原子写盘；写前滚动 20 份快照（FR-17）。"""
        util.atomic_write_json(self.path, {"schedules": self._rows}, snapshot=True)

    def _find(self, sid: str) -> dict[str, Any] | None:
        """按 id 找到内存中的原始记录（供原地修改）。"""
        for row in self._rows:
            if row.get("id") == sid:
                return row
        return None

    # ------------------------------------------------------------------ CRUD
    def list(self) -> list[dict[str, Any]]:
        """返回全部任务的深拷贝。"""
        return copy.deepcopy(self._rows)

    def get(self, sid: str) -> dict[str, Any] | None:
        """按 id 取单个任务深拷贝，不存在返回 ``None``。"""
        row = self._find(sid)
        return copy.deepcopy(row) if row is not None else None

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        """新建任务：校验 name / action / trigger，成功后补齐全部字段并落盘。"""
        raw = dict(data or {})
        name = str(raw.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "name 不能为空"}
        try:
            action = _normalize_action(raw.get("action"))
            trigger = normalize_trigger(raw.get("trigger"))
            next_run_at = compute_next_run(trigger)
        except Exception as exc:  # noqa: BLE001  校验失败转 error 字典，不外抛
            return {"ok": False, "error": f"参数校验失败：{exc}"}

        stamp = util.now()
        row: dict[str, Any] = {
            "id": util.uid("sch_"),
            "owner_id": self.owner_id,
            "name": name,
            "enabled": util.as_bool(raw.get("enabled"), True),
            "trigger": trigger,
            "trigger_text": trigger_text(trigger),
            "action": action,
            "created_at": stamp,
            "updated_at": stamp,
            "last_run_at": None,
            "next_run_at": next_run_at,
            "run_count": 0,
            "history": [],
        }
        self._rows.append(row)
        self._save()
        return copy.deepcopy(row)

    def update(self, sid: str, patch: dict[str, Any]) -> dict[str, Any]:
        """局部更新任务；trigger 变化会重算 trigger_text 与 next_run_at。"""
        row = self._find(sid)
        if row is None:
            return {"ok": False, "error": f"未找到定时任务：{sid}"}
        changes = dict(patch or {})
        updated = copy.deepcopy(row)
        try:
            if "name" in changes:
                name = str(changes.get("name") or "").strip()
                if not name:
                    raise ValueError("name 不能为空")
                updated["name"] = name
            if "enabled" in changes:
                updated["enabled"] = util.as_bool(changes.get("enabled"), True)
            if "action" in changes:
                merged = util.deep_merge(updated.get("action") or {}, changes.get("action") or {})
                updated["action"] = _normalize_action(merged)
            if "trigger" in changes:
                trigger = normalize_trigger(changes.get("trigger"))
                updated["trigger"] = trigger
                updated["trigger_text"] = trigger_text(trigger)
                updated["next_run_at"] = compute_next_run(trigger)
        except Exception as exc:  # noqa: BLE001  校验失败不污染内存记录
            return {"ok": False, "error": f"参数校验失败：{exc}"}
        updated["updated_at"] = util.now()
        row.clear()
        row.update(updated)
        self._save()
        return copy.deepcopy(row)

    def delete(self, sid: str) -> bool:
        """删除任务，返回是否命中。"""
        row = self._find(sid)
        if row is None:
            return False
        self._rows.remove(row)
        self._save()
        return True

    def toggle(self, sid: str, enabled: bool) -> dict[str, Any]:
        """启停任务，成功返回更新后的任务字典。

        重新启用时会把停用过期的 ``next_run_at`` 重算到下一个未来时刻，
        避免服务恢复后立刻补跑（specs/03 §四「服务停止期间不补跑」）；
        ``once`` 且已执行过的任务置为「不再运行」，防止二次触发。
        """
        row = self._find(sid)
        if row is None:
            return {"ok": False, "error": f"未找到定时任务：{sid}"}
        was_enabled = bool(row.get("enabled"))
        row["enabled"] = bool(enabled)
        if enabled and not was_enabled:
            trigger = row.get("trigger") if isinstance(row.get("trigger"), dict) else {}
            if trigger.get("type") == "once" and self._as_int(row.get("run_count"), 0) > 0:
                row["next_run_at"] = _NO_MORE_RUN
            else:
                try:
                    row["next_run_at"] = compute_next_run(trigger, datetime.now())
                except Exception:  # noqa: BLE001  重算失败保留原值，绝不外抛
                    pass
        row["updated_at"] = util.now()
        self._save()
        return copy.deepcopy(row)

    @staticmethod
    def _as_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    # --------------------------------------------------------------- 触发记账
    def mark_triggered(self, sid: str) -> dict[str, Any] | None:
        """触发后更新 ``last_run_at`` / ``run_count`` / ``next_run_at``；once 自动禁用。"""
        row = self._find(sid)
        if row is None:
            return None
        stamp = util.now()
        row["last_run_at"] = stamp
        row["updated_at"] = stamp
        try:
            row["run_count"] = int(row.get("run_count") or 0) + 1
        except (TypeError, ValueError):
            row["run_count"] = 1
        trigger = row.get("trigger") if isinstance(row.get("trigger"), dict) else {}
        if trigger.get("type") == "once":
            row["enabled"] = False
        else:
            try:
                row["next_run_at"] = compute_next_run(trigger, datetime.now())
            except Exception:  # noqa: BLE001  重算失败保留原值，绝不外抛
                pass
        self._save()
        return copy.deepcopy(row)

    def reschedule(self, sid: str) -> dict[str, Any] | None:
        """只重算 ``next_run_at``（不记 ``last_run_at`` / ``run_count``）。

        供「上次未跑完记 skipped」与「过期任务跳过」使用：把过期的下次时间
        直接推到下一个未来时刻，避免每次 tick 都重复记 skipped / 重复尝试。
        """
        row = self._find(sid)
        if row is None:
            return None
        trigger = row.get("trigger") if isinstance(row.get("trigger"), dict) else {}
        if trigger.get("type") == "once":
            # once 没有可推进的周期；已执行过的置哨兵，未执行过的保留 at
            if self._as_int(row.get("run_count"), 0) > 0:
                row["next_run_at"] = _NO_MORE_RUN
                self._save()
            return copy.deepcopy(row)
        try:
            row["next_run_at"] = compute_next_run(trigger, datetime.now())
            row["updated_at"] = util.now()
            self._save()
        except Exception:  # noqa: BLE001  重算失败保留原值，绝不外抛
            pass
        return copy.deepcopy(row)

    def add_history(self, sid: str, entry: dict[str, Any]) -> None:
        """追加一条运行历史（新在前，最多 :data:`MAX_HISTORY` 条）；任务已删除则忽略。"""
        row = self._find(sid)
        if row is None:
            return
        history = row.get("history")
        if not isinstance(history, list):
            history = []
            row["history"] = history
        history.insert(
            0,
            {
                "at": str(entry.get("at") or util.now()),
                "status": str(entry.get("status") or "error"),
                "task_id": str(entry.get("task_id") or ""),
                "error": _redact(str(entry.get("error") or "")),
            },
        )
        del history[MAX_HISTORY:]
        self._save()

    def history(self, sid: str) -> list[dict[str, Any]]:
        """返回该任务的运行历史（新在前）。"""
        row = self._find(sid)
        items = row.get("history") if row is not None else None
        return copy.deepcopy(items[:MAX_HISTORY]) if isinstance(items, list) else []
