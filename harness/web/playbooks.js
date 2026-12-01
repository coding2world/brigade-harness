/* Brigade Harness v2 · 剧本管理页
   普通 script，挂 window.PlaybooksPage，暴露 init() / onShow()。
   网络封装、确认模态、toast 复用 app.js 暴露的 window.Brigade（缺失时走轻量兜底）。 */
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
    /* 轻量兜底：直接复用页面内通用确认模态 DOM */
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
  var loading = false;
  var errorMsg = '';
  var editing = null;      // 正在编辑的剧本名，null 表示新建
  var inited = false;
  var reqSeq = 0;

  /* ---------- 步骤解析（前端正则，不依赖后端 steps 端点） ---------- */
  function stripFrontmatter(body) {
    var text = String(body == null ? '' : body);
    if (!/^\s*---\s*\r?\n/.test(text)) return text;
    var rest = text.replace(/^\s*---\s*\r?\n/, '');
    var end = rest.search(/\r?\n---\s*(?:\r?\n|$)/);
    if (end < 0) return text;
    return rest.slice(end).replace(/^\r?\n---\s*(?:\r?\n)?/, '');
  }
  function parseSteps(body) {
    var out = [];
    var lines = stripFrontmatter(body).split(/\r?\n/);
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i], m;
      if ((m = /^\s*[-*+]\s*\[([ xX])\]\s+(.+)$/.exec(line))) {
        out.push({ text: m[2].trim(), checked: m[1].toLowerCase() === 'x' });
      } else if ((m = /^\s*\d+[.)]\s+(.+)$/.exec(line))) {
        out.push({ text: m[1].trim(), checked: false });
      }
    }
    return out;
  }
  function renderStepPreview() {
    var box = $('pb-step-preview');
    if (!box) return;
    var steps = parseSteps(val('pb-f-body'));
    setText('pb-step-count', String(steps.length));
    box.replaceChildren();
    if (!steps.length) {
      box.appendChild(D.el('div', 'empty-mini', '用 - [ ] 或 1. 编号行定义步骤，这里会实时预览'));
      return;
    }
    steps.forEach(function (s, i) {
      var row = D.el('div', 'pb-step');
      row.appendChild(D.el('span', 'pb-step-num', String(i + 1)));
      row.appendChild(D.el('span', 'pb-step-mark' + (s.checked ? ' checked' : ''), s.checked ? '✓' : '○'));
      row.appendChild(D.el('span', 'pb-step-text', s.text));
      box.appendChild(row);
    });
  }

  /* ---------- 加载 ---------- */
  function load() {
    var seq = ++reqSeq;
    loading = true;
    errorMsg = '';
    render();
    api('/api/capabilities?kind=playbook').then(function (data) {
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

  function refreshSelect() {
    var b = bridge();
    if (b && typeof b.refreshPlaybookSelect === 'function') {
      try { b.refreshPlaybookSelect(); } catch (e) { console.warn(e); }
    }
  }

  /* ---------- 渲染 ---------- */
  function stateNode(text, kind) {
    var wrap = D.el('div', 'pb-state card');
    var ico = D.el('span', 'pb-state-ico');
    ico.innerHTML = (kind === 'error' ? (D.icons.info) : (D.icons.book));
    ico.style.display = 'inline-flex';
    wrap.appendChild(ico);
    wrap.appendChild(D.el('div', 'pb-state-text', text));
    return wrap;
  }
  function render() {
    var box = $('pb-list');
    if (!box) return;
    if ($('mine-count')) setText('mine-count', String(items.length));
    box.replaceChildren();
    if (loading) { box.appendChild(stateNode('正在加载剧本…')); return; }
    if (errorMsg) {
      var err = stateNode('暂时无法加载剧本列表：' + errorMsg, 'error');
      var retry = D.el('button', 'btn-ghost', '重试');
      retry.type = 'button';
      retry.addEventListener('click', load);
      err.appendChild(retry);
      box.appendChild(err);
      box.appendChild(D.el('div', 'empty-mini', '后端尚未就绪时，可稍后重试或点击「重载」。'));
      return;
    }
    var q = val('pb-search').trim().toLowerCase();
    var list = items.filter(function (p) {
      if (!q) return true;
      return ((p.name || '') + ' ' + (p.description || '') + ' ' + (p.id || '')).toLowerCase().indexOf(q) >= 0;
    });
    if (!list.length) {
      box.appendChild(stateNode(q ? '没有匹配的剧本' : '暂无剧本，点击右上「新建剧本」创建'));
      return;
    }
    list.forEach(function (p) { box.appendChild(card(p)); });
  }

  function actionBtn(cls, iconName, label, enabled, fn) {
    var b = D.el('button', cls + ' pb-btn', label);
    b.type = 'button';
    if (iconName && D.icons[iconName]) {
      var i = D.el('span', 'pb-btn-ico');
      i.innerHTML = D.icons[iconName];
      i.style.display = 'inline-flex';
      b.insertBefore(i, b.firstChild);
    }
    if (!enabled) {
      b.disabled = true;
      b.title = '插件来源只读，不可修改';
    } else {
      b.addEventListener('click', fn);
    }
    return b;
  }

  function card(p) {
    var name = p.name || p.id || '未命名';
    var local = String(p.source || '').toLowerCase() === 'local';
    var steps = parseSteps(p.body);
    var root = D.el('div', 'card pb-card');

    var top = D.el('div', 'pb-card-top');
    top.appendChild(D.el('div', 'pb-name', name));
    // 本地可编辑是常态，不再逐卡打标签；只有插件内的只读剧本需要提示
    if (!local) {
      top.appendChild(D.el('span', 'pb-tag pb-tag-readonly', '只读 · ' + (p.origin || p.source || '插件')));
    }
    root.appendChild(top);
    root.appendChild(D.el('div', 'pb-desc', p.description || '（无描述）'));

    var meta = D.el('div', 'pb-meta');
    meta.appendChild(D.el('span', 'pb-meta-item', '步骤 ' + steps.length));
    var path = p.path || p.origin || p.id || '';
    if (path) {
      var pth = D.el('span', 'pb-meta-item mono', path);
      pth.title = path;
      meta.appendChild(pth);
    }
    root.appendChild(meta);

    var acts = D.el('div', 'pb-actions');
    acts.appendChild(actionBtn('btn-ghost', null, '编辑', local, function () { openModal(p); }));
    acts.appendChild(actionBtn('btn-danger-ghost', 'trash', '删除', local, function () { remove(p); }));
    acts.appendChild(D.el('span', 'row-gap'));
    acts.appendChild(actionBtn('btn-ghost', 'play', '试跑', true, function () { tryRun(p); }));
    root.appendChild(acts);
    return root;
  }

  /* ---------- 新建 / 编辑模态 ---------- */
  function openModal(p) {
    editing = p ? (p.name || p.id || '') : null;
    setText('pb-modal-title', p ? '编辑剧本' : '新建剧本');
    setVal('pb-f-name', p ? (p.name || '') : '');
    var nameEl = $('pb-f-name');
    if (nameEl) {
      nameEl.readOnly = !!p;
      nameEl.classList.toggle('is-readonly', !!p);
    }
    setVal('pb-f-desc', p ? (p.description || '') : '');
    setVal('pb-f-body', p ? (p.body || '') : '');
    setHint('pb-modal-hint', p ? '名称不可修改；保存会覆盖同名剧本' : '');
    renderStepPreview();
    var modal = $('pb-modal'), bd = $('pb-modal-backdrop');
    if (modal) modal.hidden = false;
    if (bd) bd.hidden = false;
    var focusEl = p ? $('pb-f-desc') : $('pb-f-name');
    if (focusEl) { try { focusEl.focus(); } catch (e) { /* ignore */ } }

    /* 列表未带正文时，补拉详情（失败则保持原样，不影响编辑） */
    if (p && !p.body) {
      var cid = p.id || ('playbook:' + (p.name || ''));
      api('/api/capabilities/' + enc(cid)).then(function (d) {
        if (d && typeof d.body === 'string' && !val('pb-f-body')) {
          setVal('pb-f-body', d.body);
          renderStepPreview();
        }
      }).catch(function () { /* 容错 */ });
    }
  }
  function closeModal() {
    var modal = $('pb-modal'), bd = $('pb-modal-backdrop');
    if (modal) modal.hidden = true;
    if (bd) bd.hidden = true;
    editing = null;
    setHint('pb-modal-hint', '');
    var btn = $('pb-modal-save');
    if (btn) { btn.disabled = false; btn.textContent = '保存'; }
  }

  function save() {
    var name = val('pb-f-name').trim();
    if (!name) { toast('请填写剧本名称', 'warn'); setHint('pb-modal-hint', '名称为必填项'); return; }
    var payload = {
      kind: 'playbook',
      name: name,
      description: val('pb-f-desc').trim(),
      body: val('pb-f-body')
    };
    var isEdit = !!editing;
    var btn = $('pb-modal-save');
    if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
    setHint('pb-modal-hint', '');
    api('/api/capabilities', {
      method: isEdit ? 'PUT' : 'POST',
      body: JSON.stringify(payload)
    }).then(function (r) {
      if (!r || typeof r !== 'object' || !(r.id || r.name)) {
        throw new Error('后端未确认保存结果');
      }
      toast(isEdit ? '剧本已更新' : '剧本已创建', 'success');
      closeModal();
      load();
      refreshSelect();
    }).catch(function (e) {
      var msg = (e && e.message) ? e.message : '未知错误';
      toast('保存失败：' + msg, 'error');
      setHint('pb-modal-hint', '保存失败：' + msg);
    }).then(function () {
      if (btn) { btn.disabled = false; btn.textContent = '保存'; }
    });
  }

  function remove(p) {
    var name = p.name || p.id || '未命名';
    var cid = p.id || ('playbook:' + (p.name || ''));
    confirmBox('删除剧本', '确定删除「' + name + '」？对应的本地 Markdown 文件会被移除。', function () {
      api('/api/capabilities/' + enc(cid), { method: 'DELETE' }).then(function (r) {
        if (r && r.ok === false) throw new Error(r.error || '删除被拒绝');
        toast('已删除剧本「' + name + '」', 'success');
        load();
        refreshSelect();
      }).catch(function (e) {
        toast('删除失败：' + ((e && e.message) || '未知错误'), 'error');
      });
    });
  }

  function reload() {
    api('/api/capabilities/reload', { method: 'POST' }).then(function () {
      toast('资产索引已重载', 'success');
    }).catch(function (e) {
      toast('重载失败：' + ((e && e.message) || '未知错误'), 'error');
    }).then(function () {
      load();
      refreshSelect();
    });
  }

  /* ---------- 试跑：选中剧本并切回对话页 ---------- */
  function tryRun(p) {
    var name = p.name || p.id || '';
    var sel = $('playbook-select');
    if (sel) {
      var found = false;
      for (var i = 0; i < sel.options.length; i++) {
        if (sel.options[i].value === name) { found = true; break; }
      }
      if (!found) {
        var opt = document.createElement('option');
        opt.value = name;
        opt.textContent = name;
        sel.appendChild(opt);
      }
      sel.value = name;
    }
    var b = bridge();
    if (b && typeof b.setView === 'function') {
      b.setView('chat');
    } else {
      /* 兜底：直接切换视图 class */
      ['chat', 'memory', 'market', 'schedules'].forEach(function (v) {
        var n = $('view-' + v);
        if (n) n.classList.toggle('active', v === 'chat');
      });
    }
    var input = $('input');
    if (input) { try { input.focus(); } catch (e) { /* ignore */ } }
    toast('已选择剧本「' + name + '」，在对话页输入目标即可试跑', 'success');
  }

  /* ---------- 事件绑定 ---------- */
  function bind() {
    on('btn-pb-new', 'click', function () { openModal(null); });
    on('btn-pb-reload', 'click', reload);
    on('pb-search', 'input', render);
    on('pb-modal-cancel', 'click', closeModal);
    on('pb-modal-backdrop', 'click', closeModal);
    on('pb-modal-save', 'click', save);
    on('pb-f-body', 'input', renderStepPreview);
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      var m = $('pb-modal');
      if (m && !m.hidden) closeModal();
    });
  }

  function init() {
    if (inited) return;
    inited = true;
    bind();
    render();
  }
  function onShow() {
    if (!inited) init();
    load();
  }

  window.PlaybooksPage = { init: init, onShow: onShow };
})();
