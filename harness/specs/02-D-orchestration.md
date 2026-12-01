# 模块任务书 D · orchestration（orders / mise / worktree / cost）

**你的唯一可写目录**：`harness/modules/orchestration/`
**必读**：`harness/specs/01-黄金契约.md`（§1 Order/Cost、§5 Protocol）
**实现 Protocol**：`Orchestrator`（16 个方法）
**导出**：`__init__.py` 里 `def create(ctx) -> OrchestratorImpl`

---

## 职责

把 noodle 的调度能力内化：orders/stages 流水线、mise 上下文快照、git worktree 隔离、成本账本与预算闸门。

### 数据落盘（全部在 `ctx.runtime_dir` 下）

| 文件 | 内容 |
|------|------|
| `.runtime/orders.json` | `{"orders": [Order...]}` |
| `.runtime/cost.json` | `{"tasks": {task_id: Cost...}}` |
| `.runtime/worktrees.json` | `{"task_id": {"path","project","branch","created_at"}}` |
| `.runtime/worktrees/<task_id>/` | worktree 工作副本目录 |

所有读写用 `core.util.atomic_write_json` / `read_json`。

### 1. orders（16 个方法里的前 5 个）

- `list_orders()`：按 `priority` 降序 + `created_at` 倒序。
- `create_order(data)`：补全 `id`(`o_`)、`stages`（缺省 `[{"name":"执行","status":"pending"}]`）、`current_stage=0`、`created_at`。
- `advance(oid)`：当前 stage 置 `done`，`current_stage+1`；若越界全完成返回 `{"done": True}`。
- `get_order`：不存在返回 None。
- `mise(tasks)`：noodle 的「上下文快照」——把任务/订单/用量汇总成一份可注入的文本快照：
  ```json
  {"generated_at":"...","tasks":{"running":2,"paused":1,"done":9},
   "orders":[{"id","title","stage"}],
   "cost":{"total_usd":0.012,"tokens":34567},
   "text":"## Mise 快照\n..."}
  ```

### 2. worktree（git 隔离，v1 已实测通过）

- `worktree_projects()`：扫描 `ctx.workspace/projects/` 下**是 git 仓库**的子目录，返回 `[{"name","path","branch"}]`；
  另外把 `ctx.workspace` 本身若为 git 仓库也列入（name=`workspace`）。
- `async prepare(task)`：**核心**
  1. 初始化成本账本（`start` 该 task，预算取 `task["budget_usd"]` 或 config）。
  2. 若 `task.get("worktree_project")` 且尚无 `worktree_path`：在该项目里
     `git worktree add <runtime>/worktrees/<task_id> -b harness/<task_id>`；
     记录到 `worktrees.json`；把 `path` 写回并返回 `{"worktree_path": path, "reused": false}`。
     已存在则复用（`reused: true`）。
  3. 失败（非 git、无权限）**不要抛**，返回 `{"worktree_path": None, "error": "..."}`，任务退回用 workspace 根。
- `async status_worktree(task_id)`：`git -C <path> status --short` + 变更文件数 + 分支名。
- `async merge_worktree(task_id, message="")`：在**主仓库**里 `git merge --no-ff harness/<id>`；
  冲突时返回 `{"ok": false, "conflict": [...]}` 不抛错。
- `async cleanup_worktree(task_id)`：`git worktree remove --force` + 删记录 + 删分支。
- `async finish(task)`：收尾（成本封账），不删 worktree（保留给用户合并/查看）。

> 所有 git 命令用 `asyncio.create_subprocess_exec`（`shell=False`），超时 60s；**禁止** `shell=True` 与字符串拼接命令。

### 3. cost（noodle 的成本保护）

- 定价表（USD / 1M tokens，可在模块内常量）：
  `deepseek-flash: in 0.14 / out 0.28`；`deepseek-v4-pro: in 1.0 / out 2.0`；其它模型按 `in 0.5 / out 1.5`；未知默认同上。
- `record_cost(task_id, usage)`：累加 `prompt_tokens/completion_tokens/total_tokens/usd/calls`；
  超过 `budget_usd>0` 时置 `exceeded=True`。原子写盘。返回 Cost dict。
- `budget_check(task_id)`：超预算时 **raise `BudgetExceeded`**（在模块内定义 `class BudgetExceeded(Exception)`，
  `loop` 会 `except Exception` 捕获并 emit error；不要依赖跨模块 import 该类）。
- `cost_summary()`：`{"total_usd","total_tokens","tasks","exceeded"}`。
- `cost_tasks()`：`list[Cost]` 按 usd 降序。

## 验收

- `prepare` 在一个 git 项目上能建出 worktree（若 `workspace/projects` 为空，用 `/tmp` 造一个 git 仓库自测）。
- `record_cost` 两次后 usd 累加正确；`budget_check` 在超限时抛异常。
- `mise` 返回含 `text` 字段。
- orders 创建/推进闭环正确。
- 只用 `import core` + 标准库。
