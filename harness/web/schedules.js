/* Brigade Harness v2 · 定时任务页
   普通 script，挂 window.SchedulesPage，暴露 init() / onShow()。
   后端调度端点未就绪时（404/503）显示空态与错误态，不抛未捕获异常。 */
(function () {
  'use strict';

  var D = window.DSH;
  function $(id) { return document.getElementById(id); }
  function enc(s) { return encodeURIComponent(String(s == null ? '' : s)); }
  function val(id) { var e = $(id); return e ? (e.value || '') : ''; }
  function setVal(id, v) { var e = $(id); if (e) e.value = (v == null ? '' : v); }
  function setText(id, v) { var e = $(id); if (e) e.textContent = String(v == null ? '' : v); }
  function setHint(id, v) { setText(id, v || ''); }
  function on(id, ev, fn) { var n = $(id); if (n) n.addEventListener(ev, fn); }
  function pad(n) { return String(n).padStart(2, '0'); }
  function dash(ts) { var s = ts ? D.fmtTime(ts) : ''; return s || '—'; }

  /* ---------- 与 app.js 的桥接（延迟读取：本文件先于 app.js 加载） ---------- */
  function bridge() { return window.Brigade || {}; }
  function api(path, opts) {
    var b = bridge();
    if (typeof b.api === 'function') return b.api(path, opts);
    var o = Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {});
    return fetch(path, o).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (!res.ok) throw new Error('请求失败 (' + res.status + ')');
        return data;
      });
    });
  }
  function toast(msg, kind) {
    var b = bridge();
    if (typeof b.toast === 'function') { b.toast(msg, kind); return; }
    if (D && typeof D.toast === 'function') D.toast(msg, kind);
  }
  function confirmBox(title, text, onOk) {
    var b = bridge();
    if (b && typeof b.askConfirm === 'function') { b.askConfirm(title, text, onOk); return; }
    var modal = $('confirm-modal'), backdrop = $('confirm-backdrop'), ok = $('confirm-ok');
    if (!modal || !ok) { toast('确认组件未就绪', 'warn'); return; }
    setText('confirm-title', title);
    setText('confirm-text', text);
    modal.hidden = false;
    backdrop.hidden = false;
    var handler = function () {
      ok.removeEventListener('click', handler);
      modal.hidden = true;
      backdrop.hidden = true;
      try { onOk(); } catch (e) { console.warn(e); }
    };
    ok.addEventListener('click', handler);
  }

  /* ---------- 状态 ---------- */
  var items = [];
  var status = null;
  var statusErr = '';
  var loading = false;
  var errorMsg = '';
  var editing = null;
  var playbooks = [];
  var inited = false;
  var reqSeq = 0;

  /* ---------- 数据加载 ---------- */
  function load() {
    var seq = ++reqSeq;
    loading = true;
    errorMsg = '';
    render();
    loadStatus();
    api('/api/schedules').then(function (data) {
      if (seq !== reqSeq) return;
      items = Array.isArray(data) ? data : [];
      loading = false;
      render();
    }).catch(function (e) {
      if (seq !== reqSeq) return;
      items = [];
      loading = false;
      errorMsg = (e && e.message) ? e.message : '未知错误';
      render();
    });
  }
  function loadStatus() {
    api('/api/schedules/status').then(function (s) {
      status = (s && typeof s === 'object') ? s : null;
      statusErr = '';
      renderStatus();
    }).catch(function (e) {
      status = null;
      statusErr = (e && e.message) ? e.message : '未知错误';
      renderStatus();
    });
  }
  function loadPlaybooks() {
    api('/api/capabilities?kind=playbook').then(function (list) {
      playbooks = Array.isArray(list) ? list : [];
      renderPlaybookOptions();
    }).catch(function () {
      playbooks = [];
      renderPlaybookOptions();
    });
  }
  function renderPlaybookOptions() {
    var sel = $('sch-f-playbook');
    if (!sel) return;
    var keep = sel.value;
    sel.replaceChildren();
    var none = document.createElement('option');
    none.value = '';
    none.textContent = '（无）';
    sel.appendChild(none);
    playbooks.forEach(function (p) {
      var o = document.createElement('option');
      o.value = p.name || p.id || '';
      o.textContent = p.name || p.id || '未命名';
      sel.appendChild(o);
    });
    sel.value = keep || '';
  }
  function ensurePlaybookOption(name) {
    if (!name) return;
    var sel = $('sch-f-playbook');
    if (!sel) return;
    for (var i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === name) return;
    }
    var o = document.createElement('option');
    o.value = name;
    o.textContent = name;
    sel.appendChild(o);
  }

  /* ---------- 状态徽章 ---------- */
  function renderStatus() {
    var box = $('sch-status');
    if (!box) return;
    box.replaceChildren();
    if (!status) {
      box.appendChild(D.el('span', 'muted', statusErr
        ? ('调度器状态暂不可用：' + statusErr)
        : '调度器状态加载中…'));
      var retry = D.el('button', 'btn-ghost sch-status-retry', '重试');
      retry.type = 'button';
      retry.addEventListener('click', loadStatus);
      box.appendChild(retry);
      return;
    }
    var running = !!status.running;
    var badge = D.el('span', 'badge sch-badge ' + (running ? 'sch-badge-on' : 'sch-badge-off'),
      running ? '运行中' : '已停止');
    box.appendChild(badge);
    box.appendChild(statItem('任务数', String(status.total == null ? items.length : status.total)
      + (status.enabled != null ? ('（启用 ' + status.enabled + '）') : '')));
    box.appendChild(statItem('下次触发', dash(status.next_run_at)));
    if (status.tick_seconds != null) box.appendChild(statItem('轮询', status.tick_seconds + 's'));
    if (status.now) box.appendChild(statItem('服务器时间', dash(status.now)));
  }
  function statItem(k, v) {
    var n = D.el('span', 'sch-status-item');
    n.appendChild(D.el('span', 'sch-status-k', k));
    n.appendChild(D.el('span', 'sch-status-v', v));
    return n;
  }

  /* ---------- 列表渲染 ---------- */
  function stateNode(text, kind) {
    var wrap = D.el('div', 'sch-state card');
    var ico = D.el('span', 'sch-state-ico');
    ico.innerHTML = D.icons[kind === 'error' ? 'info' : 'clock'];
    ico.style.display = 'inline-flex';
    wrap.appendChild(ico);
    wrap.appendChild(D.el('div', 'sch-state-text', text));
    return wrap;
  }
  function render() {
    var box = $('sch-list');
    if (!box) return;
    box.replaceChildren();
    if (loading) { box.appendChild(stateNode('正在加载定时任务…')); return; }
    if (errorMsg) {
      var err = stateNode('暂时无法加载定时任务：' + errorMsg, 'error');
      var retry = D.el('button', 'btn-ghost', '重试');
      retry.type = 'button';
      retry.addEventListener('click', load);
      err.appendChild(retry);
      box.appendChild(err);
      box.appendChild(D.el('div', 'empty-mini', '调度端点尚未就绪时页面保持可用，可稍后重试。'));
      return;
    }
    if (!items.length) {
      box.appendChild(stateNode('暂无定时任务，点击右上「新建任务」创建'));
      box.appendChild(D.el('div', 'empty-mini', '需保持 Harness 服务运行；定时默认 auto 模式，避免卡在审批。'));
      return;
    }
    items.forEach(function (s) { box.appendChild(card(s)); });
  }

  function metaItem(k, v, extraCls) {
    var n = D.el('div', 'sch-meta-item');
    n.appendChild(D.el('span', 'sch-meta-k', k));
    var value = D.el('span', 'sch-meta-v' + (extraCls ? (' ' + extraCls) : ''), v == null ? '—' : String(v));
    n.appendChild(value);
    return n;
  }
  function statusPill(st) {
    var s = String(st || '—');
    var cls = s === 'ok' ? 'sch-h-ok' : (s === 'error' ? 'sch-h-err' : 'sch-h-skip');
    return D.el('span', 'sch-h-status ' + cls, s);
  }
  function iconBtn(cls, iconName, label, fn) {
    var b = D.el('button', cls + ' sch-btn', label);
    b.type = 'button';
    if (iconName && D.icons[iconName]) {
      var i = D.el('span', 'sch-btn-ico');
      i.innerHTML = D.icons[iconName];
      i.style.display = 'inline-flex';
      b.insertBefore(i, b.firstChild);
    }
    b.addEventListener('click', function () {
      try { fn(); } catch (e) { toast('操作失败：' + ((e && e.message) || '未知错误'), 'error'); }
    });
    return b;
  }

  function card(s) {
    var name = s.name || s.id || '未命名任务';
    var enabled = s.enabled !== false;
    var action = (s.action && typeof s.action === 'object') ? s.action : {};
    var history = Array.isArray(s.history) ? s.history : [];
    var last = history.length ? history[0] : null;
    var root = D.el('div', 'card sch-card');

    var top = D.el('div', 'sch-card-top');
    var title = D.el('div', 'sch-card-title');
    title.appendChild(D.el('div', 'sch-name', name));
    title.appendChild(D.el('div', 'sch-trigger', s.trigger_text || triggerFallback(s.trigger)));
    top.appendChild(title);
    top.appendChild(D.el('span', 'row-gap'));
    var sw = D.el('button', 'switch' + (enabled ? ' on' : ''));
    sw.type = 'button';
    sw.title = enabled ? '点击停用' : '点击启用';
    sw.setAttribute('aria-label', '启用开关');
    sw.addEventListener('click', function () {
      try { toggle(s); } catch (e) { toast('启停失败：' + e.message, 'error'); }
    });
    top.appendChild(sw);
    root.appendChild(top);

    var meta = D.el('div', 'sch-meta');
    meta.appendChild(metaItem('剧本', action.playbook || '（无）'));
    meta.appendChild(metaItem('模式', action.mode || 'auto', 'sch-mode'));
    meta.appendChild(metaItem('上次运行', dash(s.last_run_at)));
    meta.appendChild(metaItem('下次运行', dash(s.next_run_at)));
    meta.appendChild(metaItem('运行次数', s.run_count == null ? '0' : String(s.run_count)));
    meta.appendChild(metaItem('最近状态', last ? (last.status || '—') : '—'));
    root.appendChild(meta);

    var acts = D.el('div', 'sch-actions');
    acts.appendChild(iconBtn('btn-ghost', 'play', '立即运行', function () { runNow(s); }));
    acts.appendChild(iconBtn('btn-ghost', null, '编辑', function () { openModal(s); }));
    acts.appendChild(iconBtn('btn-ghost', enabled ? 'pause' : 'play', enabled ? '停用' : '启用', function () { toggle(s); }));
    acts.appendChild(D.el('span', 'row-gap'));
    acts.appendChild(iconBtn('btn-danger-ghost', 'trash', '删除', function () { remove(s); }));
    root.appendChild(acts);

    var det = document.createElement('details');
    det.className = 'sch-history';
    var sum = document.createElement('summary');
    sum.appendChild(D.el('span', '', '运行历史（' + history.length + '）'));
    det.appendChild(sum);
    var body = D.el('div', 'sch-history-body');
    if (!history.length) {
      body.appendChild(D.el('div', 'empty-mini', '暂无运行记录'));
    } else {
      history.forEach(function (h) {
        var row = D.el('div', 'sch-h-row');
        row.appendChild(D.el('span', 'sch-h-time', dash(h.at)));
        row.appendChild(statusPill(h.status));
        if (h.task_id) {
          var tid = D.el('span', 'sch-h-task mono', h.task_id);
          tid.title = h.task_id;
          row.appendChild(tid);
        }
        if (h.error) {
          var em = D.el('span', 'sch-h-error', h.error);
          em.title = h.error;
          row.appendChild(em);
        }
        body.appendChild(row);
      });
    }
    det.appendChild(body);
    root.appendChild(det);
    return root;
  }
  function triggerFallback(tr) {
    if (!tr || typeof tr !== 'object') return '（未设置触发）';
    if (tr.type === 'interval') return '每隔 ' + (Number(tr.seconds) || 60) + ' 秒';
    if (tr.type === 'once') return '一次性 ' + String(tr.at || '');
    return 'cron ' + String(tr.expr || '');
  }

  /* ---------- 操作 ---------- */
  function toggle(s) {
    var next = !(s.enabled !== false);
    api('/api/schedules/' + enc(s.id) + '/toggle', {
      method: 'POST', body: JSON.stringify({ enabled: next })
    }).then(function (r) {
      if (r && r.ok === false) throw new Error(r.error || '操作失败');
      s.enabled = next;
      toast((next ? '已启用 ' : '已停用 ') + (s.name || s.id), 'success');
      load();
    }).catch(function (e) {
      toast('启停失败：' + ((e && e.message) || '未知错误'), 'error');
    });
  }
  function runNow(s) {
    api('/api/schedules/' + enc(s.id) + '/run', { method: 'POST' }).then(function (r) {
      if (r && r.ok === false) throw new Error(r.error || '运行失败');
      var tid = (r && r.task_id) ? String(r.task_id) : '';
      toast('已触发运行' + (tid ? ('，task_id=' + tid) : ''), 'success');
      load();
    }).catch(function (e) {
      toast('立即运行失败：' + ((e && e.message) || '未知错误'), 'error');
    });
  }
  function remove(s) {
    var name = s.name || s.id || '未命名任务';
    confirmBox('删除定时任务', '确定删除「' + name + '」？其运行历史也会一并移除。', function () {
      api('/api/schedules/' + enc(s.id), { method: 'DELETE' }).then(function (r) {
        if (r && r.ok === false) throw new Error(r.error || '删除被拒绝');
        toast('已删除任务「' + name + '」', 'success');
        load();
      }).catch(function (e) {
        toast('删除失败：' + ((e && e.message) || '未知错误'), 'error');
      });
    });
  }

  /* ---------- 新建 / 编辑模态 ---------- */
  function isEnabled() {
    var sw = $('sch-f-enabled');
    return !!(sw && sw.classList.contains('on'));
  }
  function setEnabled(on) {
    var sw = $('sch-f-enabled');
    if (sw) sw.classList.toggle('on', !!on);
    setText('sch-f-enabled-label', on ? '已启用' : '已停用');
  }
  function getWeekdays() {
    var box = $('sch-f-weekdays');
    if (!box) return [];
    var out = [];
    var cbs = box.querySelectorAll('input[type="checkbox"]');
    for (var i = 0; i < cbs.length; i++) {
      if (cbs[i].checked) out.push(parseInt(cbs[i].value, 10));
    }
    return out;
  }
  function setWeekdays(days) {
    var box = $('sch-f-weekdays');
    if (!box) return;
    var wanted = (days || []).map(function (x) { return Number(x); });
    var cbs = box.querySelectorAll('input[type="checkbox"]');
    for (var i = 0; i < cbs.length; i++) {
      cbs[i].checked = wanted.indexOf(parseInt(cbs[i].value, 10)) >= 0;
    }
  }
  var TRIGGER_WRAPS = [
    'sch-f-time-wrap', 'sch-f-week-wrap', 'sch-f-interval-wrap',
    'sch-f-once-wrap', 'sch-f-cron-wrap', 'sch-cron-hint'
  ];
  function syncTriggerFields() {
    var t = val('sch-f-trigger-type');
    var show = [];
    if (t === 'daily') show = ['sch-f-time-wrap'];
    else if (t === 'weekly') show = ['sch-f-time-wrap', 'sch-f-week-wrap'];
    else if (t === 'interval') show = ['sch-f-interval-wrap'];
    else if (t === 'once') show = ['sch-f-once-wrap'];
    else if (t === 'cron') show = ['sch-f-cron-wrap', 'sch-cron-hint'];
    TRIGGER_WRAPS.forEach(function (id) {
      var n = $(id);
      if (n) n.hidden = show.indexOf(id) < 0;
    });
  }
  function setTriggerType(t) {
    setVal('sch-f-trigger-type', t);
    syncTriggerFields();
  }
  function fillTrigger(tr) {
    var t = (tr && tr.type) || 'cron';
    if (t === 'interval') {
      setTriggerType('interval');
      setVal('sch-f-interval', String(Math.max(1, Math.round((Number(tr.seconds) || 60) / 60))));
      return;
    }
    if (t === 'once') {
      setTriggerType('once');
      setVal('sch-f-once', String(tr.at || '').slice(0, 16));
      return;
    }
    var expr = String((tr && tr.expr) || '').trim();
    var f = expr.split(/\s+/).filter(Boolean);
    if (f.length === 5) {
      var m = parseInt(f[0], 10), h = parseInt(f[1], 10);
      var time = (Number.isFinite(h) && Number.isFinite(m)) ? (pad(h) + ':' + pad(m)) : '09:00';
      var plain = Number.isFinite(h) && Number.isFinite(m);
      if (plain && f[2] === '*' && f[3] === '*' && f[4] === '*') {
        setTriggerType('daily'); setVal('sch-f-time', time); return;
      }
      if (plain && f[2] === '*' && f[3] === '*' && f[4] !== '*' && /^[\d,]+$/.test(f[4])) {
        setTriggerType('weekly');
        setVal('sch-f-time', time);
        setWeekdays(f[4].split(',').map(function (x) { return parseInt(x, 10); }));
        return;
      }
    }
    setTriggerType('cron');
    setVal('sch-f-cron', expr);
  }

  function openModal(s) {
    editing = s || null;
    setText('sch-modal-title', s ? '编辑定时任务' : '新建定时任务');
    setHint('sch-modal-hint', s ? ('任务 ID：' + (s.id || '—')) : '定时默认 auto 模式，避免卡在审批');
    setVal('sch-f-name', s ? (s.name || '') : '');
    setEnabled(s ? s.enabled !== false : true);

    renderPlaybookOptions();
    var action = (s && s.action && typeof s.action === 'object') ? s.action : {};
    if (s) fillTrigger(s.trigger);
    else {
      setTriggerType('daily');
      setVal('sch-f-time', '09:00');
      setWeekdays([1, 2, 3, 4, 5]);
      setVal('sch-f-interval', '60');
      setVal('sch-f-once', '');
      setVal('sch-f-cron', '0 9 * * 1-5');
    }
    ensurePlaybookOption(action.playbook || '');
    setVal('sch-f-playbook', action.playbook || '');
    setVal('sch-f-mode', action.mode || 'auto');
    setVal('sch-f-prompt', action.prompt || '');
    setVal('sch-f-budget', action.budget_usd == null ? '0.5' : String(action.budget_usd));
    setVal('sch-f-workspace', action.workspace || '');

    var modal = $('sch-modal'), bd = $('sch-modal-backdrop');
    if (modal) modal.hidden = false;
    if (bd) bd.hidden = false;
    var first = $('sch-f-name');
    if (first) { try { first.focus(); } catch (e) { /* ignore */ } }
    loadPlaybooks();
  }
  function closeModal() {
    var modal = $('sch-modal'), bd = $('sch-modal-backdrop');
    if (modal) modal.hidden = true;
    if (bd) bd.hidden = true;
    editing = null;
    setHint('sch-modal-hint', '');
    var btn = $('sch-modal-save');
    if (btn) { btn.disabled = false; btn.textContent = '保存'; }
  }

  function buildTrigger() {
    var t = val('sch-f-trigger-type');
    if (t === 'interval') {
      var mins = Math.max(1, parseInt(val('sch-f-interval'), 10) || 60);
      return { type: 'interval', seconds: mins * 60 };
    }
    if (t === 'once') {
      var at = val('sch-f-once').trim();
      if (!at) throw new Error('请选择一次性触发时间');
      return { type: 'once', at: at };
    }
    if (t === 'cron') {
      var expr = val('sch-f-cron').trim();
      if (!expr) throw new Error('请填写 cron 表达式');
      if (expr.split(/\s+/).filter(Boolean).length !== 5) {
        throw new Error('cron 需要 5 个字段：分 时 日 月 周');
      }
      return { type: 'cron', expr: expr };
    }
    var parts = (val('sch-f-time') || '09:00').split(':');
    var h = parseInt(parts[0], 10), m = parseInt(parts[1], 10);
    if (!Number.isFinite(h)) h = 9;
    if (!Number.isFinite(m)) m = 0;
    var dow = '*';
    if (t === 'weekly') {
      var days = getWeekdays();
      if (!days.length) throw new Error('请至少选择一个星期');
      dow = days.join(',');
    }
    return { type: 'cron', expr: m + ' ' + h + ' * * ' + dow };
  }
  function buildAction() {
    var text = val('sch-f-prompt').trim();
    if (!text) throw new Error('提示词为必填项');
    var budget = parseFloat(val('sch-f-budget'));
    if (!Number.isFinite(budget) || budget < 0) budget = 0;
    return {
      playbook: val('sch-f-playbook') || '',
      prompt: text,
      mode: val('sch-f-mode') || 'auto',
      workspace: val('sch-f-workspace').trim(),
      skills: [],
      budget_usd: budget
    };
  }
  function save() {
    var name = val('sch-f-name').trim();
    if (!name) { toast('请填写任务名称', 'warn'); setHint('sch-modal-hint', '名称为必填项'); return; }
    var payload;
    try {
      payload = {
        name: name,
        enabled: isEnabled(),
        trigger: buildTrigger(),
        action: buildAction()
      };
    } catch (e) {
      var msg = (e && e.message) || '表单填写有误';
      toast(msg, 'warn');
      setHint('sch-modal-hint', msg);
      return;
    }
    if (editing && editing.id) payload.id = editing.id;
    var isEdit = !!editing;
    var btn = $('sch-modal-save');
    if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
    setHint('sch-modal-hint', '');
    api('/api/schedules', {
      method: isEdit ? 'PUT' : 'POST',
      body: JSON.stringify(payload)
    }).then(function (r) {
      if (r && r.ok === false) throw new Error(r.error || '保存失败');
      toast(isEdit ? '定时任务已更新' : '定时任务已创建', 'success');
      closeModal();
      load();
    }).catch(function (e) {
      var m = (e && e.message) || '未知错误';
      toast('保存失败：' + m, 'error');
      setHint('sch-modal-hint', '保存失败：' + m);
    }).then(function () {
      if (btn) { btn.disabled = false; btn.textContent = '保存'; }
    });
  }

  /* ---------- 事件绑定 ---------- */
  function bind() {
    on('btn-sch-new', 'click', function () { openModal(null); });
    on('sch-modal-cancel', 'click', closeModal);
    on('sch-modal-backdrop', 'click', closeModal);
    on('sch-modal-save', 'click', save);
    on('sch-f-trigger-type', 'change', syncTriggerFields);
    on('sch-f-enabled', 'click', function () { setEnabled(!isEnabled()); });
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      var m = $('sch-modal');
      if (m && !m.hidden) closeModal();
    });
  }
  function init() {
    if (inited) return;
    inited = true;
    bind();
    render();
    loadPlaybooks();
  }
  function onShow() {
    if (!inited) init();
    load();
    loadPlaybooks();
  }

  window.SchedulesPage = { init: init, onShow: onShow };
})();
