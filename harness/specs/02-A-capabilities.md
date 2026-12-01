# 模块任务书 A · capabilities（能力注册表 + Claude/DSH plugin）

**你的唯一可写目录**：`harness/modules/capabilities/`
**必读**：`harness/specs/01-黄金契约.md`（尤其 §1 数据字典、§5 Protocol、§8 工具函数）
**实现 Protocol**：`CapabilityProvider`（`core/protocols.py`，全部 11 个方法，签名一字不差）
**导出**：`__init__.py` 里 `def create(ctx) -> CapabilityRegistry`

---

## 职责

把「散装资产」和「Claude plugin 包 / DSH plugin 包」统一解析成 `Capability` dict，供全局检索、路由、注入上下文。

### 1. 扫描散装资产（来源 `ctx.workspace`）

| kind | 路径 | 说明 |
|------|------|------|
| skill | `skills/<name>/SKILL.md` 或 `skills/<name>.md` | 95 个已存在 |
| playbook | `playbooks/*.md` | 22 个已存在 |
| agent | `agents/*.md` | 用户以后提供，目前空 |
| command | `commands/*.md` | 斜杠命令 |
| hook | `hooks/*.json` | 事件处理器 |
| mcp | `mcp/*.json` | MCP server 配置 |

- 用 `core.util.parse_frontmatter` 解析 YAML frontmatter：`name` / `description` / 其它全量进 `metadata`。
- **重要（v1 踩过的坑）**：部分 playbook 没有 frontmatter。此时 `name` 取文件名（去扩展名），`description` 取正文首个非空行（去掉 `#`/`*` 修饰）或文件名；**绝不能让 description 为空**，否则 LLM 路由失效。
- `body` 为去掉 frontmatter 后的正文；`path` 为绝对路径；`source="local"`；`origin=""`。

### 2. 扫描插件包（Claude plugin 规范，本模块的核心价值）

根目录：`ctx.workspace/plugins/<plugin_name>/`。识别以下清单（按优先级）：
- `.claude-plugin/plugin.json` → `kind="claude-plugin"`
- `plugin.json` / `.dsh/plugin.json` / `dsh-plugin.json` → `kind="dsh-plugin"`

清单字段：`name`（必需，缺省用目录名）、`version`、`description`、`author`、`skills` / `agents` / `commands` / `hooks` / `mcp` / `playbooks`（可为路径列表，缺省则按标准目录自动发现）。

按标准结构发现组件：
```
<plugin>/skills/<n>/SKILL.md   → kind=skill
<plugin>/agents/<n>.md         → kind=agent
<plugin>/commands/<n>.md       → kind=command
<plugin>/playbooks/<n>.md      → kind=playbook
<plugin>/hooks/hooks.json      → kind=hook
<plugin>/.mcp.json             → 每个 mcpServers 条目拆成一个 kind=mcp
<plugin>/scripts/*             → 记录进 PluginInfo.components["scripts"]
```
- 插件内 Capability 的 `id` = `plugin:<plugin_name>/<kind>:<name>`，`origin=plugin_name`，`source="claude-plugin"|"dsh-plugin"`。
- **`${CLAUDE_PLUGIN_ROOT}`**：读到 `.mcp.json` 或 hooks 里的该占位符，替换为插件根目录绝对路径后再存 `body`。
- `.mcp.json` 的每个 server 拆成 `Capability(kind="mcp", name=<server_name>, body=json.dumps(server_conf))`，
  `tools` 模块会通过 `ctx.capabilities.list("mcp")` 消费它——**这是跨模块协作的唯一通道，务必实现**。
- 插件被禁用（`enabled=false`，见 `.runtime/plugins.json`，由 marketplace 模块维护，你只读）时，其组件 `enabled=false`。
- 清单解析失败不要整体崩，`PluginInfo.error` 记录原因并继续扫描别的插件。

### 3. 各方法要求

- `list(kind=None, enabled_only=True, query="")`：按 kind 过滤、按 enabled 过滤、query 对 `name+description` 做不区分大小写子串匹配；稳定排序（kind → name）。
- `get(cid)` / `by_name(kind, name)`：精确匹配；`by_name` 优先返回 local 源。
- `render(ids)`：把若干 Capability 拼成给 LLM 的 system 上下文，格式：
  `## 技能 <name>\n<body>` / `## 剧本 <name>\n<body>` / `## Agent <name>\n<body>`，用 `\n\n` 连接；单个 body 超 6000 字符要截断，总量上限 24000。
- `steps(playbook)`：从剧本正文抽编号步骤（正则 `^\s*\d+[\.\)]\s*\*{0,2}(.+?)\*{0,2}\s*$`，去掉 `*`），
  上限取 `ctx.config()["execution"]["max_steps"]`；抽不到时返回 `[playbook 名]`（保证至少 1 步）。
- `route(prompt)`：**async**。用 `ctx.llm.chat()` 让 LLM 从 playbook 目录中选最合适的名字，只输出名字或 `none`；
  有异常/无结果时按关键词兜底（bug/修复/报错 → 含 fix 的剧本；调查/为什么 → 含 investigat 的剧本；否则 none）。
  **必须容错**：LLM 返回带反引号、大写、多余解释时清洗后匹配。
- `reload()`：**async**。重新扫描全部来源，重建内存索引，返回 `{"total": n, "by_kind": {...}, "plugins": n}`。
- `plugins()` → `list[PluginInfo dict]`；`stats()` → `{"total", "by_kind", "plugins", "sources"}`。
- `write(kind, name, description, body)`：写散装资产到对应目录（skill 写 `skills/<name>/SKILL.md`，其余写 `<dir>/<name>.md`），
  带 frontmatter；`core.util.safe_name` 校验；写完自动 reload；返回新 Capability dict。
- `delete(kind, name)`：只删散装（plugin 内组件禁止删）；校验路径 `within`；返回 bool。

### 4. 落盘与性能

- 内存索引即可（文件即真相），**不要**额外写索引文件；`create()` 时做一次全量扫描。
- 忽略 `.git`、`node_modules`、`__pycache__`、以 `.` 开头的隐藏目录（但 `.claude-plugin` 例外）。
- 扫描到 95+ 技能时不能慢（用一次 `rglob` 批量）。

## 验收

- `create(ctx)` 后 `stats()["by_kind"]["skill"] >= 95`、`playbook >= 22`，且所有 playbook 的 `description` 非空。
- 手工在 `workspace/plugins/` 造一个含 `.claude-plugin/plugin.json` + `skills/demo/SKILL.md` + `.mcp.json` 的包，
  `await reload()` 后能查到 `skill`、`mcp` 两类新 Capability，`plugins()` 有对应记录。
- `steps(<某个剧本>)` 返回 ≥1 个步骤；`route("帮我修个 bug")` 不抛异常。
- 只用 `import core`，不 import 任何 `modules.*`。
