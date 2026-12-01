---
kind: reflection
title: "列出 workspace/playbooks 目录里有哪些剧本文件，并说明每个剧"
task: "列出 workspace/playbooks 目录里有哪些剧本文件，并说明每个剧"
date: 2026-11-30
tags: ["legacy-reflection"]
---

# 列出 workspace/playbooks 目录里有哪些剧本文件，并说明每个剧

- 时间：2026-11-30T10:44:35
- 剧本：investigation
- 结论：## 结论先行

`workspace/playbooks/` 目录下只有 **2 个剧本文件**：

| 文件 | name（frontmatter） | 用途 |
|---|---|---|
| `bug-fix.md` | `bug-fix` | 修 bug 的流程剧本：复现 → 二分定位 → 确认机制 → 最小修复 → 同场景验证 → 先提交失败用例再提交修复 |
| `investigation.md` | `investigation` | 只读调查剧本：回答"X 怎么工作 / 为什么这么设计 / 我们确定吗"，产出带证据的解释，不改代码 |

两个剧本都采用 `YAML frontmatter + Markdown 正文` 结构，正文里用 `1. 2. 3.` 编号列出步骤，步骤会被程序自动抽取为执行流水线的 stage。

---

## 证据逐条

**1. 目录内容（实测）**

```
$ ls -la workspace/playbooks
-rw-r--r-- bug-fix.md        1109 bytes / 24 行
-rw-r--r-- inv
