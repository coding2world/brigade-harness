"""自动匹配验收：剧本 + 技能路由 / JSON 解析 / 关键词兜底 / 显式关闭。

全部用假 ctx 与假 LLM，不发网络请求：
1. ``route_plan`` 一次调用同时返回剧本与技能；
2. LLM 返回 JSON 时按名单校验，不认识的丢弃；
3. LLM 失败/为空/无 Key 时退关键词，不阻塞任务；
4. ``need_playbook=False`` / ``need_skills=False`` 只回需要的部分；
5. 单步兜底函数不把不相关的剧本/技能硬塞进来。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from modules.capabilities.registry import (  # noqa: E402
    CapabilityRegistry,
    _fallback_route,
    _fallback_skills,
    _parse_route_json,
)
from modules.loop.runner import AgentLoop, _assemble_final, _parse_titles  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    RESULTS.append((bool(ok), label))
    print(("OK   " if ok else "FAIL ") + label + (f" | {detail}" if detail else ""))


CAPS = [
    {"kind": "playbook", "enabled": True, "name": "bug-fix", "description": "定位并修复缺陷"},
    {"kind": "playbook", "enabled": True, "name": "investigation", "description": "调查根因"},
    {"kind": "playbook", "enabled": False, "name": "hidden-pb", "description": "禁用"},
    {"kind": "skill", "enabled": True, "name": "debugging", "description": "调试与复现"},
    {"kind": "skill", "enabled": True, "name": "code-review", "description": "代码审查"},
    {"kind": "skill", "enabled": False, "name": "hidden-skill", "description": "禁用"},
]


class FakeLLM:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls = 0

    async def chat(self, messages, tools=None):  # noqa: ANN001
        self.calls += 1
        return {"role": "assistant", "content": json.dumps(self.payload, ensure_ascii=False)}


def fake(payload: object | None = None, llm: bool = True):
    ctx = SimpleNamespace(llm=FakeLLM(payload) if llm else None)
    return SimpleNamespace(_caps=CAPS, ctx=ctx)


def route(prompt: str, payload: object | None = None, *, llm: bool = True,
          need_playbook: bool = True, need_skills: bool = True):
    return asyncio.run(
        CapabilityRegistry.route_plan(
            fake(payload, llm=llm),
            prompt,
            need_playbook=need_playbook,
            need_skills=need_skills,
        )
    )


def test_parse() -> None:
    print("\n[1] JSON 解析")
    check(_parse_route_json('{"playbook":"bug-fix","skills":["debugging"]}') == {
        "playbook": "bug-fix", "skills": ["debugging"]
    }, "正常 JSON")
    check(_parse_route_json("好的：```json\n{\"playbook\": null}\n```") == {"playbook": None}, "包在代码块里也能解析")
    check(_parse_route_json("not json") is None, "非 JSON 返回 None")


def test_fallback() -> None:
    print("\n[2] 关键词兜底")
    pbs = [c for c in CAPS if c["kind"] == "playbook" and c["enabled"]]
    sks = [c for c in CAPS if c["kind"] == "skill" and c["enabled"]]
    check(_fallback_route("线上报错，帮我修复", pbs) == "bug-fix", "修复 → bug-fix")
    check(_fallback_route("调查一下为什么变慢", pbs) == "investigation", "调查 → investigation")
    check(_fallback_route("今天天气不错", pbs) is None, "无关请求不硬塞剧本")
    check(_fallback_skills("please debugging this", sks) == ["debugging"], "技能名命中")
    check(_fallback_skills("今天天气不错", sks) == [], "无关请求不硬塞技能")


def test_llm_route() -> None:
    print("\n[3] 模型路由")
    r = route("帮我看下这个 bug", {"playbook": "bug-fix", "skills": ["debugging", "code-review"]})
    check(r["playbook"] == "bug-fix", "返回剧本", str(r))
    check(r["skills"] == ["debugging", "code-review"], "返回技能")
    check(r["source"] == "llm", "标记来源 llm")
    r2 = route("随便聊聊", {"playbook": "no-such", "skills": ["no-such"]})
    check(r2["playbook"] is None and r2["skills"] == [], "不存在的名字被丢弃", str(r2))
    r3 = route("只给我技能", {"playbook": "bug-fix", "skills": ["code-review"]}, need_playbook=False)
    check(r3["playbook"] is None and r3["skills"] == ["code-review"], "need_playbook=False 不回剧本", str(r3))
    r4 = route("只给我剧本", {"playbook": "bug-fix", "skills": ["debugging"]}, need_skills=False)
    check(r4["playbook"] == "bug-fix" and r4["skills"] == [], "need_skills=False 不回技能", str(r4))


def test_tailored_plan() -> None:
    print("\n[3b] 剧本标题与用户目标融合")
    check(_parse_titles('["a","b"]') == ["a", "b"], "JSON 标题数组")
    check(_parse_titles('前言 ["a"] 后记') == ["a"], "嵌在文本里也能取到")
    check(_parse_titles("no json") == [], "非数组返回 []")

    class Titled:
        async def chat(self, messages, tools=None):  # noqa: ANN001
            return {"role": "assistant", "content": '["在登录页复现 XSS", "定位登录页成因", "修复并验证"]'}

    fake_self = SimpleNamespace(ctx=SimpleNamespace(llm=Titled()))
    fused = asyncio.run(
        AgentLoop._tailored_titles(fake_self, "bug-fix", "修复登录页 XSS", ["a", "b", "c"])
    )
    check(fused == ["在登录页复现 XSS", "定位登录页成因", "修复并验证"], "融合用户目标", str(fused))

    class Broken:
        async def chat(self, messages, tools=None):  # noqa: ANN001
            return {"role": "assistant", "content": "不是 JSON"}

    fallback = asyncio.run(
        AgentLoop._tailored_titles(SimpleNamespace(ctx=SimpleNamespace(llm=Broken())),
                                  "bug-fix", "修复", ["a", "b"])
    )
    check(fallback == ["a", "b"], "解析失败回退剧本原步骤", str(fallback))
    system = AgentLoop._build_system("## 剧本上下文\n步骤", "", "", "")
    check("## 剧本上下文" in system and system.index("## 剧本上下文") < system.index("## 技能") if "## 技能" in system else True,
          "system 带剧本文本")


def test_final_and_refs() -> None:
    print("\n[3c] 最终答复 / 剧本引用技能")
    body = "**unslop** skill 与 `why` skill；Plan, route, write；`architect` 可选"
    class Caps:
        def by_name(self, kind, name):  # noqa: ANN001
            return {"body": body}
        def list(self, kind):  # noqa: ANN001
            return [{"name": n} for n in ("unslop", "why", "architect", "plan")]
    fake = SimpleNamespace(ctx=SimpleNamespace(capabilities=Caps()))
    refs = AgentLoop._playbook_skills(fake, "investigation")
    check("unslop" in refs and "why" in refs and "plan" not in refs,
          "只注入显式引用的技能，不误吞 Plan", str(refs))
    final = _assemble_final(["按 `playbooks/x.md` 第 1 步执行\n正文", "润色后的正文"], "对回复应用 unslop")
    check(final == "润色后的正文", "末步是润色时直接用末步", final[:25])
    final2 = _assemble_final(["按 `playbooks/x.md` 第 1 步执行\n正文A", "短结论"], "")
    check(final2 == "正文A\n\n短结论", "过程话术被过滤后拼接", final2[:25])
    final3 = _assemble_final(["开头", "x" * 300], "")
    check(final3 == "x" * 300, "末步是长交付时只用末步")


def test_no_llm() -> None:
    print("\n[4] 无模型 / 失败时兜底")
    r = route("线上报错，帮我修复", llm=False)
    check(r["source"] == "fallback" and r["playbook"] == "bug-fix", "无 LLM 走关键词", str(r))
    r2 = route("今天天气不错", llm=False)
    check(r2["playbook"] is None and r2["skills"] == [], "兜底也找不到就留空", str(r2))

    class Boom:
        async def chat(self, messages, tools=None):  # noqa: ANN001
            raise RuntimeError("timeout")

    obj = SimpleNamespace(_caps=CAPS, ctx=SimpleNamespace(llm=Boom()))
    r3 = asyncio.run(CapabilityRegistry.route_plan(obj, "调查为什么变慢"))
    check(r3["source"] == "fallback" and r3["playbook"] == "investigation", "LLM 异常不阻塞任务", str(r3))


def main() -> int:
    print("=" * 68)
    print("自动匹配验收（剧本 + 技能）")
    print("=" * 68)
    test_parse()
    test_fallback()
    test_llm_route()
    test_tailored_plan()
    test_final_and_refs()
    test_no_llm()
    passed = sum(1 for ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 68)
    for ok, label in RESULTS:
        if not ok:
            print(f"FAIL {label}")
    print(f"==== Routing：{passed}/{total} 通过 ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
