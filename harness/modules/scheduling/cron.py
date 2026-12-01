"""5 字段 cron 表达式解析与匹配（分 时 日 月 周）。

纯标准库实现，不引入 croniter 等第三方依赖。约定：

* 字段语法支持 ``*``、``*/n``、``a,b``、``a-b``、``a-b/n``；
* 周字段遵循标准 cron：``0`` 与 ``7`` 均表示周日，``1``=周一 … ``6``=周六；
* 日 / 周同时受限（两个字段都不含 ``*``，含 ``*/n`` 视为不受限）时采用标准 cron 的「或」语义；
* 时间一律按服务器本地时间（``datetime.now()``）处理，不做任何时区转换。

对外接口：:func:`validate`、:func:`matches`、:func:`next_after`、:func:`describe`。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from functools import lru_cache
from typing import NamedTuple

__all__ = ["validate", "matches", "next_after", "describe"]

# 五个字段各自的合法取值闭区间
_MINUTE: tuple[int, int] = (0, 59)
_HOUR: tuple[int, int] = (0, 23)
_DOM: tuple[int, int] = (1, 31)
_MONTH: tuple[int, int] = (1, 12)
_DOW: tuple[int, int] = (0, 7)

# 中文星期名：把归一后的周日（0）记作 7，排在周六之后更符合阅读习惯
_DOW_NAMES: dict[int, str] = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日"}

# next_after 的搜索上限（天）
_MAX_SEARCH_DAYS: int = 366

_INT = re.compile(r"[0-9]+")


class _Cron(NamedTuple):
    """编译后的 cron：五字段取值集合 + 日 / 周是否受限的标志位。"""

    minute: frozenset[int]
    hour: frozenset[int]
    dom: frozenset[int]
    month: frozenset[int]
    dow: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool


def _parse_part(part: str, lo: int, hi: int) -> set[int]:
    """解析单个片段（``*`` / ``a`` / ``a-b``，可带 ``/n`` 步长）为取值集合。"""
    token = (part or "").strip()
    if not token:
        raise ValueError("cron 字段片段为空")

    step = 1
    if "/" in token:
        token, _, raw_step = token.partition("/")
        if "/" in raw_step or not _INT.fullmatch(raw_step.strip()):
            raise ValueError(f"cron 步长非法：{part}")
        step = int(raw_step.strip())
        if step < 1:
            raise ValueError(f"cron 步长必须 >= 1：{part}")
        token = token.strip()

    if token == "*":
        start, end = lo, hi
    elif "-" in token:
        left, _, right = token.partition("-")
        if not (_INT.fullmatch(left.strip()) and _INT.fullmatch(right.strip())):
            raise ValueError(f"cron 范围非法：{part}")
        start, end = int(left.strip()), int(right.strip())
        if start > end:
            raise ValueError(f"cron 范围起点大于终点：{part}")
    elif _INT.fullmatch(token):
        start = end = int(token)
    else:
        raise ValueError(f"cron 字段非法：{part}")

    if start < lo or end > hi:
        raise ValueError(f"cron 字段超出范围 [{lo},{hi}]：{part}")
    return set(range(start, end + 1, step))


def _parse_field(text: str, lo: int, hi: int) -> frozenset[int]:
    """解析一个完整字段（逗号分隔的多个片段）为不可变取值集合。"""
    values: set[int] = set()
    for part in (text or "").strip().split(","):
        values |= _parse_part(part, lo, hi)
    if not values:
        raise ValueError(f"cron 字段无有效取值：{text}")
    return frozenset(values)


def _normalize_dow(values: frozenset[int]) -> frozenset[int]:
    """把周字段里的 ``7`` 归一为 ``0``（周日），便于与 datetime 换算值比较。"""
    if 7 not in values:
        return values
    return frozenset((values - {7}) | {0})


@lru_cache(maxsize=256)
def _compile(expr: str) -> _Cron:
    """编译并缓存表达式；语法 / 范围非法时抛 :class:`ValueError`。"""
    if not isinstance(expr, str):
        raise ValueError("cron 表达式必须是字符串")
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("cron 表达式必须为 5 字段：分 时 日 月 周")
    minute_field, hour_field, dom_field, month_field, dow_field = parts
    # 标准 cron（Vixie）判定「受限」的依据是字段是否含 ``*``：只要出现 ``*``
    # （含 ``*/n`` / ``1,*/2``），该字段即视为非受限，日 / 周之间走 AND；
    # 仅当两个字段都不含 ``*`` 时才启用「或」语义。原实现只判断字段恰为 ``*``，
    # 会把 ``*/1``（等价每天）误判为受限，导致 ``0 0 */1 * 1`` 每天都命中。
    return _Cron(
        minute=_parse_field(minute_field, *_MINUTE),
        hour=_parse_field(hour_field, *_HOUR),
        dom=_parse_field(dom_field, *_DOM),
        month=_parse_field(month_field, *_MONTH),
        dow=_normalize_dow(_parse_field(dow_field, *_DOW)),
        dom_restricted="*" not in dom_field,
        dow_restricted="*" not in dow_field,
    )


def _dow_value(dt: datetime) -> int:
    """``datetime.weekday()``（周一=0…周日=6）→ cron 周值（周日=0、周一=1…周六=6）。"""
    return (dt.weekday() + 1) % 7


def _matches(cron: _Cron, dt: datetime) -> bool:
    """判断某个本地时刻是否命中已编译的 cron。"""
    if dt.minute not in cron.minute or dt.hour not in cron.hour or dt.month not in cron.month:
        return False
    dom_ok = dt.day in cron.dom
    dow_ok = _dow_value(dt) in cron.dow
    if cron.dom_restricted and cron.dow_restricted:
        # 标准 cron：日与周都受限时，命中其一即可
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def validate(expr: str) -> None:
    """校验 5 字段 cron 表达式；非法时抛 :class:`ValueError`（由调用方转成 error 返回）。"""
    _compile(expr)


def matches(expr: str, dt: datetime) -> bool:
    """判断本地时间 ``dt`` 是否匹配 cron 表达式 ``expr``。"""
    return _matches(_compile(expr), dt)


def next_after(expr: str, now: datetime) -> datetime:
    """返回严格晚于 ``now`` 的下一个匹配时刻（本地时间，秒与微秒归零）。

    从 ``now`` 所在分钟的下一分钟起逐分钟向后查找，最多搜索 366 天；
    始终找不到匹配时抛 :class:`ValueError`。
    """
    cron = _compile(expr)
    candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    deadline = candidate + timedelta(days=_MAX_SEARCH_DAYS)
    while candidate <= deadline:
        if _matches(cron, candidate):
            return candidate
        candidate += timedelta(minutes=1)
    raise ValueError(f"cron 表达式在 {_MAX_SEARCH_DAYS} 天内无匹配时刻：{expr}")


def _dow_text(values: frozenset[int]) -> str:
    """把周值集合转成「每周一至周五」式中文；周日（0）视为 7 排到末尾。"""
    mapped = sorted(7 if v == 0 else v for v in values)
    if not mapped:
        return "每周"
    if len(mapped) == 7:
        return "每天"
    if len(mapped) > 1 and mapped == list(range(mapped[0], mapped[-1] + 1)):
        return f"每周{_DOW_NAMES[mapped[0]]}至周{_DOW_NAMES[mapped[-1]]}"
    if len(mapped) == 1:
        return f"每周{_DOW_NAMES[mapped[0]]}"
    return "每周" + "、".join(f"周{_DOW_NAMES[v]}" for v in mapped)


def describe(expr: str) -> str:
    """把 cron 表达式生成中文化描述；复杂或非法表达式回退为原样展示，永不抛异常。"""
    text = (expr or "").strip()
    fallback = f"按 cron「{text}」执行"
    try:
        parts = text.split()
        if len(parts) != 5:
            return fallback
        minute, hour, dom, month, dow = [p.strip() for p in parts]
        if not (minute.isdigit() and hour.isdigit()):
            return fallback
        _compile(text)  # 保证 dow 字段合法，下面的解析不会再抛
        clock = f"{int(hour):02d}:{int(minute):02d}"
        if month == "*" and dom == "*" and dow == "*":
            return f"每天 {clock}"
        if month == "*" and dom == "*":
            return f"{_dow_text(_normalize_dow(_parse_field(dow, *_DOW)))} {clock}"
        if month == "*" and dom.isdigit():
            return f"每月 {int(dom)} 日 {clock}"
    except Exception:  # noqa: BLE001  描述失败只回退，不影响调度
        return fallback
    return fallback
