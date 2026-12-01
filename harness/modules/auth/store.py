"""身份数据层：部署口令（加盐哈希）+ 成员名录 + 票据签名密钥。

S1 只做「数据能承载多人」，不做登录页、不做请求拦截（S2 一次性上默认拒绝中间件）。
但口令与票据的**落盘格式**必须先定死，否则 S2 改结构就要再动一次迁移：

* ``.runtime/auth.json``（0600，原子写 + 滚动快照）
  - ``salt`` / ``password_hash`` / ``iterations``：PBKDF2-HMAC-SHA256 加盐哈希，
    禁止明文口令落盘（PRD FR-01）。整份文件只有**一个部署口令**（PRD 5.1-A）。
  - ``ticket_secret``：HMAC 签名密钥，首次启动随机生成；改口令时轮换，
    这样「重置口令 → 所有票据立即失效」（FR-09）不需要再扫票据。
  - ``credential_version``：票据里带版本号，轮换密钥时自增，供 S2 校验。
  - ``members``：``User`` 列表，至少有一个 ``role=admin`` 的管理员（固定 ``u_admin``）。

口令规则按 PRD：≥12 字符；未设置时 ``has_password()`` 为假，S2 会据此拒绝
非回环监听（FR-11）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, TYPE_CHECKING

from core import models, util

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["AuthError", "AuthStore", "MIN_PASSWORD", "TICKET_TTL_HOURS", "create"]

AUTH_FILE = "auth.json"
SCHEMA_VERSION = 1
MIN_PASSWORD = 12
TICKET_TTL_HOURS = 12
ALG = "pbkdf2_sha256"
ITERATIONS = 260_000
SALT_BYTES = 16
SECRET_BYTES = 32
ADMIN_NAME = "管理员"
ADMIN_ROLE = "admin"


class AuthError(ValueError):
    """身份数据层的可预期错误（口令太短、成员不存在等），路由层可直接转 400。"""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def hash_password(plain: str, salt: bytes, iterations: int = ITERATIONS) -> str:
    """PBKDF2-HMAC-SHA256；返回十六进制摘要。"""
    return hashlib.pbkdf2_hmac(
        "sha256", plain.encode("utf-8"), salt, iterations, dklen=32
    ).hex()


class AuthStore:
    """``auth.json`` 的读写与票据签发/校验。线程安全，写盘 0600。"""

    def __init__(self, runtime_dir: str | Path) -> None:
        self.runtime = Path(runtime_dir)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.path = self.runtime / AUTH_FILE
        self._lock = threading.RLock()
        self._data = self._load_or_init()

    # ------------------------------------------------------------------ 载入
    def _defaults(self) -> dict[str, Any]:
        stamp = util.now()
        return {
            "version": SCHEMA_VERSION,
            "alg": ALG,
            "iterations": ITERATIONS,
            "salt": "",
            "password_hash": "",
            "password_set_at": "",
            "ticket_secret": secrets.token_hex(SECRET_BYTES),
            "credential_version": 1,
            "members": [],
            "created_at": stamp,
            "updated_at": stamp,
        }

    def _load_or_init(self) -> dict[str, Any]:
        """读取现有 auth.json；缺失/损坏时初始化，并保证管理员存在。"""
        raw = util.read_json_recover(self.path, None) if self.path.exists() else None
        dirty = False
        if not isinstance(raw, dict):
            data = self._defaults()
            dirty = True
        else:
            data = raw
            if not isinstance(data.get("members"), list):
                data["members"] = []
                dirty = True
            if not data.get("ticket_secret"):
                data["ticket_secret"] = secrets.token_hex(SECRET_BYTES)
                dirty = True
            if not isinstance(data.get("credential_version"), int) or data["credential_version"] < 1:
                data["credential_version"] = 1
                dirty = True
            for key, value in self._defaults().items():
                if key not in data:
                    data[key] = value
                    dirty = True

        # 管理员必须在场：迁移脚本要用它当存量数据的 owner_id。
        members = [m for m in data.get("members") or [] if isinstance(m, dict) and m.get("id")]
        if not any(m.get("role") == ADMIN_ROLE for m in members):
            admin = models.User(
                id=models.LOCAL_OWNER_ID, name=ADMIN_NAME, role=ADMIN_ROLE
            ).model_dump()
            admin["created_at"] = data.get("created_at") or util.now()
            members.insert(0, admin)
            dirty = True
        data["members"] = members

        if dirty:
            self._data = data
            self._save()
        return data

    def _save(self) -> None:
        self._data["updated_at"] = util.now()
        util.atomic_write_json(self.path, self._data, snapshot=True)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ------------------------------------------------------------------ 成员
    @property
    def admin_id(self) -> str:
        """管理员 id；迁移与 owner 缺省值都引用它。"""
        for member in self._data["members"]:
            if member.get("role") == ADMIN_ROLE:
                return str(member["id"])
        return models.LOCAL_OWNER_ID

    def members(self) -> list[dict[str, Any]]:
        """成员副本（不含任何口令/密钥字段）。"""
        return [dict(m) for m in self._data["members"]]

    def get_member(self, uid: str) -> dict[str, Any] | None:
        for member in self._data["members"]:
            if member.get("id") == uid:
                return dict(member)
        return None

    def create_member(self, name: str) -> dict[str, Any]:
        """建一个角色固定的成员（PRD FR-01：登录即建档，管理员本机提升）。"""
        clean = str(name or "").strip()
        if not clean:
            raise AuthError("显示名不能为空")
        if len(clean) > 32:
            raise AuthError("显示名最长 32 个字符")
        member = models.User(name=clean, role="member").model_dump()
        with self._lock:
            self._data["members"].append(member)
            self._save()
        return dict(member)

    def set_member_disabled(self, uid: str, disabled: bool) -> dict[str, Any] | None:
        """停用/启用成员；停用后其票据校验直接失败（FR-09 踢下线）。"""
        with self._lock:
            for member in self._data["members"]:
                if member.get("id") != uid:
                    continue
                member["disabled"] = bool(disabled)
                self._save()
                return dict(member)
        return None

    def record_seen(self, uid: str) -> None:
        with self._lock:
            for member in self._data["members"]:
                if member.get("id") == uid:
                    member["last_seen_at"] = util.now()
                    self._save()
                    return

    # ------------------------------------------------------------------ 口令
    def has_password(self) -> bool:
        return bool(self._data.get("password_hash"))

    def set_password(self, plain: str) -> None:
        """设置/重置部署口令；轮换票据密钥使全部旧票据立即失效。"""
        if not isinstance(plain, str) or len(plain) < MIN_PASSWORD:
            raise AuthError(f"口令至少 {MIN_PASSWORD} 个字符")
        salt = secrets.token_bytes(SALT_BYTES)
        digest = hash_password(plain, salt, ITERATIONS)
        with self._lock:
            self._data.update(
                {
                    "alg": ALG,
                    "iterations": ITERATIONS,
                    "salt": salt.hex(),
                    "password_hash": digest,
                    "password_set_at": util.now(),
                    "ticket_secret": secrets.token_hex(SECRET_BYTES),
                    "credential_version": int(self._data.get("credential_version") or 1) + 1,
                }
            )
            self._save()

    def verify_password(self, plain: str) -> bool:
        """恒定时间比较；未设口令时恒为假。"""
        stored = str(self._data.get("password_hash") or "")
        if not stored:
            return False
        try:
            salt = bytes.fromhex(str(self._data.get("salt") or ""))
            iterations = int(self._data.get("iterations") or ITERATIONS)
        except (TypeError, ValueError):
            return False
        if not salt:
            return False
        return hmac.compare_digest(hash_password(str(plain or ""), salt, iterations), stored)

    def rotate_ticket_secret(self) -> None:
        with self._lock:
            self._data["ticket_secret"] = secrets.token_hex(SECRET_BYTES)
            self._data["credential_version"] = int(self._data.get("credential_version") or 1) + 1
            self._save()

    # ------------------------------------------------------------------ 票据
    def _secret(self) -> bytes:
        return bytes.fromhex(str(self._data.get("ticket_secret") or ""))

    def issue_ticket(self, user_id: str, ttl_hours: int = TICKET_TTL_HOURS) -> str:
        """签发 ``<body>.<sig>`` 票据；body 是 base64url 的紧凑 JSON。"""
        member = self.get_member(user_id)
        if member is None:
            raise AuthError(f"成员不存在: {user_id}")
        if member.get("disabled"):
            raise AuthError("成员已停用")
        now = int(time.time())
        body = {
            "uid": user_id,
            "role": member.get("role") or "member",
            "ver": int(self._data.get("credential_version") or 1),
            "iat": now,
            "exp": now + int(ttl_hours) * 3600,
        }
        payload = _b64(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        signature = _b64(hmac.new(self._secret(), payload.encode("ascii"), hashlib.sha256).digest())
        return f"{payload}.{signature}"

    def verify_ticket(self, token: str) -> dict[str, Any] | None:
        """校验签名 / 过期 / 版本 / 成员状态；任何一项不过返回 ``None``（不抛异常）。"""
        try:
            payload, signature = str(token or "").split(".", 1)
        except ValueError:
            return None
        expected = _b64(hmac.new(self._secret(), payload.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        try:
            body = json.loads(_unb64(payload).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(body, dict):
            return None
        if int(body.get("exp") or 0) <= int(time.time()):
            return None
        if int(body.get("ver") or 0) != int(self._data.get("credential_version") or 1):
            return None
        member = self.get_member(str(body.get("uid") or ""))
        if member is None or member.get("disabled"):
            return None
        return body

    # ------------------------------------------------------------------ 概览
    def summary(self) -> dict[str, Any]:
        """给 /health / 启动横幅用的最小信息（绝不回传哈希/密钥）。"""
        return {
            "members": len(self._data["members"]),
            "password_set": self.has_password(),
            "schema": int(self._data.get("version") or SCHEMA_VERSION),
        }


def create(ctx: "Context") -> AuthStore:
    """按「只依赖 core」的契约装配身份数据层。"""
    return AuthStore(ctx.runtime_dir)
