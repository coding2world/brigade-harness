"""S1 地基验收：迁移 / 幂等 / 回滚 / 快照恢复 / 身份数据层 / owner_id 落盘。

全部在临时目录里跑，不碰真实 ``.runtime``。对应交接手册 §7.2 的四条硬要求
与路线图 §5.2 S1 出口：

1. 迁移只加字段：会话 / 定时任务补 ``owner_id``，工作区归一 ``added_by``；
2. 幂等：连跑三次，第二次起一个字节都不改（文件 hash 一致）；
3. 失败即回滚：校验失败时状态文件恢复原样，``schema_version`` 不残留；
4. 计数校验：迁移前后五个计数完全一致，备份可查；
5. 快照：写前滚动 20 份，损坏时自动恢复并保留 ``.corrupt.<ts>``；
6. 身份数据层：盐哈希（无明文）、票据签名/篡改/轮换、成员状态；
7. 归属接线：新建会话 / 定时任务默认带 ``owner_id``。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import migrate as migrate_mod  # noqa: E402
from core import util  # noqa: E402
from modules.auth import AuthError, AuthStore  # noqa: E402
from modules.scheduling.store import ScheduleStore  # noqa: E402
from modules.sessions.store import SessionStore  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    RESULTS.append((bool(ok), label))
    mark = "OK  " if ok else "FAIL"
    print(f"{mark} {label}" + (f" | {detail}" if detail else ""))


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _hash_state(root: Path) -> str:
    digest = hashlib.sha256()
    for name in ("sessions.json", "workspaces.json", "schedules.json", "schema_version.json"):
        digest.update((root / name).read_bytes() if (root / name).exists() else b"")
    return digest.hexdigest()


# --------------------------------------------------------------------- 夹具
def make_runtime() -> Path:
    """构造一份 v1 存量数据：15 条会话不便断言，取 3 会话 / 2 任务 / 2 成本记录。"""
    root = Path(tempfile.mkdtemp(prefix="s1_migrate_"))
    _write(root / "sessions.json", {
        "sessions": [
            {"id": "s_1", "title": "旧会话一", "created_at": "2026-11-30T10:00:00"},
            {"id": "s_2", "title": "旧会话二", "created_at": "2026-11-30T11:00:00"},
            {"id": "s_3", "title": "别人的会话", "owner_id": "u_other", "created_at": "2026-11-30T12:00:00"},
        ]
    })
    _write(root / "workspaces.json", {
        "workspaces": [
            {"id": "w_1", "name": "项目一", "path": "/tmp/w1", "added_at": "2026-11-30T09:00:00", "added_by": "admin"},
            {"id": "w_2", "name": "别人的项目", "path": "/tmp/w2", "added_at": "2026-11-30T09:30:00",
             "added_by": "u_other", "shared": False},
        ]
    })
    _write(root / "schedules.json", {
        "schedules": [{"id": "sch_1", "name": "每晚总结", "enabled": True, "run_count": 0, "history": []}]
    })
    _write(root / "cost.json", {"tasks": {"t_1": {"usd": 0.5}, "t_2": {"usd": 1.5}}})
    tasks = root / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    for tid in ("t_1", "t_2"):
        _write(tasks / f"{tid}.json", {"id": tid, "session_id": "s_1", "status": "completed"})
    return root


# ------------------------------------------------------------------ 1. 迁移
def test_migrate_adds_owner() -> None:
    print("\n[1] 迁移只加字段，计数不变")
    root = make_runtime()
    try:
        before = migrate_mod.collect_counts(root)
        report = migrate_mod.migrate(root)
        after = migrate_mod.collect_counts(root)
        check(report["ok"] and not report["skipped"], "迁移成功返回 ok")
        check(before == after, "五个计数完全一致", f"{before} -> {after}")
        check(report["counts"]["before"] == report["counts"]["after"], "报告内计数一致")

        sessions = json.loads((root / "sessions.json").read_text())["sessions"]
        check(all(s.get("owner_id") == "u_admin" for s in sessions if s["id"] != "s_3"),
              "缺 owner_id 的会话补成管理员", f"{[s.get('owner_id') for s in sessions]}")
        check(sessions[2].get("owner_id") == "u_other", "已有归属不被覆盖")

        schedules = json.loads((root / "schedules.json").read_text())["schedules"]
        check(schedules[0].get("owner_id") == "u_admin", "定时任务补 owner_id")

        workspaces = json.loads((root / "workspaces.json").read_text())["workspaces"]
        check(workspaces[0].get("added_by") == "u_admin", "旧占位 added_by=admin 归一成真实 id")
        check(workspaces[1].get("added_by") == "u_other" and workspaces[1].get("shared") is False,
              "已有归属与私有标记不被覆盖")

        check(migrate_mod.schema_version(root) == 2, "schema_version 推进到 2")
        check(report["changed"]["sessions"] == 2, "报告：补归属会话 2 条",
              str(report["changed"]))
        check(report["changed"]["schedules"] == 1, "报告：补归属定时 1 条")

        backup = Path(report["backup"])
        check(backup.is_dir() and (backup / "sessions.json").exists(), "全量备份已生成",
              backup.name)
        original = json.loads((backup / "sessions.json").read_text())["sessions"]
        check(original[0].get("id") == "s_1" and "owner_id" not in original[0]
              and original[2].get("owner_id") == "u_other", "备份是迁移前原样")

        auth = json.loads((root / "auth.json").read_text())
        check(auth["members"][0]["id"] == "u_admin" and auth["members"][0]["role"] == "admin",
              "auth.json 已就绪且含管理员")
        check(bool(auth.get("ticket_secret")), "票据签名密钥已生成")
        check(oct((root / "auth.json").stat().st_mode & 0o777) == "0o600", "auth.json 权限 0600")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------- 2. 幂等
def test_idempotent() -> None:
    print("\n[2] 连跑三次，第二次起一个字节都不改")
    root = make_runtime()
    try:
        migrate_mod.migrate(root)
        h1 = _hash_state(root)
        second = migrate_mod.migrate(root)
        h2 = _hash_state(root)
        third = migrate_mod.migrate(root)
        h3 = _hash_state(root)
        check(second.get("skipped") and third.get("skipped"), "v2 后再次执行直接跳过")
        check(h1 == h2 == h3, "三次迁移后状态文件 hash 一致", h1[:12])
        backups = [p for p in root.iterdir() if p.is_dir() and p.name.startswith("backup-")]
        check(len(backups) == 1, "跳过时不产生新备份", f"{len(backups)} 份")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------- 3. dry-run 与回滚
def test_dry_run_and_rollback() -> None:
    print("\n[3] dry-run 不写盘；校验失败整体回滚")
    root = make_runtime()
    try:
        before = _hash_state(root)
        report = migrate_mod.migrate(root, dry_run=True)
        check(report["ok"] and report["dry_run"], "dry-run 返回 ok")
        check(_hash_state(root) == before, "dry-run 未改动任何状态文件")
        check(report["changed"]["sessions"] == 2, "dry-run 如实报告将改条数")
        check(not (root / "schema_version.json").exists(), "dry-run 不写 schema")

        original = {name: (root / name).read_bytes() for name in
                    ("sessions.json", "workspaces.json", "schedules.json")}
        real_verify = migrate_mod.verify_migration

        def boom(*_args: object, **_kwargs: object) -> dict[str, bool]:
            raise migrate_mod.MigrationError("注入的校验失败")

        migrate_mod.verify_migration = boom  # type: ignore[assignment]
        try:
            try:
                migrate_mod.migrate(root)
                check(False, "注入失败后抛 MigrationError", "没有抛异常")
            except migrate_mod.MigrationError as exc:
                check("校验失败" in str(exc), "注入失败后抛 MigrationError", str(exc)[:32])
        finally:
            migrate_mod.verify_migration = real_verify  # type: ignore[assignment]

        for name, content in original.items():
            check((root / name).read_bytes() == content, f"回滚后 {name} 与迁移前逐字节一致")
        check(not (root / "schema_version.json").exists(), "回滚后不残留 schema_version")
        backups = [p for p in root.iterdir() if p.is_dir() and p.name.startswith("backup-")]
        check(any((b / "sessions.json").exists() for b in backups), "回滚后备份仍保留可人工恢复")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------ 4. 备份保留期
def test_backup_retention() -> None:
    print("\n[4] 备份保留：超过 7 天的旧备份被清理，新备份保留")
    root = make_runtime()
    try:
        stale = root / "backup-20260101T000000"
        stale.mkdir()
        (stale / "sessions.json").write_text("{}", encoding="utf-8")
        old = time.time() - 30 * 86400
        os.utime(stale, (old, old))

        report = migrate_mod.migrate(root)
        check(stale.exists() is False, "30 天前的旧备份已清理")
        check(Path(report["backup"]).is_dir(), "本次备份保留")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- 5. 快照
def test_snapshot_and_recovery() -> None:
    print("\n[5] 写前滚动 20 份快照 + 损坏自动恢复")
    tmp = Path(tempfile.mkdtemp(prefix="s1_snap_"))
    try:
        class Ctx:
            runtime_dir = tmp
            workspace = tmp / "workspace"
            auth = None

        (tmp / "workspace").mkdir(parents=True, exist_ok=True)
        store = SessionStore(Ctx())  # type: ignore[arg-type]
        store.create({"title": "s1"})
        check(not (tmp / ".snapshots" / "sessions.json").exists(), "首次写盘不产生快照")

        for i in range(2, 26):  # 再写 24 次 → 24 份快照，滚动保留 20
            store.create({"title": f"s{i}"})
        snaps = sorted((tmp / ".snapshots" / "sessions.json").glob("*.json"))
        check(len(snaps) == 20, "快照滚动保留 20 份", f"{len(snaps)} 份")

        # 人为写坏 sessions.json：应隔离坏文件、从最近快照恢复
        good = json.loads((tmp / "sessions.json").read_text())["sessions"]
        (tmp / "sessions.json").write_text('{"sessions": [ 坏掉了', encoding="utf-8")
        reader = SessionStore(Ctx())  # type: ignore[arg-type]
        recovered = reader.list()
        corrupts = list(tmp.glob("sessions.json.corrupt.*"))
        check(len(corrupts) == 1, "坏文件被隔离为 .corrupt.<ts>", corrupts[0].name if corrupts else "-")
        check(len(recovered) == len(good) - 1,
              "从最近快照恢复（写前快照 = 上一次成功状态）",
              f"恢复 {len(recovered)} 条 / 坏前 {len(good)} 条")
        check(reader.get(good[0]["id"]) is not None, "恢复后的数据可正常读取")
        check(json.loads((tmp / "sessions.json").read_text())["sessions"], "源文件已自动修复")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------ 6. 身份数据层
def test_auth_store() -> None:
    print("\n[6] auth.json：盐哈希 / 票据签名 / 轮换 / 成员")
    tmp = Path(tempfile.mkdtemp(prefix="s1_auth_"))
    try:
        auth = AuthStore(tmp)
        check(auth.admin_id == "u_admin", "首次启动生成管理员", auth.admin_id)
        check(auth.has_password() is False, "首次启动未设置口令")

        try:
            auth.set_password("short")
            check(False, "拒绝短于 12 字符的口令", "被接受")
        except AuthError:
            check(True, "拒绝短于 12 字符的口令")

        secret = "correct-horse-battery"
        auth.set_password(secret)
        raw = (tmp / "auth.json").read_text(encoding="utf-8")
        check(auth.has_password(), "口令已设置")
        check(secret not in raw, "口令明文不落盘")
        check(auth.verify_password(secret) and not auth.verify_password(secret + "x"),
              "口令校验正确且拒绝错误口令")
        check(bool(auth.members()[0].get("id")), "成员名录可读")
        check(oct((tmp / "auth.json").stat().st_mode & 0o777) == "0o600", "auth.json 权限 0600")
        snap_dir = tmp / ".snapshots" / "auth.json"
        check(snap_dir.is_dir() and any(snap_dir.glob("*.json")), "auth.json 写前快照已生成")

        token = auth.issue_ticket("u_admin")
        body = auth.verify_ticket(token)
        check(bool(body) and body.get("uid") == "u_admin", "票据可签发与校验")

        tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
        check(auth.verify_ticket(tampered) is None, "篡改票据校验失败")

        auth.set_password("another-long-secret")
        check(auth.verify_ticket(token) is None, "改口令后旧票据立即失效（密钥轮换）")

        member = auth.create_member("小明")
        member_token = auth.issue_ticket(member["id"])
        check(auth.verify_ticket(member_token) is not None, "新成员票据有效")
        auth.set_member_disabled(member["id"], True)
        check(auth.verify_ticket(member_token) is None, "停用成员票据立即失效")
        check(bool(auth.issue_ticket("u_admin")), "管理员票据仍可签发")

        # 重启后口令与密钥不变（不是每次启动重新生成）
        reloaded = AuthStore(tmp)
        check(reloaded.verify_password("another-long-secret"),
              "重启后口令仍可校验（密钥持久化）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------ 7. owner_id 接线
def test_owner_wired() -> None:
    print("\n[7] 新建会话 / 定时任务默认带 owner_id")
    tmp = Path(tempfile.mkdtemp(prefix="s1_owner_"))
    try:
        class Ctx:
            runtime_dir = tmp
            workspace = tmp / "workspace"
            auth = AuthStore(tmp)
            config = lambda self: {}  # noqa: E731

        (tmp / "workspace").mkdir(parents=True, exist_ok=True)
        store = SessionStore(Ctx())  # type: ignore[arg-type]
        session = store.create({"title": "带归属的会话"})
        check(session.get("owner_id") == "u_admin", "会话 owner_id = auth.admin_id",
              str(session.get("owner_id")))

        schedule_store = ScheduleStore(tmp / "schedules.json", owner_id="u_admin")
        created = schedule_store.create({
            "name": "每小时巡检",
            "trigger": {"type": "interval", "seconds": 3600},
            "action": {"prompt": "巡检"},
        })
        check(created.get("owner_id") == "u_admin", "定时任务 owner_id 落盘")

        # 没有 auth 模块时退回本机常量，不能写空串
        class BareCtx:
            runtime_dir = tmp / "bare"
            workspace = tmp / "workspace"

        (tmp / "bare").mkdir(parents=True, exist_ok=True)
        bare = SessionStore(BareCtx())  # type: ignore[arg-type]
        check(bare.create({"title": "无 auth"}).get("owner_id") == "u_admin",
              "无 auth 模块时归属退回本机常量")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("=" * 68)
    print("S1 · 地基验收（迁移 / 快照 / 身份 / 归属）")
    print("=" * 68)
    test_migrate_adds_owner()
    test_idempotent()
    test_dry_run_and_rollback()
    test_backup_retention()
    test_snapshot_and_recovery()
    test_auth_store()
    test_owner_wired()

    passed = sum(1 for ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 68)
    for ok, label in RESULTS:
        if not ok:
            print(f"FAIL {label}")
    print(f"==== S1：{passed}/{total} 通过 ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
