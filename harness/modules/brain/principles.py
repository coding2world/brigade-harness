"""原则自动引用：把任务文本里的关键词映射到 ``brain/principles/`` 下真实存在的原则文件。

规则来源为任务书附录的关键词表（20 组），另补 4 组 v1 ``backend/principles.py``
同源关键词，合计 24 条。每条规则由三部分组成：

- ``label``：中文原则名，用于展示；
- ``keywords``：触发词，命中任意一个即认为该规则被触发；
- ``slugs``：候选文件名片段，按优先级在真实原则文件里做模糊匹配。

任务书要求「具体文件名以 brain/principles/ 实际存在的为准，用文件名模糊匹配，
找不到就跳过该条」：因此这里不虚构文件名，命中关键词后逐个尝试 ``slugs``，
全部落空才跳过该规则。中文关键词用子串匹配，英文短词（如 ``PR`` / ``token``）
用词边界匹配，避免 ``prompt`` 误触发 ``pr``。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from core import util


@dataclass(frozen=True)
class Rule:
    """一条「关键词 → 原则文件」的匹配规则。"""

    label: str
    keywords: tuple[str, ...]
    slugs: tuple[str, ...]
    summary: str


# 附录 20 组 + v1 同源 4 组 = 24 条
RULES: tuple[Rule, ...] = (
    Rule("修根因", ("bug", "报错", "异常", "崩溃", "不工作", "失败", "根因", "调试"),
         ("fix-root-causes",), "先复现、追到根因再修，别用补丁掩盖症状。"),
    Rule("量化", ("性能", "慢", "卡", "基准", "延迟", "benchmark"),
         ("explain-the-number", "prove-it-works"), "用可复现的数字说明改进，别只说「更快了」。"),
    Rule("小步重构", ("重构", "整理", "清理", "refactor"),
         ("laziness-protocol", "subtract-before-you-add", "outcome-oriented-execution"),
         "先做减法、分阶段落地，避免大爆炸式重写。"),
    Rule("先写测试", ("测试", "覆盖", "用例", "test"),
         ("test-behavior-not-implementation", "prove-it-works"),
         "用可验证的行为断言证明改动确实有效。"),
    Rule("先设计后写", ("设计", "架构", "方案", "architecture"),
         ("exhaust-the-design-space", "redesign-from-first-principles", "foundational-thinking"),
         "先穷举方案、从第一性原理出发，再动手实现。"),
    Rule("安全边界", ("安全", "注入", "权限", "密钥", "validation"),
         ("boundary-discipline",), "在系统边界做校验与错误处理，不信任外部输入。"),
    Rule("留痕", ("文档", "说明", "注释", "documentation"),
         ("encode-lessons-in-structure",), "把结论写进结构与文档，而不是只留在对话里。"),
    Rule("消除重复", ("重复", "抽象", "复用", "duplicate"),
         ("encode-lessons-in-structure", "subtract-before-you-add"),
         "用结构消除重复，避免复制粘贴式扩展。"),
    Rule("锁版本", ("依赖", "升级", "版本", "dependency"),
         ("make-operations-idempotent", "foundational-thinking"),
         "固定依赖与可复现环境，让执行结果幂等。"),
    Rule("交叉审查", ("review", "审查", "检查"),
         ("prove-it-works", "exhaust-the-design-space"), "换视角复核，用多个方案互相证伪。"),
    Rule("标注不确定性", ("假设", "猜测", "推测", "assumption"),
         ("foundational-thinking", "exhaust-the-design-space"),
         "把假设显式写出并标注置信度，不要当成事实。"),
    Rule("可回滚", ("回滚", "备份", "风险", "rollback"),
         ("make-operations-idempotent", "never-block-on-the-human"),
         "让操作幂等可逆，避免不可逆的单点动作。"),
    Rule("并发安全", ("并发", "异步", "竞态", "concurrent"),
         ("serialize-shared-state-mutations",), "共享状态的写入要串行化，先分离再序列化。"),
    Rule("迁移可逆", ("数据", "迁移", "schema", "migrate"),
         ("migrate-callers-then-delete-legacy-apis",),
         "先迁移调用方再删旧接口，保证过程可回退。"),
    Rule("环境隔离", ("配置", "环境", "environment"),
         ("boundary-discipline", "guard-the-context-window"),
         "明确环境边界，隔离配置污染与上下文串味。"),
    Rule("可观测", ("日志", "观测", "监控", "observability"),
         ("prove-it-works", "guard-the-context-window"),
         "留下可验证的观测证据，不要靠猜测下结论。"),
    Rule("控成本", ("成本", "预算", "token", "budget"),
         ("cost-aware-delegation", "guard-the-context-window"),
         "控制上下文与调用成本，按价值委派任务。"),
    Rule("用户视角", ("体验", "交互", "界面", "ux"),
         ("experience-first",), "从使用者的实际体验出发定义完成标准。"),
    Rule("小提交", ("提交", "commit", "PR"),
         ("sequence-verifiable-units", "outcome-oriented-execution"),
         "拆成可独立验证的小单元，按序提交。"),
    Rule("删死代码", ("死代码", "无用", "dead code"),
         ("migrate-callers-then-delete-legacy-apis", "subtract-before-you-add"),
         "迁移完成后彻底删除旧路径，不留残留。"),
    # 以下 4 条补自 v1 backend/principles.py，凑足任务书所称的 24 条
    Rule("边界校验", ("校验", "错误处理", "边界", "validation"),
         ("boundary-discipline",), "外部输入一律校验，错误在边界统一处理。"),
    Rule("幂等重试", ("重试", "幂等", "crash", "retry", "idempotent"),
         ("make-operations-idempotent",), "重试安全，重复执行结果保持一致。"),
    Rule("守护上下文", ("上下文", "大文件", "context", "fan-out"),
         ("guard-the-context-window",), "控制进入上下文的信息量，避免窗口膨胀。"),
    Rule("不阻塞人工", ("要不要问", "可逆", "继续做", "decide"),
         ("never-block-on-the-human",), "可逆决策自行推进，只把不可逆选择交给人。"),
)

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _hit(keyword: str, lowered: str) -> bool:
    """判断单个关键词是否命中：中文走子串，英文短词走词边界避免误报。"""
    if not keyword:
        return False
    kw = keyword.lower()
    if _CJK.search(kw):
        return kw in lowered
    return re.search(r"(?<![0-9a-z])" + re.escape(kw) + r"(?![0-9a-z])", lowered) is not None


def _stem(path: str) -> str:
    """取原则文件的文件名主干（不含扩展名），用于模糊匹配。"""
    return Path(path).stem


def _wiki(path: str) -> str:
    """把相对路径转成 wikilink 目标：去掉 ``.md`` 后缀。"""
    return path[:-3] if path.endswith(".md") else path


def _excerpt(text: str, n: int = 90) -> str:
    """取正文首段的可读摘录，供「## 适用原则」块引用。"""
    _, body = util.parse_frontmatter(text or "")
    flat = re.sub(r"\s+", " ", body).strip()
    return flat[:n]


def _find_file(rule: Rule, available: list[tuple[str, str]]) -> tuple[str, str] | None:
    """按 slugs 顺序在真实原则文件里模糊匹配，返回 (相对路径, 主干)；找不到返回 None。"""
    for slug in rule.slugs:
        for path, stem in available:
            if slug in stem:
                return path, stem
    return None


def match(text: str, principles: dict[str, str]) -> list[dict[str, str]]:
    """按关键词匹配原则文件。

    :param text: 任务文本（标题 / 提示词 / 终态输出）
    :param principles: ``{相对 brain 根的路径: 文件全文}``，仅包含 principles/ 下的真实文件
    :return: 命中列表 ``[{label, path, stem, wiki, summary, excerpt}]``，同一文件只出现一次
    """
    lowered = (text or "").lower()
    available = [(p, _stem(p)) for p in principles]
    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    for rule in RULES:
        if not any(_hit(kw, lowered) for kw in rule.keywords):
            continue
        found = _find_file(rule, available)
        if found is None:  # 找不到对应文件：按附录要求跳过该条
            continue
        path, stem = found
        if path in seen:
            continue
        seen.add(path)
        hits.append({
            "label": rule.label,
            "path": path,
            "stem": stem,
            "wiki": _wiki(path),
            "summary": rule.summary,
            "excerpt": _excerpt(principles.get(path, "")),
        })
    return hits


def render(text: str, principles: dict[str, str], limit: int = 6) -> str:
    """生成可直接注入 prompt 的「## 适用原则」块；无匹配返回空串。"""
    hits = match(text, principles)[:max(0, limit)]
    if not hits:
        return ""
    lines: list[str] = ["## 适用原则", ""]
    for hit in hits:
        excerpt = hit["excerpt"]
        tail = f" 参考：{excerpt}" if excerpt else ""
        lines.append(f"- **{hit['label']}**（{hit['path']}）：{hit['summary']}{tail}")
    return "\n".join(lines).strip()


def link_paths(text: str, principles: dict[str, str], limit: int = 4) -> list[str]:
    """返回命中原则的 wikilink 目标，供反思的「## 关联」段使用。"""
    return [hit["wiki"] for hit in match(text, principles)[:max(0, limit)]]
