---
kind: reflection
task: "用一句话说明什么是 git worktree"
date: 2026-12-01
tags: ["chat", "subtract-before-you-add", "encode-lessons-in-structure", "llm"]
---

## 结论
这次任务要求用一句话说清 git worktree，最终用一句主句抓住“多工作目录 + 共享同一份 `.git` 对象库与引用 + 免 clone、免 stash、免反复切分支”这条主干，再用两点边界作限定。概念解释的完成度不在于覆盖全部细节，而在于主句能独立成立、限定不喧宾夺主。

## 证据
- 主句按“它是什么 → 靠什么机制成立 → 因此省掉了什么”组织，把定义和收益压进一句，读的人不必先接受术语再理解价值。
- 收益部分直接对照旧做法（重复 clone、stash、切分支），使“worktree 解决什么问题”可被验证，而不是停留在抽象描述。
- 补充的两点边界——同一分支不能被两个 worktree 同时检出、worktree 只是额外目录加 `.git` 文件指针且删除后需 `git worktree prune`——都被明确标注为“不展开”，保持了主句的密度。
- 边界里包含一个可操作后果（prune 清理），使限定不只是警告，也能落地。

## 教训
- 解释一个概念时，先找到它替代掉的旧做法；说清“省掉了什么”，比复述定义更快暴露本质。
- 一句话解释的力量来自删减而非穷举：主句只保留能独立成立的最小结构，其余信息降级为限定或省略。
- 给出定义后应主动补边界，防止读者把类比外推到不成立的地方；但边界必须显式标记为次要，否则会稀释主句。
- 硬约束（如分支互斥）应作为结构的一部分被记住和陈述，而不是依赖临场回忆；能被结构承载的知识比能被背诵的知识更可靠。

## 关联
- [[principles/subtract-before-you-add]]
- [[principles/boundary-discipline]]
- [[principles/encode-lessons-in-structure]]
