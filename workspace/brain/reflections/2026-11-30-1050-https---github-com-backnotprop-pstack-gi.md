---
kind: reflection
title: "https://github.com/backnotprop/pstack.gi"
task: "https://github.com/backnotprop/pstack.gi"
date: 2026-11-30
tags: ["legacy-reflection"]
---

# https://github.com/backnotprop/pstack.gi

- 时间：2026-11-30T10:50:52
- 剧本：investigation
- 结论：pstack 仓库不在本地，磁盘上也找不到副本。先确认网络与工具边界，同时读执行引擎，看「URL 类任务」在代码里实际走哪条路径。



我先确认工作区现状和前面步骤的上下文，再判断“选 A 还是 B”是否真的成立。

本地确认没有 pstack 副本。现在验证“网络与工具边界”这条结论，并看引擎对 URL 任务的实际路径。

`run_command` 只按子串拦截 curl/wget/cp/mv/rm，`git clone`、`git fetch`、`python -c urllib` 都不在列表里 —— 这点先记下，稍后要纠正“禁止网络命令”的说法。现在看引擎怎么处理只给 URL 的任务。
