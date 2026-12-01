# 模块任务书 C · tools（内置工具 + MCP + 插件命令）

**你的唯一可写目录**：`harness/modules/tools/`
**必读**：`harness/specs/01-黄金契约.md`（§1 ToolDef/ToolResult、§5 Protocol）
**实现 Protocol**：`ToolExecutor`（7 个方法）
**导出**：`__init__.py` 里 `def create(ctx) -> ToolRegistry`

---

## 职责

统一工具面：内置文件/shell 工具、MCP 动态发现与调用、插件 `scripts/` 命令；负责**安全边界**与**计时/错误包装**。

### 1. 内置工具（`origin="builtin"`，名字前缀 `builtin__`）

| 工具 | 参数 | 说明 |
|------|------|------|
| `builtin__list_files` | `path?`, `depth?` | 列目录（默认当前 root） |
| `builtin__read_file` | `path`, `max_bytes?` | 读文本，默认上限 200KB |
| `builtin__write_file` | `path`, `content` | 原子写（敏感工具） |
| `builtin__search_files` | `pattern`, `path?`, `glob?` | 正则搜索，返回 `path:line: text`，上限 100 条 |
| `builtin__run_command` | `command`, `cwd?` | **白名单命令 + shell=False**（敏感工具） |
| `builtin__git_status` | `path?` | 便捷 git 只读 |

**`run_command` 安全要求（v1 教训，必须照做）**：
- 只允许白名单首命令：`ls cat head tail wc grep rg find git python python3 pytest node npm pnpm yarn go cargo make echo pwd tree sed awk sort uniq diff`。
- `shell=False`，用 `shlex.split`；拒绝含 `; | & > < $ \` ~` 的原始命令串。
- `cwd` 必须 `within(root)`；不允许绝对路径逃逸。
- 子进程 env 裁剪为 `PATH/HOME/LANG/TERM`；超时 60s 强杀；输出截断 8000 字符。

**根目录限制**：`execute(call, root=None)` 的 `root` 由 loop 传入（worktree 或 workspace）。
所有文件路径 resolve 后必须 `within(root)`，否则返回 `is_error=True` 的拒绝信息。

### 2. MCP 发现（`origin="mcp:<server>"`）

- 来源合并两处：`ctx.workspace/mcp/*.json` 与 `ctx.capabilities.list("mcp")`（插件 `.mcp.json` 拆出来的）。
  后者 `body` 是 server 配置 JSON 文本，`name` 是 server 名。
- 支持 `stdio`（`command`+`args`+`env`）与 `http`（`url`+`headers`）两种 transport。
- 用 `mcp` Python SDK（v1 已装）连接并 `list_tools`；**连接超时 8s、发现失败不要抛**，记录 `_error` 并继续。
- 工具名形如 `<server>__<tool>`（避免与 builtin 冲突）。
- `execute` 时按需建立 session 调用 `call_tool`，结果转字符串。

### 3. 插件命令（`origin="plugin:<name>"`，可选但推荐）

`ctx.capabilities.list("command")` 中 `origin != ""` 的 command：名字 `plugin__<plugin>__<cmd>`，
执行时把 command 的 `body` 作为**提示词**返回（不直接执行 shell），让 loop 把它当指令注入。
（这样安全且符合 Claude plugin「slash command」语义。）

### 4. 方法要求

- `definitions(mode="standard") -> list[dict]`：按 mode 过滤——`none` → `[]`；`readonly` → 只读工具（不含 write_file/run_command）；
  `*`/其它 → 全部。返回 `ToolDef` dict（含 `inputSchema`，JSON Schema）。
- `async discover() -> list[dict]`：返回 MCP 工具清单（同样 ToolDef dict），带缓存（60s）。
- `async execute(call, root=None) -> dict`：**必须返回完整 ToolResult**：
  `call_id/name/content/is_error/duration_ms/started_at/origin/arguments`。
  任何异常都转成 `is_error=True` + 错误文本，绝不向外抛。
- `sensitive(name) -> bool`：`builtin__write_file` / `builtin__run_command` / 任何 MCP 写类工具 → True。
- `servers() -> list[dict]`：`[{"file_name","name","config"}]`（合并散装 + 插件，插件项标 `source="plugin:<n>"` 且不可删）。
- `save_server(name, cfg) -> dict` / `delete_server(file_name) -> bool`：只操作 `workspace/mcp/*.json`，`safe_name` 校验。

## 验收

- `definitions("chat")` 为空；`definitions("plan")` 不含写工具；`definitions("standard")` 含 6 个 builtin。
- `execute({"name":"builtin__read_file","arguments":{"path":"../../../etc/passwd"}}, root=<workspace>)` 返回 `is_error=True`。
- `execute` 一个不存在的工具，返回 `is_error=True` 而非抛异常。
- `definitions()` 里每个 ToolDef 都有非空 `inputSchema`。
- 只用 `import core`（MCP SDK 可直接 import，属第三方）。
