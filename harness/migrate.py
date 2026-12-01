#!/usr/bin/env python3
"""S1 地基迁移：``.runtime`` schema v1 → v2（给存量数据补 ``owner_id``）。

迁移对象（只加字段，不删不改原有内容）：

* ``sessions.json``  每条会话补 ``owner_id``（= 管理员 id）
* ``schedules.json`` 每条定时任务补 ``owner_id``
* ``workspaces.json`` ``added_by`` 归一成真实 user_id，``shared`` 缺省为 ``true``
* ``auth.json``      确保存在管理员（迁移引用的 owner_id 来自它）
* ``schema_version.json`` 最后原子写 ``{"version": 2}``

四条硬要求（交接手册 §7.2，别简化）：

1. 副本先行：``--root /tmp/copy`` 跑三次结果一致，才允许碰真实目录；
2. 失败即回滚：任何一步异常都还原备份，不留「部分迁移」；
3. 校验计数：会话 / 任务 / 成本记录 / 工作区 / 定时任务迁移前后完全一致；
4. 幂等：version 已是 2 时直接跳过，一个字节都不写。

用法::

    ../venv/bin/python migrate.py --root /tmp/brigade-runtime-copy          # 副本演练
    ../venv/bin/python migrate.py --root /tmp/brigade-runtime-copy --dry-run
    ../venv/bin/python migrate.py                                          # 真实 .runtime（先停服务）

迁移会先抢 ``harness.lock``：服务正在跑时直接拒绝，避免内存缓存把 owner_id 覆盖回去。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config, util  # noqa: E402
from core.lock import LOCK_NAME, InstanceLock, InstanceLockError  # noqa: E402
from modules.auth import AuthStore  # noqa: E402

SCHEMA_FILE = "schema_version.json"
SCHEMA_VERSION = 2
BACKUP_PREFIX = "backup-"
BACKUP_KEEP_DAYS = 7
REPORT_FILE = "migration-report.json"
_STATE = (
    ("sessions.json", "sessions"),
    ("workspaces.json", "workspaces"),
    ("schedules.json", "schedules"),
)


class MigrationError(RuntimeError):
    """迁移前置条件不满足 / 校验失败；调用方负责回滚与退出码。"""


# ============================================================ 只读：版本与计数
def schema_version(root: str | Path) -> int:
    """读 schema 版本；文件缺失或损坏一律按 v1（旧结构）处理。"""
    data = util.read_json(Path(root) / SCHEMA_FILE, None)
    if isinstance(data, dict):
        try:
            return int(data.get("version") or 1)
        except (TypeError, ValueError):
            return 1
    return 1


def _count(value: Any) -> int:
    try:
        return len(value or [])
    except TypeError:
        return 0


def collect_counts(root: str | Path) -> dict[str, int]:
    """迁移前后用来对账的五个计数（只读，不修任何文件）。"""
    base = Path(root)

    def rows(name: str, key: str) -> Any:
        data = util.read_json(base / name, None)
        if isinstance(data, dict):
            return data.get(key)
        return None

    tasks_dir = base / "tasks"
    return {
        "sessions": _count(rows("sessions.json", "sessions")),
        "tasks": len(list(tasks_dir.glob("*.json"))) if tasks_dir.is_dir() else 0,
        "cost_records": _count(rows("cost.json", "tasks")),
        "workspaces": _count(rows("workspaces.json", "workspaces")),
        "schedules": _count(rows("schedules.json", "schedules")),
    }


def _read_state(root: Path, name: str, key: str) -> dict[str, Any]:
    """读取并校验一份真相源文件：必须能解析、目标字段必须是数组。"""
    path = root / name
    if not path.exists():
        return {key: []}
    data = util.read_json(path, None)
    if not isinstance(data, dict):
        raise MigrationError(f"{name} 不是合法 JSON 对象，拒绝迁移（先人工修复）")
    value = data.get(key)
    if value is None:
        data[key] = []
        return data
    if not isinstance(value, list):
        raise MigrationError(f"{name} 的 {key} 不是数组，拒绝迁移（先人工修复）")
    return data


# ============================================================ 迁移内容（纯函数）
def _apply_sessions(doc: dict[str, Any], admin_id: str) -> int:
    changed = 0
    for session in doc["sessions"]:
        if not isinstance(session, dict):
            continue
        if not str(session.get("owner_id") or "").strip():
            session["owner_id"] = admin_id
            changed += 1
    return changed


def _apply_schedules(doc: dict[str, Any], admin_id: str) -> int:
    changed = 0
    for schedule in doc["schedules"]:
        if not isinstance(schedule, dict):
            continue
        if not str(schedule.get("owner_id") or "").strip():
            schedule["owner_id"] = admin_id
            changed += 1
    return changed


def _apply_workspaces(doc: dict[str, Any], admin_id: str) -> int:
    changed = 0
    for workspace in doc["workspaces"]:
        if not isinstance(workspace, dict):
            continue
        owner = str(workspace.get("added_by") or "").strip()
        if not owner or owner == "admin":  # 旧数据里的占位值，归一成真实 user_id
            workspace["added_by"] = admin_id
            changed += 1
        if not isinstance(workspace.get("shared"), bool):
            workspace["shared"] = True
            changed += 1
    return changed


# ============================================================ 备份 / 回滚
def backup_runtime(root: Path, keep_days: int = BACKUP_KEEP_DAYS) -> Path:
    """把整个 runtime 复制到 ``backup-<ts>/``；排除备份自身、快照与锁文件。"""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = root / f"{BACKUP_PREFIX}{stamp}"
    suffix = 1
    while dest.exists():
        dest = root / f"{BACKUP_PREFIX}{stamp}-{suffix}"
        suffix += 1
    try:
        dest.mkdir(parents=True)
        for entry in sorted(root.iterdir()):
            name = entry.name
            if name.startswith(BACKUP_PREFIX) or name == util.SNAPSHOT_DIRNAME:
                continue
            if name == LOCK_NAME:  # 锁文件不备份：恢复到副本里会误导下一棒
                continue
            if entry.is_dir():
                shutil.copytree(entry, dest / name)
            else:
                shutil.copy2(entry, dest / name)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    prune_backups(root, keep_days, protect=dest)
    return dest


def prune_backups(root: Path, keep_days: int, protect: Path | None = None) -> None:
    """备份保留 ``keep_days`` 天；刚创建的那一份永不删。"""
    cutoff = time.time() - max(keep_days, 0) * 86400
    for entry in root.iterdir():
        if not entry.is_dir() or not entry.name.startswith(BACKUP_PREFIX):
            continue
        if protect is not None and entry.resolve() == protect.resolve():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def restore_runtime(root: Path, backup: Path) -> None:
    """把备份里的状态文件复制回去，并撤掉本次写入的 schema 版本。"""
    for name, _key in _STATE:
        source = backup / name
        if source.exists():
            shutil.copy2(source, root / name)
    schema = root / SCHEMA_FILE
    if schema.exists() and not (backup / SCHEMA_FILE).exists():
        try:
            schema.unlink()
        except OSError:
            pass


# ============================================================ 验证
def verify_migration(
    root: Path, before: dict[str, int], admin_id: str
) -> dict[str, bool]:
    """迁移后核对：计数完全一致 + 每条记录都有归属 + 版本号已推进。"""
    after = collect_counts(root)
    if after != before:
        raise MigrationError(f"迁移后计数不一致：before={before} after={after}")

    sessions = _read_state(root, "sessions.json", "sessions")["sessions"]
    missing_sessions = [
        s.get("id") for s in sessions
        if isinstance(s, dict) and not str(s.get("owner_id") or "").strip()
    ]
    if missing_sessions:
        raise MigrationError(f"{len(missing_sessions)} 条会话仍缺 owner_id：{missing_sessions[:3]}")

    schedules = _read_state(root, "schedules.json", "schedules")["schedules"]
    missing_schedules = [
        s.get("id") for s in schedules
        if isinstance(s, dict) and not str(s.get("owner_id") or "").strip()
    ]
    if missing_schedules:
        raise MigrationError(
            f"{len(missing_schedules)} 条定时任务仍缺 owner_id：{missing_schedules[:3]}"
        )

    workspaces = _read_state(root, "workspaces.json", "workspaces")["workspaces"]
    bad_ws = [w.get("id") for w in workspaces if isinstance(w, dict) and not w.get("added_by")]
    if bad_ws:
        raise MigrationError(f"{len(bad_ws)} 个工作区缺 added_by：{bad_ws[:3]}")

    if schema_version(root) != SCHEMA_VERSION:
        raise MigrationError("schema_version.json 未推进到 2")
    return {"counts_equal": True, "owner_id_complete": True, "schema_written": True}


# ============================================================ 主流程
def migrate(
    root: str | Path,
    *,
    dry_run: bool = False,
    use_lock: bool = True,
    keep_days: int = BACKUP_KEEP_DAYS,
) -> dict[str, Any]:
    """执行迁移并返回结构化报告；失败抛 :class:`MigrationError`（已回滚）。"""
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        raise MigrationError(f"runtime 目录不存在：{base}")

    started = time.monotonic()
    from_version = schema_version(base)
    report: dict[str, Any] = {
        "ok": False,
        "skipped": False,
        "dry_run": dry_run,
        "root": str(base),
        "schema": {"from": from_version, "to": SCHEMA_VERSION},
        "started_at": util.now(),
        "finished_at": "",
        "duration_ms": 0,
        "counts": {"before": {}, "after": {}},
        "changed": {},
    }

    # 1) 幂等：已经是 v2 就一个字节都不写
    if from_version >= SCHEMA_VERSION:
        report.update(
            ok=True,
            skipped=True,
            finished_at=util.now(),
            duration_ms=int((time.monotonic() - started) * 1000),
            counts={"before": collect_counts(base), "after": collect_counts(base)},
        )
        return report

    # 2) 身份数据层先就绪：迁移要引用管理员 id 当存量 owner_id
    auth = AuthStore(base)
    admin_id = auth.admin_id
    report["admin_id"] = admin_id

    # 3) 读取 + 校验（这一步不写盘，失败不会污染任何文件）
    docs = {name: _read_state(base, name, key) for name, key in _STATE}
    before = collect_counts(base)
    report["counts"]["before"] = before

    if dry_run:
        planned = {
            "sessions": sum(
                1 for s in docs["sessions.json"]["sessions"]
                if isinstance(s, dict) and not str(s.get("owner_id") or "").strip()
            ),
            "schedules": sum(
                1 for s in docs["schedules.json"]["schedules"]
                if isinstance(s, dict) and not str(s.get("owner_id") or "").strip()
            ),
            "workspaces": sum(
                1 for w in docs["workspaces.json"]["workspaces"]
                if isinstance(w, dict) and (
                    not str(w.get("added_by") or "").strip()
                    or str(w.get("added_by")).strip() == "admin"
                    or not isinstance(w.get("shared"), bool)
                )
            ),
        }
        report.update(
            ok=True,
            changed=planned,
            counts={"before": before, "after": before},
            finished_at=util.now(),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        report["message"] = "dry-run：只报告将要改动的条数，未写任何文件"
        return report

    # 4) 抢锁：服务正在跑时内存缓存会在下次保存时把 owner_id 覆盖回去
    lock = InstanceLock(base)
    if use_lock:
        try:
            lock.acquire(
                {
                    "host": "127.0.0.1",
                    "port": 0,
                    "started_at": util.now(),
                    "root": str(ROOT),
                    "mode": "migrate",
                }
            )
        except InstanceLockError as exc:
            raise MigrationError(
                f"迁移被拒绝：{exc}\n请先停止 Harness 服务，再重新执行迁移。"
            ) from None

    backup: Path | None = None
    try:
        backup = backup_runtime(base, keep_days)
        report["backup"] = str(backup)

        changed = {
            "sessions": _apply_sessions(docs["sessions.json"], admin_id),
            "schedules": _apply_schedules(docs["schedules.json"], admin_id),
            "workspaces": _apply_workspaces(docs["workspaces.json"], admin_id),
        }
        report["changed"] = changed

        for name, _key in _STATE:
            util.atomic_write_json(base / name, docs[name], snapshot=True)

        util.atomic_write_json(
            base / SCHEMA_FILE,
            {
                "version": SCHEMA_VERSION,
                "from_version": from_version,
                "migrated_at": util.now(),
                "migrated_by": "harness/migrate.py",
                "admin_id": admin_id,
                "backup": backup.name,
            },
        )

        verified = verify_migration(base, before, admin_id)
        report.update(
            ok=True,
            verified=verified,
            counts={"before": before, "after": collect_counts(base)},
            finished_at=util.now(),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return report
    except Exception as exc:  # noqa: BLE001  任何异常都回滚，不留部分迁移
        if backup is not None:
            try:
                restore_runtime(base, backup)
            except Exception as restore_exc:  # noqa: BLE001
                raise MigrationError(
                    f"迁移失败且回滚失败（{restore_exc}）。备份在 {backup}，请人工恢复。"
                ) from exc
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(f"迁移失败，已从备份回滚：{exc}") from exc
    finally:
        lock.release()


# ============================================================ 报告与 CLI
def print_report(report: dict[str, Any]) -> None:
    bar = "=" * 62
    print(f"\n{bar}\n Brigade Harness · S1 迁移报告\n{bar}")
    print(f"  runtime     {report.get('root')}")
    if report.get("skipped"):
        print("  结果        已是 v2，跳过（幂等：未改动任何文件）")
        print(f"{bar}\n")
        return
    if report.get("dry_run"):
        print(f"  结果        dry-run：{report.get('message', '')}")
        print(f"  将补归属    会话 {report.get('changed', {}).get('sessions', 0)} 条"
              f" / 定时 {report.get('changed', {}).get('schedules', 0)} 条"
              f" / 工作区 {report.get('changed', {}).get('workspaces', 0)} 个")
        print(f"{bar}\n")
        return

    before = report.get("counts", {}).get("before", {})
    after = report.get("counts", {}).get("after", {})
    changed = report.get("changed", {})
    print(f"  版本        {report.get('schema', {}).get('from')} -> {report.get('schema', {}).get('to')}")
    print(f"  管理员      {report.get('admin_id')}")
    print(f"  备份        {report.get('backup')}")
    print("  计数        " + "  ".join(f"{key} {before.get(key)}->{after.get(key)}" for key in before))
    print(f"  补 owner   会话 {changed.get('sessions', 0)} 条"
          f" / 定时 {changed.get('schedules', 0)} 条"
          f" / 工作区 {changed.get('workspaces', 0)} 个")
    verified = report.get("verified", {})
    print(f"  校验        {'计数一致 归属完整 版本已推进' if verified else '未通过'}")
    print(f"  耗时        {report.get('duration_ms')} ms")
    print(f"{bar}\n")


def _write_report(root: Path, report: dict[str, Any]) -> None:
    try:
        util.atomic_write_json(Path(root) / REPORT_FILE, report)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="S1 迁移：给 .runtime 存量数据补 owner_id（幂等 / 备份 / 校验 / 回滚）"
    )
    parser.add_argument("--root", default=str(config.RUNTIME_DIR), help="runtime 目录（默认 harness/.runtime）")
    parser.add_argument("--dry-run", action="store_true", help="只报告将要改动的内容，不写盘")
    parser.add_argument("--no-lock", action="store_true", help="不抢单实例锁（仅给临时副本用）")
    parser.add_argument("--keep-days", type=int, default=BACKUP_KEEP_DAYS, help="备份保留天数")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    try:
        report = migrate(
            root, dry_run=args.dry_run, use_lock=not args.no_lock, keep_days=args.keep_days
        )
    except MigrationError as exc:
        print(f"\n[migrate] 失败：{exc}\n", file=sys.stderr)
        _write_report(
            root,
            {
                "ok": False,
                "error": str(exc),
                "root": str(root),
                "at": util.now(),
            },
        )
        return 2

    if not report.get("skipped") and not report.get("dry_run"):
        _write_report(root, report)
    print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
