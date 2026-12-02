/* Brigade Harness v2 · DSH 风格控制台主逻辑
   纯原生 JS（普通 script），只通过相对 API 路径与后端交互。 */
(function () {
  'use strict';

  var D = window.DSH;
  function $(id) { return document.getElementById(id); }
  function enc(s) { return encodeURIComponent(String(s == null ? '' : s)); }
  function setVal(id, v) { var e = $(id); if (e) e.value = (v == null ? '' : v); }
  function val(id) { var e = $(id); return e ? (e.value || '') : ''; }

  var DEFAULT_MODES = [
    { id: 'standard', name: 'Standard 标准', description: '完整编码 agent：文件、shell、搜索、技能、规划、子代理', tools: '*', approval: 'sensitive' },
    { id: 'handyman', name: 'Handyman 全能', description: '标准 + 插件命令 + 全部 MCP', tools: '*', approval: 'sensitive' },
    { id: 'plan', name: 'Plan 规划', description: '只读分析，先出计划不执行写操作', tools: 'readonly', approval: 'never' },
    { id: 'chat', name: 'Chat 轻聊', description: '不使用工具，纯对话', tools: 'none', approval: 'never' }
  ];

  var state = {
    boot: {},
    config: {},
    sessions: [],
    modes: DEFAULT_MODES.slice(),
    workspaces: [],
    plugins: [],
    capabilities: { playbooks: [], skills: [] },
    selectedSkills: [],
    skillsMode: 'auto',
    currentSid: null,
    currentWorkspaceId: '',
    currentMode: 'standard',
    theme: 'light',
    view: 'chat',
    rightHidden: false,
    taskSession: {},
    perSession: {},
    mem: { scope: 'all', notes: [], checkup: null, activePath: null },
    market: { sources: [], catalog: [], installed: [], kind: 'plugin' },
    approvalQueue: [],
    activeApproval: null,
    memoryDirty: false,
    sending: false,
    sessionQuery: '',
    activeRun: null,
    activeTasks: [],
    llmProvider: 'openai',
    llmBases: null,
    llmModels: null,
    settingsDirty: false,
    _lastView: 'chat'
  };

  var LLM_PRESETS = {
    openai: {
      label: 'OpenAI 兼容',
      base: 'https://api.openai.com/v1',
      models: ['gpt-4o-mini', 'gpt-4.1', 'deepseek-chat', 'deepseek-reasoner', 'qwen-plus']
    },
    anthropic: {
      label: 'Anthropic',
      base: 'https://api.anthropic.com',
      models: ['claude-sonnet-4-5', 'claude-opus-4-1', 'claude-haiku-4-5']
    }
  };

  var WELCOME_PROMPTS = [
    '总结这个仓库的目录结构，并说明怎么启动',
    '看最近一次提交改了什么，解释对现有功能的影响',
    '找出代码里一个明显的安全问题，给出修复建议',
    '给这个项目补一段「快速开始」的 README'
  ];

  /* ================= 移动端侧栏抽屉 ================= */
  function closeMobileSidebar() {
    var app = $('app');
    if (app) app.classList.remove('sidebar-open');
  }

  /* ================= 数据与网络 ================= */
  function api(path, opts) {
    var o = Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {});
    return fetch(path, o).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (!res.ok) {
          var msg = '请求失败 (' + res.status + ')';
          if (data) {
            if (typeof data.detail === 'string') msg = data.detail;
            else if (typeof data.error === 'string') msg = data.error;
            else if (data.detail) msg = JSON.stringify(data.detail);
          }
          throw new Error(msg);
        }
        return data;
      });
    });
  }

  function getSession(sid) {
    var key = sid || '__none__';
    var s = state.perSession[key];
    if (!s) {
      s = state.perSession[key] = {
        id: key,
        streamEl: D.el('div', 'stream-inner'),
        toolCards: {},
        assistantBuf: null,
        round: null,
        step: null,
        plan: [],
        cost: null,
        stats: { toolCalls: 0, toolDone: 0, toolsReady: 0 },
        worktree: '',
        streams: {},
        subagents: {},
        taskId: null,
        sawMessage: false,
        restored: false
      };
    }
    return s;
  }

  function findSession(sid) {
    for (var i = 0; i < state.sessions.length; i++) {
      if (state.sessions[i].id === sid) return state.sessions[i];
    }
    return null;
  }

  function defaultModeId() {
    var cfg = (state.config && state.config.execution) || {};
    var mode = cfg.mode && cfg.mode !== 'auto' ? cfg.mode : '';
    if (mode) return mode;
    return state.modes.length ? (state.modes[0].id || 'standard') : 'standard';
  }

  function runtimeOf(sess) {
    var paused = false, running = false;
    var keys = Object.keys(sess.streams);
    for (var i = 0; i < keys.length; i++) {
      var st = sess.streams[keys[i]];
      if (!st || st.finished) continue;
      if (st.paused) paused = true; else running = true;
    }
    if (running) return 'running';
    if (paused) return 'paused';
    return 'idle';
  }

  /* ================= 主题与连接状态 ================= */
  function applyTheme(t) {
    var th = (t === 'dark') ? 'dark' : 'light';
    state.theme = th;
    document.documentElement.setAttribute('data-theme', th);
    var btn = $('btn-theme');
    if (btn) btn.innerHTML = D.icons[th === 'dark' ? 'sun' : 'moon'];
    try { localStorage.setItem('dsh-theme', th); } catch (e) { /* ignore */ }
  }
  function loadTheme() {
    var t = 'light';
    try { t = localStorage.getItem('dsh-theme') || 'light'; } catch (e) { /* ignore */ }
    applyTheme(t);
  }
  function setConn(kind) {
    var node = $('conn-status');
    if (!node) return;
    node.classList.remove('offline', 'reconnect');
    var dot = '<i class="conn-dot"></i>';
    if (kind === 'offline') { node.classList.add('offline'); node.innerHTML = dot + '离线'; }
    else if (kind === 'reconnect') { node.classList.add('reconnect'); node.innerHTML = dot + '重连中'; }
    else { node.innerHTML = dot + '已连接'; }
  }

  /* ================= 启动 ================= */
  function init() {
    try {
      hydrateIcons();
      bindStatic();
      loadTheme();
      renderModes();
      renderWorkspaceSelect();
      boot();
      loadCapabilities();
      if (window.PlaybooksPage && typeof window.PlaybooksPage.init === 'function') {
        try { window.PlaybooksPage.init(); } catch (e) { console.error('[PlaybooksPage.init]', e); }
      }
      if (window.SchedulesPage && typeof window.SchedulesPage.init === 'function') {
        try { window.SchedulesPage.init(); } catch (e) { console.error('[SchedulesPage.init]', e); }
      }
    } catch (e) {
      console.error(e);
      showBootError(e);
    }
  }

  function hydrateIcons(root) {
    var scope = root || document;
    var nodes = scope.querySelectorAll('[data-icon]');
    for (var i = 0; i < nodes.length; i++) {
      var s = nodes[i];
      if (s.dataset.filled) continue;
      var name = s.getAttribute('data-icon');
      var svg = D.icons[name];
      if (svg) {
        s.innerHTML = svg;
        s.dataset.filled = '1';
        s.style.display = 'inline-flex';
        s.style.alignItems = 'center';
      }
    }
  }

  function boot() {
    api('/api/bootstrap').then(function (b) {
      setConn('ok');
      applyBootstrap(b || {});
    }).catch(function (e) {
      setConn('offline');
      applyBootstrap({});
      showBootError(e);
    });
  }

  function applyBootstrap(b) {
    state.boot = b || {};
    state.config = (b && b.config) || {};
    state.sessions = Array.isArray(b.sessions) ? b.sessions.slice() : [];
    state.modes = (Array.isArray(b.modes) && b.modes.length) ? b.modes : DEFAULT_MODES.slice();
    state.workspaces = Array.isArray(b.workspaces) ? b.workspaces.slice() : [];
    state.plugins = Array.isArray(b.plugins) ? b.plugins : [];
    if (!state.workspaces.length) {
      state.workspaces = [{ id: 'default', name: 'Brigade 工作区', path: '' }];
    }
    var t = null;
    try { t = localStorage.getItem('dsh-theme'); } catch (e) { /* ignore */ }
    if (!t) t = (state.config.ui && state.config.ui.theme) || 'light';
    applyTheme(t);

    updateModelBadge();
    renderModes();
    renderWorkspaceSelect();
    fillSettings();
    renderSessions();
    refreshActiveTasks();

    if (state.sessions.length) {
      selectSession(state.sessions[0].id, true);
    } else {
      state.currentSid = null;
      state.currentMode = defaultModeId();
      syncModeUI();
      mountStream('__none__');
      updateGuide();
      renderRightbar();
    }
    applyRightbar();
  }

  function showBootError(e) {
    var sess = getSession('__none__');
    var box = D.el('div', 'boot-error');
    var strong = D.el('div', '', '无法连接后端');
    strong.style.fontWeight = '700';
    box.appendChild(strong);
    box.appendChild(D.el('p', '', '启动数据加载失败：' + (e && e.message ? e.message : '未知错误') + '。请确认 harness 服务已启动。'));
    var btn = D.el('button', 'btn-primary', '重试');
    btn.type = 'button';
    btn.addEventListener('click', function () { location.reload(); });
    box.appendChild(btn);
    sess.streamEl.appendChild(box);
    mountStream('__none__');
  }

  /* ================= 会话 ================= */
  function refreshSessions() {
    return api('/api/sessions').then(function (list) {
      if (Array.isArray(list)) state.sessions = list;
      renderSessions();
    }).catch(function () { /* 容错 */ });
  }

  function createSession(ws, title) {
    var w = ws || currentWorkspace();
    return api('/api/sessions', {
      method: 'POST',
      body: JSON.stringify({ title: title || '新会话', workspace: w ? (w.path || '') : '', mode: state.currentMode })
    }).then(function (s) {
      if (s && s.id) {
        state.sessions.unshift(s);
        renderSessions();
        selectSession(s.id, false);
        return s;
      }
      return null;
    }).catch(function (e) {
      D.toast('创建会话失败：' + e.message, 'error');
      return null;
    });
  }

  function selectSession(sid, restore) {
    var s = findSession(sid);
    if (!s) return;
    state.currentSid = sid;
    state.currentMode = s.mode || defaultModeId();
    var wid = '';
    if (s.workspace) {
      for (var i = 0; i < state.workspaces.length; i++) {
        var w = state.workspaces[i];
        if (w.path && w.path === s.workspace) { wid = w.id || w.path; break; }
      }
    }
    if (!wid && !s.workspace) {
      // 会话未记录 workspace：回退到默认工作区，否则历史会话会因输入框禁用而无法继续对话
      var def = state.workspaces.filter(function (x) { return x.id === 'default'; })[0] || state.workspaces[0];
      if (def) wid = def.id || def.path;
    }
    state.currentWorkspaceId = wid;
    if ($('workspace-select')) $('workspace-select').value = wid || '';
    // 回填该会话的剧本与技能，避免发送时把上下文覆盖成空
    if ($('playbook-select')) $('playbook-select').value = s.playbook || '';
    state.selectedSkills = Array.isArray(s.skills) ? s.skills.slice() : [];
    state.skillsMode = state.selectedSkills.length ? 'manual' : 'auto';
    renderSkills();
    if (state.view !== 'chat') setView('chat');
    syncModeUI();
    mountStream(sid);
    renderSessionEmpty(getSession(sid));
    renderSessions();
    updateGuide();
    renderRightbar();
    updateWelcome();
    if (restore) restoreSession(sid, s.task_ids || []);
  }

  function renderSessionEmpty(sess) {
    if (!sess || sess.taskId || sess.streamEl.querySelector('.msg')) return;
    if (sess.streamEl.querySelector('.session-empty')) return;
    var ws = currentWorkspace();
    var box = D.el('div', 'session-empty');
    box.appendChild(D.el('p', 'se-title', '这个会话还没有目标'));
    box.appendChild(D.el('p', 'se-sub', '写下第一句话，Agent 会在「' + ((ws && ws.name) || '工作区') + '」里读文件、调工具，并把每一步留在这里。'));
    var row = D.el('div', 'se-prompts');
    ['总结这个仓库的目录结构', '找出一个明显的安全问题'].forEach(function (text) {
      var b = D.el('button', 'prompt-item', text);
      b.type = 'button';
      b.addEventListener('click', function () {
        var input = $('input');
        if (input) { input.value = text; input.focus(); }
      });
      row.appendChild(b);
    });
    box.appendChild(row);
    sess.streamEl.appendChild(box);
  }

  function mountStream(sid) {
    var stream = $('stream');
    if (!stream) return;
    var sess = getSession(sid || '__none__');
    stream.replaceChildren(sess.streamEl);
    stream.scrollTop = stream.scrollHeight;
  }

  function replayTrace(sess, sid, events) {
    var sawText = false;
    var lastSeq = 0;
    (events || []).forEach(function (ev) {
      if (!ev || typeof ev !== 'object') return;
      if (typeof ev.seq === 'number') lastSeq = Math.max(lastSeq, ev.seq);
      var name = ev.event || '';
      var d = (ev.data && typeof ev.data === 'object') ? ev.data : {};
      switch (name) {
        case 'tool_call': onToolCall(sess, d); break;
        case 'tool_result': onToolResult(sess, d); break;
        case 'cache_hit':
          sess.streamEl.appendChild(sysNote('refresh', '复用上次结论' +
            (d.saved_at ? '（' + relativeTime(d.saved_at) + '）' : '') +
            '，本次 0 次模型调用；输入 /fresh 可重新调查'));
          break;
        case 'assistant_message':
          if (d.content) { onMessage(sess, d); sawText = true; }
          break;
        case 'subagent_start': onSubagentStart(sess, d); break;
        case 'subagent_done': onSubagentDone(sess, d); break;
        case 'plan':
          if (Array.isArray(d.steps)) sess.plan = d.steps;
          else if (Array.isArray(d)) sess.plan = d;
          break;
        case 'cost': sess.cost = (d.cost && typeof d.cost === 'object') ? d.cost : d; break;
        default: break;
      }
    });
    return { sawText: sawText, lastSeq: lastSeq };
  }

  function restoreSession(sid, taskIds) {
    var sess = getSession(sid);
    if (sess.restored) { renderRightbar(); return; }
    sess.restored = true;
    var ids = Array.isArray(taskIds) ? taskIds.slice() : [];
    if (!ids.length) { renderRightbar(); return; }
    // 回放：提问 + 历史事件（工具卡 / 多轮回复 / 子代理）；旧任务没有事件时退回 final。
    // 最后一条未结束的任务用 lastSeq 续流，避免重复回放。
    Promise.all(ids.map(function (tid) {
      return Promise.all([
        api('/api/tasks/' + enc(tid)).catch(function () { return null; }),
        api('/api/tasks/' + enc(tid) + '/events?limit=3000').catch(function () { return []; })
      ]).then(function (res) {
        return {
          tid: tid,
          task: res[0] || {},
          events: Array.isArray(res[1]) ? res[1] : []
        };
      }).catch(function () { return null; });
    })).then(function (rows) {
      var valid = rows.filter(Boolean);
      valid.forEach(function (row, i) {
        var t = row.task;
        state.taskSession[row.tid] = sid;
        sess.taskId = row.tid;
        if (t.prompt) appendUser(sess, String(t.prompt));
        var replay = replayTrace(sess, sid, row.events);
        if (!replay.sawText && t.final) { appendAssistant(sid, t.final); sess.sawMessage = true; }
        if (t.error) appendError(sess, t.error);
        if (Array.isArray(t.plan) && t.plan.length) sess.plan = t.plan;
        var terminal = (t.status === 'completed' || t.status === 'failed' || t.status === 'cancelled');
        if (!terminal) {
          startRun(sid, row.tid, t.title || '任务运行中');
          if (i === valid.length - 1) openStream(sid, row.tid, replay.lastSeq);
        }
      });
      renderRightbar();
      renderSessions();
    }).catch(function () { /* 容错：任务可能已删除 */ });
  }

  function relativeTime(iso) {
    if (!iso) return '';
    var ts = Date.parse(iso);
    if (!ts) return '';
    var diff = Date.now() - ts;
    if (diff < 60000) return '刚刚';
    if (diff < 3600000) return Math.floor(diff / 60000) + ' 分钟前';
    if (diff < 86400000) return Math.floor(diff / 3600000) + ' 小时前';
    if (diff < 7 * 86400000) return Math.floor(diff / 86400000) + ' 天前';
    var d = new Date(ts);
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function modeShort(id) {
    var map = { standard: '标准', handyman: '全能', plan: '只读', chat: '对话' };
    return map[id] || id || '';
  }

  function updateWelcome() {
    var box = $('welcome');
    if (!box) return;
    var first = !state.sessions.length && state.view === 'chat' && !!currentWorkspace();
    box.hidden = !first;
    var stream = $('stream');
    if (stream) stream.hidden = first;
    if (!first) return;
    if (!box.dataset.built) {
      box.dataset.built = '1';
      var list = $('welcome-prompts');
      if (list) {
        WELCOME_PROMPTS.forEach(function (text) {
          var b = D.el('button', 'prompt-item', text);
          b.type = 'button';
          b.addEventListener('click', function () {
            var input = $('input');
            if (input) { input.value = text; input.focus(); }
          });
          list.appendChild(b);
        });
      }
      var cta = $('welcome-cta');
      if (cta) {
        cta.addEventListener('click', function () {
          var input = $('input');
          if (!currentWorkspace()) { D.toast('先选择一个工作区', 'warn'); return; }
          if (input) input.focus();
        });
      }
    }
  }

  var runTimer = null;

  function startRun(sid, tid, title) {
    state.activeRun = {
      sid: sid, tid: tid, title: title || '任务运行中',
      startedAt: Date.now(), cost: 0, step: ''
    };
    updateRunBar();
    if ($('run-route')) $('run-route').textContent = '';
    if ($('run-memory')) { $('run-memory').hidden = true; $('run-memory').textContent = ''; $('run-memory').title = ''; }
    var stopBtn = $('btn-run-stop');
    if (stopBtn) { stopBtn.disabled = false; stopBtn.textContent = '停止'; }
    if (!runTimer) runTimer = setInterval(updateRunBar, 1000);
  }

  function onCacheHit(sess, d, isCurrent) {
    if (!isCurrent) return;
    var when = d && d.saved_at ? relativeTime(d.saved_at) : '';
    var head = d && d.head ? ' · HEAD ' + d.head : '';
    var text = '复用上次结论' + (when ? '（' + when + head + '）' : head) +
      '，本次 0 次模型调用；输入 /fresh 可重新调查';
    sess.streamEl.appendChild(sysNote('refresh', text));
    D.toast('命中答案缓存，未调用模型', 'success');
  }

  function onMemoryUsed(sess, d, isCurrent) {
    if (!isCurrent) return;
    var el = $('run-memory');
    if (!el) return;
    var count = Number(d && d.count) || 0;
    if (!count) { el.hidden = true; el.textContent = ''; return; }
    el.hidden = false;
    el.textContent = '记忆 ' + count + ' 条';
    el.title = (Array.isArray(d.titles) ? d.titles : []).join('\n');
  }

  function onRoute(sess, d, isCurrent) {
    sess.route = d || {};
    if (!isCurrent) return;
    var bits = [];
    if (d && d.playbook) {
      bits.push((d.auto_playbook ? '自动剧本 ' : '剧本 ') + d.playbook);
    }
    if (d && Array.isArray(d.skills) && d.skills.length) {
      bits.push(d.auto_skills ? (d.skills.length + ' 个自动技能') : (d.skills.length + ' 个技能'));
    }
    if ($('run-route')) {
      var autoUsed = !!(d && (d.auto_playbook || d.auto_skills));
      $('run-route').textContent = bits.length
        ? bits.join(' · ')
        : (autoUsed ? '自动：未匹配' : '');
    }
  }

  function stopRun(tid) {
    if (tid && state.activeRun && state.activeRun.tid !== tid) return;
    state.activeRun = null;
    if (runTimer) { clearInterval(runTimer); runTimer = null; }
    var bar = $('run-bar');
    if (bar) bar.hidden = true;
    var stopBtn = $('btn-run-stop');
    if (stopBtn) { stopBtn.disabled = false; stopBtn.textContent = '停止'; }
  }

  function updateRunBar() {
    var bar = $('run-bar');
    if (!bar) return;
    var run = state.activeRun;
    if (!run) { bar.hidden = true; return; }
    bar.hidden = false;
    if ($('run-title')) $('run-title').textContent = run.title;
    if ($('run-step')) $('run-step').textContent = run.step || '';
    if ($('run-cost')) $('run-cost').textContent = run.cost ? fmtUsd(run.cost) : '';
    var sec = Math.max(0, Math.floor((Date.now() - run.startedAt) / 1000));
    var m = Math.floor(sec / 60), s = sec % 60;
    if ($('run-time')) {
      $('run-time').textContent = String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0');
    }
  }

  function stopActiveRun() {
    var run = state.activeRun;
    if (!run || !run.tid) { cancelCurrent(); return; }
    var btn = $('btn-run-stop');
    if (btn) { btn.disabled = true; btn.textContent = '停止中…'; }
    api('/api/tasks/' + enc(run.tid) + '/cancel', { method: 'POST' }).then(function () {
      D.toast('已请求停止任务', 'success');
    }).catch(function (e) {
      D.toast('停止失败：' + e.message, 'error');
      if (btn) { btn.disabled = false; btn.textContent = '停止'; }
    });
  }

  function activeStatusLabel(status) {
    return status === 'paused' ? '已暂停' : '运行中';
  }

  function sessionOfTask(task) {
    var sid = task && task.session_id;
    var list = state.sessions || [];
    for (var i = 0; i < list.length; i++) {
      if (sid && list[i].id === sid) return list[i];
    }
    for (var j = 0; j < list.length; j++) {
      if ((list[j].task_ids || []).indexOf(task.id) >= 0) return list[j];
    }
    return null;
  }

  function renderActivePanel() {
    var panel = $('active-panel');
    if (!panel) return;
    panel.replaceChildren();
    var arr = state.activeTasks || [];
    if (!arr.length) {
      panel.appendChild(D.el('div', 'active-empty', '没有正在运行的任务'));
      return;
    }
    arr.forEach(function (task) {
      var sess = sessionOfTask(task);
      var item = D.el('div', 'active-item');
      item.appendChild(D.el('span', 'active-dot'));
      var body = D.el('div', 'ai-body');
      body.appendChild(D.el('div', 'ai-title', task.title || '未命名任务'));
      var meta = [];
      if (sess) meta.push(sess.title || '未命名会话');
      if (task.current_step) meta.push('第 ' + task.current_step + ' 步');
      if (task.updated_at) meta.push(relativeTime(task.updated_at));
      body.appendChild(D.el('div', 'ai-meta', meta.join(' · ')));
      item.appendChild(body);
      item.appendChild(D.el('span', 'ai-status', activeStatusLabel(task.status)));
      item.addEventListener('click', function () {
        hideActivePanel();
        if (sess && sess.id) {
          selectSession(sess.id, true);
          closeMobileSidebar();
        } else {
          D.toast('找不到该任务所属的会话', 'error');
        }
      });
      panel.appendChild(item);
    });
  }

  function renderActiveTasks() {
    var arr = state.activeTasks || [];
    var btn = $('btn-active-tasks');
    if (btn) {
      btn.hidden = arr.length === 0;
      if ($('active-task-count')) $('active-task-count').textContent = String(arr.length);
    }
    var panel = $('active-panel');
    if (!arr.length && panel && !panel.hidden) hideActivePanel();
    if (panel && !panel.hidden) renderActivePanel();
  }

  function refreshActiveTasks() {
    api('/api/tasks').then(function (list) {
      state.activeTasks = (Array.isArray(list) ? list : []).filter(function (t) {
        return t && (t.status === 'running' || t.status === 'paused');
      });
      renderActiveTasks();
    }).catch(function () { /* 轮询失败静默 */ });
  }

  function hideActivePanel() {
    var panel = $('active-panel');
    if (panel) panel.hidden = true;
  }

  function toggleActivePanel() {
    var panel = $('active-panel');
    if (!panel) return;
    if (panel.hidden) {
      renderActivePanel();
      panel.hidden = false;
    } else {
      panel.hidden = true;
    }
  }

  function sessionGroup(iso) {
    var ts = Date.parse(iso || '');
    if (!ts) return '更早';
    var now = new Date();
    var start = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    var day = 86400000;
    if (ts >= start) return '今天';
    if (ts >= start - day) return '昨天';
    if (ts >= start - day * 7) return '本周';
    return '更早';
  }

  function renderSessions() {
    var list = $('session-list');
    if (!list) return;
    list.replaceChildren();
    if ($('session-count')) $('session-count').textContent = String(state.sessions.length);
    if (!state.sessions.length) {
      var empty = D.el('div', 'empty-mini', '还没有会话。点上方「新会话」，或在输入框写下第一个目标。');
      empty.style.padding = '12px 6px';
      list.appendChild(empty);
      syncCancelBtn();
      updateWelcome();
      return;
    }
    var query = (state.sessionQuery || '').trim().toLowerCase();
    var items = state.sessions.filter(function (s) {
      if (!query) return true;
      return ((s.title || '') + ' ' + (s.preview || '') + ' ' + modeShort(s.mode) + ' ' + (s.workspace || ''))
        .toLowerCase().indexOf(query) >= 0;
    });
    if (!items.length) {
      list.appendChild(D.el('div', 'empty-mini', '没有匹配「' + query + '」的会话'));
      syncCancelBtn();
      updateWelcome();
      return;
    }

    function appendCard(s) {
      var item = D.el('div', 'session-item' + (s.id === state.currentSid ? ' active' : ''));
      item.dataset.sid = s.id;
      var rt = runtimeOf(getSession(s.id));
      var dotWrap = D.el('span', 'si-dot');
      if (rt === 'running') dotWrap.appendChild(D.el('i', 'pulse-dot'));
      else if (rt === 'paused') dotWrap.appendChild(D.el('i', 'pulse-dot wait'));
      item.appendChild(dotWrap);
      var main = D.el('div', 'si-main');
      var title = D.el('span', 'si-title', s.title || '未命名会话');
      title.title = s.title || '';
      main.appendChild(title);
      var preview = String(s.preview || '').replace(/\s+/g, ' ').trim();
      if (preview && preview.indexOf(String(s.title || '').slice(0, 12)) !== 0) {
        main.appendChild(D.el('span', 'si-preview', preview));
      }
      var meta = [];
      var when = relativeTime(s.updated_at || s.created_at);
      if (when) meta.push(when);
      if (s.mode) meta.push(modeShort(s.mode));
      var count = s.task_count != null ? Number(s.task_count) : (s.task_ids || []).length;
      if (count) meta.push(count + ' 任务');
      if (meta.length) main.appendChild(D.el('span', 'si-meta', meta.join(' · ')));
      item.appendChild(main);
      var del = D.el('button', 'si-del');
      del.type = 'button';
      del.title = '删除会话';
      del.innerHTML = D.icons.trash;
      item.appendChild(del);

      item.addEventListener('click', function (e) {
        if (e.target.closest && e.target.closest('.si-del')) return;
        selectSession(s.id, true);
        closeMobileSidebar();
      });
      item.addEventListener('dblclick', function (e) {
        if (e.target.closest && e.target.closest('.si-del')) return;
        startRename(item, s);
      });
      del.addEventListener('click', function (e) {
        e.stopPropagation();
        askConfirm('删除会话', '确定删除「' + (s.title || '未命名会话') + '」？其任务记录也会一并删除。', function () {
          deleteSession(s);
        });
      });
      list.appendChild(item);
    }

    if (query) {
      items.forEach(appendCard);
    } else {
      var currentGroup = '';
      var groupCounts = {};
      items.forEach(function (s) {
        var g = sessionGroup(s.updated_at || s.created_at);
        groupCounts[g] = (groupCounts[g] || 0) + 1;
      });
      items.forEach(function (s) {
        var g = sessionGroup(s.updated_at || s.created_at);
        if (g !== currentGroup) {
          currentGroup = g;
          var head = D.el('div', 'session-group');
          head.appendChild(D.el('span', '', g));
          head.appendChild(D.el('span', 'session-group-count', String(groupCounts[g] || 0)));
          list.appendChild(head);
        }
        appendCard(s);
      });
    }
    syncCancelBtn();
  }

  function relativeTime(iso) {
    if (!iso) return '';
    var ts = Date.parse(iso);
    if (!ts) return '';
    var diff = Date.now() - ts;
    if (diff < 60000) return '刚刚';
    if (diff < 3600000) return Math.floor(diff / 60000) + ' 分钟前';
    if (diff < 86400000) return Math.floor(diff / 3600000) + ' 小时前';
    if (diff < 7 * 86400000) return Math.floor(diff / 86400000) + ' 天前';
    var d = new Date(ts);
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function modeShort(id) {
    var map = { standard: '标准', handyman: '全能', plan: '只读', chat: '对话' };
    return map[id] || id || '';
  }

  function updateWelcome() {
    var box = $('welcome');
    if (!box) return;
    var first = !state.sessions.length && state.view === 'chat' && !!currentWorkspace();
    box.hidden = !first;
    var stream = $('stream');
    if (stream) stream.hidden = first;
    if (!first) return;
    if (!box.dataset.built) {
      box.dataset.built = '1';
      var list = $('welcome-prompts');
      if (list) {
        WELCOME_PROMPTS.forEach(function (text) {
          var b = D.el('button', 'prompt-item', text);
          b.type = 'button';
          b.addEventListener('click', function () {
            var input = $('input');
            if (input) { input.value = text; input.focus(); }
          });
          list.appendChild(b);
        });
      }
      var cta = $('welcome-cta');
      if (cta) {
        cta.addEventListener('click', function () {
          var input = $('input');
          if (!currentWorkspace()) { D.toast('先选择一个工作区', 'warn'); return; }
          if (input) input.focus();
        });
      }
    }
  }

  var runTimer = null;

  function startRun(sid, tid, title) {
    state.activeRun = {
      sid: sid, tid: tid, title: title || '任务运行中',
      startedAt: Date.now(), cost: 0, step: ''
    };
    updateRunBar();
    if ($('run-route')) $('run-route').textContent = '';
    if ($('run-memory')) { $('run-memory').hidden = true; $('run-memory').textContent = ''; $('run-memory').title = ''; }
    var stopBtn = $('btn-run-stop');
    if (stopBtn) { stopBtn.disabled = false; stopBtn.textContent = '停止'; }
    if (!runTimer) runTimer = setInterval(updateRunBar, 1000);
  }

  function onCacheHit(sess, d, isCurrent) {
    if (!isCurrent) return;
    var when = d && d.saved_at ? relativeTime(d.saved_at) : '';
    var head = d && d.head ? ' · HEAD ' + d.head : '';
    var text = '复用上次结论' + (when ? '（' + when + head + '）' : head) +
      '，本次 0 次模型调用；输入 /fresh 可重新调查';
    sess.streamEl.appendChild(sysNote('refresh', text));
    D.toast('命中答案缓存，未调用模型', 'success');
  }

  function onMemoryUsed(sess, d, isCurrent) {
    if (!isCurrent) return;
    var el = $('run-memory');
    if (!el) return;
    var count = Number(d && d.count) || 0;
    if (!count) { el.hidden = true; el.textContent = ''; return; }
    el.hidden = false;
    el.textContent = '记忆 ' + count + ' 条';
    el.title = (Array.isArray(d.titles) ? d.titles : []).join('\n');
  }

  function onRoute(sess, d, isCurrent) {
    sess.route = d || {};
    if (!isCurrent) return;
    var bits = [];
    if (d && d.playbook) {
      bits.push((d.auto_playbook ? '自动剧本 ' : '剧本 ') + d.playbook);
    }
    if (d && Array.isArray(d.skills) && d.skills.length) {
      bits.push(d.auto_skills ? (d.skills.length + ' 个自动技能') : (d.skills.length + ' 个技能'));
    }
    if ($('run-route')) {
      var autoUsed = !!(d && (d.auto_playbook || d.auto_skills));
      $('run-route').textContent = bits.length
        ? bits.join(' · ')
        : (autoUsed ? '自动：未匹配' : '');
    }
  }

  function stopRun(tid) {
    if (tid && state.activeRun && state.activeRun.tid !== tid) return;
    state.activeRun = null;
    if (runTimer) { clearInterval(runTimer); runTimer = null; }
    var bar = $('run-bar');
    if (bar) bar.hidden = true;
    var stopBtn = $('btn-run-stop');
    if (stopBtn) { stopBtn.disabled = false; stopBtn.textContent = '停止'; }
  }

  function updateRunBar() {
    var bar = $('run-bar');
    if (!bar) return;
    var run = state.activeRun;
    if (!run) { bar.hidden = true; return; }
    bar.hidden = false;
    if ($('run-title')) $('run-title').textContent = run.title;
    if ($('run-step')) $('run-step').textContent = run.step || '';
    if ($('run-cost')) $('run-cost').textContent = run.cost ? fmtUsd(run.cost) : '';
    var sec = Math.max(0, Math.floor((Date.now() - run.startedAt) / 1000));
    var m = Math.floor(sec / 60), s = sec % 60;
    if ($('run-time')) {
      $('run-time').textContent = String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0');
    }
  }

  function stopActiveRun() {
    var run = state.activeRun;
    if (!run || !run.tid) { cancelCurrent(); return; }
    var btn = $('btn-run-stop');
    if (btn) { btn.disabled = true; btn.textContent = '停止中…'; }
    api('/api/tasks/' + enc(run.tid) + '/cancel', { method: 'POST' }).then(function () {
      D.toast('已请求停止任务', 'success');
    }).catch(function (e) {
      D.toast('停止失败：' + e.message, 'error');
      if (btn) { btn.disabled = false; btn.textContent = '停止'; }
    });
  }

  function activeStatusLabel(status) {
    return status === 'paused' ? '已暂停' : '运行中';
  }

  function sessionOfTask(task) {
    var sid = task && task.session_id;
    var list = state.sessions || [];
    for (var i = 0; i < list.length; i++) {
      if (sid && list[i].id === sid) return list[i];
    }
    for (var j = 0; j < list.length; j++) {
      if ((list[j].task_ids || []).indexOf(task.id) >= 0) return list[j];
    }
    return null;
  }

  function renderActivePanel() {
    var panel = $('active-panel');
    if (!panel) return;
    panel.replaceChildren();
    var arr = state.activeTasks || [];
    if (!arr.length) {
      panel.appendChild(D.el('div', 'active-empty', '没有正在运行的任务'));
      return;
    }
    arr.forEach(function (task) {
      var sess = sessionOfTask(task);
      var item = D.el('div', 'active-item');
      item.appendChild(D.el('span', 'active-dot'));
      var body = D.el('div', 'ai-body');
      body.appendChild(D.el('div', 'ai-title', task.title || '未命名任务'));
      var meta = [];
      if (sess) meta.push(sess.title || '未命名会话');
      if (task.current_step) meta.push('第 ' + task.current_step + ' 步');
      if (task.updated_at) meta.push(relativeTime(task.updated_at));
      body.appendChild(D.el('div', 'ai-meta', meta.join(' · ')));
      item.appendChild(body);
      item.appendChild(D.el('span', 'ai-status', activeStatusLabel(task.status)));
      item.addEventListener('click', function () {
        hideActivePanel();
        if (sess && sess.id) {
          selectSession(sess.id, true);
          closeMobileSidebar();
        } else {
          D.toast('找不到该任务所属的会话', 'error');
        }
      });
      panel.appendChild(item);
    });
  }

  function renderActiveTasks() {
    var arr = state.activeTasks || [];
    var btn = $('btn-active-tasks');
    if (btn) {
      btn.hidden = arr.length === 0;
      if ($('active-task-count')) $('active-task-count').textContent = String(arr.length);
    }
    var panel = $('active-panel');
    if (!arr.length && panel && !panel.hidden) hideActivePanel();
    if (panel && !panel.hidden) renderActivePanel();
  }

  function refreshActiveTasks() {
    api('/api/tasks').then(function (list) {
      state.activeTasks = (Array.isArray(list) ? list : []).filter(function (t) {
        return t && (t.status === 'running' || t.status === 'paused');
      });
      renderActiveTasks();
    }).catch(function () { /* 轮询失败静默 */ });
  }

  function hideActivePanel() {
    var panel = $('active-panel');
    if (panel) panel.hidden = true;
  }

  function toggleActivePanel() {
    var panel = $('active-panel');
    if (!panel) return;
    if (panel.hidden) {
      renderActivePanel();
      panel.hidden = false;
    } else {
      panel.hidden = true;
    }
  }

  function startRename(item, s) {
    var titleEl = item.querySelector('.si-title');
    if (!titleEl) return;
    var input = document.createElement('input');
    input.className = 'si-rename';
    input.value = s.title || '';
    titleEl.replaceWith(input);
    input.focus();
    input.select();
    var done = false;
    function finish(save) {
      if (done) return;
      done = true;
      var val = (input.value || '').trim();
      if (save && val && val !== s.title) {
        api('/api/sessions/' + enc(s.id), { method: 'PATCH', body: JSON.stringify({ title: val }) })
          .then(function (upd) { s.title = (upd && upd.title) ? upd.title : val; renderSessions(); })
          .catch(function (e) { D.toast('重命名失败：' + e.message, 'error'); renderSessions(); });
      } else {
        renderSessions();
      }
    }
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    });
    input.addEventListener('blur', function () { finish(true); });
  }

  function deleteSession(s) {
    api('/api/sessions/' + enc(s.id), { method: 'DELETE' }).then(function () {
      state.sessions = state.sessions.filter(function (x) { return x.id !== s.id; });
      var sess = state.perSession[s.id];
      if (sess) {
        Object.keys(sess.streams).forEach(function (tid) {
          var st = sess.streams[tid];
          if (st && st.es) { try { st.es.close(); } catch (e) { /* ignore */ } }
        });
        delete state.perSession[s.id];
      }
      if (state.currentSid === s.id) {
        state.currentSid = null;
        if (state.sessions.length) {
          selectSession(state.sessions[0].id, true);
        } else {
          mountStream('__none__');
          state.currentMode = defaultModeId();
          syncModeUI();
          updateGuide();
          renderRightbar();
        }
      }
      renderSessions();
      D.toast('会话已删除', 'success');
    }).catch(function (e) { D.toast('删除失败：' + e.message, 'error'); });
  }

  /* ================= 工作区 ================= */
  function renderWorkspaceSelect() {
    var sel = $('workspace-select');
    if (!sel) return;
    sel.replaceChildren();
    var ph = document.createElement('option');
    ph.value = '';
    ph.textContent = '选择工作区…';
    sel.appendChild(ph);
    state.workspaces.forEach(function (w) {
      var o = document.createElement('option');
      o.value = w.id || w.path || '';
      o.textContent = w.name || w.path || '未命名';
      sel.appendChild(o);
    });
    sel.value = state.currentWorkspaceId || '';
  }

  function currentWorkspace() {
    var id = state.currentWorkspaceId;
    if (!id) return null;
    for (var i = 0; i < state.workspaces.length; i++) {
      var w = state.workspaces[i];
      if ((w.id || w.path) === id) return w;
    }
    // 会话记录的是历史路径 / 自定义路径，不在当前工作区列表里也要可用，
    // 否则会因 input.disabled 导致历史会话无法继续对话。
    if (id === '.' || id.indexOf('/') >= 0 || id.indexOf('\\') >= 0) {
      var parts = id.split(/[\\/]/).filter(Boolean);
      return { id: id, path: id, name: parts.length ? parts[parts.length - 1] : id };
    }
    return null;
  }

  function updateGuide() {
    var hasWs = !!currentWorkspace();
    var guide = $('workspace-guide');
    var input = $('input');
    var hint = $('send-hint');
    var pathHint = $('ws-path-hint');
    if (guide) guide.hidden = hasWs || state.view !== 'chat';
    if (input) input.disabled = !hasWs;
    if (hint) hint.textContent = hasWs ? ((currentWorkspace().name || '工作区') + ' 已就绪') : '未选择工作区';
    if (pathHint) pathHint.textContent = hasWs ? (currentWorkspace().path || '（默认）') : '';
    syncSendBtn();
  }

  function syncSendBtn() {
    var btn = $('btn-send');
    if (!btn) return;
    var hasWs = !!currentWorkspace();
    btn.disabled = !hasWs;
    btn.classList.toggle('sending', !!state.sending);
  }

  function onWorkspaceChange(val) {
    state.currentWorkspaceId = val || '';
    var ws = currentWorkspace();
    updateGuide();
    updateWelcome();
    if (ws && state.currentSid) {
      var s = findSession(state.currentSid);
      if (s) s.workspace = ws.path || '';
      api('/api/sessions/' + enc(state.currentSid), {
        method: 'PATCH',
        body: JSON.stringify({ workspace: ws.path || '' })
      }).catch(function () { /* 容错 */ });
    }
  }

  function useDefaultWs() {
    var w = null;
    for (var i = 0; i < state.workspaces.length; i++) {
      if ((state.workspaces[i].id || '') === 'default') { w = state.workspaces[i]; break; }
    }
    if (!w) w = state.workspaces[0];
    if (!w) { D.toast('没有可用工作区', 'warn'); return; }
    state.currentWorkspaceId = w.id || w.path || '';
    if ($('workspace-select')) $('workspace-select').value = state.currentWorkspaceId;
    onWorkspaceChange(state.currentWorkspaceId);
  }

  /* ================= 模式 ================= */
  function renderModes() {
    var sel = $('mode-select');
    if (!sel) return;
    sel.replaceChildren();
    state.modes.forEach(function (m) {
      var o = document.createElement('option');
      o.value = m.id;
      o.textContent = m.name || m.id;
      o.title = m.description || '';
      sel.appendChild(o);
    });
    syncModeUI();
  }

  function syncModeUI() {
    var sel = $('mode-select');
    if (sel && sel.value !== state.currentMode) sel.value = state.currentMode;
  }

  function setMode(mode) {
    if (!mode) return;
    state.currentMode = mode;
    syncModeUI();
    if (state.currentSid) {
      var s = findSession(state.currentSid);
      if (s) s.mode = mode;
      api('/api/sessions/' + enc(state.currentSid), {
        method: 'PATCH',
        body: JSON.stringify({ mode: mode })
      }).catch(function () { /* 容错 */ });
    }
    var label = mode;
    for (var i = 0; i < state.modes.length; i++) if (state.modes[i].id === mode) label = state.modes[i].name || mode;
    D.toast('模式切换：' + label, 'info');
  }

  function updateModelBadge() {
    var llm = (state.config && state.config.llm) || {};
    var provider = llm.provider || (String(llm.base_url || '').indexOf('anthropic') >= 0 ? 'anthropic' : 'openai');
    var model = llm.model || (state.boot && state.boot.llm && state.boot.llm.model) || '—';
    var preset = LLM_PRESETS[provider] || LLM_PRESETS.openai;
    var badge = $('provider-badge');
    if (badge) {
      badge.textContent = preset.label + ' · ' + model;
      badge.title = '模型接口：' + preset.label + '\n模型：' + model + (llm.base_url ? ('\n' + llm.base_url) : '');
      badge.dataset.provider = provider;
    }
    var cm = $('composer-model');
    if (cm) cm.textContent = model;
  }

  /* ================= 能力（剧本 / 技能） ================= */
  function loadCapabilities() {
    Promise.all([
      api('/api/capabilities?kind=playbook').catch(function () { return []; }),
      api('/api/capabilities?kind=skill').catch(function () { return []; })
    ]).then(function (res) {
      state.capabilities.playbooks = Array.isArray(res[0]) ? res[0] : [];
      state.capabilities.skills = Array.isArray(res[1]) ? res[1] : [];
      renderPlaybooks();
      renderSkills();
    }).catch(function () { /* 容错 */ });
  }

  function renderPlaybooks() {
    var sel = $('playbook-select');
    if (!sel) return;
    var prev = sel.value;
    sel.replaceChildren();
    var auto = document.createElement('option');
    auto.value = '';
    auto.textContent = '自动匹配';
    sel.appendChild(auto);
    var off = document.createElement('option');
    off.value = '__none__';
    off.textContent = '不用剧本';
    sel.appendChild(off);
    state.capabilities.playbooks.forEach(function (p) {
      var o = document.createElement('option');
      o.value = p.name || p.id || '';
      o.textContent = p.name || p.id || '未命名';
      o.title = p.description || '';
      sel.appendChild(o);
    });
    if (prev && (prev === '__none__' || prev === '' || state.capabilities.playbooks.some(function (p) {
      return (p.name || p.id || '') === prev;
    }))) {
      sel.value = prev;
    }
  }

  function skillsSummary() {
    if (state.skillsMode === 'auto') return '自动';
    if (state.skillsMode === 'none') return '0';
    return String(state.selectedSkills.length);
  }

  function setSkillsMenu(open) {
    var menu = $('skills-menu');
    if (!menu) return;
    menu.hidden = !open;
    var btn = $('btn-skills');
    if (btn) {
      btn.classList.toggle('on', !!open);
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    if (open) renderSkills();
  }

  function setSkillsMode(mode) {
    state.skillsMode = (mode === 'manual' || mode === 'none') ? mode : 'auto';
    if (state.skillsMode !== 'manual') state.selectedSkills = [];
    renderSkills();
  }

  function renderSkills() {
    var list = $('skills-list');
    var skills = state.capabilities.skills || [];
    if ($('skills-count')) $('skills-count').textContent = skillsSummary();
    if ($('skills-auto')) $('skills-auto').classList.toggle('active', state.skillsMode === 'auto');
    if ($('skills-none')) $('skills-none').classList.toggle('active', state.skillsMode === 'none');
    if (!list) return;
    var q = ((($('skills-search') || {}).value) || '').trim().toLowerCase();
    list.replaceChildren();
    if (!skills.length) {
      list.appendChild(D.el('div', 'empty-mini', '未发现技能'));
      return;
    }
    var shown = 0;
    skills.forEach(function (sk) {
      var name = sk.name || sk.id || '';
      if (q && ((name + ' ' + (sk.description || '')).toLowerCase().indexOf(q) < 0)) return;
      shown += 1;
      var row = D.el('button', 'skills-item' + (state.skillsMode === 'manual' && state.selectedSkills.indexOf(name) >= 0 ? ' on' : ''));
      row.type = 'button';
      row.setAttribute('role', 'option');
      row.title = sk.description || '';
      var box = D.el('span', 'skills-check', state.skillsMode === 'manual' && state.selectedSkills.indexOf(name) >= 0 ? '✓' : '');
      row.appendChild(box);
      var main = D.el('span', 'skills-item-main');
      main.appendChild(D.el('span', 'skills-item-name', name));
      if (sk.description) main.appendChild(D.el('span', 'skills-item-desc', sk.description));
      row.appendChild(main);
      row.addEventListener('click', function () {
        if (state.skillsMode !== 'manual') {
          state.skillsMode = 'manual';
          state.selectedSkills = [];
        }
        var i = state.selectedSkills.indexOf(name);
        if (i >= 0) state.selectedSkills.splice(i, 1); else state.selectedSkills.push(name);
        if (!state.selectedSkills.length) state.skillsMode = 'none';
        renderSkills();
      });
      list.appendChild(row);
    });
    if (!shown) list.appendChild(D.el('div', 'empty-mini', '没有匹配的技能'));
  }

  /* ================= 消息渲染 ================= */
  function sysNote(iconName, text) {
    var n = D.el('div', 'sys-note');
    var i = D.el('span', 'sn-ico');
    i.innerHTML = D.icons[iconName] || D.icons.info;
    n.appendChild(i);
    n.appendChild(D.el('span', '', text || ''));
    return n;
  }

  function newAssistant(sess) {
    var wrap = D.el('div', 'msg msg-assistant');
    var role = D.el('div', 'msg-role');
    role.appendChild(D.el('span', '', '助手'));
    role.appendChild(D.el('span', 'role-time', new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })));
    var col = D.el('div', 'md-body');
    wrap.appendChild(role);
    wrap.appendChild(col);
    sess.streamEl.appendChild(wrap);
    return { el: col, raw: '', finalized: false };
  }

  function ensureBuf(sess) {
    var b = sess.assistantBuf;
    if (!b || b.finalized) { b = newAssistant(sess); sess.assistantBuf = b; }
    return b;
  }

  function closeBuf(sess) {
    var b = sess.assistantBuf;
    if (!b) return;
    if (!b.finalized) {
      if (b.raw) b.el.innerHTML = D.renderMarkdown(b.raw);
      b.finalized = true;
    }
    sess.assistantBuf = null;
  }

  function appendUser(sess, text) {
    var empty = sess.streamEl.querySelector('.session-empty');
    if (empty) empty.remove();
    closeBuf(sess);
    var wrap = D.el('div', 'msg msg-user');
    var b = D.el('div', 'bubble');
    b.textContent = text;
    wrap.appendChild(b);
    sess.streamEl.appendChild(wrap);
  }

  function appendAssistant(sid, content) {
    var sess = getSession(sid);
    var b = newAssistant(sess);
    b.el.innerHTML = D.renderMarkdown(content || '');
    b.raw = content || '';
    b.finalized = true;
  }

  function appendError(sess, message) {
    if (typeof sess === 'string') sess = getSession(sess);
    var box = D.el('div', 'msg-error', '发生错误：' + (message || '未知错误'));
    if (state.lastPrompt) {
      var retry = D.el('button', 'btn-ghost msg-retry', '重试上次目标');
      retry.type = 'button';
      retry.addEventListener('click', function () {
        var input = $('input');
        if (input) { input.value = state.lastPrompt; input.focus(); }
      });
      box.appendChild(retry);
    }
    sess.streamEl.appendChild(box);
  }

  function maybeScroll(sess, isCurrent) {
    if (!isCurrent) return;
    var stream = $('stream');
    if (!stream) return;
    var near = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 140;
    if (near) stream.scrollTop = stream.scrollHeight;
  }

  /* ================= 工具卡片 ================= */
  function onToolCall(sess, d) {
    closeBuf(sess);
    var id = (d && d.id) || ('tc_' + Date.now() + '_' + Math.floor(Math.random() * 1000));
    var existing = sess.toolCards[id];
    if (existing) {
      existing.setRound(d.round != null ? d.round : sess.round, d.step != null ? d.step : sess.step);
      return existing;
    }
    var card = D.makeToolCard({
      id: id,
      name: d.name,
      arguments: d.arguments,
      inputSchema: d.inputSchema || d.schema,
      origin: d.origin,
      round: (d.round != null ? d.round : sess.round),
      step: (d.step != null ? d.step : sess.step),
      task_id: sess.taskId
    });
    sess.toolCards[id] = card;
    sess.streamEl.appendChild(card.el);
    sess.stats.toolCalls += 1;
    return card;
  }

  function onToolResult(sess, d) {
    var id = (d && (d.id || d.call_id)) || '';
    var card = sess.toolCards[id];
    if (!card) {
      card = D.makeToolCard({
        id: id || ('orphan_' + Date.now()),
        name: d.name,
        arguments: d.arguments || {},
        round: sess.round,
        step: sess.step,
        orphan: true,
        task_id: sess.taskId
      });
      sess.toolCards[id] = card;
      sess.streamEl.appendChild(card.el);
    }
    card.applyResult(d || {});
    sess.stats.toolDone += 1;
  }

  /* ================= SSE ================= */
  function openStream(sid, tid, afterSeq) {
    var sess = getSession(sid);
    var prev = sess.streams[tid];
    if (prev && prev.es) { prev.closed = true; try { prev.es.close(); } catch (e) { /* ignore */ } prev.es = null; }
    var st = {
      tid: tid,
      es: null,
      lastSeq: Number(afterSeq) || 0,
      finished: false,
      paused: false,
      closed: false,
      reconnectTimer: null
    };
    sess.streams[tid] = st;
    sess.taskId = tid;
    state.taskSession[tid] = sid;

    var url = '/api/tasks/' + enc(tid) + '/stream?after_seq=' + (st.lastSeq || 0);
    var es;
    try { es = new EventSource(url); } catch (e) { D.toast('无法建立事件流：' + e.message, 'error'); return; }
    st.es = es;
    setConn('ok');

    es.onopen = function () { setConn('ok'); };
    es.onmessage = function (m) {
      var ev = null;
      try { ev = JSON.parse(m.data); } catch (e) { return; }
      try { handleEvent(ev, sid, tid); } catch (err) { console.warn('[handleEvent]', err); }
    };
    es.onerror = function () {
      try { es.close(); } catch (e) { /* ignore */ }
      st.es = null;
      if (st.finished || st.paused || st.closed) return;
      setConn('reconnect');
      scheduleReconnect(sid, tid);
    };
    renderSessions();
  }

  function scheduleReconnect(sid, tid) {
    var sess = getSession(sid);
    var st = sess.streams[tid];
    if (!st || st.finished || st.paused || st.closed || st.reconnectTimer) return;
    st.reconnectTimer = setTimeout(function () {
      st.reconnectTimer = null;
      if (st.finished || st.paused || st.closed) return;
      openStream(sid, tid, st.lastSeq);
    }, 1500);
  }

  function finishStream(sess, st) {
    stopRun(st ? st.tid : null);
    if (st) {
      st.finished = true;
      st.closed = true;
      if (st.es) { try { st.es.close(); } catch (e) { /* ignore */ } st.es = null; }
      if (st.reconnectTimer) { clearTimeout(st.reconnectTimer); st.reconnectTimer = null; }
    }
    closeBuf(sess);
    setConn('ok');
    renderRightbar();
    renderSessions();
  }

  function handleEvent(ev, sid, tid) {
    if (!ev || typeof ev !== 'object') return;
    var name = ev.event || '';
    if (name === 'task_start' || name === 'task_done' || name === 'error' ||
        name === 'paused' || name === 'cancelled') {
      refreshActiveTasks();
    }
    var d = (ev.data && typeof ev.data === 'object') ? ev.data : {};
    var evTid = ev.task_id || tid;
    var mapped = state.taskSession[evTid] || state.taskSession[tid] || sid || state.currentSid;
    if (!mapped) return;
    var sess = getSession(mapped);
    var st = sess.streams[evTid] || null;
    if (st && typeof ev.seq === 'number' && ev.seq > (st.lastSeq || 0)) st.lastSeq = ev.seq;
    var isCurrent = (mapped === state.currentSid);

    switch (name) {
      case 'task_start': onTaskStart(sess, d); break;
      case 'round_start': onRoundStart(sess, d); break;
      case 'step_start': onStepStart(sess, d); break;
      case 'assistant_delta': onDelta(sess, d); break;
      case 'assistant_message': onMessage(sess, d); break;
      case 'tool_call': onToolCall(sess, d); break;
      case 'tool_result': onToolResult(sess, d); break;
      case 'route': onRoute(sess, d, isCurrent); break;
      case 'memory_used': onMemoryUsed(sess, d, isCurrent); break;
      case 'cache_hit': onCacheHit(sess, d, isCurrent); break;
      case 'approval_required': enqueueApproval(d, mapped, evTid); break;
      case 'approval_resolved': onApprovalResolved(d); break;
      case 'plan': onPlan(sess, d, isCurrent); break;
      case 'stage_done': onStageDone(sess, d, isCurrent); break;
      case 'subagent_start': onSubagentStart(sess, d); break;
      case 'subagent_done': onSubagentDone(sess, d); break;
      case 'worktree': onWorktree(sess, d, isCurrent); break;
      case 'tools_ready': onToolsReady(sess, d, isCurrent); break;
      case 'cost': onCost(sess, d, isCurrent); break;
      case 'memory': onMemory(sess, d); break;
      case 'paused': onPaused(sess, st, d, mapped); break;
      case 'cancelled': dismissApprovals(evTid); onTerminal(sess, st, 'cancelled'); break;
      case 'task_done': dismissApprovals(evTid); onTaskDone(sess, st, d, mapped); break;
      case 'error': dismissApprovals(evTid); onTaskError(sess, st, d); break;
      case 'heartbeat': break;
      default: break;
    }
    maybeScroll(sess, isCurrent);
  }

  /* ---------- 事件处理器 ---------- */
  function onTaskStart(sess, d) {
    closeBuf(sess);
    sess.sawMessage = false;
    startRun(state.currentSid || sess.id, sess.taskId, (d && d.title) || '任务运行中');
  }

  function onRoundStart(sess, d) {
    closeBuf(sess);
    sess.round = D.num(d.round);
    sess.step = D.num(d.step);
    var total = D.num(d.total_steps);
    if (state.activeRun && state.activeRun.sid === (sess.id || state.currentSid)) {
      state.activeRun.step = '第 ' + (d.round || '—') + ' 轮 · 第 ' + (d.step || '—') + ' 步';
      updateRunBar();
    }
    var label = '第 ' + (sess.round == null ? '—' : sess.round) + ' 轮 · 第 ' + (sess.step == null ? '—' : sess.step) + ' 步';
    if (total != null) label += ' / 共 ' + total + ' 步';
    // 单步骤任务不插轮次分隔线（右栏与运行条已有步骤信息）
    if (total == null || total > 1) {
      var mark = D.el('div', 'round-mark');
      mark.appendChild(D.el('span', '', label));
      sess.streamEl.appendChild(mark);
    }
  }

  function onStepStart(sess, d) {
    // 单步骤任务再打一条「步骤开始」只会制造噪音：任务开始那条已经说明了目标
    if (d && d.title && Array.isArray(sess.plan) && sess.plan.length > 1) {
      sess.streamEl.appendChild(sysNote('layers', '步骤开始 · ' + d.title));
    }
  }

  function onDelta(sess, d) {
    var text = (d && d.text != null) ? String(d.text) : '';
    if (!text) return;
    var b = ensureBuf(sess);
    b.raw += text;
    b.el.appendChild(document.createTextNode(text));
  }

  function onMessage(sess, d) {
    var content = (d && d.content != null) ? String(d.content) : '';
    var b = sess.assistantBuf;
    if (!b || b.finalized) b = newAssistant(sess);
    b.el.innerHTML = D.renderMarkdown(content);
    b.raw = content;
    b.finalized = true;
    sess.assistantBuf = null;
    sess.sawMessage = true;
  }

  function onPlan(sess, d, isCurrent) {
    var steps = Array.isArray(d.steps) ? d.steps : (Array.isArray(d) ? d : []);
    sess.plan = steps;
    if (isCurrent) renderRightbar();
  }

  function onStageDone(sess, d, isCurrent) {
    if (!Array.isArray(sess.plan)) sess.plan = [];
    var idx = D.num(d.index);
    if (idx != null) {
      for (var i = 0; i < sess.plan.length; i++) {
        if (D.num(sess.plan[i].index) === idx) {
          sess.plan[i].status = 'done';
          if (d.output) sess.plan[i].output = d.output;
        }
      }
    }
    if (d.title) sess.streamEl.appendChild(sysNote('check', '步骤完成 · ' + d.title));
    if (isCurrent) renderRightbar();
  }

  function onSubagentStart(sess, d) {
    var card = D.el('div', 'subagent-card');
    var title = D.el('div', 'sa-title');
    title.innerHTML = D.icons.layers;
    title.appendChild(D.el('span', '', '子代理 · ' + (d.agent || 'agent')));
    card.appendChild(title);
    card.appendChild(D.el('div', 'sa-body', d.task || ''));
    sess.streamEl.appendChild(card);
    if (!sess.subagents) sess.subagents = {};
    sess.subagents[d.agent || 'agent'] = card;
  }

  function onSubagentDone(sess, d) {
    if (!sess.subagents) sess.subagents = {};
    var key = d.agent || 'agent';
    var card = sess.subagents[key];
    if (!card) {
      card = D.el('div', 'subagent-card');
      card.appendChild(D.el('div', 'sa-title', '子代理 · ' + key));
      card.appendChild(D.el('div', 'sa-body'));
      sess.streamEl.appendChild(card);
      sess.subagents[key] = card;
    }
    var body = card.querySelector('.sa-body');
    if (body) body.textContent = d.report || '（已完成）';
    var tspan = card.querySelector('.sa-title span');
    if (tspan) tspan.textContent = '子代理 · ' + key + ' · 完成';
  }

  function onWorktree(sess, d, isCurrent) {
    var path = (d && d.path) || '';
    if (!path) return;  // 未指定隔离项目时不产生 worktree，不提示
    sess.worktree = path;
    D.toast('Worktree 就绪' + (d && d.reused ? '（复用）' : ''), 'success');
    if (isCurrent) renderRightbar();
  }

  function onToolsReady(sess, d, isCurrent) {
    sess.stats.toolsReady = D.num(d.count) || 0;
    if (isCurrent) renderRightbar();
  }

  function onCost(sess, d, isCurrent) {
    sess.cost = (d && d.cost) ? d.cost : (d || {});
    if (state.activeRun && state.activeRun.sid === (sess.id || state.currentSid)) {
      state.activeRun.cost = Number(sess.cost.usd || 0);
      updateRunBar();
    }
    if (isCurrent) renderRightbar();
  }

  function onMemory(sess, d) {
    state.memoryDirty = true;
    var dot = $('memory-dot');
    if (dot) dot.hidden = false;
    D.toast('已写入记忆：' + ((d && d.path) || ''), 'success');
    if (state.view === 'memory') loadMemory();
  }

  function onPaused(sess, st, d, sid) {
    closeBuf(sess);
    stopRun(st ? st.tid : sess.taskId);
    var tid = st ? st.tid : sess.taskId;
    if (st) {
      st.paused = true;
      st.finished = true;
      if (st.es) { try { st.es.close(); } catch (e) { /* ignore */ } st.es = null; }
    }
    var bar = D.el('div', 'paused-bar');
    var ico = D.el('span', 'sn-ico');
    ico.innerHTML = D.icons.pause;
    bar.appendChild(ico);
    bar.appendChild(D.el('span', '', '等待确认' + ((d && d.reason) ? '：' + d.reason : '') + '（已暂停）'));
    bar.appendChild(D.el('span', 'row-gap'));
    var btn = D.el('button', 'btn-primary', '继续');
    btn.type = 'button';
    btn.addEventListener('click', function () { resumeTask(sid, tid, btn); });
    bar.appendChild(btn);
    sess.streamEl.appendChild(bar);
    renderSessions();
  }

  function resumeTask(sid, tid, btn) {
    if (!tid) { D.toast('无法继续：缺少任务 id', 'error'); return; }
    if (btn) { btn.disabled = true; btn.textContent = '继续中…'; }
    api('/api/tasks/' + enc(tid) + '/resume', { method: 'POST' }).then(function () {
      var sess = getSession(sid);
      var st = sess.streams[tid];
      var seq = st ? (st.lastSeq || 0) : 0;
      if (st) { st.paused = false; st.finished = false; st.closed = false; st.reconnectTimer = null; }
      if (btn && btn.parentNode) btn.parentNode.removeChild(btn.parentNode);
      openStream(sid, tid, seq);
      D.toast('已继续运行', 'success');
      renderSessions();
    }).catch(function (e) {
      if (btn) { btn.disabled = false; btn.textContent = '继续'; }
      D.toast('继续失败：' + e.message, 'error');
    });
  }

  function onTaskDone(sess, st, d, sid) {
    closeBuf(sess);
    var final = (d && d.final) ? String(d.final) : '';
    if (final && !sess.sawMessage && !sess.streamEl.querySelector('.msg-assistant')) {
      appendAssistant(sid, final);
      sess.sawMessage = true;
    }
    finishStream(sess, st);
  }

  function onTaskError(sess, st, d) {
    closeBuf(sess);
    appendError(sess, (d && d.message) || '任务执行出错');
    finishStream(sess, st);
  }

  function onTerminal(sess, st, kind) {
    closeBuf(sess);
    sess.streamEl.appendChild(sysNote('x', kind === 'cancelled' ? '任务已取消' : '任务结束'));
    stopRun(st ? st.tid : sess.taskId);
    finishStream(sess, st);
  }

  /* ================= 审批 ================= */
  function enqueueApproval(d, sid, tid) {
    if (!d || !d.id) return;
    state.approvalQueue.push({
      id: d.id,
      tool: d.tool || 'unknown',
      arguments: d.arguments || {},
      reason: d.reason || '',
      sid: sid,
      tid: tid || ''
    });
    if (!state.activeApproval) showNextApproval();
  }

  function showNextApproval() {
    var a = state.approvalQueue.shift() || null;
    state.activeApproval = a;
    var modal = $('approval-modal'), backdrop = $('approval-backdrop');
    if (!a) {
      if (modal) modal.hidden = true;
      if (backdrop) backdrop.hidden = true;
      return;
    }
    var risk = approvalRisk(a);
    var session = findSession(a.sid);
    var wsPath = (session && session.workspace) || (currentWorkspace() && currentWorkspace().path) || '';
    if ($('ap-tool')) $('ap-tool').textContent = a.tool;
    if ($('ap-tool-sub')) {
      $('ap-tool-sub').textContent = '会话「' + ((session && session.title) || '未知') + '」 · 工作区 ' +
        (wsPath || '未记录');
    }
    if ($('ap-risk')) {
      $('ap-risk').textContent = '风险 · ' + (risk.level === 'high' ? '高' : (risk.level === 'mid' ? '中' : '低'));
      $('ap-risk').className = 'ap-risk' + (risk.level === 'high' ? ' high' : '');
    }
    if ($('ap-risk-text')) $('ap-risk-text').textContent = risk.text;
    var pre = $('ap-args');
    if (pre) pre.textContent = JSON.stringify(a.arguments || {}, null, 2);
    if ($('ap-reason')) $('ap-reason').textContent = a.reason || '（Agent 未说明原因）';
    var q = $('ap-queue');
    if (q) q.textContent = state.approvalQueue.length ? ('还有 ' + state.approvalQueue.length + ' 个待审批') : '';
    var ids = ['ap-deny', 'ap-once', 'ap-always'];
    ids.forEach(function (id) { var b = $(id); if (b) b.disabled = false; });
    var always = $('ap-always');
    if (always) {
      var blocked = risk.level === 'high';
      always.disabled = blocked;
      always.textContent = blocked ? '高风险不可常驻' : '本会话始终允许';
      always.title = blocked ? '参数含删除 / 提权 / 外部下载等动作，不能一键常驻' : '';
    }
    renderRightbar();
    if (modal) modal.hidden = false;
    if (backdrop) backdrop.hidden = false;
    var target = risk.level === 'high' ? $('ap-deny') : $('ap-once');
    if (target) setTimeout(function () { try { target.focus(); } catch (e) { /* ignore */ } }, 60);
  }

  function approvalRisk(a) {
    var tool = String((a && a.tool) || '').toLowerCase();
    var args = '';
    try { args = JSON.stringify((a && a.arguments) || {}).toLowerCase(); } catch (e) { args = ''; }
    if (/rm\s|rm$|sudo|chmod|chown|mkfs|dd\b|shutdown|reboot|kill|pkill|curl|wget|npm\s+install|pip\s+install|>\s*\/|\|\s*sh/.test(args)) {
      return { level: 'high', text: '参数包含删除 / 提权 / 外部下载等不可逆操作，先确认目录与影响范围' };
    }
    if (/run_command|interpreter|shell/.test(tool)) {
      return { level: 'mid', text: '会在工作区内执行命令；只读命令可直接批准' };
    }
    if (/write|edit|create|delete|move|rename|patch/.test(tool)) {
      return { level: 'mid', text: '会改动工作区文件；确认路径无误再批准' };
    }
    return { level: 'low', text: '常规工具调用，可先查看参数' };
  }

  function dismissApprovals(tid) {
    // 只清理该任务（或该会话）的审批；其它任务仍在等待，不能被一起清空
    if (tid) {
      state.approvalQueue = state.approvalQueue.filter(function (a) { return a.tid !== tid; });
      if (state.activeApproval && state.activeApproval.tid !== tid) return; // 当前这条属于别的任务
      state.activeApproval = null;
    } else {
      state.approvalQueue = [];
      state.activeApproval = null;
    }
    showNextApproval();
    renderRightbar();
  }

  function resolveApproval(status, remember) {
    var a = state.activeApproval;
    if (!a) return;
    var ids = ['ap-deny', 'ap-once', 'ap-always'];
    ids.forEach(function (id) { var b = $(id); if (b) b.disabled = true; });
    api('/api/approvals/' + enc(a.id), {
      method: 'POST',
      body: JSON.stringify({ status: status, remember: !!remember })
    }).then(function () {
      var msg = status === 'denied' ? '已拒绝该调用' : (status === 'always' ? '本会话已允许该工具' : '已批准本次调用');
      D.toast(msg, status === 'denied' ? 'warn' : 'success');
      state.activeApproval = null;
      showNextApproval();
    }).catch(function (e) {
      D.toast('审批失败：' + e.message, 'error');
      ids.forEach(function (id) { var b = $(id); if (b) b.disabled = false; });
    });
  }

  function onApprovalResolved(d) {
    if (state.activeApproval && d && state.activeApproval.id === d.id) {
      state.activeApproval = null;
      showNextApproval();
    }
  }

  /* ================= 右栏 ================= */
  function plainPreview(text, n) {
    var s = String(text == null ? '' : text);
    s = s.replace(/```[\s\S]*?```/g, ' ');
    s = s.replace(/[|#*_>`-]{2,}/g, ' ').replace(/[|#*_>`]+/g, ' ');
    s = s.replace(/\s+/g, ' ').trim();
    return s.length > n ? s.slice(0, n) + '…' : s;
  }

  function planIcon(st) {
    if (st === 'done') return '✓';
    if (st === 'running') return '◐';
    if (st === 'failed') return '✗';
    if (st === 'skipped') return '–';
    return '○';
  }
  function fmtUsd(v) {
    var n = Number(v);
    if (!Number.isFinite(n)) return '$0.0000';
    return '$' + n.toFixed(4);
  }
  function fmtInt(v) {
    var n = Number(v);
    if (v == null || !Number.isFinite(n)) return '—';
    return n.toLocaleString('en-US');
  }
  function renderStats(id, rows) {
    var box = $(id);
    if (!box) return;
    box.replaceChildren();
    rows.forEach(function (r) {
      var cell = D.el('div', 'stat-cell');
      cell.appendChild(D.el('div', 'k', r[0]));
      cell.appendChild(D.el('div', 'v', String(r[1])));
      box.appendChild(cell);
    });
  }

  function renderRightbar() {
    var sess = getSession(state.currentSid || '__none__');
    var rt = runtimeOf(sess);
    var waiting = !!state.activeApproval;
    if ($('rb-status')) {
      var label = waiting ? '等待批准' : (rt === 'running' ? '运行中' : (rt === 'paused' ? '已暂停' : '空闲'));
      $('rb-status').textContent = label;
      $('rb-status').className = 'rb-status' + (waiting ? ' wait' : '');
    }
    var plan = Array.isArray(sess.plan) ? sess.plan : [];
    var hasRun = !!(plan.length || sess.cost || sess.taskId ||
      (sess.stats && (sess.stats.toolCalls || sess.stats.toolReady || sess.stats.toolsReady)));
    ['rb-plan', 'rb-cost', 'rb-tools'].forEach(function (id) {
      var node = $(id);
      if (node) node.hidden = !hasRun;
    });
    if ($('rb-empty')) $('rb-empty').hidden = hasRun;
    var total = plan.length, done = 0;
    plan.forEach(function (p) { if (p.status === 'done') done += 1; });
    var pct = total ? Math.round((done / total) * 100) : 0;
    if ($('plan-progress-text')) $('plan-progress-text').textContent = done + ' / ' + total + ' 步';
    if ($('plan-progress-pct')) $('plan-progress-pct').textContent = pct + '%';
    if ($('plan-progress-bar')) $('plan-progress-bar').style.width = pct + '%';

    var stepsBox = $('plan-steps');
    if (stepsBox) {
      stepsBox.replaceChildren();
      if (!total) {
        stepsBox.appendChild(D.el('div', 'empty-mini', '暂无计划'));
      } else {
        plan.forEach(function (p, i) {
          var st = p.status || 'pending';
          var row = D.el('div', 'plan-step');
          row.appendChild(D.el('span', 'ps-icon st-' + st, planIcon(st)));
          var col = D.el('div', '');
          col.appendChild(D.el('div', 'ps-title', p.title || ('步骤 ' + (i + 1))));
          if (p.output) col.appendChild(D.el('div', 'ps-output', plainPreview(p.output, 90)));
          row.appendChild(col);
          stepsBox.appendChild(row);
        });
      }
    }

    var cost = sess.cost || {};
    renderStats('cost-grid', [
      ['花费 USD', fmtUsd(cost.usd)],
      ['Tokens', fmtInt(cost.total_tokens)],
      ['调用', fmtInt(cost.calls)],
      ['预算', cost.budget_usd ? fmtUsd(cost.budget_usd) : '不限']
    ]);
    renderStats('tool-stats', [
      ['工具调用', fmtInt(sess.stats.toolCalls)],
      ['已完成', fmtInt(sess.stats.toolDone)],
      ['可用工具', fmtInt(sess.stats.toolsReady)],
      ['轮次', sess.round == null ? '—' : String(sess.round)]
    ]);

    var wsec = $('worktree-section');
    if (wsec) {
      if (sess.worktree) {
        wsec.hidden = false;
        if ($('worktree-path')) $('worktree-path').textContent = sess.worktree;
      } else {
        wsec.hidden = true;
      }
    }
  }

  /* ================= 发送 ================= */
  function setSending(on) {
    state.sending = !!on;
    var btn = $('btn-send');
    if (btn) {
      btn.classList.toggle('sending', state.sending);
      var label = $('send-label');
      if (label) label.textContent = state.sending ? '发送中…' : '发送';
    }
    if (!on) syncSendBtn();
  }

  function ensureSessionTitle(sid, text) {
    var s = findSession(sid);
    var title = text ? text.slice(0, 30) : '';
    if (!s || !title) return;
    if ((s.title || '') !== '新会话') return;
    api('/api/sessions/' + enc(sid), { method: 'PATCH', body: JSON.stringify({ title: title }) })
      .then(function (upd) {
        s.title = (upd && upd.title) ? upd.title : title;
        renderSessions();
      }).catch(function () { /* 命名失败不影响任务 */ });
  }

  /* ================= 输入框 / 命令：/ 指定剧本或技能 ================= */
  var slashState = { open: false, index: 0, start: 0, items: [] };

  function findPlaybookByName(name) {
    var key = String(name || '').toLowerCase();
    var list = state.capabilities.playbooks || [];
    for (var i = 0; i < list.length; i++) {
      if (String(list[i].name || list[i].id || '').toLowerCase() === key) return list[i].name || list[i].id;
    }
    return null;
  }

  function findSkillByName(name) {
    var key = String(name || '').toLowerCase();
    var list = state.capabilities.skills || [];
    for (var i = 0; i < list.length; i++) {
      if (String(list[i].name || list[i].id || '').toLowerCase() === key) return list[i].name || list[i].id;
    }
    return null;
  }

  function parseSlash(raw) {
    var text = String(raw || '');
    var playbook = null;
    var skills = [];
    var noPlaybook = false;
    var noSkills = false;
    var fresh = false;
    var out = text.replace(/(^|[\s])[\/]([^\s]+)/g, function (all, lead, token) {
      var name = token;
      var lower = name.toLowerCase();
      if (lower === 'fresh' || lower === '重新调查' || lower === '重新查') {
        fresh = true;
        return lead;
      }
      if (lower === 'no-playbook' || lower === 'none-playbook' || name === '不用剧本' || name === '无剧本') {
        noPlaybook = true;
        return lead;
      }
      if (lower === 'no-skills' || lower === 'none-skills' || name === '不用技能' || name === '无技能') {
        noSkills = true;
        return lead;
      }
      var explicitPb = name.indexOf('p:') === 0 ? name.slice(2) : '';
      var explicitSk = name.indexOf('s:') === 0 ? name.slice(2) : '';
      if (explicitPb) {
        var pb = findPlaybookByName(explicitPb);
        if (pb) { playbook = pb; return lead; }
        return all;
      }
      if (explicitSk) {
        var sk = findSkillByName(explicitSk);
        if (sk && skills.indexOf(sk) < 0) skills.push(sk);
        return sk ? lead : all;
      }
      var hitPb = findPlaybookByName(name);
      if (hitPb) { playbook = hitPb; return lead; }
      var hitSk = findSkillByName(name);
      if (hitSk) { if (skills.indexOf(hitSk) < 0) skills.push(hitSk); return lead; }
      return all; // 不认识的斜杠词保留给 Agent，不吞掉
    });
    return {
      text: out.replace(/[ \t]{2,}/g, ' ').replace(/\n{3,}/g, '\n\n').trim(),
      playbook: playbook,
      skills: skills,
      noPlaybook: noPlaybook,
      noSkills: noSkills,
      fresh: fresh
    };
  }

  function slashCandidates(query) {
    var q = String(query || '').toLowerCase();
    var extras = [
      { kind: 'option', name: '不用剧本', token: '/no-playbook', desc: '本次不套剧本，让 Agent 自己规划', keywords: 'no-playbook 不用 无 剧本' },
      { kind: 'option', name: '不用技能', token: '/no-skills', desc: '本次不注入任何技能', keywords: 'no-skills 不用 无 技能' },
      { kind: 'option', name: '重新调查', token: '/fresh', desc: '跳过答案缓存，重新执行', keywords: 'fresh 重新 调查 缓存' }
    ].filter(function (it) {
      if (!q) return true;
      return (it.name + ' ' + it.keywords).toLowerCase().indexOf(q) >= 0;
    });
    function pick(list, kind, capacity) {
      var out = [];
      (list || []).forEach(function (item) {
        if (out.length >= capacity) return;
        var name = item.name || item.id || '';
        if (!name) return;
        if (q && (name + ' ' + (item.description || '')).toLowerCase().indexOf(q) < 0) return;
        out.push({ kind: kind, name: name, desc: item.description || '' });
      });
      return out;
    }
    var rest = pick(state.capabilities.playbooks, 'playbook', q ? 8 : 6)
      .concat(pick(state.capabilities.skills, 'skill', q ? 8 : 6));
    return extras.concat(rest).slice(0, 16);
  }

  function renderSlashMenu() {
    var menu = $('slash-menu');
    if (!menu) return;
    menu.replaceChildren();
    if (!slashState.items.length) {
      menu.appendChild(D.el('div', 'slash-empty', '没有匹配的剧本或技能'));
      return;
    }
    slashState.items.forEach(function (it, i) {
      var row = D.el('button', 'slash-item' + (i === slashState.index ? ' active' : ''));
      row.type = 'button';
      var kindLabel = it.kind === 'playbook' ? '剧本' : (it.kind === 'skill' ? '技能' : '选项');
      row.appendChild(D.el('span', 'slash-kind', kindLabel));
      row.appendChild(D.el('span', 'slash-name', it.name));
      if (it.desc) row.appendChild(D.el('span', 'slash-desc', it.desc.slice(0, 60)));
      row.addEventListener('mousedown', function (e) {
        e.preventDefault();
        insertSlash(it);
      });
      menu.appendChild(row);
    });
  }

  function openSlash(query, start) {
    slashState.items = slashCandidates(query);
    slashState.start = start;
    slashState.index = Math.min(slashState.index, Math.max(0, slashState.items.length - 1));
    slashState.open = true;
    var menu = $('slash-menu');
    if (menu) menu.hidden = false;
    renderSlashMenu();
  }

  function closeSlash() {
    slashState.open = false;
    var menu = $('slash-menu');
    if (menu) menu.hidden = true;
  }

  function insertSlash(item) {
    var input = $('input');
    if (!input) return;
    var value = input.value || '';
    var cursor = input.selectionStart == null ? value.length : input.selectionStart;
    var before = value.slice(0, slashState.start);
    var after = value.slice(cursor);
    // 剧本用 /name（最自然），技能用 /s:name 避免与同名剧本冲突
    var token = item.kind === 'option'
      ? (item.token + ' ')
      : ((item.kind === 'skill' ? '/s:' : '/') + item.name + ' ');
    input.value = before + token + after.replace(/^\s+/, '');
    var pos = (before + token).length;
    try { input.setSelectionRange(pos, pos); } catch (e) { /* ignore */ }
    closeSlash();
    input.focus();
  }

  function updateSlashMenu() {
    var input = $('input');
    if (!input) return;
    var cursor = input.selectionStart == null ? (input.value || '').length : input.selectionStart;
    var before = (input.value || '').slice(0, cursor);
    var match = /(?:^|[\s])\/([^\s]*)$/.exec(before);
    if (!match) { closeSlash(); return; }
    openSlash(match[1], cursor - match[1].length - 1);
  }

  function sendMessage() {
    var ws = currentWorkspace();
    if (!ws) { D.toast('请先选择一个工作区', 'warn'); return; }
    var input = $('input');
    if (!input) return;
    var parsed = parseSlash(input.value || '');
    var text = parsed.text;
    if (!text) {
      D.toast('先写一个目标', 'warn');
      input.focus();
      return;
    }
    input.value = '';
    closeSlash();
    state.lastPrompt = text;
    setSending(true);

    var shown = false;
    function showUser(sess) {
      if (shown) return;
      shown = true;
      appendUser(sess, text);
    }

    var ensure = state.currentSid
      ? Promise.resolve(state.currentSid)
      : createSession(ws, text.slice(0, 30)).then(function (s) { return s ? s.id : null; });

    ensure.then(function (realSid) {
      // 剧本/技能只在 prompt 里用 / 指定；没指定就交给后端自动匹配
      var playbook = parsed.noPlaybook ? '__none__' : (parsed.playbook || null);
      var skills;
      if (parsed.noSkills) skills = ['__none__'];
      else if (parsed.skills.length) skills = parsed.skills.slice();
      else if (Array.isArray(state.selectedSkills) && state.selectedSkills.length) skills = state.selectedSkills.slice();
      else skills = [];
      var body = {
        prompt: text,
        mode: state.currentMode,
        workspace: ws.path || '',
        playbook: playbook,
        skills: skills,
        fresh: !!parsed.fresh
      };
      if (realSid) body.session_id = realSid;
      return api('/api/chat', { method: 'POST', body: JSON.stringify(body) }).then(function (task) {
        if (!task || !task.id) throw new Error('未返回任务 id');
        var target = task.session_id || realSid || '__none__';
        ensureSessionTitle(target, text);
        var targetSess = getSession(target);
        showUser(targetSess);
        targetSess.sawMessage = false;
        state.taskSession[task.id] = target;
        if (!realSid) {
          return refreshSessions().then(function () {
            if (findSession(target)) selectSession(target, false);
            openStream(target, task.id, 0);
            renderSessions();
            maybeScroll(getSession(target), true);
          });
        }
        if (target !== state.currentSid && findSession(target)) selectSession(target, false);
        openStream(target, task.id, 0);
        renderSessions();
        maybeScroll(targetSess, target === state.currentSid);
      });
    }).catch(function (e) {
      D.toast('发送失败：' + e.message, 'error');
      var s2 = getSession(state.currentSid || '__none__');
      showUser(s2);
      maybeScroll(s2, true);
      appendError(s2, '发送失败：' + e.message);
    }).then(function () {
      setSending(false);
    });
  }

  function syncCancelBtn() {
    // 停止入口只保留运行条上的「停止」，避免输入区与运行条两处重复
    var btn = $('btn-cancel-task');
    if (btn) btn.hidden = true;
  }

  function cancelCurrent() {
    var sess = getSession(state.currentSid || '__none__');
    var tid = null;
    Object.keys(sess.streams).forEach(function (k) {
      var st = sess.streams[k];
      if (st && !st.finished) tid = k;
    });
    if (!tid) tid = sess.taskId;
    if (!tid) { D.toast('没有运行中的任务', 'warn'); return; }
    api('/api/tasks/' + enc(tid) + '/cancel', { method: 'POST' }).then(function () {
      D.toast('已请求取消任务', 'success');
    }).catch(function (e) { D.toast('取消失败：' + e.message, 'error'); });
  }

  /* ================= 确认模态 ================= */
  var confirmCb = null;
  function askConfirm(title, text, onOk) {
    confirmCb = (typeof onOk === 'function') ? onOk : null;
    if ($('confirm-title')) $('confirm-title').textContent = title || '确认操作';
    if ($('confirm-text')) $('confirm-text').textContent = text || '';
    if ($('confirm-modal')) $('confirm-modal').hidden = false;
    if ($('confirm-backdrop')) $('confirm-backdrop').hidden = false;
  }
  function closeConfirm() {
    if ($('confirm-modal')) $('confirm-modal').hidden = true;
    if ($('confirm-backdrop')) $('confirm-backdrop').hidden = true;
    confirmCb = null;
  }
  function onConfirmOk() {
    var cb = confirmCb;
    closeConfirm();
    if (cb) { try { cb(); } catch (e) { console.warn(e); } }
  }

  /* ================= 设置抽屉 ================= */
  function setNavActive(view) {
    var btns = document.querySelectorAll('#nav button');
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].dataset.view === view);
    }
  }

  function openDrawer() {
    state._lastView = state.view;
    fillSettings();
    renderCfgWorkspaces();
    if ($('drawer-backdrop')) $('drawer-backdrop').hidden = false;
    if ($('settings-drawer')) $('settings-drawer').hidden = false;
    setNavActive('settings');
  }
  function closeDrawer(force) {
    if (!force && state.settingsDirty) {
      askConfirm('设置尚未保存', '改动尚未保存，关闭会丢失。确定关闭吗？', function () {
        state.settingsDirty = false;
        closeDrawer(true);
      });
      return;
    }
    if ($('drawer-backdrop')) $('drawer-backdrop').hidden = true;
    if ($('settings-drawer')) $('settings-drawer').hidden = true;
    setNavActive(state.view);
  }

  function markSettingsDirty() {
    if (state.settingsDirty) return;
    state.settingsDirty = true;
    if ($('cfg-save-hint')) $('cfg-save-hint').textContent = '有未保存的修改';
    var btn = $('btn-save-config');
    if (btn) btn.textContent = '保存设置 •';
  }

  function clearSettingsDirty() {
    state.settingsDirty = false;
    if ($('cfg-save-hint')) $('cfg-save-hint').textContent = '';
    var btn = $('btn-save-config');
    if (btn) btn.textContent = '保存设置';
  }

  function renderProviderCards() {
    var box = $('cfg-provider-cards');
    if (!box) return;
    var cards = box.querySelectorAll('.provider-card');
    for (var i = 0; i < cards.length; i++) {
      cards[i].classList.toggle('active', cards[i].getAttribute('data-provider') === state.llmProvider);
      cards[i].setAttribute('aria-checked', cards[i].getAttribute('data-provider') === state.llmProvider ? 'true' : 'false');
    }
  }

  function renderModelList(provider) {
    var list = $('cfg-model-list');
    if (!list) return;
    list.replaceChildren();
    var preset = LLM_PRESETS[provider] || LLM_PRESETS.openai;
    preset.models.forEach(function (name) {
      var opt = document.createElement('option');
      opt.value = name;
      list.appendChild(opt);
    });
    var input = $('cfg-model');
    if (input) input.placeholder = preset.models[0] || '模型名称';
  }

  function selectProvider(provider) {
    if (!LLM_PRESETS[provider]) return;
    var prev = state.llmProvider;
    if (!state.llmBases) state.llmBases = {};
    var baseInput = $('cfg-base-url');
    if (baseInput) {
      // 切协议时记住每个协议用过的地址；新协议没记录过就用它的默认地址
      state.llmBases[prev] = (baseInput.value || '').trim();
      baseInput.value = state.llmBases[provider] || LLM_PRESETS[provider].base;
    }
    if (!state.llmModels) state.llmModels = {};
    var modelInput = $('cfg-model');
    if (modelInput) {
      state.llmModels[prev] = (modelInput.value || '').trim();
      modelInput.value = state.llmModels[provider] || LLM_PRESETS[provider].models[0];
    }
    state.llmProvider = provider;
    setVal('cfg-api-key', '');
    renderProviderCards();
    renderModelList(provider);
    markSettingsDirty();
    if ($('cfg-test-result')) { $('cfg-test-result').textContent = ''; $('cfg-test-result').className = 'cfg-test-result'; }
  }

  function fillSettings() {
    var cfg = state.config || {};
    var llm = cfg.llm || {};
    var ex = cfg.execution || {};
    state.llmProvider = llm.provider || (String(llm.base_url || '').indexOf('anthropic') >= 0 ? 'anthropic' : 'openai');
    state.llmBases = {};
    state.llmModels = {};
    Object.keys(LLM_PRESETS).forEach(function (k) {
      state.llmBases[k] = LLM_PRESETS[k].base;
      state.llmModels[k] = LLM_PRESETS[k].models[0];
    });
    state.llmBases[state.llmProvider] = llm.base_url || LLM_PRESETS[state.llmProvider].base;
    state.llmModels[state.llmProvider] = llm.model || LLM_PRESETS[state.llmProvider].models[0];
    renderProviderCards();
    renderModelList(state.llmProvider);
    setVal('cfg-base-url', llm.base_url || (LLM_PRESETS[state.llmProvider] || LLM_PRESETS.openai).base);
    setVal('cfg-model', state.llmModels[state.llmProvider] || '');
    setVal('cfg-api-key', '');
    var keyInput = $('cfg-api-key');
    if (keyInput) keyInput.placeholder = llm.api_key_set ? (llm.api_key || '已设置（留空不改）') : '尚未设置';
    if ($('cfg-key-hint')) {
      $('cfg-key-hint').textContent = llm.api_key_set
        ? ('当前密钥：' + (llm.api_key || '已设置') + '，留空表示不修改')
        : '尚未配置 API Key；Anthropic 使用 x-api-key，OpenAI 兼容接口使用 Bearer';
    }
    setVal('cfg-mode', ex.mode || 'auto');
    setVal('cfg-max-rounds', ex.max_rounds != null ? ex.max_rounds : 12);
    setVal('cfg-max-concurrency', ex.max_concurrency != null ? ex.max_concurrency : 3);
    setVal('cfg-budget', ex.budget_usd != null ? ex.budget_usd : 0);
    setVal('cfg-approval', ex.approval || 'sensitive');
    if ($('cfg-test-result')) { $('cfg-test-result').textContent = ''; $('cfg-test-result').className = 'cfg-test-result'; }
    clearSettingsDirty();
  }

  function saveSettings() {
    var patch = {
      llm: {
        provider: state.llmProvider,
        base_url: val('cfg-base-url').trim(),
        model: val('cfg-model').trim()
      },
      execution: {
        mode: (($('cfg-mode') || {}).value || 'auto'),
        max_rounds: Math.max(1, parseInt((($('cfg-max-rounds') || {}).value), 10) || 12),
        max_concurrency: Math.max(1, parseInt((($('cfg-max-concurrency') || {}).value), 10) || 3),
        budget_usd: Math.max(0, parseFloat((($('cfg-budget') || {}).value)) || 0),
        approval: (($('cfg-approval') || {}).value || 'sensitive')
      }
    };
    var key = ((($('cfg-api-key') || {}).value) || '').trim();
    if (key) patch.llm.api_key = key;
    var btn = $('btn-save-config');
    if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
    api('/api/config', { method: 'POST', body: JSON.stringify(patch) }).then(function (cfg) {
      if (cfg) state.config = cfg;
      fillSettings();
      updateModelBadge();
      state.settingsDirty = false;
      if ($('cfg-save-hint')) $('cfg-save-hint').textContent = '已保存 ' + new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
      var saveBtn = $('btn-save-config');
      if (saveBtn) saveBtn.textContent = '保存设置';
      D.toast('设置已保存', 'success');
    }).catch(function (e) {
      D.toast('保存失败：' + e.message, 'error');
    }).then(function () {
      if (btn) { btn.disabled = false; btn.textContent = '保存设置'; }
    });
  }

  function testLLM() {
    var out = $('cfg-test-result');
    var btn = $('btn-llm-test');
    var payload = {
      provider: state.llmProvider,
      base_url: val('cfg-base-url').trim(),
      model: val('cfg-model').trim()
    };
    var key = val('cfg-api-key').trim();
    if (key) payload.api_key = key;
    if (out) { out.className = 'cfg-test-result'; out.textContent = '正在连接…'; }
    if (btn) { btn.disabled = true; btn.textContent = '测试中…'; }
    api('/api/llm/health', { method: 'POST', body: JSON.stringify(payload) }).then(function (r) {
      if (r && r.reachable) {
        if (out) {
          out.className = 'cfg-test-result ok';
          out.textContent = '连接正常' + (r.models && r.models.length ? (' · 发现 ' + r.models.length + ' 个模型') : (r.model ? (' · ' + r.model) : ''));
        }
      } else if (out) {
        out.className = 'cfg-test-result bad';
        out.textContent = '连接失败：' + ((r && r.error) || '未知错误');
      }
    }).catch(function (e) {
      if (out) { out.className = 'cfg-test-result bad'; out.textContent = '连接失败：' + e.message; }
    }).then(function () {
      if (btn) { btn.disabled = false; btn.textContent = '测试连接'; }
    });
  }

  function renderCfgWorkspaces() {
    var box = $('cfg-workspaces');
    if (!box) return;
    box.replaceChildren();
    state.workspaces.forEach(function (w) {
      var item = D.el('div', 'cfg-ws-item');
      item.appendChild(D.el('span', '', w.name || '未命名'));
      item.appendChild(D.el('span', 'cw-path', w.path || ''));
      if ((w.id || '') !== 'default') {
        var del = D.el('button', 'src-del');
        del.type = 'button';
        del.title = '移除';
        del.innerHTML = D.icons.trash;
        del.addEventListener('click', function () { removeWorkspace(w); });
        item.appendChild(del);
      }
      box.appendChild(item);
    });
  }

  function addWorkspaceFromSettings() {
    var path = ((($('cfg-ws-path') || {}).value) || '').trim();
    var name = ((($('cfg-ws-name') || {}).value) || '').trim();
    if (!path) { D.toast('请输入工作区路径', 'warn'); return; }
    api('/api/workspaces', { method: 'POST', body: JSON.stringify({ path: path, name: name }) }).then(function () {
      return api('/api/workspaces').catch(function () { return state.workspaces; });
    }).then(function (list) {
      if (Array.isArray(list) && list.length) state.workspaces = list;
      if (!state.workspaces.length) state.workspaces = [{ id: 'default', name: 'Brigade 工作区', path: '' }];
      setVal('cfg-ws-path', '');
      setVal('cfg-ws-name', '');
      renderCfgWorkspaces();
      renderWorkspaceSelect();
      D.toast('工作区已添加', 'success');
    }).catch(function (e) { D.toast('添加失败：' + e.message, 'error'); });
  }

  function removeWorkspace(w) {
    askConfirm('移除工作区', '确定移除「' + (w.name || w.path) + '」？', function () {
      api('/api/workspaces/' + enc(w.id), { method: 'DELETE' }).then(function () {
        return api('/api/workspaces').catch(function () {
          return state.workspaces.filter(function (x) { return x.id !== w.id; });
        });
      }).then(function (list) {
        if (Array.isArray(list) && list.length) state.workspaces = list;
        else if (!list) state.workspaces = state.workspaces.filter(function (x) { return x.id !== w.id; });
        if (!state.workspaces.length) state.workspaces = [{ id: 'default', name: 'Brigade 工作区', path: '' }];
        renderCfgWorkspaces();
        renderWorkspaceSelect();
        D.toast('已移除工作区', 'success');
      }).catch(function (e) { D.toast('移除失败：' + e.message, 'error'); });
    });
  }

  /* ================= 记忆页 ================= */
  function loadMemory() {
    var previewCard = $('mem-preview-card');
    if (previewCard) previewCard.hidden = !state.mem.activePath;
    var scope = state.mem.scope || 'all';
    Promise.all([
      api('/api/brain/checkup?scope=' + enc(scope)).catch(function () { return null; }),
      api('/api/brain/notes?scope=' + enc(scope)).catch(function () { return []; })
    ]).then(function (res) {
      state.mem.checkup = res[0] || null;
      state.mem.notes = Array.isArray(res[1]) ? res[1] : [];
      renderMemoryScopes();
      renderHealth();
      renderIssues();
      renderNotes();
    }).catch(function (e) {
      D.toast('记忆加载失败：' + e.message, 'error');
    });
  }

  function renderMemoryScopes() {
    var box = $('memory-scopes');
    if (!box) return;
    var scopes = [{ id: 'all', label: '全部' }, { id: 'global', label: '全局' }];
    (state.mem.notes || []).forEach(function (n) {
      var sc = n.scope || '';
      if (sc.indexOf('project:') === 0) {
        var exists = false;
        for (var i = 0; i < scopes.length; i++) if (scopes[i].id === sc) exists = true;
        if (!exists) scopes.push({ id: sc, label: '项目：' + sc.slice(8) });
      }
    });
    box.replaceChildren();
    scopes.forEach(function (sc) {
      var b = D.el('button', 'scope-btn' + (state.mem.scope === sc.id ? ' active' : ''), sc.label);
      b.type = 'button';
      b.addEventListener('click', function () { state.mem.scope = sc.id; loadMemory(); });
      box.appendChild(b);
    });
  }

  function renderHealth() {
    var ring = $('health-ring');
    if (!ring) return;
    var c = state.mem.checkup || {};
    var health = (typeof c.health === 'number') ? c.health : 0;
    ring.innerHTML = D.healthRing(health);
    var meta = $('health-meta');
    if (meta) {
      var count = (c.count != null) ? c.count : (state.mem.notes || []).length;
      meta.textContent = count + ' 条笔记' + (c.last_check ? (' · ' + D.fmtTime(c.last_check)) : '');
    }
  }

  function renderIssues() {
    var box = $('memory-issues');
    if (!box) return;
    var c = state.mem.checkup || {};
    var issues = c.issues || {};
    var groups = [
      ['fix_first', '优先修复'],
      ['needs_decision', '需要决策'],
      ['can_tidy', '可以整理']
    ];
    box.replaceChildren();
    var total = 0;
    groups.forEach(function (g) {
      var arr = Array.isArray(issues[g[0]]) ? issues[g[0]] : [];
      total += arr.length;
      var det = document.createElement('details');
      det.className = 'issue-group';
      if (g[0] === 'fix_first' && arr.length) det.open = true;
      var summary = document.createElement('summary');
      var ico = D.el('span');
      ico.innerHTML = D.icons.alert;
      ico.style.display = 'inline-flex';
      summary.appendChild(ico);
      summary.appendChild(D.el('span', '', g[1] + '（' + arr.length + '）'));
      det.appendChild(summary);
      if (!arr.length) {
        det.appendChild(D.el('div', 'issue-item', '无'));
      } else {
        // 同一原因合并成一行，避免 24 条「缺 frontmatter」刷屏
        var byReason = {};
        var order = [];
        arr.forEach(function (it) {
          var key = it.reason || it.title || '问题';
          if (!byReason[key]) { byReason[key] = []; order.push(key); }
          byReason[key].push(it);
        });
        order.forEach(function (key) {
          var list = byReason[key];
          var first = list[0] || {};
          var item = D.el('div', 'issue-item');
          var sev = first.severity || '';
          var sevClass = (sev === 'high' || sev === '严重' || sev === '高') ? 'sev-high'
            : ((sev === 'mid' || sev === 'medium' || sev === '中') ? 'sev-mid' : 'sev-low');
          var reason = D.el('div', 'issue-reason', key + (list.length > 1 ? ' × ' + list.length : ''));
          var sevText = sev === 'high' ? '高' : (sev === 'medium' ? '中' : '低');
          if (sev) reason.appendChild(D.el('span', 'sev ' + sevClass, sevText));
          item.appendChild(reason);
          var paths = list.map(function (x) { return x.path; }).filter(Boolean);
          if (paths.length) {
            var names = paths.map(function (x) {
              var base = String(x).split('/').pop();
              return base.length > 18 ? base.slice(0, 17) + '…' : base;
            });
            var pathLine = names.slice(0, 2).join('、') + (names.length > 2 ? ' 等 ' + names.length + ' 篇' : '');
            var pathEl = D.el('div', 'issue-path', pathLine);
            pathEl.title = paths.join('\n');
            item.appendChild(pathEl);
          }
          if (first.suggestion) item.appendChild(D.el('div', 'issue-sug', '建议：' + first.suggestion));
          det.appendChild(item);
        });
      }
      box.appendChild(det);
    });
    if ($('issue-count')) $('issue-count').textContent = String(total);
    var fixFirst = Array.isArray(issues.fix_first) ? issues.fix_first.length : 0;
    var dot = $('memory-dot');
    if (dot) dot.hidden = (fixFirst === 0 && !state.memoryDirty);
  }

  function cleanExcerpt(text) {
    var s = String(text == null ? '' : text);
    s = s.replace(/^\s*---[\s\S]*?---\s*/, '');
    s = s.replace(/<!--[\s\S]*?-->/g, '');
    s = s.replace(/\[\[([^\]|]+)\|([^\]]+)\]\]/g, '$2');
    s = s.replace(/\[\[([^\]]+)\]\]/g, '$1');
    s = s.replace(/^#{1,6}\s+/gm, '').replace(/[`*_>]+/g, '');
    s = s.replace(/\s+/g, ' ').trim();
    s = s.replace(/[\[\]|]+$/g, '').replace(/\s*[-–—]\s*$/g, '');
    return s.slice(0, 110);
  }

  function kindLabel(kind) {
    var map = { principle: '原则', reflection: '反思', lesson: '教训', note: '笔记' };
    return map[kind] || kind || '笔记';
  }

  function scopeLabel(scope) {
    var s = String(scope || 'global');
    if (s === 'global') return '全局';
    if (s.indexOf('project:') === 0) return '项目 · ' + s.slice(8);
    return s;
  }

  function renderNotes() {
    var box = $('note-list');
    if (!box) return;
    var q = ((($('note-search') || {}).value) || '').trim().toLowerCase();
    var notes = (state.mem.notes || []).filter(function (n) {
      if (!q) return true;
      return ((n.title || '') + ' ' + (n.path || '') + ' ' + (n.excerpt || '')).toLowerCase().indexOf(q) >= 0;
    });
    box.replaceChildren();
    if (!notes.length) { box.appendChild(D.el('div', 'empty-mini', '没有匹配的笔记')); return; }
    notes.forEach(function (n) {
      var item = D.el('div', 'note-item' + (state.mem.activePath === n.path ? ' active' : ''));
      var ico = D.el('span', 'note-ico');
      ico.innerHTML = D.icons.file;
      item.appendChild(ico);
      var main = D.el('div', 'note-main');
      main.appendChild(D.el('div', 'note-title', n.title || n.path || '未命名'));
      main.appendChild(D.el('div', 'note-meta', kindLabel(n.kind) + ' · ' + scopeLabel(n.scope)));
      var excerpt = cleanExcerpt(n.excerpt);
      if (excerpt) main.appendChild(D.el('div', 'note-excerpt', excerpt));
      item.appendChild(main);
      item.addEventListener('click', function () { openNote(n.path); });
      box.appendChild(item);
    });
  }

  function openNote(path) {
    if (!path) return;
    state.mem.activePath = path;
    var card = $('mem-preview-card');
    if (card) card.hidden = false;
    renderNotes();
    var prev = $('note-preview');
    if (!prev) return;
    prev.innerHTML = '<div class="empty-mini">加载中…</div>';
    api('/api/brain/note?path=' + enc(path)).then(function (r) {
      var content = (r && r.content) ? String(r.content) : '（空笔记）';
      content = content.replace(/^\s*---[\s\S]*?---\s*/, '');
      prev.innerHTML = '<div class="md-body">' + D.renderMarkdown(content) + '</div>';
      var note = (state.mem.notes || []).filter(function (n) { return n.path === path; })[0];
      if ($('note-preview-title')) {
        $('note-preview-title').textContent = note ? (note.title + ' · ' + path) : path;
      }
    }).catch(function (e) {
      prev.innerHTML = '<div class="empty-mini">读取失败：' + D.escapeHtml(e.message) + '</div>';
    });
  }

  /* ================= 插件市场 ================= */
  function loadMarket() {
    Promise.all([
      api('/api/marketplaces').catch(function () { return []; }),
      api('/api/marketplace/catalog').catch(function () { return []; }),
      api('/api/plugins').catch(function () { return []; })
    ]).then(function (res) {
      state.market.sources = Array.isArray(res[0]) ? res[0] : [];
      state.market.catalog = Array.isArray(res[1]) ? res[1] : [];
      state.market.installed = Array.isArray(res[2]) ? res[2] : [];
      renderSources();
      renderCatalog();
      renderInstalled();
    }).catch(function (e) { D.toast('市场加载失败：' + e.message, 'error'); });
  }

  function renderSources() {
    var box = $('marketplace-sources');
    if (!box) return;
    var arr = state.market.sources || [];
    if ($('source-count')) $('source-count').textContent = String(arr.length);
    box.replaceChildren();
    if (!arr.length) {
      box.appendChild(D.el('span', 'muted', '尚未添加市场源（可添加本地路径或 git 仓库）'));
      return;
    }
    arr.forEach(function (s) {
      var chip = D.el('div', 'source-chip');
      var ico = D.el('span');
      ico.innerHTML = (s.kind === 'git') ? D.icons.git : D.icons.folder;
      ico.style.display = 'inline-flex';
      ico.style.color = 'var(--text-3)';
      chip.appendChild(ico);
      chip.appendChild(D.el('span', 'src-path', s.source || s.id || ''));
      if (s.plugins != null) chip.appendChild(D.el('span', 'muted', s.plugins + ' 个插件'));
      var del = D.el('button', 'src-del');
      del.type = 'button';
      del.title = '移除源';
      del.innerHTML = D.icons.trash;
      del.addEventListener('click', function () { removeSource(s); });
      chip.appendChild(del);
      box.appendChild(chip);
    });
  }

  function renderCatalog() {
    var box = $('catalog-grid');
    if (!box) return;
    var q = ((($('catalog-search') || {}).value) || '').trim().toLowerCase();
    var kind = state.market.kind || 'plugin';
    var all = state.market.catalog || [];
    var pluginCount = all.filter(function (x) { return (x.kind || 'plugin') === 'plugin'; }).length;
    var playbookCount = all.filter(function (x) { return x.kind === 'playbook'; }).length;
    if ($('branch-plugin-count')) $('branch-plugin-count').textContent = String(pluginCount);
    if ($('branch-playbook-count')) $('branch-playbook-count').textContent = String(playbookCount);
    var items = all.filter(function (it) {
      if ((it.kind || 'plugin') !== kind) return false;
      if (!q) return true;
      return ((it.name || '') + ' ' + (it.description || '')).toLowerCase().indexOf(q) >= 0;
    });
    if ($('catalog-count')) $('catalog-count').textContent = String(items.length);
    box.replaceChildren();
    if (!items.length) {
      var total = kind === 'playbook' ? playbookCount : pluginCount;
      var emptyText = total ? '没有匹配的条目' : (kind === 'playbook' ? '市场源里还没有剧本' : '市场源里还没有插件');
      box.appendChild(D.el('div', 'empty-mini', emptyText));
      return;
    }
    items.forEach(function (it) {
      var isPb = (it.kind || 'plugin') === 'playbook';
      var card = D.el('div', 'catalog-card');
      var top = D.el('div', 'cc-top');
      var ico = D.el('div', 'cc-ico');
      ico.innerHTML = isPb ? (D.icons.book || D.icons.puzzle) : D.icons.puzzle;
      top.appendChild(ico);
      var info = D.el('div', '');
      var nameRow = D.el('div', 'cc-name');
      nameRow.appendChild(document.createTextNode(it.name || it.id || '未命名'));
      nameRow.appendChild(D.el('span', 'kind-badge' + (isPb ? ' pb' : ''), isPb ? '剧本' : '插件'));
      info.appendChild(nameRow);
      if (it.version && !isPb) info.appendChild(D.el('div', 'cc-ver', 'v' + it.version));
      top.appendChild(info);
      card.appendChild(top);
      card.appendChild(D.el('div', 'cc-desc', it.description || '（无描述）'));
      var meta = [];
      if (it.author) meta.push('作者：' + it.author);
      if (it.marketplace) meta.push('来源：' + (/^mp_/.test(it.marketplace) ? '内置市场' : it.marketplace));
      if (meta.length) card.appendChild(D.el('div', 'cc-meta', meta.join(' · ')));
      var foot = D.el('div', 'cc-foot');
      if (it.installed) {
        // 状态只写一次；不再放一个 disabled 的「已安装」按钮
        foot.appendChild(D.el('span', 'muted', isPb ? '已加入剧本库' : '已安装'));
        if (isPb) {
          var rm = D.el('button', 'btn-danger-ghost', '移除');
          rm.type = 'button';
          rm.addEventListener('click', function () { removePlaybook(it, rm); });
          foot.appendChild(rm);
        }
      } else {
        var btn = D.el('button', 'btn-primary', isPb ? '添加到剧本库' : '安装');
        btn.type = 'button';
        btn.addEventListener('click', function () { installPlugin(it, btn); });
        foot.appendChild(btn);
      }
      card.appendChild(foot);
      box.appendChild(card);
    });
  }

  function renderInstalled() {
    var isPlaybook = (state.market.kind || 'plugin') === 'playbook';
    var pluginBox = $('market-installed-plugins');
    var mineBox = $('market-mine');
    if (pluginBox) pluginBox.hidden = isPlaybook;
    if (mineBox) mineBox.hidden = !isPlaybook;
    // 剧本分支：目录在上、我的剧本整行铺开（剧本卡片多，320px 侧栏放不下）
    var cols = document.querySelector('.market-cols');
    if (cols) cols.classList.toggle('market-cols--pb', isPlaybook);
    if (isPlaybook) {
      // 剧本分支右栏 = 「我的剧本」：直接复用剧本管理页的列表（本地可编辑，插件内只读）
      var page = window.PlaybooksPage;
      if (page && typeof page.onShow === 'function') {
        try { page.onShow(); } catch (e) { console.warn('[PlaybooksPage.onShow]', e); }
      }
      return;
    }
    var box = $('installed-list');
    if (!box) return;
    var arr = state.market.installed || [];
    if ($('installed-count')) $('installed-count').textContent = String(arr.length);
    box.replaceChildren();
    if (!arr.length) { box.appendChild(D.el('div', 'empty-mini', '尚未安装插件')); return; }
    arr.forEach(function (p) {
      var item = D.el('div', 'inst-item');
      var top = D.el('div', 'inst-top');
      top.appendChild(D.el('span', 'inst-name', p.name || p.id || '未命名'));
      if (p.version) top.appendChild(D.el('span', 'cc-ver', 'v' + p.version));
      item.appendChild(top);
      if (p.description) item.appendChild(D.el('div', 'cc-desc', p.description));
      var actions = D.el('div', 'inst-actions');
      var enabled = p.enabled !== false;
      var sw = D.el('button', 'switch' + (enabled ? ' on' : ''));
      sw.type = 'button';
      sw.title = '启用 / 停用';
      sw.addEventListener('click', function () { togglePlugin(p, sw); });
      actions.appendChild(sw);
      actions.appendChild(D.el('span', 'muted', enabled ? '已启用' : '已停用'));
      actions.appendChild(D.el('span', 'row-gap'));
      var un = D.el('button', 'btn-danger-ghost', '卸载');
      un.type = 'button';
      un.addEventListener('click', function () { uninstallPlugin(p); });
      actions.appendChild(un);
      item.appendChild(actions);
      box.appendChild(item);
    });
  }

  function installPlugin(it, btn) {
    var isPb = (it.kind || 'plugin') === 'playbook';
    var idle = isPb ? '添加到剧本库' : '安装';
    if (btn) { btn.disabled = true; btn.textContent = isPb ? '添加中…' : '安装中…'; }
    var payload = { id: it.id, kind: it.kind || 'plugin', name: it.name, source: it.source, root: it.root, marketplace: it.marketplace };
    api('/api/marketplace/install', { method: 'POST', body: JSON.stringify(payload) }).then(function (r) {
      if (r && r.ok === false) throw new Error(r.error || (isPb ? '添加失败' : '安装失败'));
      D.toast((isPb ? '已添加剧本 ' : '已安装 ') + (it.name || it.id), 'success');
      loadMarket();
      if (isPb && window.Brigade && typeof window.Brigade.refreshPlaybookSelect === 'function') {
        window.Brigade.refreshPlaybookSelect();
      }
    }).catch(function (e) {
      D.toast((isPb ? '添加失败：' : '安装失败：') + e.message, 'error');
      if (btn) { btn.disabled = false; btn.textContent = idle; }
    });
  }

  function removePlaybook(it, btn) {
    askConfirm('移除剧本', '确定从剧本库移除「' + (it.name || it.id) + '」？', function () {
      if (btn) btn.disabled = true;
      api('/api/plugins/' + enc('playbook:' + it.name), { method: 'DELETE' }).then(function () {
        D.toast('已移除', 'success');
        loadMarket();
        if (window.Brigade && typeof window.Brigade.refreshPlaybookSelect === 'function') {
          window.Brigade.refreshPlaybookSelect();
        }
      }).catch(function (e) {
        D.toast('移除失败：' + e.message, 'error');
        if (btn) btn.disabled = false;
      });
    });
  }

  function togglePlugin(p, sw) {
    var next = !(p.enabled !== false);
    if (sw) sw.disabled = true;
    api('/api/plugins/' + enc(p.id) + '/toggle', { method: 'POST', body: JSON.stringify({ enabled: next }) }).then(function () {
      p.enabled = next;
      D.toast((next ? '已启用 ' : '已停用 ') + (p.name || p.id), 'success');
      renderInstalled();
    }).catch(function (e) {
      D.toast('操作失败：' + e.message, 'error');
      if (sw) sw.disabled = false;
    });
  }

  function uninstallPlugin(p) {
    askConfirm('卸载插件', '确定卸载「' + (p.name || p.id) + '」？', function () {
      api('/api/plugins/' + enc(p.id), { method: 'DELETE' }).then(function () {
        D.toast('已卸载', 'success');
        loadMarket();
      }).catch(function (e) { D.toast('卸载失败：' + e.message, 'error'); });
    });
  }

  function addSource() {
    var inp = $('source-input');
    if (!inp) return;
    var src = (inp.value || '').trim();
    if (!src) { D.toast('请输入市场源地址', 'warn'); return; }
    var btn = $('btn-add-source');
    if (btn) { btn.disabled = true; btn.textContent = '添加中…'; }
    api('/api/marketplaces', { method: 'POST', body: JSON.stringify({ source: src }) }).then(function (r) {
      if (r && r.ok === false) throw new Error(r.error || '添加失败');
      inp.value = '';
      D.toast('市场源已添加', 'success');
      loadMarket();
    }).catch(function (e) {
      D.toast('添加失败：' + e.message, 'error');
    }).then(function () {
      if (btn) { btn.disabled = false; btn.textContent = '添加源'; }
    });
  }

  function removeSource(s) {
    askConfirm('移除市场源', '确定移除「' + (s.source || s.id) + '」？', function () {
      api('/api/marketplaces/' + enc(s.id), { method: 'DELETE' }).then(function () {
        D.toast('已移除', 'success');
        loadMarket();
      }).catch(function (e) { D.toast('移除失败：' + e.message, 'error'); });
    });
  }

  /* ================= 视图与右栏折叠 ================= */
  function setView(view) {
    state.view = view;
    ['chat', 'memory', 'market', 'schedules'].forEach(function (v) {
      var node = $('view-' + v);
      if (node) node.classList.toggle('active', v === view);
    });
    setNavActive(view === 'settings' ? 'settings' : view);
    updateGuide();
    updateWelcome();
    applyRightbar();
    if (view === 'memory') loadMemory();
    if (view === 'market') loadMarket();
    if (view === 'schedules' && window.SchedulesPage && typeof window.SchedulesPage.onShow === 'function') {
      try { window.SchedulesPage.onShow(); } catch (e) { console.warn('[SchedulesPage.onShow]', e); }
    }
  }

  function applyRightbar() {
    document.body.classList.toggle('rb-hidden', !!state.rightHidden || state.view !== 'chat');
  }

  function toggleRight() {
    state.rightHidden = !state.rightHidden;
    applyRightbar();
  }

  /* ================= 事件绑定 ================= */
  function bindStatic() {
    var on = function (id, ev, fn) {
      var node = $(id);
      if (node) node.addEventListener(ev, fn);
    };

    on('btn-new-session', 'click', function () {
      // 「新会话」遵循设置里的默认模式（当前会话里临时切过的模式不带到下一个会话）
      state.currentMode = defaultModeId();
      syncModeUI();
      createSession();
      closeMobileSidebar();
    });
    on('session-search', 'input', function (e) { state.sessionQuery = e.target.value || ''; renderSessions(); });
    on('btn-menu', 'click', function () {
      var app = $('app');
      if (app) app.classList.toggle('sidebar-open');
    });
    on('sidebar-mask', 'click', closeMobileSidebar);
    on('workspace-select', 'change', function (e) { onWorkspaceChange(e.target.value); });
    on('btn-use-default-ws', 'click', useDefaultWs);
    on('btn-theme', 'click', function () { applyTheme(state.theme === 'dark' ? 'light' : 'dark'); });
    on('btn-collapse-right', 'click', toggleRight);
    on('btn-hide-right', 'click', toggleRight);
    on('btn-open-settings', 'click', openDrawer);
    on('btn-close-drawer', 'click', function () { closeDrawer(); });
    on('drawer-backdrop', 'click', function () { closeDrawer(); });
    on('btn-save-config', 'click', saveSettings);
    on('btn-add-workspace', 'click', addWorkspaceFromSettings);

    on('btn-send', 'click', sendMessage);
    on('input', 'keydown', function (e) {
      // 中文输入法选词时的回车不应触发发送（isComposing / keyCode 229）
      if (e.isComposing || e.keyCode === 229) return;
      if (slashState.open) return; // 斜杠菜单打开时 Enter/Tab 交给菜单处理
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
    });
    on('btn-cancel-task', 'click', cancelCurrent);
    on('btn-skills', 'click', function () {
      var menu = $('skills-menu');
      if (!menu) return;
      var willOpen = menu.hidden;
      setSkillsMenu(willOpen);
      if (willOpen && !state.capabilities.skills.length) loadCapabilities();
    });
    on('skills-auto', 'click', function () { setSkillsMode('auto'); });
    on('skills-none', 'click', function () { setSkillsMode('none'); });
    on('skills-search', 'input', renderSkills);
    on('mode-select', 'change', function () { setMode(val('mode-select')); });
    on('playbook-select', 'change', function () { /* 只改本次发送的选择，不持久化 */ });

    var inputEl = $('input');
    if (inputEl) {
      inputEl.addEventListener('input', updateSlashMenu);
      inputEl.addEventListener('keydown', function (e) {
        if (!slashState.open) return;
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          slashState.index = Math.min(slashState.index + 1, slashState.items.length - 1);
          renderSlashMenu();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          slashState.index = Math.max(slashState.index - 1, 0);
          renderSlashMenu();
        } else if (e.key === 'Enter' || (e.key === 'Tab' && !e.shiftKey)) {
          if (!slashState.items.length) {
            // 没有候选项（比如输入的是 /usr/bin 这种路径）：关闭菜单，Enter 仍按发送处理
            closeSlash();
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              sendMessage();
            }
            return;
          }
          e.preventDefault();
          e.stopPropagation();
          insertSlash(slashState.items[Math.min(slashState.index, slashState.items.length - 1)]);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeSlash();
        }
      });
    }
    document.addEventListener('mousedown', function (e) {
      var target = e.target;
      if (slashState.open && !(target.closest && target.closest('#slash-menu')) && target !== inputEl) {
        closeSlash();
      }
      var dd = $('skills-dd');
      if (dd && dd.contains(target) === false) setSkillsMenu(false);
    });

    // 审批
    on('ap-deny', 'click', function () { resolveApproval('denied', false); });
    on('ap-once', 'click', function () { resolveApproval('approved', false); });
    on('ap-always', 'click', function () { resolveApproval('always', true); });
    var apModal = $('approval-modal');
    if (apModal) {
      // 焦点陷阱：审批浮层打开时 Tab 只在三个按钮间移动，避免焦点跑到背后页面
      apModal.addEventListener('keydown', function (e) {
        if (e.key !== 'Tab') return;
        var focusable = apModal.querySelectorAll('button:not([disabled])');
        if (!focusable.length) return;
        var first = focusable[0], last = focusable[focusable.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      });
    }

    // 确认模态
    on('confirm-cancel', 'click', closeConfirm);
    on('confirm-backdrop', 'click', closeConfirm);
    on('confirm-ok', 'click', onConfirmOk);

    // 导航
    var nav = $('nav');
    if (nav) {
      nav.addEventListener('click', function (e) {
        var b = e.target.closest ? e.target.closest('button[data-view]') : null;
        if (!b) return;
        var v = b.dataset.view;
        if (v === 'settings') { openDrawer(); setNavActive('settings'); closeMobileSidebar(); return; }
        if (state.settingsDirty && $('settings-drawer') && !$('settings-drawer').hidden) {
          closeDrawer();
          return;
        }
        closeDrawer();
        setView(v);
        closeMobileSidebar();
      });
    }

    // 记忆页
    on('btn-memory-refresh', 'click', loadMemory);
    on('note-search', 'input', renderNotes);

    // 市场页
    on('btn-run-stop', 'click', stopActiveRun);
    var pcards = $('cfg-provider-cards');
    if (pcards) {
      pcards.addEventListener('click', function (e) {
        var card = e.target && e.target.closest ? e.target.closest('.provider-card') : null;
        if (card) selectProvider(card.getAttribute('data-provider'));
      });
    }
    on('btn-llm-test', 'click', testLLM);
    on('btn-active-tasks', 'click', function (e) { e.stopPropagation(); toggleActivePanel(); refreshActiveTasks(); });
    document.addEventListener('click', function (e) {
      var panel = $('active-panel');
      if (!panel || panel.hidden) return;
      if (e.target.closest && (e.target.closest('#active-panel') || e.target.closest('#btn-active-tasks'))) return;
      hideActivePanel();
    });
    setInterval(refreshActiveTasks, 10000);
    var drawer = $('settings-drawer');
    if (drawer) {
      drawer.addEventListener('input', markSettingsDirty);
      drawer.addEventListener('change', markSettingsDirty);
    }
    on('btn-market-refresh', 'click', loadMarket);
    on('catalog-search', 'input', renderCatalog);
    var kf = $('market-kind-filter');
    if (kf) {
      kf.addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('[data-kind]') : null;
        if (!btn) return;
        state.market.kind = btn.getAttribute('data-kind') || 'plugin';
        Array.prototype.forEach.call(kf.querySelectorAll('[data-kind]'), function (b) {
          if (b === btn) b.classList.add('active'); else b.classList.remove('active');
        });
        renderCatalog();
        renderInstalled();
      });
    }
    on('btn-add-source', 'click', addSource);

    // 全局 Esc
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      if ($('approval-modal') && !$('approval-modal').hidden) {
        // Esc 视为「拒绝本次」并关闭浮层，保证任何情况下都能退出
        var cur = state.activeApproval;
        state.activeApproval = null;
        if (cur) {
          api('/api/approvals/' + enc(cur.id), {
            method: 'POST', body: JSON.stringify({ status: 'denied', remember: false })
          }).catch(function () { /* 审批已失效时静默 */ });
        }
        showNextApproval();
        return;
      }
      if ($('confirm-modal') && !$('confirm-modal').hidden) { closeConfirm(); return; }
      if ($('active-panel') && !$('active-panel').hidden) { hideActivePanel(); return; }
      if ($('settings-drawer') && !$('settings-drawer').hidden) { closeDrawer(); return; }
      closeMobileSidebar();
    });
  }

  /* ================= 对外桥接：供 playbooks.js / schedules.js 复用 ================= */
  window.Brigade = {
    api: api,
    askConfirm: askConfirm,
    toast: function (msg, kind) { D.toast(msg, kind); },
    setView: setView,
    refreshPlaybookSelect: loadCapabilities,
    approvalRisk: approvalRisk,
    state: state
  };

  /* ================= 启动 ================= */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
