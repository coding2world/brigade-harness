# 模块任务书 F · sessions（会话 / 模式 / 审批 / Plan）

**你的唯一可写目录**：`harness/modules/sessions/`
**必读**：`harness/specs/01-黄金契约.md`（§1 Session/Task/Approval/PlanStep、§5 Protocol）
**实现 Protocol**：`SessionManager`（20 个方法）
**导出**：`__init__.py` 里 `def create(ctx) -> SessionStore`

---

## 职责

所有「会话态」的真相源：多会话并行、每会话的 mode/workspace/playbook、任务落盘、DSH 的 Plan 面板、敏感操作审批闸门。

### 数据落盘（`ctx.runtime_dir` 下）

| 文件 | 内容 |
|------|------|
| `.runtime/sessions.json` | `{"sessions":[Session...]}` |
| `.runtime/workspaces.json` | `{"workspaces":[{"id","name","path","added_at"}]}` |
| `.runtime/tasks/<task_id>.json` | 每个 Task 一个文件（`core.util.atomic_write_json`） |
| `.runtime/approvals/<task_id>.json` | 每个任务一份 approvals 列表 |

### 1. 会话

- `list()`：按 `updated_at` 倒序。
- `create(data)`：用 `core.models.new_session` 补全；`title` 缺省从 `data["title"]` 或「新会话」；
  若 `mode` 缺失用 config `execution.mode` 无关，默认 `standard`；写盘返回 dict。
- `update(sid, patch)`：只允许改 `title/workspace/mode/model/playbook/skills/budget_usd/always_allow`；刷新 `updated_at`。
- `delete(sid)`：删除会话记录**及其所有任务文件**（连带 approvals）；返回 bool。
- `get(sid)`。

### 2. 模式与工作区

- `modes()`：返回固定四种（见黄金契约 §5）：
  `standard / handyman / plan / chat`，每个含 `id,name,description,tools,approval`。
- `workspaces()`：含一个隐式默认项（`id="default"`, `path=str(ctx.workspace)`, `name="Brigade 工作区"`）+ 用户添加的。
- `add_workspace(path, name="")`：`Path(path).resolve()` 必须存在且是目录；去重；返回 dict。
- `remove_workspace(wid)`：不能删 `default`。

### 3. 任务

- `create_task(data)`：用 `core.models.new_task` 补全所有字段；`title` 缺省取 prompt 前 60 字；
  `session_id` 必填（若不存在则报错由 api 层处理）；写盘；把 tid 追加进 session.task_ids。
- `get_task / list_tasks(sid=None)`：`list_tasks` 读目录，按 `created_at` 倒序。
- `save_task(task)`：原子写；同步更新 session.updated_at。
- `delete_task(tid)`：删任务文件 + 从 session.task_ids 移除。

### 4. Plan（DSH 计划面板）

- `set_plan(tid, steps)`：`steps` 为 `[{index,title,status,output?}]`；写进任务并返回 `{"task_id","steps"}`。
- `plan(tid)`：返回任务里的 plan（无则 `[]`）。

### 5. 审批（关键：阻塞等待）

- `async request_approval(data)`：
  - 参数：`{task_id, session_id, tool, arguments, reason}`。
  - **先检查会话 `always_allow`**：命中则直接返回 `{"status":"always","auto":true}`，不生成待审批。
  - 否则生成 `ApprovalRequest`（`id="a_"`），写盘，`emit approval_required`，然后 `await event.wait()`（`asyncio.Event` 存在内存字典 `_waiters[aid]`）。
  - 用 `asyncio.wait_for` 超时 **300s**；超时视为 `denied`（`reason="timeout"`）。
  - 返回最终 approval dict（含 `status`）。
- `resolve_approval(aid, status, remember=False)`：`status ∈ approved|denied|always`；
  更新记录与 `resolved_at`；若 `remember` 或 `status=="always"` 把 tool 加入该 session 的 `always_allow`；
  `set()` 对应 Event；`emit approval_resolved`；返回 dict。
- `pending_approvals(tid=None)`：扫 approvals 文件，筛 `status=="pending"`。
- `get_approval(aid)`：扫（可维护内存索引）。

> 重启后内存 Event 丢失：`pending_approvals` 仍能从文件读出，`resolve_approval` 对无 waiter 的记录只更新文件（不报错）。

## 验收

- 创建会话 → 创建任务 → `set_plan` → `list_tasks` 闭环正确，文件真实落盘。
- `request_approval` 在另一个协程 `resolve_approval(..., "approved")` 后返回 approved；超时返回 denied。
- `always_allow` 命中时直接返回 `always`。
- `delete(sid)` 连带删除任务文件。
- 只用 `import core`。
