# 模块任务书 G · marketplace（插件市场）

**你的唯一可写目录**：`harness/modules/marketplace/`
**必读**：`harness/specs/01-黄金契约.md`、`harness/specs/00-架构重设计.md`（第三节 Claude plugin 规范）
**实现 Protocol**：`MarketplaceProvider`（8 个方法）
**导出**：`__init__.py` 里 `def create(ctx) -> PluginMarket`

---

## 职责

Claude/DSH 插件市场的本地实现：市场源管理、目录浏览搜索、一键安装、启用停用、卸载。
安装后**必须触发 `await ctx.capabilities.reload()`**，让新能力立刻可用。

### 数据落盘

| 文件 | 内容 |
|------|------|
| `.runtime/marketplaces.json` | `{"sources":[{"id","source","kind":"local|git","plugins":n,"added_at"}]}` |
| `.runtime/plugins.json` | `{"enabled": {plugin_id: bool}}`（capabilities 模块读取此文件判断 enabled） |

### 1. 市场源

- `list_marketplaces()` → `[{"id","source","kind","plugins","added_at"}]`。
- `add_marketplace(source)`：
  - `source` 可以是本地目录或 git URL（`https://` / `git@` / `github.com/`）。
  - 本地：读 `<source>/.claude-plugin/marketplace.json`（或 `marketplace.json`）。
  - git：`git clone --depth 1 <url> <runtime>/marketplaces/<id>` 后读取上述清单（`asyncio.create_subprocess_exec`，超时 120s）。
  - 清单结构兼容两种：`{"plugins":[{"name","source","./path"|"url","description"}]}` 或 Claude 官方 `marketplace.json` 的 `plugins[]`。
  - 失败返回 `{"ok":false,"error":"..."}` 不抛。
- `remove_marketplace(mid)`：删记录（git 源连带删 clone 目录）。

### 2. 目录与安装

- `catalog(query="", marketplace="")`：汇总所有源里可安装的插件，返回
  `[{"id","name","description","version","author","marketplace","source","installed":bool}]`；`query` 过滤 name+description。
- `install(item)`：
  - `item` 可含 `{id, name, source, root, marketplace}`。
  - 定位插件源目录：`root`（本地绝对路径）优先；否则按 `source` 相对市场源解析；否则 git clone。
  - 目标：`ctx.workspace/plugins/<name>/`（`core.util.safe_name` 校验 name；已存在则先备份为 `<name>.bak.<ts>`）。
  - 复制用 `shutil.copytree`（忽略 `.git`），**必须校验源目录含 `plugin.json` 或 `.claude-plugin/plugin.json`**，
    否则返回 `{"ok":false,"error":"不是合法插件包"}`。
  - 写 `.runtime/plugins.json` 置 enabled=True。
  - `await ctx.capabilities.reload()`。
  - 返回 `{"ok":true,"plugin":<匹配到的 PluginInfo>}`。
- `installed()`：等价 `ctx.capabilities.plugins()`，但合并 enabled 状态。
- `toggle(plugin_id, enabled)`：写 plugins.json → `await ctx.capabilities.reload()`。
- `uninstall(plugin_id)`：移走 `workspace/plugins/<name>`（删除，不用 rm；用 `shutil.rmtree` 前 `within` 校验）；
  清 plugins.json 记录；reload。

### 3. 内置示例源（保证 UI 一打开就有内容）

`create()` 时若 `marketplaces.json` 为空，自动注册一个本地示例源：
`ctx.workspace/plugins/_example-market/`（由你创建），内含 `marketplace.json` 与 2 个演示插件：
- `code-reviewer`：一个 `agents/reviewer.md` + `skills/review/SKILL.md`
- `web-research`：一个 `skills/research/SKILL.md` + `.mcp.json`（示例，指向一个 echo stdio server，注释说明）

> 示例插件只是为了让「插件市场」有可见内容，**不要**注册成已安装。

## 验收

- `catalog()` 至少返回 2 条示例项，`installed=false`。
- `install` 示例项后，`ctx.capabilities.plugins()` 出现该插件，且其 skill 能被 `ctx.capabilities.list("skill")` 查到。
- `toggle(pid, False)` 后该插件组件 `enabled=false`。
- `uninstall` 能移除目录与记录。
- 只用 `import core` + 标准库。
