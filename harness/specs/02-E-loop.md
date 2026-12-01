# 模块任务书 E · loop（Agent Loop，系统心脏）

**你的唯一可写目录**：`harness/modules/loop/`
**必读**：`harness/specs/01-黄金契约.md`（§2 事件白名单、§5 Protocol、§6 数据流）
**实现 Protocol**：`LoopRunner`（4 个方法）
**导出**：`__init__.py` 里 `def create(ctx) -> AgentLoop`

---

## 职责

实现「给一个目标，agent 在工具里循环直到完成」的主循环。**所有跨模块能力都通过 `ctx` 调用**：

- `ctx.sessions`：取/存 Task、Plan、审批
- `ctx.capabilities`：剧本/技能/agent 渲染、步骤、路由
- `ctx.brain`：记忆注入、原则、反思
- `ctx.tools`：工具面、执行
- `ctx.orc`：worktree、成本
- `ctx.llm`：模型调用
- `ctx.bus` / `ctx.emit`：事件

### `async run(task_id, resume=False)`

1. 取 task（`ctx.sessions.get_task`），置 `status=running`、`started_at`，保存；`emit task_start`。
2. `mode = task["mode"]`；`approval_policy = ctx.config()["execution"]["approval"]`。
3. **manual 模式**（`execution.mode=="manual"` 且非 resume）：置 `paused`，`emit paused {reason:"manual"}`，直接返回。
4. 组装上下文：
   - `playbook = task["playbook"] or await ctx.capabilities.route(task["prompt"])`；回写 task。
   - `skill_ctx = ctx.capabilities.render(task["skills"])`
   - `brain_ctx = ctx.brain.inject(task.get("workspace",""), task["prompt"])`
   - `prin = ctx.brain.principles(task["prompt"])`
   - 合并成 system 前缀（顺序：角色 → 技能 → 记忆 → 原则）。
5. **Plan**：`steps = ctx.capabilities.steps(playbook) if playbook else [task["prompt"]]`；
   构造 `[{index:i+1,title,status:"pending"}]`，`ctx.sessions.set_plan(...)`，`emit plan`。
   （supervised 模式下每一步结束会暂停等人工确认。）
6. `prep = await ctx.orc.prepare(task)`；若返回 `worktree_path`，`emit worktree`。
7. `tools = ctx.tools.definitions(mode) + await ctx.tools.discover()`（`discover` 失败不影响）；
   追加 `subagent__delegate` 工具定义；`emit tools_ready {count, names}`。
8. 逐步骤执行（`start = task["paused_at_step"] if resume else 0`）：
   - `emit step_start {index,total,title}`；`sessions.set_plan` 标记 running。
   - 进入**轮次循环** `for round in 1..max_rounds`：
     - `emit round_start {round, step:index, total_steps}`
     - 调 `ctx.llm.chat_with_usage(messages, openai_tools)`；失败 `emit error` 并退出。
     - **成本**：`ctx.orc.record_cost(task_id, usage)`；再 `ctx.orc.budget_check(task_id)`，
       超预算 → `emit error {message:"预算超限"}` → `cancel` → 返回。
     - assistant `content` 非空：`emit assistant_message {content, round}`（首轮额外流式可选）。
     - `tool_calls` 为空 → 结束本轮循环（该步完成）。
     - **并行执行本轮的多个 tool_call**（`asyncio.gather`，每个 call 一个协程）：
       - 审批：若 `ctx.tools.sensitive(name)` 且策略要求（`always` 或 `sensitive`），
         `await ctx.sessions.request_approval({...})`；`status=="denied"` → 结果填「用户拒绝执行」并 `emit tool_result(is_error=true)`，跳过实际执行。
         `status=="always"` → 本会话加入 `always_allow`。
       - `emit tool_call {id,name,arguments,origin,inputSchema,round,step}`
       - 若是 `subagent__delegate` → 走子代理（见下）；否则 `await ctx.tools.execute(call, root=task_root)`。
       - `emit tool_result`（完整字段）。
       - 结果按 `tool_call_id` 回填 `messages`（OpenAI 格式 `{"role":"tool","tool_call_id","content"}`）。
     - **取消检查**：`is_cancelled(task_id)` → 返回。
   - 步骤完成：`emit stage_done {index,title,output}`；`sessions.set_plan` 标 done；写 `task["results"]`。
   - **supervised**：若还有后续步骤，置 `paused`、`paused_at_step=index`、`emit paused {step,next}`，保存并返回。
9. 全部完成：
   - `final = "\n\n".join(results)`
   - `note = await ctx.brain.reflect(task, final)`；`emit memory {path}`
   - `status=completed`、`completed_at`、`final`；保存
   - `emit cost`（`ctx.orc.cost_summary()` 里该任务段）+ `emit task_done {id,steps,final}`
   - `await ctx.orc.finish(task)`
10. 任何未捕获异常：`status=failed`、`error`，保存，`emit error {message}`。

### 并发上限

模块内 `asyncio.Semaphore(int(ctx.config()["execution"]["max_concurrency"]))`；`run` 全程 `async with`。
（`app.py` 用 `asyncio.create_task(ctx.loop.run(...))` 触发，不要在 `run` 里再套 create_task。）

### Tool Call 协议与容错

- 兼容 `message["tool_calls"]`（OpenAI 标准）。同时**过滤 DSML 伪标记**：若 `content` 里出现 `<|DSML|>`/`<tool_call>` 之类，
  从 `content` 中剥离，不要当成工具调用（v1 踩过：DeepSeek 有时把工具调用写进正文）。
- `arguments` 解析失败 → `{}` 并继续，不崩。
- 最多 `max_rounds`（默认 12）轮；超限时 `emit error {message:"达到最大轮次"}`，但把已有 content 作为结果保存。

### 子代理（`subagent__delegate`）

参数 `{agent, task, context}`。实现一个**精简内循环**：取 `ctx.capabilities.by_name("agent", agent)` 的 body 作 system，
最多 4 轮工具调用（用 `ctx.tools`），`emit subagent_start/subagent_done`，返回文本报告。
找不到该 agent 时用通用「你是严谨的子代理」system。**不要递归派生子代理**。
若当前 mode 是 `plan`/`chat`，子代理不获得写工具。

### `cancel / resume / is_cancelled`

- `cancel(task_id)`：标记取消集合，task 置 `cancelled`，`emit cancelled`，返回 bool。
- `async resume(task_id)`：task 必须 `paused`，`asyncio.create_task(self.run(task_id, resume=True))`，返回 True。
- `is_cancelled(task_id)`：查集合。

## 验收

- 用 mock LLM（无 key 时自建一个假 `ctx.llm`）跑通：事件序列含 `task_start → round_start → tool_call → tool_result → task_done`。
- 审批被拒时，工具没有真正执行，`tool_result.is_error=True`。
- 预算超限能终止并 emit error。
- 只 import `core`。
