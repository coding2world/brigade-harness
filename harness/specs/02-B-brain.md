# 模块任务书 B · brain（记忆 / 原则 / 反思）

**你的唯一可写目录**：`harness/modules/brain/`
**必读**：`harness/specs/01-黄金契约.md`
**实现 Protocol**：`BrainProvider`（10 个方法）
**导出**：`__init__.py` 里 `def create(ctx) -> Brain`

---

## 职责

把 brainmaxxing 的 Obsidian 式记忆变成运行时内生机制：跨会话记忆注入、原则自动引用、任务后结构化反思、记忆体检。

### 数据根

`ctx.workspace / "brain"`（v1 已有 `principles/` 16 篇，另有 `reflections/`、`notes/` 可能为空，自己 mkdir）。

### 方法要求

1. `inject(workspace="", prompt="") -> str`
   拼给 LLM 的 system 注入块，包含：
   - `brain/principles/*.md` 的核心约定（每篇取前 600 字符，最多 8 篇）；
   - `brain/reflections/` 最近 5 篇的「教训」段（每篇取前 400 字符）；
   - 若 `workspace` 非空且存在 `brain/projects/<项目名>/*.md`，追加该项目笔记摘要（最多 5 篇）。
   总长 ≤ 8000 字符。为空时返回 `""`。**绝不能抛异常影响主流程**（全部 try/except）。

2. `principles(text) -> str`
   关键词 → 原则文件的自动匹配（迁移 v1 `principles.py` 的 24 条规则，见附录）。返回形如：
   ```
   ## 适用原则
   - **修根因**（principle-fix-root-causes）：...
   ```
   无匹配返回 `""`。

3. `async reflect(task, final) -> str`
   调 `ctx.llm.chat()` 生成**结构化**反思（不要自由散文），模板：
   ```
   ---
   kind: reflection
   task: <title>
   date: YYYY-MM-DD
   tags: [...]
   ---
   ## 结论
   ## 证据
   ## 教训
   ## 关联
   - [[principles/xxx]]
   ```
   写入 `brain/reflections/YYYY-MM-DD-<slug>.md`，返回相对路径。LLM 失败时退化为规则模板（不抛异常）。
   同时更新 `.runtime/brain/index.json`（wikilink 图）。

4. `notes(scope="all") -> list[dict]`
   遍历 `brain/**/*.md`，返回 `BrainNote` dict（见契约 §1）：`path`（相对 brain 根）、`title`（frontmatter.title 或首个 H1 或文件名）、
   `scope`（`global` 或 `project:<名>`）、`kind`（principle/reflection/lesson/note）、`updated_at`、`excerpt`（前 160 字）。
   `scope` 参数过滤：`all` / `global` / `project:<名>`。

5. `read(path) -> str | None` / `write(path, content) -> bool` / `delete(path) -> bool`
   **路径安全**：`core.util.within(brain_root / path, brain_root)`，拒绝 `..`、绝对路径穿越；`delete` 用 `unlink` 不用 `rm`。
   `write` 自动 mkdir + 原子写。

6. `checkup(scope="all") -> dict`
   给 DSH 记忆页用的体检结果：
   ```json
   {"scope":"all","health":86,"count":21,"last_check":"...",
    "issues":{"fix_first":[...],"needs_decision":[...],"can_tidy":[...]},
    "rules":[{"name":"frontmatter 完整","deduct":4,"detail":"..."}]}
   ```
   规则示例：缺 frontmatter / 正文过短(<40字) / 无 wikilink 的 reflection / 重复标题 / 超 30 天未确认。
   每项 issue：`{"path","reason","suggestion","severity"}`。健康分 = 100 - 扣分，下限 0。

7. `index() -> dict`
   `{"nodes":[{"path","title","kind"}], "edges":[{"from","to"}], "orphans":[...], "updated_at"}`，
   用 `core.util.wikilinks` 解析 `[[...]]`。

### 附录 · 24 条原则关键词规则

`bug|报错|异常|崩溃|不工作|失败` → 修根因；`性能|慢|卡|基准|延迟` → 量化；`重构|整理|清理` → 小步重构；
`测试|覆盖|用例` → 先写测试；`设计|架构|方案` → 先设计后写；`安全|注入|权限|密钥` → 安全边界；
`文档|说明|注释` → 留痕；`重复|抽象|复用` → 消除重复；`依赖|升级|版本` → 锁版本；
`review|审查|检查` → 交叉审查；`假设|猜测|推测` → 标注不确定性；`回滚|备份|风险` → 可回滚；
`并发|异步|竞态` → 并发安全；`数据|迁移|schema` → 迁移可逆；`配置|环境` → 环境隔离；
`日志|观测|监控` → 可观测；`成本|预算|token` → 控成本；`体验|交互|界面` → 用户视角；
`提交|commit|PR` → 小提交；`死代码|无用` → 删死代码；其余默认不注入。
（具体文件名以 `brain/principles/` 实际存在的为准，用文件名模糊匹配，找不到就跳过该条。）

## 验收

- `inject()` 在 v1 的 brain 目录下返回非空且 < 8000 字。
- `notes()` 能列出 ≥16 个 principle。
- `checkup()` 返回 health 为 0~100 的数字与三类 issues。
- `write/read/delete` 对 `../etc/passwd` 这类路径返回 False/None，不写盘。
- 只用 `import core`。
