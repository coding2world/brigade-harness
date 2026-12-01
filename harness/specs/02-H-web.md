# 模块任务书 H · web（DSH 风格前端）

**你的唯一可写目录**：`harness/web/`
**必读**：`harness/specs/00-架构重设计.md`（第二节 DSH 范式 · 12 项界面元素）、`harness/specs/01-黄金契约.md`（§2 事件、§6 API、§7 前端契约）
**产出**：`index.html` / `style.css` / `app.js` 三文件（可再拆 `components.js`，但不得引入外部依赖）

---

## 总原则

- **这是「Agent 运行时控制台」，不是聊天网站**：核心是让用户**观察与干预**一个正在工具循环里干活的 agent。
- 纯原生 HTML/CSS/JS，**禁止 CDN、外部字体、图标库、构建工具**。图标用内联 SVG。
- **默认浅色**（浅底深字），提供深浅切换（`data-theme="light|dark"` + CSS 变量）。
- **禁止 `alert/confirm/prompt`**（预览面板会屏蔽），用页面内模态框和 toast。
- 所有网络失败要有可读错误，不允许白屏。

## 布局

```
┌───────────┬──────────────────────────────────────────────┬─────────────┐
│ 侧栏 260px│ 顶栏：工作区选择 ▾ | 模式选择器 | 模型 | 设置 ⚙  │ 右侧面板 300px│
│           ├──────────────────────────────────────────────┤ (可折叠)     │
│ + 新会话   │                                              │ 计划 / 目标   │
│ 会话列表   │            消息流（可滚动）                    │ 本轮工具     │
│  · 标题    │   user 气泡 / assistant 文本 / 工具卡片        │ 成本         │
│  · 状态点  │                                              │ 上下文统计    │
│           │                                              │             │
│ ─────────  ├──────────────────────────────────────────────┤             │
│ 对话       │ 输入框（多行，Enter 发送，Shift+Enter 换行）    │             │
│ 记忆       │ [剧本 ▾] [技能 chips]              发送 ⟶      │             │
│ 插件市场   │                                              │             │
│ 设置       │                                              │             │
└───────────┴──────────────────────────────────────────────┴─────────────┘
```

侧栏底部四个导航视图（单页切换，不刷新）：**对话 / 记忆 / 插件市场 / 设置**。

## 必须实现的 12 个 DSH 元素

1. **左侧会话栏**：新建、点击切换、双击重命名、悬停删除；运行中的会话标题左侧显示脉冲圆点。
2. **工作区选择**（顶栏）：`GET /api/workspaces` 下拉；**未选择时输入框 `disabled`**，中央显示「先选择一个工作区」引导卡片（带「使用默认工作区」按钮）。
3. **模式选择器**（输入框上方）：`GET /api/modes` 渲染为分段控件（segmented），当前会话切换后 `PATCH /api/sessions/{id}`。
4. **消息流**：user 右对齐气泡；assistant 左对齐正文（简易 Markdown：标题/粗体/代码块/列表/行内代码，自己写 50 行渲染器即可）。
5. **工具卡片**（重中之重）：
   - 折叠态一行：`[icon] 工具 <name>` + 一行参数摘要（如 `{"command":"ls -la"}` 截断 80 字）+ 右侧状态点 + 时长 `34ms`；
   - 展开态五个标签页：**概述 / 参数 / 结果 / Schema / 计时**；
   - 标题右侧显示 `第 N 轮 · 第 M 步`；
   - 结果用 `<pre>` 等宽字体，超 4000 字折叠「展开全部」；
   - 失败时卡片左边框红色 + 错误文案。
6. **轮次步骤标记**：在 assistant 消息上方或工具卡片组上方显示 `第 3 轮 · 第 2 步`（来自 `round_start`）。
7. **审批浮层**：收到 `approval_required` → 弹出居中模态：工具名、参数（JSON 高亮）、原因、
   三个按钮「拒绝 / 仅本次批准 / 本会话始终允许」→ `POST /api/approvals/{id}` `{status,remember}`；
   处理完收起并 toast。
8. **设置抽屉**（右侧滑出）：模型（base_url / model / api_key，key 输入框 placeholder 显示当前掩码，留空表示不改）、
   执行参数（mode、max_rounds、max_concurrency、budget_usd、approval 策略）、工作区管理；保存 `POST /api/config`。
9. **插件市场页**：市场源列表 + 「添加源」输入框；目录卡片（名称/描述/版本/作者/安装按钮）；
   已装插件列表带启用开关与卸载；操作后 toast。
10. **记忆页**：左侧范围（全部/全局/各项目）+ 健康分环形图（纯 CSS/SVG）+ 三类 issues 折叠列表 +
    笔记搜索与列表；点击笔记在右侧预览（`GET /api/brain/note?path=`）。
11. **计划面板**（右栏）：`plan` 事件刷新，步骤列表带状态图标（pending ○ / running ◐ / done ✓ / failed ✗），显示 `x/y` 进度条。
12. **多会话并行**：切换会话即切换 `session_id`，各自独立 SSE 与消息流；后台会话仍在跑时侧栏显示状态点。

## 交互与数据流

```
启动 → GET /api/bootstrap
      → 渲染会话列表 / 模式 / 工作区 / 配置 / 插件 / 统计
      → 若已有会话，选中第一个并 GET /api/tasks/{last} + 打开 SSE
发送 → POST /api/chat {session_id,prompt,mode,playbook,skills,workspace}
      → 拿到 task.id → 打开 EventSource(`/api/tasks/{id}/stream?after_seq=0`)
      → 事件分发：
         task_start       → 插入 assistant 占位、显示轮次
         round_start      → 记录 round/step，渲染分隔标记
         assistant_delta  → 追加到当前 assistant 文本（打字机效果）
         assistant_message→ 覆盖为完整 content
         tool_call        → 新建工具卡片（含 inputSchema，供 Schema 标签）
         tool_result      → 回填对应卡片结果/时长/错误态
         approval_required→ 弹审批模态
         plan             → 刷新右栏计划
         stage_done       → 步骤打勾
         worktree         → toast + 右栏显示路径
         subagent_start/done → 嵌套子卡片
         cost             → 右栏成本数字更新
         memory           → toast「已写入记忆」+ 记忆页可刷新
         paused           → 显示「等待确认」条 + 「继续」按钮（POST /api/tasks/{id}/resume）
         task_done / error / cancelled → 关闭 SSE，侧栏状态点复位
断线重连：记录最后 seq，EventSource 关闭后 1.5s 重建并带 after_seq。
```

- SSE 用 `EventSource`；**每条事件都要容错**（缺字段不能抛错）。
- 工具卡片按 `tool_call.id` 索引，`tool_result` 到来时按 id 回填；找不到就新建一张「孤立结果」卡片。
- 输入框 `Enter` 发送、`Shift+Enter` 换行；发送中允许再次发送（并行任务）但按钮显示 loading。

## 视觉规范（DSH 观感）

- 字体：`-apple-system, "SF Pro Text", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif`；代码 `ui-monospace, "SF Mono", Menlo, monospace`。
- 浅色：背景 `#fbfbfa`，面板 `#ffffff`，边框 `#e8e6e1`，主文字 `#1f2023`，次文字 `#6b6f76`，强调色 `#4f46e5`（靛蓝），成功 `#16a34a`，警告 `#d97706`，危险 `#dc2626`。
- 深色：背景 `#17181a`，面板 `#1f2124`，边框 `#2e3033`，主文字 `#ececec`，次文字 `#a0a4ab`。
- 圆角 10px，卡片阴影极轻（`0 1px 2px rgba(0,0,0,.04)`），分隔用 1px 边框而非重阴影。
- 间距 4/8/12/16/24 体系；消息流最大宽度 820px 居中。
- 动效克制：卡片展开 160ms ease，toast 200ms，脉冲点 1.6s。

## 验收

- 打开 `http://127.0.0.1:3080/` 无报错、无白屏；未选工作区时输入框禁用。
- 手工 `POST /api/chat` 后（或真实对话）能看到：轮次标记、工具卡片可展开五个标签、结果回填、审批浮层。
- 切换会话互不串扰；切换深浅主题生效；记忆页/市场页/设置页可打开且有内容。
- 页面无 `alert/confirm/prompt`，无外链资源（`grep -n "http" harness/web/*` 只能出现注释或 API 相对路径）。
