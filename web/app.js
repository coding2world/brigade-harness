// Brigade 前端交互 · 完全体
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const state = {
  currentTaskId: null,
  currentNote: null,
  source: null,
  lastSeq: 0,
  noteDirty: false,
  selectedSkills: [],
  sessions: JSON.parse(localStorage.getItem("brigade_sessions") || "[]"),
};

// ---------- 工具 ----------
async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`${res.status} ${text.slice(0, 200)}`);
  }
  return res.json();
}
function post(path, body) {
  return api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}
function del(path) {
  return api(path, { method: "DELETE" });
}
function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text == null ? "" : String(text);
  return div.innerHTML;
}
function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString("zh-CN", { hour12: false });
}
function toast(message, kind = "info") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

// 极简 Markdown 渲染（标题/粗体/行内代码/代码块/列表/表格/链接）
function renderMarkdown(text) {
  if (!text) return "";
  let s = escapeHtml(text);
  // 代码块
  s = s.replace(/```(\w*)\n([\s\S]*?)```/g, (_, lang, code) =>
    `<pre><code class="lang-${lang}">${code.trim()}</code></pre>`);
  // 行内代码
  s = s.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  // 标题
  s = s.replace(/^### (.+)$/gm, "<h3>$1</h3>")
       .replace(/^## (.+)$/gm, "<h2>$1</h2>")
       .replace(/^# (.+)$/gm, "<h1>$1</h1>");
  // 粗体
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  // 表格（简单支持）
  s = s.replace(/^\|(.+)\|$/gm, (line) => {
    if (/^\|[\s\-:|]+\|$/.test(line)) return "";
    const cells = line.slice(1, -1).split("|").map((c) => `<td>${c.trim()}</td>`).join("");
    return `<tr>${cells}</tr>`;
  });
  s = s.replace(/(<tr>[\s\S]*?<\/tr>)(?=<tr>|$)/g, (m) => m); // 保持
  // 列表
  s = s.replace(/^\s*[-*] (.+)$/gm, "<li>$1</li>");
  // 分段
  s = s.split("\n").map((line) => {
    if (/^<(h[123]|pre|li|tr|div)/.test(line.trim())) return line;
    if (line.trim() === "") return "<br>";
    return `<p>${line}</p>`;
  }).join("");
  // 把连续 li 包成 ul
  s = s.replace(/(<li>[\s\S]*?<\/li>)+/g, (m) => `<ul>${m}</ul>`);
  // 把连续 tr 包成 table
  s = s.replace(/(<tr>[\s\S]*?<\/tr>)+/g, (m) => `<table>${m}</table>`);
  return s;
}

// ---------- 导航 ----------
$$(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$(".nav-item").forEach((b) => b.classList.remove("active"));
    $$(".view").forEach((v) => v.classList.remove("active"));
    btn.classList.add("active");
    $("#view-" + btn.dataset.view).classList.add("active");
    const view = btn.dataset.view;
    if (view === "tasks") loadTasks();
    if (view === "memory") loadNotes();
    if (view === "settings") loadSettings();
    if (view === "chat") renderSessionNav();
  });
});

// ---------- 启动 ----------
async function bootstrap() {
  try {
    const [health, cfg] = await Promise.all([api("/api/health"), api("/api/config")]);
    $("#statusDot").className = "dot " + (health.ok ? "ok" : "err");
    $("#statusText").textContent = health.ok ? "服务已连接" : "服务异常";
    $("#modelLine").textContent = `模型：${cfg.llm.model} · ${cfg.llm.api_key_set ? "Key 已配置" : "未配置 Key"}`;
    await Promise.all([loadPlaybooks(), loadSkills(), loadTasks(), renderSessionNav()]);
  } catch (e) {
    $("#statusDot").className = "dot err";
    $("#statusText").textContent = "连接失败";
    toast("后端连接失败：" + e.message, "error");
  }
}

async function loadPlaybooks() {
  try {
    const items = await api("/api/assets/playbook");
    fillSelect($("#playbookSelect"), items, "自动匹配剧本", (i) => `${i.name} — ${i.description.slice(0, 28)}`);
  } catch (e) { toast("加载剧本失败：" + e.message, "error"); }
}
let allSkills = [];
async function loadSkills() {
  try {
    allSkills = await api("/api/assets/skill");
    const dl = $("#skillOptions");
    dl.innerHTML = allSkills.map((s) => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.description.slice(0, 60))}</option>`).join("");
    await loadWorktreeProjects();
  } catch (e) { toast("加载技能失败：" + e.message, "error"); }
}
async function loadWorktreeProjects() {
  try {
    const projects = await api("/api/worktree/projects");
    fillSelect($("#worktreeSelect"), projects, "不隔离（直接工作）", (p) => `隔离: ${p.name}`);
  } catch (e) { /* worktree 不可用时静默降级 */ }
}
function renderSelectedSkills() {
  const box = $("#selectedSkills");
  box.innerHTML = "";
  state.selectedSkills.forEach((name) => {
    const chip = document.createElement("span");
    chip.className = "skill-chip";
    chip.innerHTML = `${escapeHtml(name)}<button type="button">×</button>`;
    chip.querySelector("button").onclick = () => {
      state.selectedSkills = state.selectedSkills.filter((s) => s !== name);
      renderSelectedSkills();
    };
    box.appendChild(chip);
  });
}
$("#skillSearch").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const value = e.target.value.trim();
  if (!value) return;
  const matched = allSkills.find((s) => s.name.toLowerCase() === value.toLowerCase());
  const name = matched ? matched.name : value;
  if (!state.selectedSkills.includes(name)) state.selectedSkills.push(name);
  e.target.value = "";
  renderSelectedSkills();
});
function fillSelect(sel, items, placeholder, labelFn) {
  const keep = sel.value;
  sel.innerHTML = "";
  const ph = document.createElement("option");
  ph.value = ""; ph.textContent = placeholder; sel.appendChild(ph);
  items.forEach((item) => {
    const opt = document.createElement("option");
    opt.value = item.name; opt.textContent = labelFn(item); sel.appendChild(opt);
  });
  if (keep && items.some((i) => i.name === keep)) sel.value = keep;
}

// ---------- 会话 ----------
function renderSessionNav() {
  const container = $("#sessionNav");
  if (!container) return;
  container.innerHTML = "";
  state.sessions.slice(0, 8).forEach((s) => {
    const item = document.createElement("button");
    item.className = "session-item" + (s.id === state.currentTaskId ? " active" : "");
    item.textContent = s.title.slice(0, 24);
    item.title = s.title;
    item.addEventListener("click", () => openSession(s.id));
    container.appendChild(item);
  });
}
function saveSession(task) {
  if (!task) return;
  const idx = state.sessions.findIndex((s) => s.id === task.id);
  const entry = { id: task.id, title: task.title, created: task.created_at || new Date().toISOString() };
  if (idx >= 0) state.sessions[idx] = entry; else state.sessions.unshift(entry);
  state.sessions = state.sessions.slice(0, 30);
  localStorage.setItem("brigade_sessions", JSON.stringify(state.sessions));
}
async function openSession(taskId) {
  if (state.source) { state.source.close(); state.source = null; }
  state.currentTaskId = taskId;
  state.lastSeq = 0;
  $("#messages").innerHTML = "";
  $("#timeline").innerHTML = "";
  try {
    const task = await api(`/api/tasks/${taskId}`);
    appendMessage("user", task.prompt);
    const div = appendMessage("assistant", "");
    if (task.final) div.querySelector(".msg-body").innerHTML = renderMarkdown(task.final);
    else if (task.status === "failed") div.querySelector(".msg-body").textContent = "失败：" + (task.error || "");
    else div.querySelector(".msg-body").textContent = `状态：${task.status}`;
    (task.results || []).forEach((r) => addTimeline(`步骤 ${r.step}`, r.title, "done"));
    renderSessionNav();
    if (["queued", "running", "paused"].includes(task.status)) streamTask(taskId, false);
  } catch (e) { toast("打开会话失败：" + e.message, "error"); }
}

// ---------- 对话 ----------
function bindSuggestions() {
  $$(".suggestion").forEach((btn) => {
    btn.onclick = () => { $("#promptInput").value = btn.dataset.prompt; $("#promptInput").focus(); };
  });
}
bindSuggestions();

$("#promptInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
});
$("#sendBtn").addEventListener("click", sendMessage);
$("#newChatBtn").addEventListener("click", () => {
  if (state.source) { state.source.close(); state.source = null; }
  state.currentTaskId = null; state.lastSeq = 0;
  $("#messages").innerHTML = `
    <div class="empty-state">
      <div class="empty-icon">◈</div>
      <h2>开始一个任务</h2>
      <p>输入你想做的事。系统会匹配剧本、展开步骤、逐步执行。</p>
      <div class="suggestions">
        <button class="suggestion" data-prompt="帮我调查一下这个仓库是怎么组织 skill 的">调查代码结构</button>
        <button class="suggestion" data-prompt="这里有个 bug，帮我复现并定位根因">修一个 bug</button>
      </div>
    </div>`;
  bindSuggestions();
  $("#timeline").innerHTML = '<div class="muted small">任务开始后，这里显示每一步的状态。</div>';
  renderSessionNav();
});

async function sendMessage() {
  const prompt = $("#promptInput").value.trim();
  if (!prompt) return;
  $("#promptInput").value = "";
  $("#sendBtn").disabled = true;
  if (state.source) { state.source.close(); state.source = null; }
  appendMessage("user", prompt);
  $("#timeline").innerHTML = "";
  try {
    const task = await post("/api/chat", {
      prompt,
      playbook: $("#playbookSelect").value || null,
      skills: [...state.selectedSkills],
      worktree_project: $("#worktreeSelect").value || null,
    });
    state.currentTaskId = task.id;
    state.lastSeq = 0;
    saveSession(task);
    renderSessionNav();
    addTimeline("任务已创建", `剧本：${task.playbook || "自动匹配"}`, "active");
    addAssistantMessage(task.id);
    streamTask(task.id, true);
  } catch (e) {
    appendMessage("assistant", `创建任务失败：${e.message}`);
    $("#sendBtn").disabled = false;
    toast("创建任务失败", "error");
  }
}

function appendMessage(role, text) {
  const empty = $("#messages .empty-state");
  if (empty) empty.remove();
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  div.innerHTML = `<div class="msg-head"><span class="msg-role">${role === "user" ? "你" : "Brigade"}</span></div><div class="msg-body"></div>`;
  div.querySelector(".msg-body").innerHTML = role === "assistant" && text ? renderMarkdown(text) : escapeHtml(text);
  $("#messages").appendChild(div);
  $("#messages").scrollTop = $("#messages").scrollHeight;
  return div;
}
function addAssistantMessage(taskId) {
  const div = document.createElement("div");
  div.className = "msg assistant";
  div.id = `msg-${taskId}`;
  div.innerHTML = `<div class="msg-head"><span class="msg-role">Brigade</span><span class="badge" id="badge-${taskId}">执行中</span></div><div class="msg-body" id="body-${taskId}">正在执行…</div>`;
  $("#messages").appendChild(div);
  $("#messages").scrollTop = $("#messages").scrollHeight;
}

function streamTask(taskId, fresh) {
  if (state.source) state.source.close();
  const after = fresh ? 0 : state.lastSeq;
  const source = new EventSource(`/api/tasks/${taskId}/stream?after_seq=${after}`);
  state.source = source;
  const body = $(`#body-${taskId}`);
  const badge = $(`#badge-${taskId}`);
  let currentStage = null;
  let buffer = "";

  source.onmessage = (event) => {
    let msg;
    try { msg = JSON.parse(event.data); } catch { return; }
    if (msg.seq) state.lastSeq = Math.max(state.lastSeq, msg.seq);
    const d = msg.data || {};
    switch (msg.event) {
      case "task_start": addTimeline("开始执行", d.title, "active"); break;
      case "worktree": addTimeline("工作区隔离", d.path.split("/").pop(), "done"); break;
      case "tools": addTimeline("工具发现", `${d.count} 个可用工具`, "done"); break;
      case "stage_start": currentStage = addTimeline(d.name, "执行中…", "active"); break;
      case "delta":
        // token 级 chunk 用纯文本增量追加；stage 级整段用 markdown 替换
        if (d.chunk) {
          buffer += d.chunk;
          if (body) { body.textContent = buffer; $("#messages").scrollTop = $("#messages").scrollHeight; }
        } else {
          buffer = d.text || "";
          if (body) { body.innerHTML = renderMarkdown(buffer); $("#messages").scrollTop = $("#messages").scrollHeight; }
        }
        break;
      case "tool_call": addTimeline("调用工具", d.name, "done"); break;
      case "stage_done":
        if (currentStage) {
          currentStage.className = "timeline-item done";
          currentStage.querySelector(".t-meta").textContent = "完成";
        }
        if (body && d.output) body.innerHTML = renderMarkdown(d.output);
        break;
      case "paused":
        if (badge) badge.textContent = "已暂停";
        addTimeline("已暂停", `第 ${d.step} 步完成`, "err");
        addResumeButton(taskId);
        source.close(); state.source = null;
        $("#sendBtn").disabled = false;
        break;
      case "subagent_start": addTimeline("派生子代理", `${d.agent}: ${d.task}`, "active"); break;
      case "subagent_done": addTimeline("子代理完成", d.agent, "done"); break;
      case "cost": addTimeline("成本统计", `${d.usage.total_tokens} tokens · $${d.cost_usd.toFixed(4)}`, "done"); break;
      case "memory": addTimeline("记忆写回", d.path, "done"); break;
      case "task_done":
        if (badge) badge.textContent = "完成";
        addTimeline("任务完成", `共 ${d.steps} 步`, "done");
        source.close(); state.source = null;
        $("#sendBtn").disabled = false;
        loadTasks();
        break;
      case "error":
        if (badge) badge.textContent = "失败";
        if (body) body.textContent += `\n\n错误：${d.message}`;
        addTimeline("错误", d.message, "err");
        source.close(); state.source = null;
        $("#sendBtn").disabled = false;
        toast("任务失败：" + d.message, "error");
        break;
      // heartbeat 忽略
    }
  };
  source.onerror = () => {
    source.close();
    if (state.source === source) state.source = null;
    $("#sendBtn").disabled = false;
  };
}

function addResumeButton(taskId) {
  const existing = $(`#resume-inline-${taskId}`);
  if (existing) return;
  const div = document.createElement("div");
  div.id = `resume-inline-${taskId}`;
  div.className = "resume-inline";
  div.innerHTML = `<button class="btn primary small">▶ 继续执行下一步</button>`;
  div.querySelector("button").addEventListener("click", async () => {
    try {
      await post(`/api/tasks/${taskId}/resume`, {});
      div.remove();
      const badge = $(`#badge-${taskId}`);
      if (badge) badge.textContent = "执行中";
      streamTask(taskId, false);
    } catch (e) { toast("继续失败：" + e.message, "error"); }
  });
  $("#messages").appendChild(div);
}

function addTimeline(title, meta, cls) {
  const div = document.createElement("div");
  div.className = `timeline-item ${cls || ""}`;
  div.innerHTML = `<div class="t-title"></div><div class="t-meta"></div>`;
  div.querySelector(".t-title").textContent = title;
  div.querySelector(".t-meta").textContent = meta || "";
  $("#timeline").appendChild(div);
  $("#timeline").scrollTop = $("#timeline").scrollHeight;
  return div;
}

// ---------- 任务看板 ----------
async function loadTasks() {
  try {
    const tasks = await api("/api/tasks");
    const board = $("#taskBoard");
    if (!tasks.length) {
      board.innerHTML = '<div class="muted">还没有任务。去对话页发起一个。</div>';
      return;
    }
    board.innerHTML = "";
    tasks.forEach((task) => {
      const card = document.createElement("div");
      card.className = "task-card";
      const done = (task.results || []).length;
      const stepCount = task.current_step || done || 1;
      const pct = task.status === "completed" ? 100 : Math.round((done / stepCount) * 100);
      card.innerHTML = `
        <div class="task-card-head">
          <span class="task-title"></span>
          <span class="badge ${task.status}">${task.status}</span>
        </div>
        <div class="task-meta"></div>
        <div class="progress"><div class="progress-bar" style="width:${pct}%"></div></div>
        <div class="btn-row">
          <button class="btn ghost small view-task">查看详情</button>
          <button class="btn ghost small open-task">在对话中打开</button>
          <button class="btn ghost small del-task">删除</button>
          ${task.status === "paused" ? '<button class="btn primary small resume-task">继续</button>' : ""}
          ${["running", "queued"].includes(task.status) ? '<button class="btn ghost small cancel-task">取消</button>' : ""}
        </div>`;
      card.querySelector(".task-title").textContent = task.title;
      card.querySelector(".task-meta").textContent =
        `剧本：${task.playbook || "—"} · 步骤 ${done}/${stepCount} · ${fmtTime(task.created_at)}`;
      card.querySelector(".view-task").onclick = () => showTaskDetail(task.id);
      card.querySelector(".open-task").onclick = () => {
        $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === "chat"));
        $$(".view").forEach((v) => v.classList.remove("active"));
        $("#view-chat").classList.add("active");
        openSession(task.id);
      };
      card.querySelector(".del-task").onclick = async () => {
        if (!confirm("确定删除这个任务？")) return;
        try { await del(`/api/tasks/${task.id}`); loadTasks(); toast("已删除"); }
        catch (e) { toast("删除失败：" + e.message, "error"); }
      };
      const resume = card.querySelector(".resume-task");
      if (resume) resume.onclick = async () => {
        try { await post(`/api/tasks/${task.id}/resume`, {}); loadTasks(); toast("已继续"); }
        catch (e) { toast("继续失败：" + e.message, "error"); }
      };
      const cancel = card.querySelector(".cancel-task");
      if (cancel) cancel.onclick = async () => {
        try { await post(`/api/tasks/${task.id}/cancel`, {}); loadTasks(); toast("已取消"); }
        catch (e) { toast("取消失败：" + e.message, "error"); }
      };
      board.appendChild(card);
    });
  } catch (e) { toast("加载任务失败：" + e.message, "error"); }
}

async function showTaskDetail(taskId) {
  try {
    const task = await api(`/api/tasks/${taskId}`);
    $("#modalTitle").textContent = task.title;
    $("#modalMeta").textContent = `剧本：${task.playbook || "—"} · 状态：${task.status} · ${fmtTime(task.created_at)}`;
    const body = $("#modalBody");
    body.innerHTML = "";
    if (task.error) {
      const sec = document.createElement("div");
      sec.className = "detail-section";
      sec.innerHTML = '<h3>错误</h3><div class="detail-output"></div>';
      sec.querySelector(".detail-output").textContent = task.error;
      body.appendChild(sec);
    }
    const results = task.results || [];
    if (!results.length) {
      const empty = document.createElement("div");
      empty.className = "detail-empty";
      empty.textContent = "这个任务还没有执行的步骤。";
      body.appendChild(empty);
    }
    results.forEach((r) => {
      const sec = document.createElement("div");
      sec.className = "detail-section";
      sec.innerHTML = `<h3>步骤 ${r.step}：${escapeHtml(r.title)}</h3><div class="detail-output markdown"></div>`;
      sec.querySelector(".detail-output").innerHTML = renderMarkdown(r.output || "(无输出)");
      body.appendChild(sec);
    });
    if (task.final && results.length > 1) {
      const sec = document.createElement("div");
      sec.className = "detail-section";
      sec.innerHTML = '<h3>最终结论</h3><div class="detail-output markdown"></div>';
      sec.querySelector(".detail-output").innerHTML = renderMarkdown(task.final);
      body.appendChild(sec);
    }
    $("#taskModal").style.display = "flex";
  } catch (e) {
    $("#modalTitle").textContent = "加载失败";
    $("#modalMeta").textContent = "";
    $("#modalBody").textContent = e.message;
    $("#taskModal").style.display = "flex";
  }
}
function closeTaskModal() { $("#taskModal").style.display = "none"; }
$("#modalClose").onclick = closeTaskModal;
$("#taskModal").onclick = (e) => { if (e.target.id === "taskModal") closeTaskModal(); };
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeTaskModal(); });
$("#refreshTasksBtn").onclick = loadTasks;

// ---------- 记忆浏览 ----------
let allNotes = [];
async function loadNotes() {
  try {
    allNotes = await api("/api/brain/notes");
    renderNoteList("");
  } catch (e) { toast("加载笔记失败：" + e.message, "error"); }
}
function renderNoteList(filter) {
  const list = $("#noteList");
  list.innerHTML = "";
  const filtered = allNotes.filter((n) => !filter || n.path.toLowerCase().includes(filter.toLowerCase()));
  if (!filtered.length) { list.innerHTML = '<div class="muted small">没有匹配的笔记。</div>'; return; }
  filtered.forEach((note) => {
    const item = document.createElement("div");
    item.className = "note-item" + (state.currentNote === note.path ? " active" : "");
    item.innerHTML = `<div class="n-title"></div><div class="n-meta"></div>`;
    item.querySelector(".n-title").textContent = note.title;
    item.querySelector(".n-meta").textContent = note.path;
    item.onclick = () => openNote(note.path);
    list.appendChild(item);
  });
}
async function openNote(path) {
  if (state.noteDirty && !confirm("当前笔记未保存，确定切换？")) return;
  try {
    const data = await api(`/api/brain/note?path=${encodeURIComponent(path)}`);
    state.currentNote = path;
    state.noteDirty = false;
    $("#notePath").textContent = path;
    $("#noteContent").value = data.content;
    const note = allNotes.find((n) => n.path === path);
    renderBacklinks(note);
    renderNoteList($("#noteSearch").value);
  } catch (e) { toast("打开笔记失败：" + e.message, "error"); }
}
function renderBacklinks(note) {
  const box = $("#backlinks");
  if (!box) return;
  if (!note || !note.links || !note.links.length) { box.innerHTML = '<div class="muted small">无出链</div>'; return; }
  box.innerHTML = "";
  note.links.forEach((link) => {
    const target = typeof link === "string" ? link : link.target;
    const btn = document.createElement("button");
    btn.className = "backlink-item";
    btn.textContent = "→ " + target;
    btn.onclick = async () => {
      const match = allNotes.find((n) => n.path === target + ".md" || n.path.replace(/\.md$/, "") === target);
      if (match) openNote(match.path);
      else toast("目标笔记不存在：" + target, "error");
    };
    box.appendChild(btn);
  });
}
$("#noteSearch").addEventListener("input", (e) => renderNoteList(e.target.value));
$("#noteContent").addEventListener("input", () => { state.noteDirty = true; });
$("#saveNoteBtn").onclick = async () => {
  if (!state.currentNote) return;
  try {
    await post("/api/brain/note", { path: state.currentNote, content: $("#noteContent").value });
    state.noteDirty = false;
    toast("已保存");
    loadNotes();
  } catch (e) { toast("保存失败：" + e.message, "error"); }
};
$("#refreshNotesBtn").onclick = loadNotes;
$("#newNoteBtn").onclick = async () => {
  const name = prompt("新笔记文件名（如 ideas/新想法）：");
  if (!name) return;
  const path = name.endsWith(".md") ? name : name + ".md";
  try { await post("/api/brain/note", { path, content: `# ${path.split("/").pop().replace(/\.md$/, "")}\n\n` }); loadNotes(); openNote(path); }
  catch (e) { toast("创建失败：" + e.message, "error"); }
};
$("#delNoteBtn").onclick = async () => {
  if (!state.currentNote) return;
  if (!confirm(`确定删除 ${state.currentNote}？`)) return;
  try { await del(`/api/brain/note?path=${encodeURIComponent(state.currentNote)}`); state.currentNote = null; $("#noteContent").value = ""; $("#notePath").textContent = "选择一篇笔记"; loadNotes(); toast("已删除"); }
  catch (e) { toast("删除失败：" + e.message, "error"); }
};

// ---------- 配置管理 ----------
async function loadSettings() {
  try {
    const cfg = await api("/api/config");
    $("#cfgBaseUrl").value = cfg.llm.base_url || "";
    $("#cfgApiKey").value = "";
    $("#cfgApiKey").placeholder = cfg.llm.api_key_set ? `已配置 ${cfg.llm.api_key}` : "未配置";
    $("#cfgModel").value = cfg.llm.model || "";
    $("#cfgTemp").value = cfg.llm.temperature ?? 0.3;
    $("#cfgMode").value = cfg.execution.mode;
    $("#cfgMaxSteps").value = cfg.execution.max_steps;
    $("#cfgConcurrency").value = cfg.execution.max_concurrency ?? 3;
    $("#cfgBudget").value = cfg.execution.budget_usd ?? 0;
    await Promise.all([loadMcpServers(), loadAssets(), loadCost(), loadOrders(), loadEvents()]);
  } catch (e) { toast("加载配置失败：" + e.message, "error"); }
}
$("#saveCfgBtn").onclick = async () => {
  const patch = { llm: {
    base_url: $("#cfgBaseUrl").value.trim(),
    model: $("#cfgModel").value.trim(),
    temperature: parseFloat($("#cfgTemp").value) || 0.3,
  }};
  const key = $("#cfgApiKey").value.trim();
  if (key) patch.llm.api_key = key;
  try { await post("/api/config", { patch }); $("#llmResult").textContent = "已保存。"; bootstrap(); }
  catch (e) { toast("保存失败：" + e.message, "error"); }
};
$("#clearKeyBtn").onclick = async () => {
  if (!confirm("确定清空 API Key？")) return;
  try { await post("/api/config", { patch: { llm: { api_key: "" } } }); $("#llmResult").textContent = "已清空"; bootstrap(); }
  catch (e) { toast("清空失败：" + e.message, "error"); }
};
$("#testLlmBtn").onclick = async () => {
  $("#llmResult").textContent = "测试中…";
  try {
    const result = await api("/api/llm/health");
    $("#llmResult").textContent = result.reachable ? `连接成功 · 模型 ${result.model}` : `连接失败：${result.error || "未知"}`;
  } catch (e) { $("#llmResult").textContent = "测试失败：" + e.message; }
};
$("#saveExecBtn").onclick = async () => {
  try {
    await post("/api/config", { patch: { execution: {
      mode: $("#cfgMode").value,
      max_steps: parseInt($("#cfgMaxSteps").value) || 25,
      max_concurrency: parseInt($("#cfgConcurrency").value) || 3,
      budget_usd: parseFloat($("#cfgBudget").value) || 0,
    } } });
    $("#execResult").textContent = "已保存";
  } catch (e) { toast("保存失败：" + e.message, "error"); }
};

async function loadMcpServers() {
  try {
    const servers = await api("/api/mcp/servers");
    const list = $("#mcpList");
    list.innerHTML = "";
    if (!servers.length) { list.innerHTML = '<div class="muted small">还没有 MCP 服务器。</div>'; return; }
    servers.forEach((s) => {
      const item = document.createElement("div");
      item.className = "list-item";
      item.innerHTML = `<span></span><span class="meta"></span><button class="btn ghost small">删除</button>`;
      item.querySelector("span").textContent = s.name;
      item.querySelector(".meta").textContent = `${s.transport} · ${s.command || s.url || ""} · ${s._file}`;
      item.querySelector("button").onclick = async () => {
        if (!confirm(`删除 MCP 服务器 ${s.name}？`)) return;
        try { await del(`/api/mcp/servers/${s._file}`); loadMcpServers(); toast("已删除"); }
        catch (e) { toast("删除失败：" + e.message, "error"); }
      };
      list.appendChild(item);
    });
  } catch (e) { toast("加载 MCP 失败：" + e.message, "error"); }
}
$("#addMcpBtn").onclick = async () => {
  const name = $("#mcpName").value.trim();
  const transport = $("#mcpTransport").value;
  const target = $("#mcpCommand").value.trim();
  if (!name || !target) { toast("请填名称和命令/URL", "error"); return; }
  const cfg = transport === "stdio"
    ? { name, transport, command: target, args: $("#mcpArgs").value.trim().split(/\s+/).filter(Boolean) }
    : { name, transport, url: target, headers: {} };
  try { await post("/api/mcp/servers", { name, config: cfg }); $("#mcpName").value = ""; $("#mcpCommand").value = ""; $("#mcpArgs").value = ""; loadMcpServers(); toast("已添加"); }
  catch (e) { toast("添加失败：" + e.message, "error"); }
};
$("#discoverBtn").onclick = async () => {
  $("#mcpResult").textContent = "正在连接所有 MCP 服务器…";
  try {
    const tools = await api("/api/mcp/tools");
    $("#mcpResult").textContent = tools.length ? tools.map((t) => `• ${t.name} — ${t.description.slice(0, 60)}`).join("\n") : "没有发现工具";
  } catch (e) { $("#mcpResult").textContent = "发现失败：" + e.message; }
};

async function loadAssets() {
  try {
    const [playbooks, skills] = await Promise.all([api("/api/assets/playbook"), api("/api/assets/skill")]);
    const list = $("#assetList");
    list.innerHTML = "";
    [...playbooks, ...skills].forEach((a) => {
      const item = document.createElement("div");
      item.className = "list-item";
      item.innerHTML = `<span></span><span class="meta"></span><button class="btn ghost small">删除</button>`;
      item.querySelector("span").textContent = `${a.kind === "playbook" ? "剧本" : "技能"} · ${a.name}`;
      item.querySelector(".meta").textContent = a.description.slice(0, 44);
      item.querySelector("button").onclick = async () => {
        if (!confirm(`删除 ${a.name}？`)) return;
        try { await del(`/api/assets/${a.kind}/${encodeURIComponent(a.name)}`); loadAssets(); loadPlaybooks(); loadSkills(); toast("已删除"); }
        catch (e) { toast("删除失败：" + e.message, "error"); }
      };
      list.appendChild(item);
    });
  } catch (e) { toast("加载资产失败：" + e.message, "error"); }
}
$("#addAssetBtn").onclick = async () => {
  const kind = $("#assetKind").value;
  const name = $("#assetName").value.trim();
  if (!name) { toast("请填名称", "error"); return; }
  try {
    await post(`/api/assets/${kind}`, { name, description: $("#assetDesc").value.trim(), body: $("#assetBody").value });
    $("#assetName").value = ""; $("#assetDesc").value = ""; $("#assetBody").value = "";
    Promise.all([loadAssets(), loadPlaybooks(), loadSkills()]); toast("已创建");
  } catch (e) { toast("创建失败：" + e.message, "error"); }
};

// ---------- 成本 / Orders / 事件 ----------
async function loadCost() {
  try {
    const [summary, tasks] = await Promise.all([api("/api/cost/summary"), api("/api/cost/tasks")]);
    $("#costSummary").innerHTML =
      `<strong>${summary.tasks}</strong> 个任务 · <strong>${summary.total_tokens.toLocaleString()}</strong> tokens · <strong>$${summary.total_cost_usd.toFixed(4)}</strong>`;
    $("#costList").textContent = tasks.slice(0, 8).map((t) =>
      `${t.task_id.slice(0, 8)} · ${t.usage.total_tokens} tok · $${t.cost_usd.toFixed(4)}${t.exceeded ? " · 超限" : ""}`
    ).join("\n") || "暂无记录";
  } catch (e) { $("#costSummary").textContent = "加载失败：" + e.message; }
}

async function loadOrders() {
  try {
    const [mise, orders] = await Promise.all([api("/api/orders/mise"), api("/api/orders")]);
    $("#miseBox").textContent =
      `待办 ${mise.backlog.length} · 活跃 ${mise.active.length} · orders ${mise.orders.length}`;
    const list = $("#orderList");
    list.innerHTML = "";
    if (!orders.length) { list.innerHTML = '<div class="muted small">暂无 order。</div>'; return; }
    orders.forEach((o) => {
      const item = document.createElement("div");
      item.className = "list-item";
      const done = o.stages.filter((s) => s.status === "completed").length;
      item.innerHTML = `<span></span><span class="meta"></span>`;
      item.querySelector("span").textContent = o.title;
      item.querySelector(".meta").textContent = `${o.status} · ${done}/${o.stages.length} stages`;
      list.appendChild(item);
    });
  } catch (e) { $("#miseBox").textContent = "加载失败：" + e.message; }
}

async function loadEvents() {
  try {
    const events = await api("/api/events/ndjson?limit=50");
    $("#eventLog").textContent = events.length
      ? events.map((e) => `${e.ts || ""} [${e.event}] ${e.task_id || ""} ${JSON.stringify(e.data || {}).slice(0, 90)}`).join("\n")
      : "暂无事件";
  } catch (e) { $("#eventLog").textContent = "加载失败：" + e.message; }
}
$("#refreshEventsBtn").onclick = loadEvents;

// ---------- 启动 ----------
bootstrap();
