"""原则自动引用：按任务关键词匹配相关的 principle-* skill。

对标 pstack 的 principles 引用机制：每个原则有触发条件，
agent 在相关场景下自动加载，而不是靠用户手动选择。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from assets import list_assets

# 关键词 → 原则名（从 pstack 迁入的 24 个 principle-* skill）
TRIGGERS: dict[str, list[str]] = {
    "principle-laziness-protocol": ["重构", "简化", "抽象", "重做", "refactor", "simplify"],
    "principle-foundational-thinking": ["架构", "设计", "数据结构", "并发", "architecture", "design"],
    "principle-redesign-from-first-principles": ["新需求", "改动设计", "集成", "integrate"],
    "principle-attack-the-premise": ["多次失败", "反复", "前提", "premise", "又失败了"],
    "principle-subtract-before-you-add": ["加功能", "重写", "迁移", "add", "rewrite"],
    "principle-minimize-reader-load": ["难读", "看不懂", "复杂度", "readability"],
    "principle-outcome-oriented-execution": ["阶段", "迁移计划", "分阶段", "phase"],
    "principle-experience-first": ["用户体验", "交互", "ux", "体验"],
    "principle-exhaust-the-design-space": ["原型", "多个方案", "对比", "prototype", "bakeoff"],
    "principle-build-the-lever": ["批量", "脚本", "自动化", "工具", "codemod"],
    "principle-model-the-domain": ["状态", "状态机", "类型", "model", "state"],
    "principle-boundary-discipline": ["校验", "错误处理", "边界", "validation", "boundary"],
    "principle-type-system-discipline": ["类型", "签名", "typescript", "type"],
    "principle-make-operations-idempotent": ["重试", "幂等", "crash", "retry", "idempotent"],
    "principle-migrate-callers-then-delete-legacy-apis": ["迁移调用方", "删除旧接口", "migrate"],
    "principle-separate-before-serializing-shared-state": ["并发写", "共享状态", "锁", "concurrent"],
    "principle-prove-it-works": ["验证", "测试", "证明", "verify", "完成"],
    "principle-fix-root-causes": ["根因", "bug", "报错", "调试", "root cause"],
    "principle-sequence-verifiable-units": ["多步", "提交", "堆叠", "commit", "sequence"],
    "principle-test-behavior-not-implementation": ["写测试", "断言", "test", "assert"],
    "principle-explain-the-number": ["性能", "数字", "基准", "benchmark", "speedup"],
    "principle-guard-the-context-window": ["上下文", "大文件", "context", "fan-out"],
    "principle-never-block-on-the-human": ["要不要问", "可逆", "继续做", "decide"],
    "principle-encode-lessons-in-structure": ["重复提醒", "教训", "lint", "encode"],
}


def match_principles(text: str, max_count: int = 3) -> list[str]:
    """按关键词匹配最多 max_count 条原则，返回原则名列表。"""
    lowered = text.lower()
    available = {a.name for a in list_assets("skill")}
    scored: list[tuple[int, str]] = []
    for name, keywords in TRIGGERS.items():
        if name not in available:
            continue
        score = sum(1 for kw in keywords if kw.lower() in lowered)
        if score:
            scored.append((score, name))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [name for _, name in scored[:max_count]]


def context_for(text: str, max_count: int = 3) -> str:
    """返回可直接注入 prompt 的原则上下文。"""
    from assets import get_asset

    names = match_principles(text, max_count)
    if not names:
        return ""
    parts = []
    for name in names:
        asset = get_asset("skill", name)
        if asset:
            # 只取正文前 600 字，避免 prompt 膨胀
            parts.append(f"### {name}\n{asset.body[:600]}")
    if not parts:
        return ""
    return "## 自动引用的工程原则\n" + "\n\n".join(parts)
