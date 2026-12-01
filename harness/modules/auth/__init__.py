"""auth 模块入口：身份数据层（口令哈希 / 成员名录 / 票据签名）。

S1 只落数据与密钥；登录页、默认拒绝中间件、票据 Cookie 属 S2。
对外只暴露 ``create(ctx)``，装配后挂在 ``ctx.auth``。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .store import AuthError, AuthStore

if TYPE_CHECKING:  # pragma: no cover
    from core.context import Context

__all__ = ["AuthError", "AuthStore", "create"]


def create(ctx: "Context") -> AuthStore:
    return AuthStore(ctx.runtime_dir)
