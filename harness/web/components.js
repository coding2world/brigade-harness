/* Brigade Harness v2 · 前端公共组件与工具函数
   普通 script，挂到 window.DSH，不引入任何外部依赖。 */
(function () {
  'use strict';

  /* ---------------- 内联 SVG 图标 ---------------- */
  function svg(inner, size) {
    const s = size || 16;
    return '<svg viewBox="0 0 24 24" width="' + s + '" height="' + s +
      '" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      inner + '</svg>';
  }
  const icons = {
    plus: svg('<path d="M12 5v14M5 12h14"/>'),
    chat: svg('<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>'),
    brain: svg('<path d="M12 4a3 3 0 0 0-5.8 1.1A3 3 0 0 0 5 11a3 3 0 0 0 1.6 4.6A3 3 0 0 0 12 18V4z"/><path d="M12 4a3 3 0 0 1 5.8 1.1A3 3 0 0 1 19 11a3 3 0 0 1-1.6 4.6A3 3 0 0 1 12 18V4z"/>'),
    store: svg('<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>'),
    settings: svg('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>'),
    wrench: svg('<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>'),
    chevronDown: svg('<path d="M6 9l6 6 6-6"/>'),
    chevronRight: svg('<path d="M9 18l6-6-6-6"/>'),
    sun: svg('<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>'),
    moon: svg('<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>'),
    send: svg('<path d="M22 2L11 13M22 2l-7 20-4-9-9-4 20-7z"/>'),
    x: svg('<path d="M18 6L6 18M6 6l12 12"/>'),
    search: svg('<circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/>'),
    trash: svg('<path d="M3 6h18M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6M10 11v6M14 11v6"/>'),
    check: svg('<path d="M20 6L9 17l-5-5"/>'),
    folder: svg('<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>'),
    refresh: svg('<path d="M23 4v6h-6M1 20v-6h6M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>'),
    layers: svg('<path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/>'),
    coin: svg('<circle cx="12" cy="12" r="9"/><path d="M12 6v12M15 9.4c0-1.4-1.3-2-3-2s-3 .6-3 2 1.3 2 3 2 3 .6 3 2-1.3 2-3 2-3-.6-3-2"/>'),
    cpu: svg('<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/>'),
    play: svg('<path d="M5 3l14 9-14 9V3z"/>'),
    pause: svg('<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>'),
    shield: svg('<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>'),
    info: svg('<circle cx="12" cy="12" r="9"/><path d="M12 16v-4M12 8h.01"/>'),
    alert: svg('<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0zM12 9v4M12 17h.01"/>'),
    external: svg('<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6M15 3h6v6M10 14L21 3"/>'),
    more: svg('<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>'),
    book: svg('<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20M4 19.5V5a2 2 0 0 1 2-2h14v18H6.5A2.5 2.5 0 0 1 4 19.5z"/>'),
    puzzle: svg('<path d="M4 4h6v2a2 2 0 1 0 4 0V4h6v6h-2a2 2 0 1 0 0 4h2v6h-6v-2a2 2 0 1 0-4 0v2H4v-6h2a2 2 0 1 0 0-4H4z"/>'),
    git: svg('<circle cx="6" cy="6" r="2"/><circle cx="6" cy="18" r="2"/><circle cx="18" cy="8" r="2"/><path d="M6 8v8M18 10a6 6 0 0 1-6 6H8"/>'),
    server: svg('<rect x="2" y="3" width="20" height="8" rx="2"/><rect x="2" y="13" width="20" height="8" rx="2"/><path d="M6 7h.01M6 17h.01"/>'),
    sliders: svg('<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>'),
    spark: svg('<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/>'),
    clock: svg('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
    file: svg('<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6"/>'),
    package: svg('<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/>'),
    columns: svg('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/>'),
    menu: svg('<path d="M3 6h18M3 12h18M3 18h18"/>')
  };

  /* ---------------- 基础工具 ---------------- */
  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = String(text);
    return n;
  }
  function escapeHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function num(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  function safeJson(v) {
    try { return JSON.stringify(v, null, 2); } catch (e) { return String(v); }
  }
  function fmtArgs(args, max) {
    let s;
    try { s = (typeof args === 'string') ? args : JSON.stringify(args); }
    catch (e) { s = String(args); }
    s = (s == null || s === '') ? '{}' : String(s);
    const m = max || 80;
    return s.length > m ? s.slice(0, m) + '…' : s;
  }
  function fmtDuration(ms) {
    if (ms == null || !Number.isFinite(Number(ms))) return '';
    const n = Number(ms);
    return n < 1000 ? Math.round(n) + 'ms' : (n / 1000).toFixed(2) + 's';
  }
  function fmtTime(ts) {
    if (!ts) return '';
    try {
      const d = new Date(ts);
      if (isNaN(d.getTime())) return String(ts);
      const p = function (x) { return String(x).padStart(2, '0'); };
      return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
        p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
    } catch (e) { return String(ts); }
  }
  function roundLabel(round, step) {
    const r = num(round), s = num(step);
    if (r == null && s == null) return '';
    return '第 ' + (r == null ? '—' : r) + ' 轮 · 第 ' + (s == null ? '—' : s) + ' 步';
  }

  /* ---------------- 简易 Markdown 渲染器 ---------------- */
  function renderInline(s) {
    const codes = [];
    let h = escapeHtml(s);
    h = h.replace(/`([^`\n]+)`/g, function (m, c) {
      codes.push('<code class="md-ic">' + c + '</code>');
      return '\u0000' + (codes.length - 1) + '\u0000';
    });
    h = h.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    h = h.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    h = h.replace(/\u0000(\d+)\u0000/g, function (m, i) { return codes[Number(i)] || ''; });
    return h;
  }
  function renderBlocks(text) {
    const lines = String(text).split('\n');
    let out = '', listType = null, items = [], para = [];

    function flushList() {
      if (!listType) return;
      out += '<' + listType + '>' + items.map(function (x) {
        const task = /^\[([ xX])\]\s+(.*)$/.exec(x);
        if (task) {
          const mark = task[1].toLowerCase() === 'x' ? '✓' : '○';
          return '<li class="md-task"><span class="md-check">' + mark + '</span>' + renderInline(task[2]) + '</li>';
        }
        return '<li>' + renderInline(x) + '</li>';
      }).join('') + '</' + listType + '>';
      listType = null; items = [];
    }
    function flushPara() {
      if (!para.length) return;
      out += '<p>' + renderInline(para.join('\n')) + '</p>';
      para = [];
    }
    function flush() { flushList(); flushPara(); }
    function cells(line) {
      return String(line).trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(function (c) { return c.trim(); });
    }
    function isSeparator(line) {
      return /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(line);
    }

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      let m;
      if (!line.trim()) { flush(); continue; }
      if ((m = /^(#{1,6})\s+(.*)$/.exec(line))) {
        flush();
        out += '<h' + m[1].length + '>' + renderInline(m[2]) + '</h' + m[1].length + '>';
        continue;
      }
      if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(line)) {
        flush(); out += '<hr>'; continue;
      }
      if (/^\s*>\s?/.test(line)) {
        flushList(); flushPara();
        const quote = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
          quote.push(lines[i].replace(/^\s*>\s?/, ''));
          i += 1;
        }
        i -= 1;
        out += '<blockquote>' + renderInline(quote.join('\n')) + '</blockquote>';
        continue;
      }
      // 管道表格：表头 + 分隔行
      if (line.indexOf('|') >= 0 && i + 1 < lines.length && isSeparator(lines[i + 1])) {
        flushList(); flushPara();
        const head = cells(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0) {
          rows.push(cells(lines[i]));
          i += 1;
        }
        i -= 1;
        out += '<div class="md-table-wrap"><table class="md-table"><thead><tr>' +
          head.map(function (c) { return '<th>' + renderInline(c) + '</th>'; }).join('') +
          '</tr></thead><tbody>' +
          rows.map(function (row) {
            return '<tr>' + row.map(function (c) { return '<td>' + renderInline(c) + '</td>'; }).join('') + '</tr>';
          }).join('') + '</tbody></table></div>';
        continue;
      }
      if ((m = /^\s*[-*+]\s+(.*)$/.exec(line))) {
        flushPara();
        if (listType && listType !== 'ul') flushList();
        listType = 'ul'; items.push(m[1]);
        continue;
      }
      if ((m = /^\s*\d+[.)]\s+(.*)$/.exec(line))) {
        flushPara();
        if (listType && listType !== 'ol') flushList();
        listType = 'ol'; items.push(m[1]);
        continue;
      }
      flushList();
      para.push(line);
    }
    flush();
    return out;
  }

  function renderMarkdown(src) {
    if (!src) return '';
    const parts = String(src).split(/```/);
    let html = '';
    for (let i = 0; i < parts.length; i++) {
      if (i % 2 === 1) {
        const seg = parts[i];
        const nl = seg.indexOf('\n');
        const code = nl >= 0 ? seg.slice(nl + 1) : seg;
        html += '<pre class="md-code"><code>' + escapeHtml(code.replace(/\n$/, '')) + '</code></pre>';
      } else {
        html += renderBlocks(parts[i]);
      }
    }
    return html;
  }

  /* ---------------- JSON 高亮（审批参数） ---------------- */
  function jsonHighlight(value) {
    let s;
    try { s = (typeof value === 'string') ? value : JSON.stringify(value, null, 2); }
    catch (e) { s = String(value); }
    s = escapeHtml(s == null ? '{}' : s);
    s = s.replace(/(&quot;[^&\n]*?&quot;)(\s*:)/g, '<span class="j-key">$1</span>$2');
    s = s.replace(/\b(true|false|null)\b/g, '<span class="j-lit">$1</span>');
    s = s.replace(/(\s|^)(-?\d+(?:\.\d+)?)(?=\s*[,}\]])/g, '$1<span class="j-num">$2</span>');
    return s;
  }

  /* ---------------- 健康分环形图（纯 SVG） ---------------- */
  function healthRing(health) {
    const h = Math.max(0, Math.min(100, Number(health) || 0));
    const C = 2 * Math.PI * 42;
    const off = C * (1 - h / 100);
    // 健康分不是第二个主色：≥80 用中性墨色，只有低于 80 才动语义色
    const color = h >= 80 ? 'var(--text-2)' : (h >= 50 ? 'var(--warning)' : 'var(--danger)');
    return '<svg class="ring-svg" viewBox="0 0 100 100" role="img" aria-label="健康分 ' + h + '">' +
      '<circle class="ring-bg" cx="50" cy="50" r="42"></circle>' +
      '<circle class="ring-fg" cx="50" cy="50" r="42" style="stroke:' + color +
      ';stroke-dasharray:' + C.toFixed(1) + ';stroke-dashoffset:' + off.toFixed(1) + '"></circle>' +
      '<text class="ring-num" x="50" y="53" text-anchor="middle">' + h + '</text>' +
      '<text class="ring-cap" x="50" y="69" text-anchor="middle">健康分</text>' +
      '</svg>';
  }

  /* ---------------- Toast ---------------- */
  function toast(msg, kind) {
    const host = document.getElementById('toasts');
    if (!host) return;
    const k = (kind === 'error' || kind === 'success' || kind === 'warn') ? kind : 'info';
    const ico = k === 'error' ? icons.alert : (k === 'success' ? icons.check : (k === 'warn' ? icons.shield : icons.info));
    const t = el('div', 'toast toast-' + k);
    const i = el('span', 'toast-ico'); i.innerHTML = ico;
    const m = el('span', 'toast-msg'); m.textContent = String(msg == null ? '' : msg);
    t.appendChild(i); t.appendChild(m);
    host.appendChild(t);
    while (host.children.length > 6) host.removeChild(host.firstChild);
    requestAnimationFrame(function () { t.classList.add('show'); });
    setTimeout(function () {
      t.classList.remove('show');
      setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 240);
    }, 3200);
  }

  /* ---------------- 工具卡片（核心组件） ---------------- */
  function makeToolCard(call) {
    const c = call || {};
    const id = c.id || ('orphan_' + Date.now() + '_' + Math.floor(Math.random() * 1000));
    const orphan = !!c.orphan;
    const root = el('div', 'tool-card' + (orphan ? ' is-orphan' : ''));
    root.dataset.callId = id;
    const summary = fmtArgs(c.arguments, 80);

    const head = el('div', 'tc-head');
    head.innerHTML =
      '<span class="tc-ico">' + icons.wrench + '</span>' +
      '<span class="tc-title"><code></code></span>' +
      '<span class="tc-summary"></span>' +
      '<span class="tc-round"></span>' +
      '<span class="tc-state"><i class="dot dot-pending"></i><span class="tc-dur"></span></span>' +
      '<span class="tc-chevron">' + icons.chevronDown + '</span>';
    head.querySelector('.tc-title code').textContent = c.name || 'unknown';
    const sumEl = head.querySelector('.tc-summary');
    sumEl.textContent = summary;
    sumEl.title = summary;
    head.querySelector('.tc-round').textContent = roundLabel(c.round, c.step);
    if (orphan) head.querySelector('.tc-title').appendChild(el('span', 'tc-badge', '孤立结果'));

    const body = el('div', 'tc-body');
    body.hidden = true;
    const tabs = el('div', 'tc-tabs');
    const tabDefs = [['overview', '概述'], ['args', '参数'], ['result', '结果'], ['schema', 'Schema'], ['timing', '计时']];
    tabDefs.forEach(function (t, i) {
      const b = el('button', i === 0 ? 'active' : '', t[1]);
      b.type = 'button'; b.dataset.tab = t[0];
      tabs.appendChild(b);
    });

    const pOverview = el('div', 'tc-panel'); pOverview.dataset.panel = 'overview';
    const pArgs = el('div', 'tc-panel'); pArgs.dataset.panel = 'args'; pArgs.hidden = true;
    const pResult = el('div', 'tc-panel'); pResult.dataset.panel = 'result'; pResult.hidden = true;
    const pSchema = el('div', 'tc-panel'); pSchema.dataset.panel = 'schema'; pSchema.hidden = true;
    const pTiming = el('div', 'tc-panel'); pTiming.dataset.panel = 'timing'; pTiming.hidden = true;
    let pDiff = null;

    const preArgs = el('pre', 'tc-pre'); preArgs.textContent = safeJson(c.arguments || {});
    pArgs.appendChild(preArgs);
    const preSchema = el('pre', 'tc-pre');
    preSchema.textContent = (c.inputSchema || c.schema) ? safeJson(c.inputSchema || c.schema) : '（无 Schema 信息）';
    pSchema.appendChild(preSchema);
    pResult.appendChild(el('div', 'empty-mini', '等待结果…'));

    body.appendChild(tabs);
    [pOverview, pArgs, pResult, pSchema, pTiming].forEach(function (p) { body.appendChild(p); });
    root.appendChild(head);
    root.appendChild(body);

    const card = {
      el: root,
      id: id,
      name: c.name || 'unknown',
      args: c.arguments || {},
      schema: c.inputSchema || c.schema || null,
      origin: c.origin || '',
      round: num(c.round),
      step: num(c.step),
      result: null,
      isError: false,
      startedAt: '',
      durationMs: null,
      taskId: c.task_id || c.taskId || ''
    };

    function kv(rows) {
      const dl = el('dl', 'tc-kv');
      rows.forEach(function (r) {
        dl.appendChild(el('dt', '', r[0]));
        dl.appendChild(el('dd', '', r[1]));
      });
      return dl;
    }
    card.renderOverview = function () {
      pOverview.replaceChildren(kv([
        ['工具', card.name],
        ['来源', card.origin || '—'],
        ['轮次', roundLabel(card.round, card.step) || '—'],
        ['状态', card.result === null ? '执行中' : (card.isError ? '失败' : '成功')],
        ['参数摘要', fmtArgs(card.args, 200)]
      ]));
    };
    card.renderTiming = function () {
      pTiming.replaceChildren(kv([
        ['开始时间', card.startedAt ? fmtTime(card.startedAt) : '—'],
        ['时长', fmtDuration(card.durationMs) || '—'],
        ['计时来源', card.origin || 'executor'],
        ['层级', '第 ' + (card.round == null ? '—' : card.round) + ' 轮 · 第 ' + (card.step == null ? '—' : card.step) + ' 步']
      ]));
    };
    card.setRound = function (r, s) {
      const nr = num(r), ns = num(s);
      if (nr != null) card.round = nr;
      if (ns != null) card.step = ns;
      head.querySelector('.tc-round').textContent = roundLabel(card.round, card.step);
      card.renderOverview();
      card.renderTiming();
    };
    card.applyResult = function (d0) {
      const d = d0 || {};
      card.result = (d.content != null) ? String(d.content) : '';
      card.isError = !!d.is_error;
      if (d.started_at) card.startedAt = d.started_at;
      if (d.duration_ms != null && Number.isFinite(Number(d.duration_ms))) card.durationMs = Number(d.duration_ms);
      if (d.origin) card.origin = d.origin;

      root.classList.toggle('is-error', card.isError);
      head.querySelector('.dot').className = 'dot ' + (card.isError ? 'dot-error' : 'dot-success');
      head.querySelector('.tc-dur').textContent = fmtDuration(card.durationMs);

      pResult.replaceChildren();
      if (card.isError) {
        pResult.appendChild(el('div', 'tc-error', '工具执行失败' + (d.message ? '：' + d.message : '')));
      }
      const pre = el('pre', 'tc-pre');
      const LONG = 4000;
      if (card.result.length > LONG) {
        pre.textContent = card.result.slice(0, LONG) + '\n… 已折叠，共 ' + card.result.length + ' 字符';
        const more = el('button', 'tc-more', '展开全部（共 ' + card.result.length + ' 字符）');
        more.type = 'button';
        more.addEventListener('click', function (e) {
          e.stopPropagation();
          pre.textContent = card.result;
          if (more.parentNode) more.parentNode.removeChild(more);
        });
        pResult.appendChild(pre);
        pResult.appendChild(more);
      } else {
        pre.textContent = card.result || '（空结果）';
        pResult.appendChild(pre);
      }
      if (d.undo && d.undo.diff) renderUndo(d.undo);
      card.renderOverview();
      card.renderTiming();
    };

    function renderUndo(undo) {
      if (!pDiff) {
        pDiff = el('div', 'tc-panel'); pDiff.dataset.panel = 'diff'; pDiff.hidden = true;
        const tab = el('button', '', '差异');
        tab.type = 'button'; tab.dataset.tab = 'diff';
        tabs.appendChild(tab);
        body.appendChild(pDiff);
      }
      pDiff.replaceChildren();
      const meta = el('div', 'tc-diff-meta');
      meta.textContent = undo.path + '   +' + (undo.added || 0) + '  -' + (undo.removed || 0) +
        (undo.existed ? '' : '（新文件）') + (undo.truncated ? ' · diff 已截断' : '');
      pDiff.appendChild(meta);
      const pre = el('pre', 'tc-pre tc-diff');
      String(undo.diff || '').split('\n').forEach(function (line) {
        const span = el('span', line.indexOf('+++') === 0 || line.indexOf('---') === 0 ? 'diff-meta'
          : (line.charAt(0) === '+' ? 'diff-add' : (line.charAt(0) === '-' ? 'diff-del' : '')));
        span.textContent = line + '\n';
        pre.appendChild(span);
      });
      pDiff.appendChild(pre);
      const btn = el('button', 'btn-ghost tc-undo', '撤销此次写入');
      btn.type = 'button';
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        runUndo(btn, undo, false);
      });
      pDiff.appendChild(btn);
    }

    function runUndo(btn, undo, force) {
      const bridge = window.Brigade || {};
      if (!card.taskId || !bridge.api) {
        if (bridge.toast) bridge.toast('缺少任务 id，无法撤销', 'error');
        return;
      }
      btn.disabled = true;
      const url = '/api/tasks/' + encodeURIComponent(card.taskId) +
        '/undo/' + encodeURIComponent(undo.id) + (force ? '?force=1' : '');
      bridge.api(url, { method: 'POST' }).then(function (r) {
        btn.textContent = '已撤销';
        if (bridge.toast) bridge.toast(r && r.action === 'deleted' ? '已删除新写入的文件' : '已恢复到写入前', 'success');
      }).catch(function (err) {
        btn.disabled = false;
        const msg = (err && err.message) || '撤销失败';
        if (/已变化/.test(msg) && bridge.askConfirm) {
          bridge.askConfirm('文件已变化', '这次写入之后文件又被修改，强制撤销会覆盖后续修改。', function () {
            runUndo(btn, undo, true);
          });
        } else if (bridge.toast) {
          bridge.toast(msg, 'error');
        }
      });
    }

    card.renderOverview();
    card.renderTiming();

    head.addEventListener('click', function () {
      const open = root.classList.toggle('open');
      body.hidden = !open;
    });
    tabs.addEventListener('click', function (e) {
      const btn = e.target.closest ? e.target.closest('button[data-tab]') : null;
      if (!btn) return;
      tabs.querySelectorAll('button').forEach(function (b) { b.classList.toggle('active', b === btn); });
      body.querySelectorAll('.tc-panel').forEach(function (p) {
        p.hidden = p.dataset.panel !== btn.dataset.tab;
      });
    });

    return card;
  }

  window.DSH = {
    icons: icons, svg: svg, el: el, escapeHtml: escapeHtml,
    renderMarkdown: renderMarkdown, jsonHighlight: jsonHighlight,
    fmtArgs: fmtArgs, fmtDuration: fmtDuration, fmtTime: fmtTime,
    roundLabel: roundLabel, num: num, healthRing: healthRing,
    toast: toast, makeToolCard: makeToolCard
  };
})();
