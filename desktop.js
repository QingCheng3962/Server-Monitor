/* Server Monitor · 虚拟桌面（无第三方依赖，纯原生 JS） */
(function () {
  'use strict';
  if (window.Desktop) return;

  var SETTINGS_KEY = 'sm_desktop_settings';
  var LOGIN_KEY = 'sm_desktop_user';
  var DEFAULT_SETTINGS = { theme: 'dark', accent: 'teal', wallpaper: 0, user: 'admin' };
  var WALLPAPERS = [
    { name: '极光', css: 'radial-gradient(600px 340px at 12% -10%, rgba(94,234,212,.34), transparent 58%), radial-gradient(520px 320px at 100% 110%, rgba(96,165,250,.34), transparent 58%), linear-gradient(160deg,#071019,#0b1830 55%,#060c14)' },
    { name: '紫夜', css: 'radial-gradient(520px 320px at 82% 0%, rgba(167,139,250,.42), transparent 58%), radial-gradient(520px 360px at 8% 100%, rgba(251,113,133,.32), transparent 58%), linear-gradient(150deg,#120a26,#241344 52%,#0c0718)' },
    { name: '落日', css: 'radial-gradient(560px 320px at 50% -10%, rgba(251,191,36,.34), transparent 60%), radial-gradient(480px 320px at 92% 100%, rgba(251,146,60,.36), transparent 58%), linear-gradient(170deg,#1b1206,#2b1d0a 46%,#0c0905)' },
    { name: '森林', css: 'radial-gradient(520px 320px at 0% 0%, rgba(52,211,153,.34), transparent 58%), radial-gradient(520px 320px at 100% 100%, rgba(34,211,238,.3), transparent 58%), linear-gradient(140deg,#04140f,#0a2620 50%,#04101a)' },
    { name: '石墨', css: 'radial-gradient(520px 300px at 20% 10%, rgba(148,163,184,.36), transparent 58%), radial-gradient(560px 380px at 90% 90%, rgba(71,85,105,.5), transparent 58%), linear-gradient(155deg,#0f141b,#1e2836 56%,#0b0f15)' },
    { name: '晚霞', css: 'radial-gradient(600px 360px at 85% 0%, rgba(244,114,182,.34), transparent 58%), radial-gradient(520px 320px at 0% 100%, rgba(129,140,248,.38), transparent 58%), linear-gradient(150deg,#170a1f,#1d1238 52%,#0a0714)' }
  ];
  var ACCENTS = ['teal', 'blue', 'violet', 'rose', 'amber', 'green', 'cyan', 'orange'];
  var ACCENT_COLORS = { teal: '#14b8a6', blue: '#3b82f6', violet: '#8b5cf6', rose: '#f43f5e', amber: '#f59e0b', green: '#22c55e', cyan: '#06b6d4', orange: '#f97316' };

  var root = null;
  var mountEl = null;
  var settings = loadSettings();
  var session = { loggedUser: null, locked: false, started: false, platform: 'windows' };
  var windows = {};     // id -> win
  var winSeq = 0;
  var zTop = 10;
  var activeWin = null;

  function $(sel, ctx) { return (ctx || document).querySelector(sel); }
  function $all(sel, ctx) { return Array.prototype.slice.call((ctx || document).querySelectorAll(sel)); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function el(tag, cls, html) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html != null) e.innerHTML = html;
    return e;
  }
  function fmtBytes(n) {
    if (n == null || isNaN(n)) return '—';
    var u = ['B', 'KB', 'MB', 'GB', 'TB'], i = 0, v = Number(n);
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return v.toFixed(v >= 100 || i === 0 ? 0 : 1) + ' ' + u[i];
  }
  function fmtTime(ts) {
    if (!ts) return '—';
    var d = new Date(ts * 1000), p = function (x) { return x < 10 ? '0' + x : '' + x; };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }
  function fmtUptime(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    var d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
    if (d > 0) return d + ' 天 ' + h + ' 小时';
    if (h > 0) return h + ' 小时 ' + m + ' 分';
    return m + ' 分 ' + (sec % 60) + ' 秒';
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  function api(url, opts) {
    opts = opts || {};
    if (opts.body && !(opts.body instanceof Blob) && typeof opts.body !== 'string') {
      opts.body = JSON.stringify(opts.body);
      opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
    }
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) { try { location.reload(); } catch (e) { /* ignore */ } }
      return r.json().catch(function () { return { ok: false, error: 'HTTP ' + r.status }; }).then(function (d) {
        if (!r.ok && d && d.ok !== false && d.error === undefined) d = { ok: false, error: 'HTTP ' + r.status };
        if (!r.ok) { var err = new Error((d && d.error) || ('HTTP ' + r.status)); err.data = d; throw err; }
        return d;
      });
    });
  }

  /* ---------------- 设置 / 提示 ---------------- */
  function loadSettings() {
    var s = Object.assign({}, DEFAULT_SETTINGS);
    try {
      var raw = JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}');
      if (raw && typeof raw === 'object') {
        if (raw.theme === 'light' || raw.theme === 'dark') s.theme = raw.theme;
        if (ACCENTS.indexOf(raw.accent) >= 0) s.accent = raw.accent;
        if (typeof raw.wallpaper === 'number' && raw.wallpaper >= 0 && raw.wallpaper < WALLPAPERS.length) s.wallpaper = raw.wallpaper;
        if (typeof raw.user === 'string' && raw.user.trim()) s.user = raw.user.trim().slice(0, 30);
      }
    } catch (e) { /* ignore */ }
    return s;
  }
  function saveSettings() {
    try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) { /* ignore */ }
  }
  function applySettings() {
    if (!root) return;
    root.dataset.theme = settings.theme;
    root.dataset.accent = settings.accent;
    root.dataset.wall = String(settings.wallpaper);
  }
  function setSettings(patch) {
    Object.assign(settings, patch);
    saveSettings();
    applySettings();
  }

  var toastTimer = null;
  function toast(msg) {
    if (!root) return;
    var t = $('.dt-toast', root);
    if (!t) { t = el('div', 'dt-toast'); root.appendChild(t); }
    t.textContent = msg;
    t.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.classList.remove('show'); }, 2200);
  }

  /* ---------------- 弹窗 ---------------- */
  function dialog(opts) {
    return new Promise(function (resolve) {
      var layer = el('div', 'dt-modal-layer');
      layer.style.zIndex = 90;
      var box = el('div', 'dt-dialog');
      box.style.width = (opts.width || 420) + 'px';
      box.innerHTML = '<div class="dt-dialog-head">' + esc(opts.title || '') + '</div>' +
        '<div class="dt-dialog-body"></div><div class="dt-dialog-foot"></div>';
      var body = $('.dt-dialog-body', box);
      if (typeof opts.body === 'string') body.innerHTML = opts.body; else if (opts.body) body.appendChild(opts.body);
      var foot = $('.dt-dialog-foot', box);
      var done = false;
      function close(val) {
        if (done) return; done = true;
        document.removeEventListener('keydown', onKey);
        if (layer.parentNode) layer.parentNode.removeChild(layer);
        resolve(val);
      }
      function onKey(e) { if (e.key === 'Escape') { e.stopPropagation(); close(null); } }
      (opts.buttons || [{ label: '确定', value: true, primary: true }]).forEach(function (b) {
        var btn = el('button', 'dt-btn' + (b.primary ? ' primary' : '') + (b.danger ? ' danger' : ''), esc(b.label));
        btn.addEventListener('click', function () {
          if (b.onClick) { var r = b.onClick(body); if (r === false) return; close(r === undefined ? true : r); return; }
          close(b.value === undefined ? true : b.value);
        });
        foot.appendChild(btn);
      });
      layer.appendChild(box);
      layer.addEventListener('mousedown', function (e) { if (e.target === layer && opts.dismissable !== false) close(null); });
      root.appendChild(layer);
      document.addEventListener('keydown', onKey, true);
      var first = $('input,textarea', body);
      if (first) setTimeout(function () { first.focus(); if (first.select) first.select(); }, 30);
      if (opts.onReady) opts.onReady(body, close);
    });
  }
  function askInput(title, label, defaultValue, placeholder, okText) {
    return dialog({
      title: title,
      body: '<p>' + esc(label) + '</p><input class="dt-input" data-role="val" value="' + esc(defaultValue || '') + '" placeholder="' + esc(placeholder || '') + '">',
      buttons: [
        { label: '取消', value: null },
        {
          label: okText || '确定', primary: true, onClick: function (body) {
            var v = $('[data-role="val"]', body).value.trim();
            if (!v) { toast('名称不能为空'); return false; }
            return v;
          }
        }
      ],
      onReady: function (body, close) {
        var inp = $('[data-role="val"]', body);
        inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); $('.dt-dialog-foot .primary', inp.closest('.dt-dialog')).click(); } });
      }
    });
  }
  function confirmDlg(title, text, okText, danger) {
    return dialog({
      title: title,
      body: '<p style="margin:0">' + esc(text) + '</p>',
      buttons: [{ label: '取消', value: null }, { label: okText || '确定', primary: !danger, danger: !!danger, value: true }]
    }).then(function (v) { return v === true; });
  }

  /* ---------------- 应用定义（在下方实现处填充） ---------------- */
  var APPS = {
    files: { id: 'files', title: '文件管理', icon: '📁', w: 920, h: 600, single: true, build: buildFiles },
    terminal: { id: 'terminal', title: '终端', icon: '⌨️', w: 840, h: 540, single: false, build: buildTerminal },
    sysmon: { id: 'sysmon', title: '系统监视器', icon: '📊', w: 840, h: 620, single: true, build: buildSysmon },
    sysinfo: { id: 'sysinfo', title: '服务器信息', icon: '🖥️', w: 780, h: 600, single: true, build: buildSysinfo },
    editor: { id: 'editor', title: '文本编辑器', icon: '📝', w: 780, h: 580, single: false, build: buildEditor },
    settings: { id: 'settings', title: '设置', icon: '⚙️', w: 660, h: 590, single: true, build: buildSettings }
  };

  /* ---------------- 窗口管理 ---------------- */
  function winArea() {
    var host = $('.dt-windows', root);
    var r = host.getBoundingClientRect();
    return { w: r.width, h: r.height, left: r.left, top: r.top };
  }
  function isNarrow() { return window.innerWidth <= 680; }

  function openApp(appId, opts) {
    opts = opts || {};
    var app = APPS[appId];
    if (!app) return null;
    if (app.single) {
      for (var k in windows) {
        if (windows[k].appId === appId) {
          var w = windows[k];
          if (w.onArgs && (opts.path || opts.cwd)) w.onArgs(opts);
          restoreWin(w); focusWin(w);
          return w;
        }
      }
    }
    if (appId === 'editor' && opts.path) {
      for (var k2 in windows) {
        if (windows[k2].appId === 'editor' && windows[k2].opts && windows[k2].opts.path === opts.path) {
          restoreWin(windows[k2]); focusWin(windows[k2]);
          return windows[k2];
        }
      }
    }
    var id = 'w' + (++winSeq);
    var area = winArea();
    var W = Math.min(app.w, Math.max(280, area.w - 24));
    var H = Math.min(app.h, Math.max(200, area.h - 24));
    var max = isNarrow();
    var offset = (winSeq % 6) * 26;
    var x = max ? 0 : Math.max(12, Math.min(area.w - W - 12, Math.floor((area.w - W) / 2) + offset - 60));
    var y = max ? 0 : Math.max(8, Math.min(area.h - H - 8, 38 + offset - 40));
    var node = el('div', 'dt-win');
    node.dataset.id = id;
    node.style.left = x + 'px'; node.style.top = y + 'px';
    node.style.width = W + 'px'; node.style.height = H + 'px';
    node.innerHTML = '<div class="dt-titlebar">' +
      '<span class="dt-tb-icon">' + app.icon + '</span>' +
      '<span class="dt-tb-title">' + esc(app.title) + '</span>' +
      '<button class="dt-tb-btn" data-act="min" title="最小化">—</button>' +
      '<button class="dt-tb-btn" data-act="max" title="最大化 / 还原">▢</button>' +
      '<button class="dt-tb-btn close" data-act="close" title="关闭">✕</button>' +
      '</div><div class="dt-win-body"></div>' +
      ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'].map(function (d) { return '<div class="dt-resize ' + d + '" data-dir="' + d + '"></div>'; }).join('');
    $('.dt-windows', root).appendChild(node);
    var win = {
      id: id, appId: appId, app: app, el: node, body: $('.dt-win-body', node), opts: opts,
      rect: { x: x, y: y, w: W, h: H }, prevRect: { x: x, y: y, w: W, h: H },
      maximized: false, minimized: false, closed: false, cleanups: []
    };
    windows[id] = win;
    bindWinEvents(win);
    try { app.build(win, opts); } catch (e) { win.body.innerHTML = '<div class="dt-empty">应用加载失败：' + esc(e.message || e) + '</div>'; }
    if (max || opts.maximized) {
      applyMaximize(win, true);
    }
    focusWin(win);
    renderTasks();
    return win;
  }

  function applyRect(win) {
    win.el.style.left = win.rect.x + 'px';
    win.el.style.top = win.rect.y + 'px';
    win.el.style.width = win.rect.w + 'px';
    win.el.style.height = win.rect.h + 'px';
  }
  function applyMaximize(win, on) {
    var area = winArea();
    if (on) {
      if (!win.maximized) win.prevRect = Object.assign({}, win.rect);
      win.maximized = true;
      win.el.classList.add('maximized');
      win.rect = { x: 0, y: 0, w: area.w, h: area.h };
    } else {
      win.maximized = false;
      win.el.classList.remove('maximized');
      var pr = win.prevRect;
      pr.x = Math.max(0, Math.min(pr.x, Math.max(0, area.w - pr.w)));
      pr.y = Math.max(0, Math.min(pr.y, Math.max(0, area.h - pr.h)));
      pr.w = Math.min(pr.w, area.w); pr.h = Math.min(pr.h, area.h);
      win.rect = { x: pr.x, y: pr.y, w: pr.w, h: pr.h };
    }
    applyRect(win);
    if (win.onBounds) { try { win.onBounds(); } catch (e) { /* ignore */ } }
  }
  function snapRect(mode) {
    var a = winArea();
    if (mode === 'left') return { x: 0, y: 0, w: Math.round(a.w / 2), h: a.h, max: false };
    if (mode === 'right') return { x: Math.round(a.w / 2), y: 0, w: a.w - Math.round(a.w / 2), h: a.h, max: false };
    if (mode === 'top') return { x: 0, y: 0, w: a.w, h: Math.round(a.h / 2), max: false };
    return { x: 0, y: 0, w: a.w, h: a.h, max: true };
  }
  function applySnap(win, mode) {
    var r = snapRect(mode);
    win.el.classList.add('snapping');
    if (mode !== 'max' && win.maximized) { win.maximized = false; win.el.classList.remove('maximized'); }
    win.maximized = r.max;
    win.el.classList.toggle('maximized', r.max);
    win.rect = { x: r.x, y: r.y, w: r.w, h: r.h };
    if (!r.max) win.prevRect = Object.assign({}, win.rect);
    applyRect(win);
    setTimeout(function () { win.el.classList.remove('snapping'); if (win.onBounds) { try { win.onBounds(); } catch (e) { /* ignore */ } } }, 190);
  }
  function focusWin(win) {
    if (!win || win.closed) return;
    Object.keys(windows).forEach(function (k) { windows[k].el.classList.remove('active'); });
    win.el.classList.add('active');
    win.el.style.zIndex = ++zTop;
    activeWin = win;
    if (win.onFocus) { try { win.onFocus(); } catch (e) { /* ignore */ } }
    renderTasks();
  }
  function restoreWin(win) {
    if (!win) return;
    if (win.minimized) { win.minimized = false; win.el.classList.remove('minimized'); }
  }
  function minimizeWin(win) {
    win.minimized = true;
    win.el.classList.add('minimized');
    if (activeWin === win) activeWin = null;
    var next = null, best = 0;
    Object.keys(windows).forEach(function (k) {
      var w = windows[k];
      if (!w.minimized && w !== win) { var z = parseInt(w.el.style.zIndex || '0', 10); if (z > best) { best = z; next = w; } }
    });
    if (next) focusWin(next);
    renderTasks();
  }
  function closeWin(win) {
    if (!win || win.closed) return;
    var doClose = function () {
      win.closed = true;
      (win.cleanups || []).forEach(function (fn) { try { fn(); } catch (e) { /* ignore */ } });
      if (win.onClose) { try { win.onClose(); } catch (e) { /* ignore */ } }
      if (win.el.parentNode) win.el.parentNode.removeChild(win.el);
      delete windows[win.id];
      if (activeWin === win) activeWin = null;
      renderTasks();
    };
    if (win.beforeClose) {
      Promise.resolve(win.beforeClose()).then(function (ok) { if (ok !== false) doClose(); }).catch(function () { });
    } else doClose();
  }
  function toggleMax(win) { applyMaximize(win, !win.maximized); }

  function bindWinEvents(win) {
    var node = win.el;
    node.addEventListener('pointerdown', function (e) {
      if (node.classList.contains('maximized') && e.target.closest('.dt-titlebar')) return;
      if (!node.classList.contains('active')) focusWin(win);
    }, true);
    $('.dt-titlebar', node).addEventListener('pointerdown', function (e) {
      if (e.button !== 0) return;
      if (e.target.closest('.dt-tb-btn')) return;
      startDrag(win, e);
    });
    $('.dt-titlebar', node).addEventListener('dblclick', function (e) {
      if (e.target.closest('.dt-tb-btn')) return;
      toggleMax(win);
    });
    $all('.dt-tb-btn', node).forEach(function (b) {
      b.addEventListener('click', function (e) {
        e.stopPropagation();
        var act = b.dataset.act;
        if (act === 'min') minimizeWin(win);
        else if (act === 'max') toggleMax(win);
        else if (act === 'close') closeWin(win);
      });
    });
    $all('.dt-resize', node).forEach(function (h) {
      h.addEventListener('pointerdown', function (e) {
        if (e.button !== 0 || win.maximized) return;
        e.stopPropagation();
        startResize(win, e, h.dataset.dir);
      });
    });
    // 触屏双击标题栏最大化，双击文件等由各自应用处理
  }

  function startDrag(win, e) {
    if (win.closed) return;
    var area = winArea();
    var preview = $('.dt-snap-preview', root);
    var pid = null;
    var startX = e.clientX, startY = e.clientY;
    var orig = { x: win.rect.x, y: win.rect.y, w: win.rect.w, h: win.rect.h };
    var wasMax = win.maximized;
    var dragging = false;
    var mode = null; // 'left' | 'right' | 'top'
    var inTop = false;
    var topTimer = null;
    var pointer = { x: 0, y: 0 };
    var title = $('.dt-titlebar', win.el);

    function showPreview(m) {
      mode = m;
      var r = snapRect(m);
      preview.style.left = r.x + 'px'; preview.style.top = r.y + 'px';
      preview.style.width = r.w + 'px'; preview.style.height = r.h + 'px';
      preview.classList.add('show');
    }
    function hidePreview() { mode = null; preview.classList.remove('show'); }
    function clearTopTimer() { if (topTimer) { clearTimeout(topTimer); topTimer = null; } }

    function onMove(ev) {
      if (ev.pointerId !== pid) return;
      var dx = ev.clientX - startX, dy = ev.clientY - startY;
      if (!dragging) {
        if (Math.abs(dx) + Math.abs(dy) < 4) return;
        dragging = true;
        win.el.classList.add('dragging');
        if (wasMax) {
          // 从最大化状态拖出：还原为上次大小，并让标题栏保持在指针下方
          win.maximized = false;
          win.el.classList.remove('maximized');
          var pr = win.prevRect || { x: 20, y: 20, w: Math.min(900, area.w - 40), h: Math.min(600, area.h - 40) };
          pr.w = Math.min(pr.w, Math.max(280, area.w)); pr.h = Math.min(pr.h, Math.max(170, area.h));
          // 之前若处于贴靠/铺满状态（几乎占满可用区域），拖出时改用默认浮动尺寸
          if (pr.w >= area.w * 0.9 || pr.h >= area.h * 0.9) {
            pr.w = Math.min(Math.round(area.w * 0.62), area.w);
            pr.h = Math.min(Math.round(area.h * 0.72), area.h);
          }
          var ratioX = Math.min(Math.max((startX - area.left) / Math.max(1, area.w), 0.08), 0.92);
          pr.x = Math.max(0, Math.min(area.w - pr.w, Math.round((startX - area.left) - pr.w * ratioX)));
          pr.y = Math.max(0, Math.min(area.h - 36, Math.round(ev.clientY - area.top - 20)));
          win.rect = { x: pr.x, y: pr.y, w: pr.w, h: pr.h };
          applyRect(win);
          orig = { x: pr.x, y: pr.y, w: pr.w, h: pr.h };
          startX = ev.clientX; startY = ev.clientY;
          dx = 0; dy = 0;
        }
        try { title.setPointerCapture(ev.pointerId); } catch (e2) { /* ignore */ }
      }
      var px = ev.clientX - area.left, py = ev.clientY - area.top;
      pointer.x = px; pointer.y = py;
      var nx2 = Math.max(-win.rect.w + 90, Math.min(area.w - 90, orig.x + dx));
      var ny2 = Math.max(0, Math.min(area.h - 36, orig.y + dy));
      win.rect.x = nx2; win.rect.y = ny2;
      applyRect(win);

      // 边缘贴靠检测
      if (px <= 6) { clearTopTimer(); inTop = false; showPreview('left'); }
      else if (px >= area.w - 6) { clearTopTimer(); inTop = false; showPreview('right'); }
      else if (py <= 6) {
        if (!inTop) {
          inTop = true;
          hidePreview();
          clearTopTimer();
          topTimer = setTimeout(function () {
            if (inTop && dragging) showPreview('top');
          }, 2000);
        }
      } else {
        inTop = false;
        clearTopTimer();
        hidePreview();
      }
    }
    function onUp(ev) {
      if (ev.pointerId !== pid) return;
      title.removeEventListener('pointermove', onMove);
      title.removeEventListener('pointerup', onUp);
      title.removeEventListener('pointercancel', onUp);
      clearTopTimer();
      try { title.releasePointerCapture(pid); } catch (e2) { /* ignore */ }
      win.el.classList.remove('dragging');
      preview.classList.remove('show');
      if (!dragging) { inTop = false; return; }
      if (mode) {
        applySnap(win, mode);
      } else if (inTop || (ev.clientY - area.top) <= 8) {
        if (ev.clientY - area.top <= 8 || inTop) applyMaximize(win, true);
      }
      inTop = false; mode = null; dragging = false;
    }
    e.preventDefault();
    pid = e.pointerId;
    title.addEventListener('pointermove', onMove);
    title.addEventListener('pointerup', onUp);
    title.addEventListener('pointercancel', onUp);
  }

  function startResize(win, e, dir) {
    e.preventDefault();
    var handle = e.target;
    var pid = e.pointerId;
    var area = winArea();
    var sx = e.clientX, sy = e.clientY;
    var r0 = Object.assign({}, win.rect);
    var MINW = 280, MINH = 170;
    function onMove(ev) {
      if (ev.pointerId !== pid) return;
      var dx = ev.clientX - sx, dy = ev.clientY - sy;
      var r = { x: r0.x, y: r0.y, w: r0.w, h: r0.h };
      if (dir.indexOf('e') >= 0) r.w = Math.max(MINW, Math.min(area.w - r.x, r0.w + dx));
      if (dir.indexOf('s') >= 0) r.h = Math.max(MINH, Math.min(area.h - r.y, r0.h + dy));
      if (dir.indexOf('w') >= 0) {
        var nw = Math.max(MINW, Math.min(r0.x + r0.w, r0.w - dx));
        r.x = r0.x + r0.w - nw; r.w = nw;
      }
      if (dir.indexOf('n') >= 0) {
        var nh = Math.max(MINH, Math.min(r0.y + r0.h, r0.h - dy));
        r.y = r0.y + r0.h - nh; r.h = nh;
      }
      win.rect = r;
      applyRect(win);
      if (win.onBounds) { try { win.onBounds(); } catch (e2) { /* ignore */ } }
    }
    function onUp(ev) {
      if (ev.pointerId !== pid) return;
      handle.removeEventListener('pointermove', onMove);
      handle.removeEventListener('pointerup', onUp);
      handle.removeEventListener('pointercancel', onUp);
      win.el.classList.remove('resizing');
      if (!win.maximized) { win.prevRect = Object.assign({}, win.rect); }
      if (win.onBounds) { try { win.onBounds(); } catch (e2) { /* ignore */ } }
    }
    win.el.classList.add('resizing');
    try { handle.setPointerCapture(pid); } catch (e2) { /* ignore */ }
    handle.addEventListener('pointermove', onMove);
    handle.addEventListener('pointerup', onUp);
    handle.addEventListener('pointercancel', onUp);
  }

  /* ---------------- 任务栏 / 开始菜单 ---------------- */
  function renderTasks() {
    var box = $('.dt-tasks', root);
    if (!box) return;
    box.innerHTML = Object.keys(windows).map(function (id) {
      var w = windows[id];
      var cls = 'dt-task' + (w === activeWin && !w.minimized ? ' active' : '') + (w.minimized ? ' minimized' : '');
      return '<button class="' + cls + '" data-id="' + id + '"><span>' + w.app.icon + '</span><span class="dt-task-title">' + esc(w.title || w.app.title) + '</span></button>';
    }).join('');
  }
  function updateClock() {
    var now = new Date();
    var p = function (x) { return x < 10 ? '0' + x : '' + x; };
    var hhmm = p(now.getHours()) + ':' + p(now.getMinutes());
    var date = now.getFullYear() + '/' + p(now.getMonth() + 1) + '/' + p(now.getDate());
    var hhmmss = hhmm + ':' + p(now.getSeconds());
    var c = $('.dt-clock', root);
    if (c) { $('b', c).textContent = hhmm; $('span', c).textContent = date; }
    var lt = $('.dt-lock-time', root), ld = $('.dt-lock-date', root);
    if (lt) lt.textContent = hhmm;
    if (ld) ld.textContent = date + ' · 星期' + ['日', '一', '二', '三', '四', '五', '六'][now.getDay()] + ' ' + p(now.getSeconds());
  }

  function toggleStartMenu(force) {
    var m = $('.dt-startmenu', root);
    var open = force === undefined ? m.classList.contains('dt-hidden') : force;
    m.classList.toggle('dt-hidden', !open);
    $('.dt-start-btn', root).classList.toggle('open', open);
    hideTrayMenu();
  }
  function hideStartMenu() { toggleStartMenu(false); }

  function buildStartMenu() {
    var items = Object.keys(APPS).map(function (id) {
      var a = APPS[id];
      return '<button class="dt-start-item" data-app="' + id + '"><span class="dt-icon-glyph">' + a.icon + '</span><span>' + esc(a.title) + '</span></button>';
    }).join('');
    return '<div class="dt-start-head"><div class="dt-avatar">' + esc((settings.user || 'A').slice(0, 1).toUpperCase()) + '</div>' +
      '<div><div class="dt-user">' + esc(settings.user || 'admin') + '</div><div class="dt-user-sub">本地会话</div></div></div>' +
      '<div class="dt-start-grid">' + items + '</div>' +
      '<div class="dt-start-foot"><button class="dt-btn" data-act="lock">锁定</button><button class="dt-btn danger" data-act="logout">退出登录</button></div>';
  }

  function showMenu(items, x, y) {
    hideMenus();
    var m = el('div', 'dt-menu');
    m.innerHTML = items.map(function (it) {
      if (it === '-') return '<hr>';
      if (it.label && it.header) return '<div class="dt-menu-label">' + esc(it.label) + '</div>';
      return '<button data-k="' + esc(it.key) + '"' + (it.danger ? ' class="danger"' : '') + '>' + (it.icon ? '<span>' + it.icon + '</span>' : '') + esc(it.label) + '</button>';
    }).join('');
    root.appendChild(m);
    var area = root.getBoundingClientRect();
    var mw = m.offsetWidth, mh = m.offsetHeight;
    m.style.left = Math.max(6, Math.min(area.width - mw - 6, x)) + 'px';
    m.style.top = Math.max(6, Math.min(area.height - mh - 6, y)) + 'px';
    m.addEventListener('click', function (e) {
      var b = e.target.closest('button[data-k]');
      if (!b) return;
      var it = items.filter(function (i) { return i !== '-' && i.key === b.dataset.k; })[0];
      hideMenus();
      if (it && it.action) it.action();
    });
    return m;
  }
  function hideMenus() {
    $all('.dt-menu', root).forEach(function (m) { m.parentNode.removeChild(m); });
  }
  function hideTrayMenu() { hideMenus(); }

  function showDesktopContext(x, y) {
    showMenu([
      { key: 'files', icon: '📁', label: '打开文件管理', action: function () { openApp('files'); } },
      { key: 'term', icon: '⌨️', label: '打开终端', action: function () { openApp('terminal'); } },
      '-',
      { key: 'wall', icon: '🖼️', label: '更换壁纸（下一张）', action: function () { setSettings({ wallpaper: (settings.wallpaper + 1) % WALLPAPERS.length }); toast('壁纸：' + WALLPAPERS[settings.wallpaper].name); } },
      { key: 'set', icon: '⚙️', label: '显示设置', action: function () { openApp('settings'); } },
      '-',
      { key: 'lock', icon: '🔒', label: '锁定屏幕', action: lockScreen },
      { key: 'logout', icon: '⏻', label: '退出登录', danger: true, action: logout }
    ], x, y);
  }
  function showTrayMenu(x, y) {
    showMenu([
      { key: 'settings', icon: '⚙️', label: '设置', action: function () { openApp('settings'); } },
      { key: 'wall', icon: '🖼️', label: '更换壁纸', action: function () { setSettings({ wallpaper: (settings.wallpaper + 1) % WALLPAPERS.length }); } },
      '-',
      { key: 'lock', icon: '🔒', label: '锁定', action: lockScreen },
      { key: 'logout', icon: '⏻', label: '退出登录', danger: true, action: logout }
    ], x, y);
  }

  /* ---------------- 登录 / 锁屏 ---------------- */
  var lockOverlay = null;
  function renderLock(mode) {
    if (lockOverlay) { lockOverlay.parentNode.removeChild(lockOverlay); lockOverlay = null; }
    lockOverlay = el('div', 'dt-lock');
    var now = new Date();
    var p = function (x) { return x < 10 ? '0' + x : '' + x; };
    var time = p(now.getHours()) + ':' + p(now.getMinutes());
    var date = now.getFullYear() + '/' + p(now.getMonth() + 1) + '/' + p(now.getDate());
    var user = session.loggedUser || settings.user || 'admin';
    if (mode === 'login') {
      lockOverlay.innerHTML = '<div class="dt-lock-time">' + time + '</div><div class="dt-lock-date">' + date + '</div>' +
        '<div class="dt-lock-card"><div class="dt-lock-avatar">👤</div>' +
        '<div class="dt-lock-user">登录到 Server Monitor 桌面</div>' +
        '<input class="dt-lock-input" data-role="user" maxlength="30" value="' + esc(settings.user || 'admin') + '" placeholder="用户名">' +
        '<div style="height:10px"></div>' +
        '<button class="dt-btn primary" data-act="login" style="width:100%;justify-content:center;height:38px">进入桌面</button>' +
        '<div class="dt-lock-hint">本地演示会话 · 无需密码</div></div>';
    } else {
      lockOverlay.innerHTML = '<div class="dt-lock-time">' + time + '</div><div class="dt-lock-date">' + date + '</div>' +
        '<div class="dt-lock-card"><div class="dt-lock-avatar">🔒</div>' +
        '<div class="dt-lock-user">' + esc(user) + ' · 会话已锁定</div>' +
        '<button class="dt-btn primary" data-act="unlock" style="width:100%;justify-content:center;height:38px">解锁</button>' +
        '<div class="dt-lock-hint">点击解锁，或按 Enter 返回桌面</div></div>';
    }
    root.appendChild(lockOverlay);
    var btn = $('[data-act]', lockOverlay);
    btn.addEventListener('click', function () { if (mode === 'login') doLogin(); else doUnlock(); });
    var inp = $('[data-role="user"]', lockOverlay);
    if (inp) inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); doLogin(); } });
    updateClock();
  }
  function doLogin() {
    var inp = lockOverlay && $('[data-role="user"]', lockOverlay);
    var user = (inp && inp.value.trim()) || settings.user || 'admin';
    settings.user = user.slice(0, 30); saveSettings();
    session.loggedUser = user; session.locked = false;
    try { sessionStorage.setItem(LOGIN_KEY, user); } catch (e) { /* ignore */ }
    if (lockOverlay) { lockOverlay.parentNode.removeChild(lockOverlay); lockOverlay = null; }
    startDesktop();
  }
  function lockScreen() {
    if (!session.loggedUser) return;
    session.locked = true;
    hideStartMenu(); hideMenus();
    renderLock('lock');
    setTimeout(function () { if (lockOverlay) lockOverlay.focus(); }, 20);
  }
  function doUnlock() {
    session.locked = false;
    if (lockOverlay) { lockOverlay.parentNode.removeChild(lockOverlay); lockOverlay = null; }
    if (activeWin) focusWin(activeWin);
  }
  function logout() {
    try { sessionStorage.removeItem(LOGIN_KEY); } catch (e) { /* ignore */ }
    session.loggedUser = null; session.locked = false;
    hideStartMenu(); hideMenus();
    Object.keys(windows).slice().forEach(function (id) { closeWin(windows[id]); });
    renderLock('login');
  }

  /* ============================================================
   * 应用：文件管理
   * ============================================================ */
  function buildFiles(win, opts) {
    var st = { cwd: opts.path || '', parent: null, entries: [], filter: '', selected: null, roots: [], loading: false, loaded: false };
    win.title = '文件管理';
    win.body.innerHTML =
      '<div class="dt-toolbar">' +
      '<button class="dt-btn small" data-act="back" title="后退">←</button>' +
      '<button class="dt-btn small" data-act="up" title="上级目录">↑</button>' +
      '<button class="dt-btn small" data-act="refresh" title="刷新">⟳</button>' +
      '<input class="dt-input" data-role="path" style="flex:1;min-width:120px;height:29px" spellcheck="false" placeholder="输入路径后回车">' +
      '<input class="dt-input" data-role="filter" style="width:130px;height:29px" placeholder="过滤…">' +
      '<button class="dt-btn small" data-act="mkdir">新建文件夹</button>' +
      '<button class="dt-btn small" data-act="newfile">新建文件</button>' +
      '<button class="dt-btn small" data-act="upload">上传</button>' +
      '<button class="dt-btn small" data-act="term">终端</button>' +
      '<input type="file" multiple class="dt-hidden" data-role="fileinput">' +
      '</div>' +
      '<div class="dt-files">' +
      '<aside class="dt-files-side"><h4>位置</h4><div data-role="roots"></div></aside>' +
      '<div class="dt-files-main">' +
      '<div class="dt-file-head"><span>名称</span><span>大小</span><span>修改时间</span><span></span></div>' +
      '<div class="dt-file-list" data-role="list"></div>' +
      '<div class="dt-drop-mask" data-role="dropmask">松开鼠标上传文件</div>' +
      '</div></div>' +
      '<div class="dt-statusbar"><span data-role="status">加载中…</span><span class="dt-spacer"></span><span data-role="sel"></span></div>';
    var pathInp = $('[data-role="path"]', win.body);
    var filterInp = $('[data-role="filter"]', win.body);
    var listEl = $('[data-role="list"]', win.body);
    var rootsEl = $('[data-role="roots"]', win.body);
    var maskEl = $('[data-role="dropmask"]', win.body);
    var fileInput = $('[data-role="fileinput"]', win.body);
    var history = [];

    function setStatus() {
      var count = $('[data-role="status"]', win.body);
      if (count) count.textContent = st.loading ? '加载中…' : (st.entries.length + ' 个项目' + (st.filter ? ' · 筛选后 ' + filtered().length + ' 个' : ''));
      var sel = $('[data-role="sel"]', win.body);
      if (sel) sel.textContent = st.selected ? st.selected.name : '';
    }
    function filtered() {
      var q = st.filter.trim().toLowerCase();
      if (!q) return st.entries;
      return st.entries.filter(function (e) { return e.name.toLowerCase().indexOf(q) >= 0; });
    }
    function iconFor(e) {
      if (e.is_dir) return '📁';
      if (e.is_image) return '🖼️';
      var x = e.ext || '';
      if (['.py', '.js', '.ts', '.java', '.c', '.cpp', '.go', '.rs', '.sh', '.bat', '.cmd', '.ps1'].indexOf(x) >= 0) return '📜';
      if (['.json', '.yml', '.yaml', '.toml', '.ini', '.cfg', '.conf', '.env'].indexOf(x) >= 0) return '🧾';
      if (['.md', '.txt', '.log'].indexOf(x) >= 0) return '📄';
      if (['.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz'].indexOf(x) >= 0) return '📦';
      if (['.mp3', '.wav', '.flac', '.ogg', '.mp4', '.mkv', '.webm', '.mov'].indexOf(x) >= 0) return '🎬';
      return '📃';
    }
    function render() {
      var rows = filtered();
      if (!rows.length) {
        listEl.innerHTML = '<div class="dt-empty">' + (st.filter ? '没有匹配的项目' : '此目录为空') + '</div>';
        setStatus();
        return;
      }
      listEl.innerHTML = rows.map(function (e, i) {
        var selCls = st.selected && st.selected.path === e.path ? ' selected' : '';
        return '<div class="dt-file-row' + selCls + '" data-i="' + i + '">' +
          '<span class="dt-file-name" title="' + esc(e.path) + '"><span class="dt-file-ico">' + iconFor(e) + '</span><span class="dt-file-txt">' + esc(e.name) + '</span></span>' +
          '<span class="dt-file-size">' + (e.is_dir ? '—' : fmtBytes(e.size)) + '</span>' +
          '<span class="dt-file-time">' + fmtTime(e.mtime) + '</span>' +
          '<span class="dt-file-actions">' +
          (e.is_dir ? '' : '<button class="dt-btn small" data-a="dl" title="下载">下载</button>') +
          '<button class="dt-btn small" data-a="rn" title="重命名">改名</button>' +
          '<button class="dt-btn small danger" data-a="del" title="删除">删除</button>' +
          '</span></div>';
      }).join('');
      setStatus();
    }
    function renderRoots() {
      rootsEl.innerHTML = st.roots.map(function (r) {
        var active = st.cwd === r.path ? ' active' : '';
        return '<button class="dt-root-btn' + active + '" data-path="' + esc(r.path) + '">' + (r.label === '主目录' ? '🏠' : '💾') + '<span>' + esc(r.label) + '</span></button>';
      }).join('');
    }
    function load(path, pushHistory) {
      st.loading = true; setStatus();
      var url = '/api/files' + (path ? '?path=' + encodeURIComponent(path) : '');
      return api(url).then(function (d) {
        st.loading = false;
        if (!d.ok) { toast(d.error || '读取失败'); setStatus(); return; }
        if (pushHistory !== false && st.cwd && pushHistory && path !== st.cwd) history.push(st.cwd);
        st.cwd = d.path; st.parent = d.parent; st.entries = d.entries || []; st.roots = d.roots || [];
        st.selected = null; st.loaded = true;
        pathInp.value = st.cwd;
        win.title = '文件管理 — ' + st.cwd;
        renderRoots(); render();
        if (win.el) $('.dt-tb-title', win.el).textContent = win.title;
      }).catch(function (err) { st.loading = false; toast('读取目录失败：' + err.message); setStatus(); });
    }
    function enterDir(path) { load(path, true); }
    function openEntry(e) {
      if (e.is_dir) { enterDir(e.path); return; }
      if (e.is_image) { previewImage(e); return; }
      if (e.is_text || (!e.ext && e.size < 512 * 1024)) {
        if (e.size > 4 * 1024 * 1024) { if (!confirmDlg('文件较大', '该文件超过 4MB，可能无法在编辑器中流畅打开，仍要打开吗？', '仍要打开')) return; }
        openEditorFor(e.path); return;
      }
      downloadEntry(e);
    }
    function downloadEntry(e) {
      var a = document.createElement('a');
      a.href = '/api/file?download=1&path=' + encodeURIComponent(e.path);
      a.download = e.name;
      document.body.appendChild(a); a.click();
      setTimeout(function () { if (a.parentNode) a.parentNode.removeChild(a); }, 500);
    }
    function previewImage(e) {
      var layer = el('div', 'dt-modal-layer');
      layer.style.zIndex = 95;
      layer.innerHTML = '<div class="dt-img-preview">' +
        '<img alt="' + esc(e.name) + '" src="/api/file?path=' + encodeURIComponent(e.path) + '&t=' + Date.now() + '">' +
        '<div class="dt-img-meta"><span>' + esc(e.name) + '</span><span>' + fmtBytes(e.size) + '</span><span class="dt-spacer" style="flex:1"></span>' +
        '<button class="dt-btn small" data-a="dl">下载</button><button class="dt-btn small" data-a="close">关闭</button></div></div>';
      function close() { if (layer.parentNode) layer.parentNode.removeChild(layer); }
      layer.addEventListener('click', function (ev) {
        if (ev.target === layer || ev.target.closest('[data-a="close"]')) close();
        else if (ev.target.closest('[data-a="dl"]')) downloadEntry(e);
      });
      root.appendChild(layer);
    }
    function upload(files) {
      if (!files || !files.length) return;
      var arr = Array.prototype.slice.call(files);
      var done = 0;
      toast('正在上传 ' + arr.length + ' 个文件…');
      function next() {
        if (!arr.length) { toast('已上传 ' + done + ' 个文件'); load(st.cwd, false); return; }
        var f = arr.shift();
        api('/api/files/upload?dir=' + encodeURIComponent(st.cwd) + '&name=' + encodeURIComponent(f.name), { method: 'POST', body: f, headers: { 'Content-Type': 'application/octet-stream' } })
          .then(function (d) { if (d.ok) done++; else toast('失败：' + d.error); })
          .catch(function (err) { toast('上传失败：' + err.message); })
          .then(next);
      }
      next();
    }

    // 事件
    win.body.addEventListener('click', function (ev) {
      var actBtn = ev.target.closest('[data-act]');
      if (actBtn) {
        var act = actBtn.dataset.act;
        if (act === 'refresh') load(st.cwd, false);
        else if (act === 'up') { if (st.parent) enterDir(st.parent); else toast('已到根目录'); }
        else if (act === 'back') { var prev = history.pop(); if (prev) load(prev, false); }
        else if (act === 'mkdir') {
          askInput('新建文件夹', '文件夹名称：', '新建文件夹', '').then(function (name) {
            if (!name) return;
            api('/api/files/mkdir', { method: 'POST', body: { path: st.cwd, name: name } })
              .then(function () { toast('已创建'); load(st.cwd, false); })
              .catch(function (err) { toast(err.message); });
          });
        } else if (act === 'newfile') {
          askInput('新建文件', '文件名称（含扩展名）：', '新建文件.txt', '').then(function (name) {
            if (!name) return;
            api('/api/files/newfile', { method: 'POST', body: { path: st.cwd, name: name } })
              .then(function (d) { toast('已创建'); load(st.cwd, false); if (d.path && /\.(txt|md|log|json|py|js|css|html?|ya?ml|ini|cfg|conf|sh|bat|cmd|ps1|csv)$/i.test(name)) openEditorFor(d.path); })
              .catch(function (err) { toast(err.message); });
          });
        } else if (act === 'upload') fileInput.click();
        else if (act === 'term') openApp('terminal', { cwd: st.cwd });
        return;
      }
      var rootBtn = ev.target.closest('.dt-root-btn');
      if (rootBtn) { enterDir(rootBtn.dataset.path); return; }
      var actionBtn = ev.target.closest('.dt-file-actions [data-a]');
      if (actionBtn) {
        var row = actionBtn.closest('.dt-file-row');
        var e = filtered()[Number(row.dataset.i)];
        if (!e) return;
        var a = actionBtn.dataset.a;
        if (a === 'dl') downloadEntry(e);
        else if (a === 'rn') renameEntry(e);
        else if (a === 'del') deleteEntry(e);
        return;
      }
      var rowEl = ev.target.closest('.dt-file-row');
      if (rowEl) {
        var entry = filtered()[Number(rowEl.dataset.i)];
        st.selected = entry;
        $all('.dt-file-row', listEl).forEach(function (r) { r.classList.toggle('selected', r === rowEl); });
        setStatus();
      }
    });
    listEl.addEventListener('dblclick', function (ev) {
      var rowEl = ev.target.closest('.dt-file-row');
      if (!rowEl || ev.target.closest('[data-a]')) return;
      var e = filtered()[Number(rowEl.dataset.i)];
      if (e) openEntry(e);
    });
    pathInp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); load(pathInp.value.trim(), true); } });
    filterInp.addEventListener('input', function () { st.filter = filterInp.value; render(); });
    fileInput.addEventListener('change', function () { upload(fileInput.files); fileInput.value = ''; });

    function renameEntry(e) {
      askInput('重命名', '新名称：', e.name, '', '重命名').then(function (name) {
        if (!name || name === e.name) return;
        api('/api/files/rename', { method: 'POST', body: { path: e.path, new_name: name } })
          .then(function () { toast('已重命名'); load(st.cwd, false); })
          .catch(function (err) { toast(err.message); });
      });
    }
    function deleteEntry(e) {
      confirmDlg('删除' + (e.is_dir ? '文件夹' : '文件'), '确定删除「' + e.name + '」吗？' + (e.is_dir ? '（将递归删除其中所有内容）' : '') + '此操作不可撤销。', '删除', true).then(function (ok) {
        if (!ok) return;
        api('/api/files/delete', { method: 'POST', body: { path: e.path } })
          .then(function () { toast('已删除'); load(st.cwd, false); })
          .catch(function (err) { toast(err.message); });
      });
    }

    // 拖放上传
    var dragDepth = 0;
    var main = $('.dt-files-main', win.body);
    main.addEventListener('dragenter', function (e) { e.preventDefault(); dragDepth++; maskEl.classList.add('show'); });
    main.addEventListener('dragover', function (e) { e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; });
    main.addEventListener('dragleave', function (e) { e.preventDefault(); dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) maskEl.classList.remove('show'); });
    main.addEventListener('drop', function (e) {
      e.preventDefault(); dragDepth = 0; maskEl.classList.remove('show');
      upload(e.dataTransfer.files);
    });
    // 防止拖到窗口其它位置时浏览器打开文件
    win.el.addEventListener('dragover', function (e) { e.preventDefault(); });
    win.el.addEventListener('drop', function (e) {
      e.preventDefault();
      if (e.target.closest('.dt-files-main') && e.dataTransfer.files && e.dataTransfer.files.length) upload(e.dataTransfer.files);
    });

    win.onArgs = function (a) { if (a && a.path) load(a.path, true); };
    load(st.cwd || '', false);
  }

  /* ============================================================
   * 应用：终端（WebSocket PTY + xterm 子集实现）
   * ============================================================ */
  var ANSI16 = ['#0b0f17', '#e06c75', '#98c379', '#e5c07b', '#61afef', '#c678dd', '#56b6c2', '#d7dae0',
    '#5c6370', '#ff7b86', '#b5e890', '#ffd68a', '#82c4ff', '#e29cf5', '#7fe3ef', '#ffffff'];

  function color256(n) {
    if (n < 16) return ANSI16[n];
    if (n < 232) {
      n -= 16;
      var r = Math.floor(n / 36), g = Math.floor(n % 36 / 6), b = n % 6;
      var lv = function (v) { return v === 0 ? 0 : 55 + v * 40; };
      return 'rgb(' + lv(r) + ',' + lv(g) + ',' + lv(b) + ')';
    }
    var g2 = 8 + (n - 232) * 10;
    return 'rgb(' + g2 + ',' + g2 + ',' + g2 + ')';
  }
  function rgbColor(r, g, b) { return 'rgb(' + Math.max(0, Math.min(255, r | 0)) + ',' + Math.max(0, Math.min(255, g | 0)) + ',' + Math.max(0, Math.min(255, b | 0)) + ')'; }
  function blankCell() { return { c: ' ', fg: null, bg: null, fl: 0 }; }
  function blankLine(cols) { var a = new Array(cols); for (var i = 0; i < cols; i++) a[i] = blankCell(); return a; }
  function cloneLine(line) { return line.map(function (c) { return { c: c.c, fg: c.fg, bg: c.bg, fl: c.fl }; }); }
  function defaultStyle() { return { fg: null, bg: null, fl: 0 }; }

  function TermView(scrollEl, inputEl, opts) {
    this.el = scrollEl;
    this.inputEl = inputEl;
    this.opts = opts || {};
    this.scrollbackEl = opts.scrollbackEl;
    this.screenEl = opts.screenEl;
    this.cols = 80; this.rows = 24;
    this.screen = []; for (var i = 0; i < 24; i++) this.screen.push(blankLine(80));
    this.history = []; // array of line cell arrays（最多 MAX_HISTORY 行）
    this.MAX_HISTORY = 1500;
    this.cur = { x: 0, y: 0 };
    this.st = defaultStyle();
    this.saved = {};
    this.top = 0; this.bottom = 23;
    this.alt = false; this.altSaved = null;
    this.cursorVisible = true; this.cursorRow = 0;
    this.autoWrap = true; this.appCursor = false; this.bracketedPaste = false;
    this.state = 'ground'; this.csi = ''; this.osc = '';
    this.dirty = {}; this.raf = 0;
    this.lineEls = [];
    this.decoder = null;
    this.charW = 8; this.lineH = 16;
    this.buildDom();
  }
  TermView.prototype.buildDom = function () {
    // 清空
    while (this.scrollbackEl.firstChild) this.scrollbackEl.removeChild(this.scrollbackEl.firstChild);
    while (this.screenEl.firstChild) this.screenEl.removeChild(this.screenEl.firstChild);
    this.lineEls = [];
    for (var y = 0; y < this.rows; y++) {
      var d = el('div', 'dt-term-line');
      this.screenEl.appendChild(d);
      this.lineEls.push(d);
    }
  };
  TermView.prototype.syncDomRows = function () {
    while (this.screenEl.children.length > this.rows) this.screenEl.removeChild(this.screenEl.lastChild);
    while (this.screenEl.children.length < this.rows) this.screenEl.appendChild(el('div', 'dt-term-line'));
    this.lineEls = Array.prototype.slice.call(this.screenEl.children);
    this.markAll();
  };

  TermView.prototype.markDirty = function (y) { if (y >= 0 && y < this.rows) this.dirty[y] = 1; this.schedule(); };
  TermView.prototype.markAll = function () { for (var y = 0; y < this.rows; y++) this.dirty[y] = 1; this.schedule(); };
  TermView.prototype.schedule = function () {
    var self = this;
    if (this.raf) return;
    this.raf = requestAnimationFrame(function () { self.raf = 0; self.render(); });
  };
  TermView.prototype.styleFor = function (cell) {
    var css = '';
    if (cell.fg) css += 'color:' + cell.fg + ';';
    if (cell.bg) css += 'background:' + cell.bg + ';';
    var inv = cell.fl & 32;
    if (inv) css += 'color:' + (cell.bg || '#0a0f18') + ';background:' + (cell.fg || '#d7e2f0') + ';';
    var cls = '';
    if (cell.fl & 1) cls += ' t-b';
    if (cell.fl & 2) cls += ' t-d';
    if (cell.fl & 4) cls += ' t-i';
    if (cell.fl & 8) cls += ' t-u';
    if (cell.fl & 16) cls += ' t-s';
    if (cell.fl & 64) css += 'color:transparent;';
    return { cls: cls, css: css };
  };
  TermView.prototype.lineHTML = function (line, cursorX, showCursor, steady) {
    var html = '', groupKey = null, groupCls = '', groupCss = '', buf = '';
    var cols = this.cols;
    function flush() {
      if (!buf) return;
      if (groupCls || groupCss) html += '<span class="' + groupCls.trim() + '" style="' + groupCss + '">' + buf + '</span>';
      else html += buf;
      buf = '';
    }
    for (var x = 0; x < cols; x++) {
      var cell = line[x] || { c: ' ', fg: null, bg: null, fl: 0 };
      if (showCursor && x === cursorX) {
        flush();
        html += '<span class="dt-term-cursor' + (steady ? ' steady' : '') + '" style="' + (cell.fg ? 'color:' + cell.fg + ';' : '') + '">' + (cell.c === ' ' || !cell.c ? ' ' : esc(cell.c)) + '</span>';
        groupKey = null; continue;
      }
      var stl = this.styleFor(cell);
      var key = stl.cls + '|' + stl.css;
      if (key !== groupKey) { flush(); groupKey = key; groupCls = stl.cls; groupCss = stl.css; }
      var ch = cell.c;
      buf += ch === '&' ? '&amp;' : ch === '<' ? '&lt;' : ch === '>' ? '&gt;' : ch;
    }
    flush();
    return html || ' ';
  };
  TermView.prototype.render = function () {
    if (!this.lineEls.length) return;
    var cx = Math.min(this.cur.x, this.cols - 1);
    for (var y = 0; y < this.rows; y++) {
      if (!this.dirty[y]) continue;
      var show = this.cursorVisible && y === this.cur.y;
      this.lineEls[y].innerHTML = this.lineHTML(this.screen[y], cx, show, this.opts.cursorSteady);
      this.dirty[y] = 0;
    }
  };
  TermView.prototype.appendHistoryDom = function (line) {
    var d = el('div', 'dt-term-line');
    d.innerHTML = this.lineHTML(line, -1, false, false);
    this.scrollbackEl.appendChild(d);
  };
  TermView.prototype.rebuildHistoryDom = function () {
    while (this.scrollbackEl.firstChild) this.scrollbackEl.removeChild(this.scrollbackEl.firstChild);
    for (var i = 0; i < this.history.length; i++) this.appendHistoryDom(this.history[i]);
  };
  TermView.prototype.nearBottom = function () {
    var elx = this.el;
    return elx.scrollHeight - elx.scrollTop - elx.clientHeight < 26;
  };
  TermView.prototype.scrollToBottom = function () { this.el.scrollTop = this.el.scrollHeight; };

  // ---- 缓冲区操作 ----
  TermView.prototype.pushHistory = function (line) {
    if (this.alt) return;
    this.history.push(line);
    if (this.history.length > this.MAX_HISTORY) {
      this.history.shift();
      if (this.scrollbackEl.firstChild) this.scrollbackEl.removeChild(this.scrollbackEl.firstChild);
      else this.opts.historyTrimmed && this.opts.historyTrimmed();
      if (this.scrollbackEl.children.length < this.history.length) {
        // 保持 DOM 与数据一致
        this.rebuildHistoryDom();
      }
    } else {
      this.appendHistoryDom(line);
    }
  };
  TermView.prototype.scrollUp = function (n) {
    for (var i = 0; i < n; i++) {
      var top = this.screen.shift();
      this.pushHistory(top);
      this.screen.push(blankLine(this.cols));
    }
    this.markAll();
  };
  TermView.prototype.scrollDown = function (n) {
    for (var i = 0; i < n; i++) {
      this.screen.pop();
      this.screen.unshift(blankLine(this.cols));
    }
    this.markAll();
  };
  TermView.prototype.lineFeed = function () {
    if (this.cur.y === this.bottom) {
      if (this.top === 0 && this.bottom === this.rows - 1) { this.scrollUp(1); this.markAll(); }
      else { this.scrollRegionUp(); }
    } else if (this.cur.y < this.rows - 1) {
      this.cur.y++;
    }
  };
  TermView.prototype.reverseIndex = function () {
    if (this.cur.y === this.top) {
      if (this.top === 0 && this.bottom === this.rows - 1) { this.scrollDown(1); }
      else {
        for (var y = this.bottom; y > this.top; y--) this.screen[y] = cloneLine(this.screen[y - 1]);
        this.screen[this.top] = blankLine(this.cols);
        this.markAll();
      }
    } else if (this.cur.y > 0) this.cur.y--;
  };
  TermView.prototype.scrollRegionUp = function () {
    for (var y = this.top; y < this.bottom; y++) this.screen[y] = cloneLine(this.screen[y + 1]);
    this.screen[this.bottom] = blankLine(this.cols);
    this.markAll();
  };
  TermView.prototype.putChar = function (ch) {
    var cw = ch === '\t' ? 0 : 1;
    if (cw && this.cur.x >= this.cols) {
      if (this.autoWrap) { this.cur.x = 0; this.lineFeed(); } else this.cur.x = this.cols - 1;
    }
    if (ch === '\t') {
      var nx = Math.min(this.cols - 1, (Math.floor(this.cur.x / 8) + 1) * 8);
      for (var x = this.cur.x; x < nx; x++) { this.cur.x = x; this.putChar(' '); }
      return;
    }
    var cell = this.screen[this.cur.y][this.cur.x];
    if (cell) {
      cell.c = ch; cell.fg = this.st.fg; cell.bg = this.st.bg; cell.fl = this.st.fl;
    }
    this.markDirty(this.cur.y);
    this.cur.x++;
  };
  TermView.prototype.resetStyle = function () { this.st = defaultStyle(); };
  TermView.prototype.clearScreen = function () {
    for (var y = 0; y < this.rows; y++) this.screen[y] = blankLine(this.cols);
    this.markAll();
  };
  TermView.prototype.resetTerminal = function () {
    this.cur = { x: 0, y: 0 }; this.top = 0; this.bottom = this.rows - 1;
    this.autoWrap = true; this.cursorVisible = true; this.appCursor = false; this.alt = false;
    this.resetStyle();
    this.history = [];
    while (this.scrollbackEl.firstChild) this.scrollbackEl.removeChild(this.scrollbackEl.firstChild);
    this.scrollbackEl.classList.remove('dt-hidden');
    this.screenEl.classList.remove('dt-hidden');
    this.clearScreen();
  };
  TermView.prototype.enterAlt = function () {
    if (this.alt) return;
    this.altSaved = { screen: this.screen, cur: { x: this.cur.x, y: this.cur.y }, top: this.top, bottom: this.bottom, st: Object.assign({}, this.st) };
    this.alt = true;
    this.screen = []; for (var y = 0; y < this.rows; y++) this.screen.push(blankLine(this.cols));
    this.cur = { x: 0, y: 0 }; this.top = 0; this.bottom = this.rows - 1;
    this.scrollbackEl.classList.add('dt-hidden');
    this.screenEl.classList.remove('dt-hidden');
    this.markAll();
  };
  TermView.prototype.leaveAlt = function () {
    if (!this.alt || !this.altSaved) { this.alt = false; return; }
    var sv = this.altSaved;
    this.alt = false;
    this.screen = sv.screen; this.top = sv.top; this.bottom = sv.bottom;
    this.cur.x = Math.min(sv.cur.x, this.cols); this.cur.y = Math.min(sv.cur.y, this.rows - 1);
    this.st = sv.st;
    this.scrollbackEl.classList.remove('dt-hidden');
    this.markAll();
  };

  // ---- 尺寸 / 重排 ----
  TermView.prototype.measure = function () {
    var cs = getComputedStyle(this.el);
    var fs = parseFloat(cs.fontSize) || 13.5;
    var fam = cs.fontFamily || 'monospace';
    var cv = TermView._cv || (TermView._cv = document.createElement('canvas'));
    var ctx = cv.getContext('2d');
    ctx.font = fs + 'px ' + fam;
    var w = ctx.measureText('MMMMMMMMMMMM').width / 12 || fs * 0.6;
    var lh = Math.round(fs * 1.22 * 100) / 100;
    var padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
    var padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
    var availW = Math.max(80, this.el.clientWidth - padX);
    var availH = Math.max(40, this.el.clientHeight - padY);
    var cols = Math.max(20, Math.floor(availW / w));
    var rows = Math.max(4, Math.floor(availH / lh));
    return { cols: cols, rows: rows, charW: w, lineH: lh };
  };
  TermView.prototype.resizeTo = function (cols, rows) {
    cols = Math.max(20, cols); rows = Math.max(4, rows);
    if (cols === this.cols && rows === this.rows) return false;
    var oldCols = this.cols, oldRows = this.rows;
    if (this.alt) {
      // 全屏应用：裁剪/补齐
      var ns = [];
      for (var y = 0; y < rows; y++) {
        var line = this.screen[y] ? this.screen[y].slice(0, cols) : [];
        while (line.length < cols) line.push(blankCell());
        ns.push(line);
      }
      this.screen = ns;
      this.cur.y = Math.min(this.cur.y, rows - 1);
      this.cur.x = Math.min(this.cur.x, cols - 1);
    } else {
      // 记录光标的绝对位置，重排后再定位到末尾
      var all = this.history.map(function (l) { return l.slice(); }).concat(this.screen.map(cloneLine));
      // 去掉尾部空行，保留一行
      while (all.length > 1) {
        var last = all[all.length - 1];
        var empty = true;
        for (var i = 0; i < last.length; i++) { if (last[i].c !== ' ' || last[i].fg || last[i].bg || last[i].fl) { empty = false; break; } }
        if (empty && all.length > oldRows) all.pop(); else break;
      }
      var wrapped = [];
      for (var li = 0; li < all.length; li++) {
        var src = all[li];
        var end = src.length;
        while (end > 0 && src[end - 1].c === ' ' && !src[end - 1].fg && !src[end - 1].bg && !src[end - 1].fl) end--;
        if (end === 0) { wrapped.push(blankLine(cols)); continue; }
        for (var pos = 0; pos < end; pos += cols) {
          var seg = src.slice(pos, Math.min(end, pos + cols));
          while (seg.length < cols) seg.push(blankCell());
          wrapped.push(seg);
        }
      }
      if (!wrapped.length) wrapped.push(blankLine(cols));
      // 末尾不足 rows 行则补齐
      while (wrapped.length < rows) wrapped.push(blankLine(cols));
      var newHistory = wrapped.slice(0, Math.max(0, wrapped.length - rows));
      var newScreen = wrapped.slice(Math.max(0, wrapped.length - rows));
      // 光标放到最后一行末尾
      var lastLine = newScreen[rows - 1];
      var cx = cols;
      for (var xx = cols - 1; xx >= 0; xx--) { if (lastLine[xx].c !== ' ' || lastLine[xx].fg || lastLine[xx].bg || lastLine[xx].fl) { cx = Math.min(cols - 1, xx + 1); break; } }
      if (cx >= cols) cx = cols - 1;
      this.history = newHistory;
      this.screen = newScreen;
      this.cur = { x: cx, y: rows - 1 };
      this.top = 0; this.bottom = rows - 1;
      this.rebuildHistoryDom();
    }
    this.cols = cols; this.rows = rows;
    this.buildDom();
    this.markAll();
    this.scrollToBottom();
    return true;
  };

  // ---- 解析 ----
  TermView.prototype.feed = function (data) {
    if (!this.decoder) this.decoder = new TextDecoder('utf-8');
    var text = typeof data === 'string' ? data : this.decoder.decode(data, { stream: true });
    for (var i = 0; i < text.length; i++) {
      var cp = text.codePointAt(i);
      var ch = cp > 0xFFFF ? text.substr(i, 2) : text[i];
      if (cp > 0xFFFF) i++;
      this.feedChar(ch, cp);
    }
  };
  TermView.prototype.feedChar = function (ch, cp) {
    if (this.state === 'ground') {
      if (cp === 0x1b) { this.state = 'esc'; return; }
      if (cp === 0x0d) { this.cur.x = 0; return; }
      if (cp === 0x0a || cp === 0x0b || cp === 0x0c) { this.lineFeed(); if (!this.autoWrap) {/* noop */ } return; }
      if (cp === 0x08) { if (this.cur.x > 0) this.cur.x--; else if (this.cur.x === 0 && false) { } return; }
      if (cp === 0x09) { this.putChar('\t'); return; }
      if (cp === 0x07) return;
      if (cp < 0x20) return;
      if (cp === 0x7f) return;
      this.putChar(ch);
      return;
    }
    if (this.state === 'esc') {
      if (ch === '[') { this.state = 'csi'; this.csi = ''; return; }
      if (ch === ']') { this.state = 'osc'; this.osc = ''; return; }
      if (ch === 'P' || ch === '^' || ch === '_' || ch === 'X') { this.state = 'str'; return; }
      if (ch === '(' || ch === ')' || ch === '*' || ch === '+' || ch === '#' || ch === '%' || ch === ' ' || ch === '-') { this.state = 'charset'; return; }
      this.state = 'ground';
      if (ch === '7') { this.saved.cursor = { x: this.cur.x, y: this.cur.y }; this.saved.style = Object.assign({}, this.st); return; }
      if (ch === '8') { if (this.saved.cursor) { this.cur = { x: this.saved.cursor.x, y: this.saved.cursor.y }; } if (this.saved.style) this.st = Object.assign({}, this.saved.style); this.markAll(); return; }
      if (ch === 'D') { this.lineFeed(); return; }
      if (ch === 'E') { this.cur.x = 0; this.lineFeed(); return; }
      if (ch === 'M') { this.reverseIndex(); return; }
      if (ch === 'c') { this.resetTerminal(); return; }
      if (ch === '=' || ch === '>' || ch === '\\') return;
      return;
    }
    if (this.state === 'charset') { this.state = 'ground'; return; }
    if (this.state === 'str') { if (ch === '\\' && this.prevStrEsc) { this.state = 'ground'; this.prevStrEsc = false; return; } this.prevStrEsc = (ch === '\x1b'); return; }
    if (this.state === 'osc') {
      if (cp === 0x07) { this.handleOsc(this.osc); this.osc = ''; this.state = 'ground'; return; }
      if (cp === 0x1b) { this.oscEsc = true; return; }
      if (cp === 0x5c && this.oscEsc) { this.handleOsc(this.osc); this.osc = ''; this.oscEsc = false; this.state = 'ground'; return; }
      this.oscEsc = false;
      if (this.osc.length < 600) this.osc += ch;
      return;
    }
    if (this.state === 'csi') {
      if (cp === 0x1b) { this.state = 'esc'; this.csi = ''; return; }
      if (cp >= 0x40 && cp <= 0x7e) {
        var cmd = ch;
        var buf = this.csi;
        this.csi = ''; this.state = 'ground';
        this.handleCsi(cmd, buf);
        return;
      }
      if (this.csi.length < 120) this.csi += ch;
      return;
    }
  };
  TermView.prototype.handleOsc = function (text) {
    var idx = text.indexOf(';');
    if (idx < 0) return;
    var code = text.slice(0, idx);
    var val = text.slice(idx + 1);
    if ((code === '0' || code === '2') && this.opts.onTitle) this.opts.onTitle(val);
  };
  TermView.prototype.handleCsi = function (cmd, buf) {
    if (cmd === 'm') { this.applySGR(buf); return; }
    var priv = '';
    if (buf && '?><='.indexOf(buf[0]) >= 0) { priv = buf[0]; buf = buf.slice(1); }
    if (cmd === 'r' && !priv) {
      var p = buf ? buf.split(';') : [];
      var t = p[0] ? parseInt(p[0], 10) : 1;
      var b = p[1] ? parseInt(p[1], 10) : this.rows;
      t = Math.max(1, Math.min(this.rows, t)); b = Math.max(1, Math.min(this.rows, b));
      if (t < b) { this.top = t - 1; this.bottom = b - 1; this.cur.x = 0; this.cur.y = t - 1; }
      return;
    }
    if (cmd === 'h' || cmd === 'l') {
      var on = cmd === 'h';
      var ps = (buf || '').split(';').map(function (x) { return parseInt(x, 10) || 0; });
      if (priv === '?') {
        ps.forEach(function (n) {
          if (n === 25) { this.cursorVisible = on; }
          else if (n === 7) { this.autoWrap = on; }
          else if (n === 1) { this.appCursor = on; }
          else if (n === 2004) { this.bracketedPaste = on; }
          else if (n === 1049 || n === 47 || n === 1047) {
            if (on) { this.enterAlt(); } else { this.leaveAlt(); }
          }
        }, this);
      }
      this.markDirty(this.cur.y);
      return;
    }
    var params = (buf || '').split(';').map(function (x) { var v = parseInt(x.split(':')[0], 10); return isNaN(v) ? 0 : v; });
    function p1(def) { return params[0] > 0 ? params[0] : def; }
    var n, x, y, i;
    switch (cmd) {
      case 'A': this.cur.y = Math.max(this.top, this.cur.y - p1(1)); this.markDirty(this.cur.y); break;
      case 'B': this.cur.y = Math.min(this.bottom, this.cur.y + p1(1)); this.markDirty(this.cur.y); break;
      case 'C': this.cur.x = Math.min(this.cols - 1, this.cur.x + p1(1)); this.markDirty(this.cur.y); break;
      case 'D': this.cur.x = Math.max(0, this.cur.x - p1(1)); this.markDirty(this.cur.y); break;
      case 'E': this.cur.y = Math.min(this.bottom, this.cur.y + p1(1)); this.cur.x = 0; this.markDirty(this.cur.y); break;
      case 'F': this.cur.y = Math.max(this.top, this.cur.y - p1(1)); this.cur.x = 0; this.markDirty(this.cur.y); break;
      case 'G': case '`': this.cur.x = Math.max(0, Math.min(this.cols - 1, p1(1) - 1)); this.markDirty(this.cur.y); break;
      case 'd': this.cur.y = Math.max(0, Math.min(this.rows - 1, p1(1) - 1)); this.markDirty(this.cur.y); break;
      case 'H': case 'f':
        y = (params[0] || 1) - 1; x = (params[1] || 1) - 1;
        this.cur.y = Math.max(0, Math.min(this.rows - 1, y));
        this.cur.x = Math.max(0, Math.min(this.cols - 1, x));
        this.markDirty(this.cur.y); break;
      case 'J':
        n = params[0] || 0;
        if (n === 0) {
          for (x = this.cur.x; x < this.cols; x++) { this.screen[this.cur.y][x] = blankCell(); }
          for (y = this.cur.y + 1; y < this.rows; y++) { this.screen[y] = blankLine(this.cols); }
        } else if (n === 1) {
          for (y = 0; y < this.cur.y; y++) this.screen[y] = blankLine(this.cols);
          for (x = 0; x <= Math.min(this.cols - 1, this.cur.x); x++) this.screen[this.cur.y][x] = blankCell();
        } else if (n === 2) {
          this.clearScreen();
        } else if (n === 3) {
          this.history = [];
          while (this.scrollbackEl.firstChild) this.scrollbackEl.removeChild(this.scrollbackEl.firstChild);
        }
        this.markAll(); break;
      case 'K':
        n = params[0] || 0;
        var line = this.screen[this.cur.y];
        if (n === 0) { for (x = Math.min(this.cols - 1, this.cur.x); x < this.cols; x++) line[x] = blankCell(); }
        else if (n === 1) { for (x = 0; x <= Math.min(this.cols - 1, this.cur.x); x++) line[x] = blankCell(); }
        else if (n === 2) { for (x = 0; x < this.cols; x++) line[x] = blankCell(); }
        this.markDirty(this.cur.y); break;
      case 'L': {
        n = p1(1);
        if (this.cur.y < this.top || this.cur.y > this.bottom) break;
        for (i = 0; i < n; i++) {
          this.screen.splice(this.bottom, 1);
          this.screen.splice(this.cur.y, 0, blankLine(this.cols));
        }
        this.markAll(); break;
      }
      case 'M': {
        n = p1(1);
        if (this.cur.y < this.top || this.cur.y > this.bottom) break;
        for (i = 0; i < n; i++) {
          this.screen.splice(this.cur.y, 1);
          this.screen.splice(this.bottom, 0, blankLine(this.cols));
        }
        this.markAll(); break;
      }
      case 'P': {
        n = p1(1);
        var ln = this.screen[this.cur.y];
        if (this.cur.x < this.cols) {
          ln.splice(this.cur.x, n);
          while (ln.length < this.cols) ln.push(blankCell());
        }
        this.markDirty(this.cur.y); break;
      }
      case '@': {
        n = p1(1);
        var ln2 = this.screen[this.cur.y];
        if (this.cur.x < this.cols) {
          for (i = 0; i < n; i++) ln2.splice(this.cur.x, 0, blankCell());
          ln2.length = this.cols;
        }
        this.markDirty(this.cur.y); break;
      }
      case 'X': {
        n = p1(1);
        var ln3 = this.screen[this.cur.y];
        for (x = this.cur.x; x < Math.min(this.cols, this.cur.x + n); x++) ln3[x] = blankCell();
        this.markDirty(this.cur.y); break;
      }
      case 'S': this.scrollUp(p1(1)); break;
      case 'T': this.scrollDown(p1(1)); break;
      case 's': this.saved.cursor = { x: this.cur.x, y: this.cur.y }; this.saved.style = Object.assign({}, this.st); break;
      case 'u': if (this.saved.cursor) { this.cur = { x: this.saved.cursor.x, y: this.saved.cursor.y }; } if (this.saved.style) this.st = Object.assign({}, this.saved.style); this.markDirty(this.cur.y); break;
      case 'n':
        if ((params[0] || 0) === 6 && this.opts.sendInput) this.opts.sendInput('\x1b[' + (this.cur.y + 1) + ';' + (this.cur.x + 1) + 'R');
        else if ((params[0] || 0) === 5 && this.opts.sendInput) this.opts.sendInput('\x1b[0n');
        break;
      case 'c':
        if (!priv && this.opts.sendInput) this.opts.sendInput('\x1b[?62;1;2;6;7;8;9;15;18;21;22c');
        break;
      default: break;
    }
  };
  TermView.prototype.applySGR = function (buf) {
    if (!buf) { this.resetStyle(); return; }
    var parts = buf.replace(/:/g, ';').split(';').map(function (x) { return x === '' ? 0 : parseInt(x, 10) || 0; });
    var i = 0;
    while (i < parts.length) {
      var n = parts[i++];
      if (n === 0) this.resetStyle();
      else if (n === 1) this.st.fl |= 1;
      else if (n === 2) this.st.fl |= 2;
      else if (n === 3) this.st.fl |= 4;
      else if (n === 4) this.st.fl |= 8;
      else if (n === 5 || n === 6) { /* blink 忽略 */ }
      else if (n === 7) this.st.fl |= 32;
      else if (n === 8) this.st.fl |= 64;
      else if (n === 9) this.st.fl |= 16;
      else if (n === 22) this.st.fl &= ~(1 | 2);
      else if (n === 23) this.st.fl &= ~4;
      else if (n === 24) this.st.fl &= ~8;
      else if (n === 25) { /* ignore */ }
      else if (n === 27) this.st.fl &= ~32;
      else if (n === 28) this.st.fl &= ~64;
      else if (n === 29) this.st.fl &= ~16;
      else if (n >= 30 && n <= 37) this.st.fg = ANSI16[n - 30];
      else if (n === 38) {
        if (parts[i] === 5) { this.st.fg = color256(parts[i + 1] || 0); i += 2; }
        else if (parts[i] === 2) { this.st.fg = rgbColor(parts[i + 1], parts[i + 2], parts[i + 3]); i += 4; }
        else { i++; }
      }
      else if (n === 39) this.st.fg = null;
      else if (n >= 40 && n <= 47) this.st.bg = ANSI16[n - 40];
      else if (n === 48) {
        if (parts[i] === 5) { this.st.bg = color256(parts[i + 1] || 0); i += 2; }
        else if (parts[i] === 2) { this.st.bg = rgbColor(parts[i + 1], parts[i + 2], parts[i + 3]); i += 4; }
        else { i++; }
      }
      else if (n === 49) this.st.bg = null;
      else if (n >= 90 && n <= 97) this.st.fg = ANSI16[8 + n - 90];
      else if (n >= 100 && n <= 107) this.st.bg = ANSI16[8 + n - 100];
    }
  };
  TermView.prototype.write = function (text) {
    var wasBottom = this.nearBottom();
    this.feed(text);
    if (wasBottom) this.scrollToBottom();
  };

  function buildTerminal(win, opts) {
    var termEl = el('div', 'dt-term');
    termEl.innerHTML =
      '<div class="dt-term-bar">' +
      '<span class="dt-term-status"><i></i><span data-role="wsstate">连接中…</span></span>' +
      '<button class="dt-term-btn" data-a="reconnect">重连</button>' +
      '<button class="dt-term-btn" data-a="restart">重启会话</button>' +
      '<button class="dt-term-btn" data-a="clear">清屏</button>' +
      '<button class="dt-term-btn" data-a="copy" title="复制选中内容（Ctrl+Shift+C）">复制</button>' +
      '<button class="dt-term-btn" data-a="paste" title="粘贴（Ctrl+V）">粘贴</button>' +
      '<span style="flex:1"></span>' +
      '<span class="dt-term-status" data-role="size" style="margin-right:0">80×24</span>' +
      '</div>' +
      '<div class="dt-term-quick" data-role="quick"></div>' +
      '<div class="dt-term-scroll" tabindex="0">' +
      '<div data-role="history"></div><div data-role="screen"></div>' +
      '</div>' +
      '<textarea class="dt-term-input" autocapitalize="off" autocomplete="off" autocorrect="off" spellcheck="false" aria-label="终端输入"></textarea>';
    win.body.appendChild(termEl);
    var scrollEl = $('.dt-term-scroll', termEl);
    var inputEl = $('.dt-term-input', termEl);
    var statusEl = $('[data-role="wsstate"]', termEl);
    var sizeEl = $('[data-role="size"]', termEl);
    var quickEl = $('[data-role="quick"]', termEl);
    var statusWrap = $('.dt-term-status', termEl);

    var ws = null, closedByUser = false, retries = 0, reconnectTimer = null, intentional = false;
    var cwd = opts && opts.cwd ? opts.cwd : '';
    var term = new TermView(scrollEl, inputEl, {
      scrollbackEl: $('[data-role="history"]', termEl),
      screenEl: $('[data-role="screen"]', termEl),
      cursorSteady: false,
      sendInput: function (s) { sendInput(s); },
      onTitle: function (t) {
        if (t) {
          var base = t.replace(/^.*\\\\?/, '');
          win.title = '终端 — ' + (base || 'shell');
          var tt = $('.dt-tb-title', win.el); if (tt) tt.textContent = win.title;
        }
      }
    });

    function setWsState(kind, text) {
      statusWrap.className = 'dt-term-status' + (kind === 'on' ? ' on' : kind === 'err' ? ' err' : '');
      statusEl.textContent = text;
    }
    function sendRaw(obj) {
      if (ws && ws.readyState === 1) { try { ws.send(JSON.stringify(obj)); return true; } catch (e) { /* ignore */ } }
      return false;
    }
    function sendInput(data) { if (data) sendRaw({ type: 'input', data: data }); }
    function sendResize() {
      sendRaw({ type: 'resize', cols: term.cols, rows: term.rows });
      if (sizeEl) sizeEl.textContent = term.cols + '×' + term.rows;
    }
    function doResize() {
      if (!scrollEl.clientWidth || !scrollEl.clientHeight) return;
      var m = term.measure();
      var changed = term.resizeTo(m.cols, m.rows);
      if (changed) sendResize();
      if (sizeEl) sizeEl.textContent = term.cols + '×' + term.rows;
    }

    function connect() {
      clearTimeout(reconnectTimer);
      if (ws) {
        intentional = true;
        try { ws.close(); } catch (e) { /* ignore */ }
        ws = null;
      }
      intentional = false;
      setWsState('', '连接中…');
      var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
      var url = proto + location.host + '/ws/pty' + (cwd ? '?cwd=' + encodeURIComponent(cwd) : '');
      try { ws = new WebSocket(url); } catch (e) { setWsState('err', '无法连接'); return; }
      ws.binaryType = 'arraybuffer';
      ws.onopen = function () {
        retries = 0;
        setWsState('on', '已连接');
        sendResize();
        if (opts && opts._pendingRestart) { opts._pendingRestart = false; }
      };
      ws.onmessage = function (ev) {
        if (typeof ev.data === 'string') {
          try {
            var m = JSON.parse(ev.data);
            if (m.type === 'pong') return;
          } catch (e) { /* ignore */ }
          term.write(ev.data);
        } else {
          term.write(new Uint8Array(ev.data));
        }
      };
      ws.onerror = function () { /* onclose 处理 */ };
      ws.onclose = function () {
        var wasIntentional = intentional || closedByUser || win.closed;
        ws = null;
        if (wasIntentional) return;
        setWsState('err', '已断开');
        if (retries < 3) {
          retries++;
          setWsState('', '重连中(' + retries + ')…');
          reconnectTimer = setTimeout(connect, 1200);
        } else {
          term.write('\r\n\x1b[31m[连接已断开，点击「重连」重新连接]\x1b[0m\r\n');
        }
      };
    }

    // 快捷命令
    var platform = session.platform || 'windows';
    var quickCmds = platform === 'windows'
      ? [['目录', 'dir\r'], ['IP', 'ipconfig\r'], ['进程', 'tasklist\r'], ['路由', 'route print\r'], ['清屏', 'cls\r'], ['ping', 'ping 127.0.0.1 -n 2\r']]
      : [['目录', 'ls -la\r'], ['磁盘', 'df -h\r'], ['进程', 'ps aux\r'], ['网络', 'ifconfig 2>/dev/null || ip addr\r'], ['清屏', 'clear\r'], ['ping', 'ping -c 2 127.0.0.1\r']];
    quickEl.innerHTML = quickCmds.map(function (q, i) { return '<button class="dt-term-chip" data-i="' + i + '">' + esc(q[0]) + '</button>'; }).join('') +
      '<button class="dt-term-chip" data-a="ctrl-c" title="发送 Ctrl+C">^C</button>';
    quickEl.addEventListener('click', function (e) {
      var b = e.target.closest('button');
      if (!b) return;
      if (b.dataset.a === 'ctrl-c') { sendInput('\x03'); inputEl.focus(); return; }
      var i = Number(b.dataset.i);
      if (quickCmds[i]) { sendInput(quickCmds[i][1]); inputEl.focus(); }
    });

    // 工具栏按钮
    termEl.addEventListener('click', function (e) {
      var b = e.target.closest('.dt-term-btn');
      if (!b) return;
      var a = b.dataset.a;
      if (a === 'reconnect') { retries = 0; connect(); inputEl.focus(); }
      else if (a === 'restart') {
        if (sendRaw({ type: 'restart' })) {
          term.resetTerminal();
          toast('会话已重启');
        } else { retries = 0; connect(); }
        inputEl.focus();
      } else if (a === 'clear') { term.history = []; while (term.scrollbackEl.firstChild) term.scrollbackEl.removeChild(term.scrollbackEl.firstChild); term.clearScreen(); inputEl.focus(); }
      else if (a === 'copy') { copySelection(); }
      else if (a === 'paste') { pasteFromClipboard(); }
    });

    function copySelection() {
      var sel = window.getSelection();
      var txt = sel && sel.rangeCount ? String(sel) : '';
      if (!txt) { toast('请先用鼠标拖选要复制的文本'); return; }
      writeClipboard(txt);
    }
    function writeClipboard(txt) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(function () { toast('已复制 ' + txt.length + ' 个字符'); }).catch(function () { fallbackCopy(txt); });
      } else fallbackCopy(txt);
    }
    function fallbackCopy(txt) {
      var ta = document.createElement('textarea');
      ta.value = txt; ta.style.position = 'fixed'; ta.style.left = '-9999px';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); toast('已复制 ' + txt.length + ' 个字符'); } catch (e) { toast('复制失败'); }
      document.body.removeChild(ta);
    }
    function pasteFromClipboard() {
      if (navigator.clipboard && navigator.clipboard.readText) {
        navigator.clipboard.readText().then(function (t) { insertPaste(t); }).catch(function () { toast('浏览器不允许读取剪贴板，请用 Ctrl+V'); });
      } else toast('请用 Ctrl+V 粘贴');
    }
    function insertPaste(text) {
      if (!text) return;
      var norm = String(text).replace(/\r\n/g, '\r').replace(/\n/g, '\r');
      if (term.bracketedPaste) sendInput('\x1b[200~' + norm + '\x1b[201~');
      else sendInput(norm);
    }

    // 选中即复制（鼠标拖选后松开）
    scrollEl.addEventListener('mouseup', function () {
      var sel = window.getSelection();
      var txt = sel && sel.rangeCount ? String(sel) : '';
      if (txt && txt.length > 0 && scrollEl.contains(sel.anchorNode) && scrollEl.contains(sel.focusNode)) {
        writeClipboard(txt);
      }
    });

    // 键盘输入
    var composing = false;
    scrollEl.addEventListener('mousedown', function () { setTimeout(function () { inputEl.focus({ preventScroll: true }); }, 0); });
    inputEl.addEventListener('blur', function () { setTimeout(function () { if (win.el.classList.contains('active') && !window.getSelection().toString() && root.querySelector('.dt-win.active') === win.el && win.body.contains(document.activeElement) === false && document.activeElement !== inputEl) { /* 不强制抢焦点 */ } }, 0); });

    function keySeq(e) {
      var k = e.key;
      var app = term.appCursor;
      var arr = app ? 'O' : '[';
      if (k === 'ArrowUp') return '\x1b' + arr + 'A';
      if (k === 'ArrowDown') return '\x1b' + arr + 'B';
      if (k === 'ArrowRight') return '\x1b' + arr + 'C';
      if (k === 'ArrowLeft') return '\x1b' + arr + 'D';
      if (k === 'Home') return '\x1b[' + (app ? 'H' : 'H');
      if (k === 'End') return '\x1b[' + (app ? 'F' : 'F');
      if (k === 'Insert') return '\x1b[2~';
      if (k === 'Delete') return '\x1b[3~';
      if (k === 'PageUp') return '\x1b[5~';
      if (k === 'PageDown') return '\x1b[6~';
      if (k === 'F1') return '\x1bOP';
      if (k === 'F2') return '\x1bOQ';
      if (k === 'F3') return '\x1bOR';
      if (k === 'F4') return '\x1bOS';
      if (k === 'F5') return '\x1b[15~';
      if (k === 'F6') return '\x1b[17~';
      if (k === 'F7') return '\x1b[18~';
      if (k === 'F8') return '\x1b[19~';
      if (k === 'F9') return '\x1b[20~';
      if (k === 'F10') return '\x1b[21~';
      if (k === 'F11') return '\x1b[23~';
      if (k === 'F12') return '\x1b[24~';
      return null;
    }
    inputEl.addEventListener('keydown', function (e) {
      if (composing) return;
      if (e.ctrlKey && e.shiftKey && (e.key === 'C' || e.key === 'c')) { e.preventDefault(); copySelection(); return; }
      if (e.ctrlKey && e.shiftKey && (e.key === 'V' || e.key === 'v')) { e.preventDefault(); pasteFromClipboard(); return; }
      var seq = keySeq(e);
      if (seq !== null) {
        if (e.altKey) seq = '\x1b' + seq;
        sendInput(seq); e.preventDefault(); return;
      }
      if (e.key === 'Enter') { sendInput('\r'); e.preventDefault(); return; }
      if (e.key === 'Backspace') { sendInput(platform === 'windows' ? '\x08' : '\x7f'); e.preventDefault(); return; }
      if (e.key === 'Tab') { sendInput('\t'); e.preventDefault(); return; }
      if (e.key === 'Escape') { sendInput('\x1b'); e.preventDefault(); return; }
      if (e.key === 'Delete' || e.key === 'Insert') { e.preventDefault(); return; }
      if (e.ctrlKey && !e.altKey && !e.metaKey && e.key.length === 1) {
        var code = e.key.toUpperCase().charCodeAt(0);
        if (code >= 64 && code <= 95) { sendInput(String.fromCharCode(code - 64)); e.preventDefault(); return; }
        if (e.key === ' ') { sendInput('\x00'); e.preventDefault(); return; }
      }
      if (e.metaKey || e.ctrlKey) return;
      if (e.key.length === 1) {
        if (e.altKey) { sendInput('\x1b' + e.key); e.preventDefault(); return; }
        sendInput(e.key); e.preventDefault(); return;
      }
    });
    inputEl.addEventListener('input', function () {
      if (composing) return;
      var v = inputEl.value;
      if (v) { sendInput(v); inputEl.value = ''; }
    });
    inputEl.addEventListener('compositionstart', function () { composing = true; });
    inputEl.addEventListener('compositionend', function (e) {
      composing = false;
      var v = e.data || inputEl.value;
      if (v) { sendInput(v); inputEl.value = ''; }
    });
    inputEl.addEventListener('paste', function (e) {
      e.preventDefault();
      var t = (e.clipboardData || window.clipboardData).getData('text');
      insertPaste(t);
    });

    // 尺寸同步
    var ro = null;
    if (window.ResizeObserver) {
      ro = new ResizeObserver(function () { doResize(); });
      ro.observe(scrollEl);
    }
    win.cleanups.push(function () { if (ro) ro.disconnect(); closedByUser = true; clearTimeout(reconnectTimer); if (ws) { try { ws.close(); } catch (e) { /* ignore */ } } });
    win.onBounds = function () { doResize(); };
    win.onFocus = function () { setTimeout(function () { inputEl.focus({ preventScroll: true }); }, 20); };

    connect();
    doResize();
  }

  /* ============================================================
   * 应用：系统监视器
   * ============================================================ */
  function drawChart(canvas, data, color, maxVal) {
    var dpr = window.devicePixelRatio || 1;
    var w = canvas.clientWidth || 300, h = canvas.clientHeight || 96;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
    }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    // 网格
    ctx.strokeStyle = 'rgba(128,144,168,.16)'; ctx.lineWidth = 1;
    for (var g = 1; g <= 3; g++) {
      var gy = Math.round(h * g / 4) + .5;
      ctx.beginPath(); ctx.moveTo(0, gy); ctx.lineTo(w, gy); ctx.stroke();
    }
    if (!data || data.length < 2) return;
    var max = maxVal || 100;
    var pad = 4;
    var stepX = w / Math.max(1, data.length - 1);
    var yOf = function (v) { return h - pad - (Math.max(0, Math.min(max, v)) / max) * (h - pad * 2); };
    var grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, color + '55'); grad.addColorStop(1, color + '00');
    ctx.beginPath();
    ctx.moveTo(0, yOf(data[0]));
    for (var i = 1; i < data.length; i++) ctx.lineTo(i * stepX, yOf(data[i]));
    ctx.lineTo((data.length - 1) * stepX, h); ctx.lineTo(0, h); ctx.closePath();
    ctx.fillStyle = grad; ctx.fill();
    ctx.beginPath();
    ctx.moveTo(0, yOf(data[0]));
    for (var j = 1; j < data.length; j++) ctx.lineTo(j * stepX, yOf(data[j]));
    ctx.strokeStyle = color; ctx.lineWidth = 1.6; ctx.lineJoin = 'round'; ctx.stroke();
    var lx = (data.length - 1) * stepX, ly = yOf(data[data.length - 1]);
    ctx.beginPath(); ctx.arc(lx, ly, 2.4, 0, Math.PI * 2); ctx.fillStyle = color; ctx.fill();
  }

  function buildSysmon(win) {
    var st = {
      cpuHist: [], memHist: [], timer: null, procTimer: null,
      sort: 'cpu', q: '', procs: [], procLoading: false, selfPid: null, status: null
    };
    win.body.innerHTML =
      '<div class="dt-sysmon">' +
      '<div class="dt-cards">' +
      '<div class="dt-card"><div class="dt-card-label"><span>CPU 使用率</span><span data-role="cores">—</span></div><div class="dt-card-val"><span data-role="cpu">—</span><small>%</small></div><div class="dt-card-sub" data-role="cpusub">—</div></div>' +
      '<div class="dt-card"><div class="dt-card-label"><span>内存</span><span data-role="memtotal">—</span></div><div class="dt-card-val"><span data-role="mem">—</span><small>%</small></div><div class="dt-card-sub" data-role="memsub">—</div></div>' +
      '<div class="dt-card"><div class="dt-card-label"><span>根磁盘</span><span data-role="rootmount">—</span></div><div class="dt-card-val"><span data-role="disk">—</span><small>%</small></div><div class="dt-card-sub" data-role="disksub">—</div></div>' +
      '<div class="dt-card"><div class="dt-card-label"><span>负载 (1 / 5 / 15)</span><span>LOAD</span></div><div class="dt-card-val"><span data-role="load1">—</span><small data-role="loadrest"></small></div><div class="dt-card-sub" data-role="upsub">—</div></div>' +
      '</div>' +
      '<div class="dt-charts">' +
      '<div class="dt-chart-card"><h4><span>CPU 历史（最近 2 分钟）</span><span data-role="cpupeak">—</span></h4><canvas data-role="cpucanvas"></canvas></div>' +
      '<div class="dt-chart-card"><h4><span>内存历史（最近 2 分钟）</span><span data-role="mempeak">—</span></h4><canvas data-role="memcanvas"></canvas></div>' +
      '</div>' +
      '<div class="dt-proc-toolbar">' +
      '<input class="dt-input" data-role="search" placeholder="搜索进程名 / PID / 用户…" style="width:220px;height:29px">' +
      '<span class="dt-spacer" style="flex:1"></span>' +
      '<span style="font-size:11.5px;color:var(--d-muted)" data-role="count">—</span>' +
      '<button class="dt-btn small" data-a="refresh">刷新</button>' +
      '</div>' +
      '<div class="dt-proc-table-wrap"><table class="dt-proc-table"><thead><tr>' +
      '<th data-sort="pid" class="num">PID</th><th data-sort="name">名称</th><th data-sort="cpu" class="num">CPU%</th><th data-sort="mem" class="num">内存%</th><th class="num">内存</th><th data-sort="user">用户</th><th></th>' +
      '</tr></thead><tbody data-role="procs"></tbody></table></div>' +
      '</div>';
    var searchInp = $('[data-role="search"]', win.body);

    function refreshStatus() {
      api('/api/status').then(function (s) {
        if (win.closed) return;
        st.status = s;
        session.platform = s.platform || session.platform;
        $('[data-role="cpu"]', win.body).textContent = (Number(s.cpu) || 0).toFixed(0);
        $('[data-role="cores"]', win.body).textContent = (s.cpu_count || 0) + ' 核';
        $('[data-role="cpusub"]', win.body).textContent = (s.host || '') + ' · 进程 ' + (s.processes != null ? s.processes : '—');
        var mem = s.mem || { total: 0, used: 0, avail: 0, percent: 0 };
        $('[data-role="mem"]', win.body).textContent = (Number(mem.percent) || 0).toFixed(0);
        $('[data-role="memtotal"]', win.body).textContent = fmtBytes(mem.total);
        $('[data-role="memsub"]', win.body).textContent = '已用 ' + fmtBytes(mem.used) + ' · 可用 ' + fmtBytes(mem.avail);
        var disks = s.disks || [];
        var root = disks.filter(function (d) { return d.mount === '/' || /^[A-Z]:\\$/.test(d.mount); })[0] || disks[0];
        if (root) {
          $('[data-role="rootmount"]', win.body).textContent = root.mount;
          $('[data-role="disk"]', win.body).textContent = (Number(root.percent) || 0).toFixed(0);
          $('[data-role="disksub"]', win.body).textContent = '已用 ' + fmtBytes(root.used) + ' / ' + fmtBytes(root.total);
        } else {
          $('[data-role="disk"]', win.body).textContent = '—';
          $('[data-role="disksub"]', win.body).textContent = '无磁盘信息';
        }
        if (Array.isArray(s.load)) {
          $('[data-role="load1"]', win.body).textContent = s.load[0].toFixed(2);
          $('[data-role="loadrest"]', win.body).textContent = ' / ' + s.load[1].toFixed(2) + ' / ' + s.load[2].toFixed(2);
        } else {
          $('[data-role="load1"]', win.body).textContent = '—';
          $('[data-role="loadrest"]', win.body).textContent = '';
        }
        $('[data-role="upsub"]', win.body).textContent = '运行 ' + fmtUptime(s.uptime);
        st.cpuHist.push(Number(s.cpu) || 0); if (st.cpuHist.length > 60) st.cpuHist.shift();
        st.memHist.push(Number(mem.percent) || 0); if (st.memHist.length > 60) st.memHist.shift();
        var accent = ACCENT_COLORS[settings.accent] || '#14b8a6';
        drawChart($('[data-role="cpucanvas"]', win.body), st.cpuHist, accent, 100);
        drawChart($('[data-role="memcanvas"]', win.body), st.memHist, '#60a5fa', 100);
        var cpH = st.cpuHist.length ? Math.max.apply(null, st.cpuHist) : 0;
        var mpH = st.memHist.length ? Math.max.apply(null, st.memHist) : 0;
        $('[data-role="cpupeak"]', win.body).textContent = '峰值 ' + cpH.toFixed(0) + '%';
        $('[data-role="mempeak"]', win.body).textContent = '峰值 ' + mpH.toFixed(0) + '%';
      }).catch(function () { /* ignore */ });
    }
    function refreshProcs() {
      if (st.procLoading || win.closed) return;
      st.procLoading = true;
      var q = st.q ? '&q=' + encodeURIComponent(st.q) : '';
      api('/api/processes?sort=' + encodeURIComponent(st.sort) + q).then(function (d) {
        st.procLoading = false;
        if (!d.ok) return;
        st.procs = d.processes || [];
        renderProcs();
      }).catch(function () { st.procLoading = false; });
    }
    function renderProcs() {
      var body = $('[data-role="procs"]', win.body);
      var shown = st.procs.slice(0, 300);
      $('[data-role="count"]', win.body).textContent = '共 ' + st.procs.length + ' 个进程' + (st.procs.length > 300 ? '（显示前 300）' : '');
      if (!shown.length) { body.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--d-muted);padding:18px">没有匹配的进程</td></tr>'; return; }
      body.innerHTML = shown.map(function (p) {
        var cpuCls = p.cpu >= 50 ? ' style="color:#f87171;font-weight:600"' : '';
        return '<tr><td class="num">' + p.pid + '</td><td class="dt-proc-name" title="' + esc(p.name) + '">' + esc(p.name) + '</td>' +
          '<td class="num"' + cpuCls + '>' + (Number(p.cpu) || 0).toFixed(1) + '</td>' +
          '<td class="num">' + (Number(p.mem) || 0).toFixed(1) + '</td>' +
          '<td class="num">' + fmtBytes(p.rss) + '</td>' +
          '<td>' + esc(p.user || '—') + '</td>' +
          '<td><button class="dt-btn small danger" data-kill="' + p.pid + '" data-name="' + esc(p.name) + '">结束</button></td></tr>';
      }).join('');
      $all('th[data-sort]', win.body).forEach(function (th) { th.classList.toggle('sorted', th.dataset.sort === st.sort); });
    }
    win.body.addEventListener('click', function (e) {
      var th = e.target.closest('th[data-sort]');
      if (th) {
        st.sort = st.sort === th.dataset.sort ? (th.dataset.sort === 'cpu' ? 'mem' : 'cpu') : th.dataset.sort;
        refreshProcs(); return;
      }
      if (e.target.closest('[data-a="refresh"]')) { refreshStatus(); refreshProcs(); return; }
      var kb = e.target.closest('[data-kill]');
      if (kb) {
        var pid = Number(kb.dataset.kill), name = kb.dataset.name;
        confirmDlg('结束进程', '确定结束进程「' + name + '」(PID ' + pid + ') 吗？将同时结束其子进程。', '结束进程', true).then(function (ok) {
          if (!ok) return;
          api('/api/processes/kill', { method: 'POST', body: { pid: pid } })
            .then(function (d) { toast(d.message || '已结束'); refreshProcs(); })
            .catch(function (err) { toast(err.message || '结束失败'); });
        });
      }
    });
    var deb = null;
    searchInp.addEventListener('input', function () {
      clearTimeout(deb);
      deb = setTimeout(function () { st.q = searchInp.value.trim(); refreshProcs(); }, 260);
    });
    win.onBounds = function () {
      var accent = ACCENT_COLORS[settings.accent] || '#14b8a6';
      drawChart($('[data-role="cpucanvas"]', win.body), st.cpuHist, accent, 100);
      drawChart($('[data-role="memcanvas"]', win.body), st.memHist, '#60a5fa', 100);
    };
    win.onFocus = function () { /* no focus stealing */ };

    refreshStatus(); refreshProcs();
    st.timer = setInterval(refreshStatus, 1500);
    st.procTimer = setInterval(refreshProcs, 3000);
    win.cleanups.push(function () { clearInterval(st.timer); clearInterval(st.procTimer); clearTimeout(deb); });
  }

  /* ============================================================
   * 应用：服务器信息
   * ============================================================ */
  function buildSysinfo(win) {
    win.body.innerHTML = '<div class="dt-toolbar"><button class="dt-btn small" data-a="refresh">⟳ 刷新</button><span style="font-size:11.5px;color:var(--d-muted)" data-role="ts"></span></div>' +
      '<div class="dt-info" data-role="info"><div class="dt-empty">加载中…</div></div>';
    var wrap = $('[data-role="info"]', win.body);
    var current = null;
    function kv(pairs) {
      return '<dl class="dt-kv">' + pairs.map(function (p) { return '<dt>' + esc(p[0]) + '</dt><dd>' + (p[2] ? p[1] : esc(p[1])) + '</dd>'; }).join('') + '</dl>';
    }
    function render(d) {
      current = d;
      var mem = d.mem || {}, sw = d.swap || {}, panel = d.panel || {};
      var html = '<div class="dt-info-grid">' +
        '<div class="dt-info-card"><h4>🧩 面板信息</h4>' + kv([
          ['名称', panel.name || 'Server Monitor'], ['版本', 'v' + (panel.version || '—')],
          ['运行平台', (panel.os || '—') + ' (Python ' + (panel.python || d.python || '—') + ')'],
          ['监听', (panel.host || '') + ':' + (panel.port || '')], ['运行时长', fmtUptime(panel.uptime)],
          ['启动于', panel.started_at || '—'], ['进程 PID', String(panel.pid || '—')]
        ]) + '</div>' +
        '<div class="dt-info-card"><h4>💻 系统</h4>' + kv([
          ['主机名', d.hostname || '—'], ['系统', d.system || '—'], ['发行版', d.os || '—'],
          ['内核/版本', d.release || '—'], ['架构', d.machine || '—'], ['平台版本', d.version || '—']
        ]) + '</div>' +
        '<div class="dt-info-card"><h4>⚙️ 处理器</h4>' + kv([
          ['型号', d.processor || '—'], ['逻辑核心', String(d.cpu_count || '—')],
          ['负载 1/5/15', Array.isArray(d.load) ? d.load.join(' / ') : '—']
        ]) + '</div>' +
        '<div class="dt-info-card"><h4>🧠 内存与交换分区</h4>' +
        '<div style="font-size:12px;margin-bottom:6px">物理内存 <b>' + fmtBytes(mem.used) + '</b> / ' + fmtBytes(mem.total) + '（' + (Number(mem.percent) || 0).toFixed(1) + '%）</div>' +
        '<div style="height:7px;border-radius:99px;background:var(--d-surface-3);overflow:hidden;margin-bottom:10px"><div style="height:100%;width:' + Math.min(100, Number(mem.percent) || 0) + '%;background:var(--d-accent)"></div></div>' +
        '<div style="font-size:12px;margin-bottom:6px">交换分区 <b>' + fmtBytes(sw.used) + '</b> / ' + fmtBytes(sw.total) + '</div>' +
        '<div style="height:7px;border-radius:99px;background:var(--d-surface-3);overflow:hidden"><div style="height:100%;width:' + (sw.total ? Math.min(100, sw.used / sw.total * 100) : 0) + '%;background:var(--d-warn)"></div></div>' +
        '</div></div>' +
        '<div class="dt-info-card"><h4>💾 磁盘分区</h4>' +
        '<table class="dt-info-table"><thead><tr><th>挂载点</th><th class="num">总容量</th><th class="num">已用</th><th class="num">可用</th><th class="num">使用率</th></tr></thead><tbody>' +
        (d.disks || []).map(function (dk) {
          return '<tr><td>' + esc(dk.mount) + '</td><td class="num">' + fmtBytes(dk.total) + '</td><td class="num">' + fmtBytes(dk.used) + '</td><td class="num">' + fmtBytes(dk.free) + '</td><td class="num">' + (Number(dk.percent) || 0).toFixed(1) + '%</td></tr>';
        }).join('') + '</tbody></table></div>' +
        '<div class="dt-info-card"><h4>🌐 网络接口</h4>' +
        (d.net && d.net.length ? d.net.map(function (n) {
          return '<div class="dt-nic"><div class="dt-nic-head">' + esc(n.name) + (n.loopback ? ' <span style="font-size:10.5px;color:var(--d-muted)">(回环)</span>' : '') +
            (n.mac ? ' <span class="mono">' + esc(n.mac) + '</span>' : '') + '</div>' +
            '<div class="dt-nic-addrs">' + (n.addresses || []).map(function (a) {
              return '<span>' + esc(a.family) + ' · ' + esc(a.address) + (a.netmask ? ' / ' + esc(a.netmask) : '') + '</span>';
            }).join('') + '</div></div>';
        }).join('') : '<div class="dt-empty">没有网络接口信息</div>') +
        '</div>';
      wrap.innerHTML = html;
    }
    function load() {
      api('/api/serverinfo').then(function (d) {
        if (win.closed) return;
        render(d);
        $('[data-role="ts"]', win.body).textContent = '更新于 ' + new Date().toLocaleTimeString();
      }).catch(function (err) { wrap.innerHTML = '<div class="dt-empty">加载失败：' + esc(err.message) + '</div>'; });
    }
    win.body.addEventListener('click', function (e) { if (e.target.closest('[data-a="refresh"]')) load(); });
    win.onFocus = function () { if (current) load(); };
    load();
  }

  /* ============================================================
   * 应用：文本编辑器
   * ============================================================ */
  function buildEditor(win, opts) {
    var st = { path: (opts && opts.path) || '', dirty: false, wrap: true, timer: null, saveTimer: null };
    win.title = '文本编辑器' + (st.path ? ' — ' + st.path : '');
    win.body.innerHTML =
      '<div class="dt-toolbar">' +
      '<button class="dt-btn small" data-a="open">打开</button>' +
      '<button class="dt-btn small" data-a="new">新建</button>' +
      '<button class="dt-btn small primary" data-a="save">保存</button>' +
      '<button class="dt-btn small" data-a="wrap">自动换行：开</button>' +
      '<span style="flex:1"></span>' +
      '<span style="font-size:11.5px;color:var(--d-muted)" data-role="path">未命名</span>' +
      '</div>' +
      '<div class="dt-editor"><div class="dt-editor-wrap">' +
      '<div class="dt-editor-gutter" data-role="gutter">1</div>' +
      '<textarea class="dt-editor-area wrap" data-role="area" spellcheck="false" wrap="soft" placeholder="在此输入文本，或点击「打开」选择文件…"></textarea>' +
      '</div><div class="dt-statusbar">' +
      '<span data-role="pos">行 1，列 1</span><span data-role="lens">0 字符</span>' +
      '<span class="dt-spacer" style="flex:1"></span>' +
      '<span data-role="dirty">已保存</span><span>UTF-8</span><span>Tab = 2 空格</span>' +
      '</div></div>';
    var area = $('[data-role="area"]', win.body);
    var gutter = $('[data-role="gutter"]', win.body);
    var posEl = $('[data-role="pos"]', win.body);
    var lensEl = $('[data-role="lens"]', win.body);
    var dirtyEl = $('[data-role="dirty"]', win.body);
    var pathEl = $('[data-role="path"]', win.body);
    var wrapBtn = $('[data-a="wrap"]', win.body);

    function setTitle() {
      var name = st.path ? st.path.replace(/^.*[\\/]/, '') : '未命名';
      win.title = '文本编辑器 — ' + name + (st.dirty ? ' *' : '');
      var tt = $('.dt-tb-title', win.el); if (tt) tt.textContent = win.title;
    }
    function updateStatus() {
      var v = area.value;
      var before = v.slice(0, area.selectionStart);
      var lines = before.split('\n');
      posEl.textContent = '行 ' + lines.length + '，列 ' + (lines[lines.length - 1].length + 1);
      lensEl.textContent = v.length + ' 字符 · ' + (v ? v.split('\n').length : 1) + ' 行';
      dirtyEl.textContent = st.dirty ? '● 未保存更改' : '已保存';
      dirtyEl.className = st.dirty ? 'dt-editor-dirty' : '';
      pathEl.textContent = st.path || '未命名';
      lenState();
    }
    function lenState() {
      var n = area.value.split('\n').length;
      if (st._lines !== n) {
        st._lines = n;
        var arr = [];
        for (var i = 1; i <= n; i++) arr.push(i);
        gutter.textContent = arr.join('\n');
      }
    }
    function syncScroll() { gutter.scrollTop = area.scrollTop; }
    function markDirty(v) {
      st.dirty = !!v;
      setTitle(); updateStatus();
    }
    area.addEventListener('input', function () { markDirty(true); });
    area.addEventListener('scroll', syncScroll);
    area.addEventListener('keyup', updateStatus);
    area.addEventListener('click', updateStatus);
    area.addEventListener('select', updateStatus);
    area.addEventListener('keydown', function (e) {
      if (e.key === 'Tab' && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        var s = area.selectionStart, en = area.selectionEnd, v = area.value;
        if (e.shiftKey) {
          // 反缩进
          var ls = v.lastIndexOf('\n', s - 1) + 1;
          if (v.substr(ls, 2) === '  ') {
            area.value = v.slice(0, ls) + v.slice(ls + 2);
            area.selectionStart = area.selectionEnd = Math.max(ls, s - 2);
          }
        } else if (s === en) {
          area.value = v.slice(0, s) + '  ' + v.slice(en);
          area.selectionStart = area.selectionEnd = s + 2;
        } else {
          var seg = v.slice(s, en).replace(/\n/g, '\n  ');
          area.value = v.slice(0, s) + '  ' + seg + v.slice(en);
          area.selectionStart = s + 2; area.selectionEnd = en + 2 + (seg.length - (en - s));
        }
        markDirty(true);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
        e.preventDefault(); save(); return;
      }
    });

    function save() {
      if (!st.path) { return promptSaveAs(); }
      return api('/api/files/save', { method: 'POST', body: { path: st.path, content: area.value } })
        .then(function (d) { markDirty(false); toast('已保存 ' + d.path); return true; })
        .catch(function (err) { toast('保存失败：' + err.message); return false; });
    }
    function promptSaveAs() {
      return askInput('另存为', '完整文件路径：', '', '/path/to/file.txt', '保存').then(function (path) {
        if (!path) return false;
        st.path = path;
        return save();
      });
    }
    function loadFile(path) {
      st.path = path; setTitle();
      return fetch('/api/file?path=' + encodeURIComponent(path)).then(function (r) {
        if (!r.ok) return r.json().then(function (j) { throw new Error(j.error || '读取失败'); });
        return r.text();
      }).then(function (txt) {
        if (txt.length > 4 * 1024 * 1024) throw new Error('文件过大（超过 4MB）');
        area.value = txt;
        st._lines = -1;
        markDirty(false);
        updateStatus();
        area.focus();
        area.setSelectionRange(0, 0);
        area.scrollTop = 0; syncScroll();
        st.path = path; win.opts = Object.assign({}, win.opts, { path: path });
        setTitle();
      }).catch(function (err) { toast('打开失败：' + err.message); });
    }
    function newFile() {
      if (st.dirty) {
        dialog({
          title: '未保存的更改', body: '<p>当前文件有未保存的更改，新建前是否保存？</p>',
          buttons: [{ label: '取消', value: 'cancel' }, { label: '不保存', value: 'discard' }, { label: '保存', primary: true, value: 'save' }]
        }).then(function (r) {
          if (r === 'save') { save().then(function () { doNew(); }); }
          else if (r === 'discard') doNew();
        });
      } else doNew();
    }
    function doNew() {
      st.path = ''; st._lines = -1;
      area.value = ''; markDirty(false); updateStatus();
      win.opts = Object.assign({}, win.opts, { path: '' });
      area.focus();
    }
    function openDialog() {
      askInput('打开文件', '输入要打开的完整文件路径：', st.path || '', '例如 /etc/hosts 或 C:\\temp\\a.txt', '打开').then(function (p) {
        if (p) loadFile(p.trim());
      });
    }
    win.body.addEventListener('click', function (e) {
      var b = e.target.closest('[data-a]');
      if (!b) return;
      var a = b.dataset.a;
      if (a === 'save') save();
      else if (a === 'open') openDialog();
      else if (a === 'new') newFile();
      else if (a === 'wrap') {
        st.wrap = !st.wrap;
        area.classList.toggle('wrap', st.wrap);
        area.setAttribute('wrap', st.wrap ? 'soft' : 'off');
        wrapBtn.textContent = '自动换行：' + (st.wrap ? '开' : '关');
        updateStatus();
      }
    });
    win.beforeClose = function () {
      if (!st.dirty) return true;
      return dialog({
        title: '未保存的更改', body: '<p>「' + esc(st.path || '未命名') + '」有未保存的更改，关闭前是否保存？</p>',
        buttons: [{ label: '取消', value: 'cancel' }, { label: '不保存', value: 'discard' }, { label: '保存', value: 'save', primary: true }]
      }).then(function (r) {
        if (r === 'save') return save().then(function () { return true; });
        return r === 'discard';
      });
    };
    area.addEventListener('keydown', function (e) {
      if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) { e.preventDefault(); e.stopPropagation(); save(); }
    });

    area.value = ''; st._lines = -1; updateStatus(); setTitle();
    if (st.path) loadFile(st.path);
  }

  /* ============================================================
   * 应用：设置
   * ============================================================ */
  function buildSettings(win) {
    function render() {
      var wallHtml = WALLPAPERS.map(function (w, i) {
        return '<button class="dt-wall-thumb' + (settings.wallpaper === i ? ' active' : '') + '" data-wall="' + i + '" style="background:' + w.css + '"><span>' + esc(w.name) + '</span></button>';
      }).join('');
      var accentHtml = ACCENTS.map(function (a) {
        return '<button class="dt-swatch' + (settings.accent === a ? ' active' : '') + '" data-accent="' + a + '" title="' + a + '" style="background:' + ACCENT_COLORS[a] + '"></button>';
      }).join('');
      win.body.innerHTML = '<div class="dt-settings">' +
        '<div class="dt-set-section"><h4>外观模式</h4><div class="dt-segment">' +
        '<button data-theme="dark" class="' + (settings.theme === 'dark' ? 'active' : '') + '">🌙 深色</button>' +
        '<button data-theme="light" class="' + (settings.theme === 'light' ? 'active' : '') + '">☀️ 浅色</button>' +
        '</div></div>' +
        '<div class="dt-set-section"><h4>主题色</h4><div class="dt-swatches">' + accentHtml + '</div></div>' +
        '<div class="dt-set-section"><h4>桌面壁纸（6 款）</h4><div class="dt-walls">' + wallHtml + '</div></div>' +
        '<div class="dt-set-section"><h4>会话与账户</h4>' +
        '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">' +
        '<span style="font-size:12.5px;color:var(--d-text-2)">当前用户：<b>' + esc(session.loggedUser || settings.user || 'admin') + '</b></span>' +
        '<span style="flex:1"></span>' +
        '<button class="dt-btn" data-act="lock">🔒 锁定屏幕</button>' +
        '<button class="dt-btn danger" data-act="logout">⏻ 退出登录</button>' +
        '</div></div>' +
        '<div class="dt-set-section"><h4>访问密码</h4>' +
        '<div class="dt-auth">' +
        '<div class="dt-auth-info" data-role="authInfo">正在读取…</div>' +
        '<div data-role="authForm">' +
        '<input class="dt-input" data-role="authCur" type="password" placeholder="当前密码（未启用密码时可留空）" autocomplete="off">' +
        '<input class="dt-input" data-role="authNew" type="password" placeholder="新密码（至少 4 位）" autocomplete="new-password">' +
        '<input class="dt-input" data-role="authNew2" type="password" placeholder="确认新密码" autocomplete="new-password">' +
        '<div class="dt-auth-btns">' +
        '<button class="dt-btn primary" data-act="authSet">设置自定义密码</button>' +
        '<button class="dt-btn" data-act="authClear">恢复使用系统密码</button>' +
        '</div>' +
        '<div class="dt-auth-msg" data-role="authMsg"></div>' +
        '</div>' +
        '</div></div>' +
        '<div class="dt-set-section"><h4>其他</h4><div style="display:flex;gap:8px;flex-wrap:wrap">' +
        '<button class="dt-btn" data-act="reset">恢复默认设置</button>' +
        '<span style="font-size:11.5px;color:var(--d-muted);align-self:center">Server Monitor v' + esc(session.version || '0.3.0') + ' · 虚拟桌面</span>' +
        '</div></div>' +
        '</div>';
      win.body.firstChild.addEventListener('click', onClick);
      refreshAuth();
    }
    function refreshAuth() {
      api('/api/auth/state').then(function (st) {
        var box = $('[data-role="authInfo"]', win.body);
        if (!box) return;
        var html;
        if (st.source === 'env') {
          html = '当前登录密码由环境变量 <b>MONITOR_PASSWORD</b> 指定，无法在面板内修改。';
        } else if (st.mode === 'custom') {
          html = '当前使用<b>自定义访问密码</b>。修改需填写当前密码，新密码至少 4 位。';
        } else if (st.enabled) {
          html = '当前使用系统用户 <b>' + esc(st.user || '') + '</b> 的密码登录。也可在下方设置单独的自定义密码。';
        } else {
          html = '当前未启用登录密码（' + esc(st.hint || '系统用户没有设置密码') + '）。可在下方设置自定义访问密码。';
        }
        box.innerHTML = html;
        var form = $('[data-role="authForm"]', win.body);
        if (form) form.classList.toggle('dt-hidden', st.source === 'env');
      }).catch(function () { /* ignore */ });
    }
    function authMsg(text, isErr) {
      var m = $('[data-role="authMsg"]', win.body);
      if (!m) return;
      m.textContent = text || '';
      m.className = 'dt-auth-msg' + (isErr ? ' err' : '');
    }
    function onClick(e) {
      var t = e.target.closest('[data-theme],[data-accent],[data-wall],[data-act]');
      if (!t) return;
      if (t.dataset.theme) { setSettings({ theme: t.dataset.theme }); render(); }
      else if (t.dataset.accent) { setSettings({ accent: t.dataset.accent }); render(); }
      else if (t.dataset.wall !== undefined) { setSettings({ wallpaper: Number(t.dataset.wall) }); render(); }
      else if (t.dataset.act === 'lock') lockScreen();
      else if (t.dataset.act === 'logout') logout();
      else if (t.dataset.act === 'authSet') {
        var cur = $('[data-role="authCur"]', win.body).value;
        var np = $('[data-role="authNew"]', win.body).value;
        var np2 = $('[data-role="authNew2"]', win.body).value;
        if (np.length < 4) { authMsg('新密码至少 4 位', true); return; }
        if (np !== np2) { authMsg('两次输入的新密码不一致', true); return; }
        authMsg('正在保存…', false);
        api('/api/auth/password', { method: 'POST', body: { current: cur, 'new': np } }).then(function (d) {
          toast(d.message || '已设置自定义访问密码');
          render();
        }).catch(function (err) {
          authMsg((err && err.message) || '设置失败', true);
        });
      }
      else if (t.dataset.act === 'authClear') {
        var cur2 = $('[data-role="authCur"]', win.body).value;
        confirmDlg('恢复使用系统密码', '将清除自定义访问密码，之后使用系统用户的密码登录（若系统用户没有设置密码，则不再需要登录）。继续？', '确认清除').then(function (ok) {
          if (!ok) return;
          api('/api/auth/password/clear', { method: 'POST', body: { current: cur2 } }).then(function (d) {
            toast(d.message || '已清除自定义密码');
            render();
          }).catch(function (err) {
            authMsg((err && err.message) || '操作失败', true);
          });
        });
      }
      else if (t.dataset.act === 'reset') {
        confirmDlg('恢复默认设置', '将外观设置恢复为默认（不影响文件与系统），继续？', '恢复默认').then(function (ok) {
          if (!ok) return;
          settings = Object.assign({}, DEFAULT_SETTINGS, { user: settings.user });
          saveSettings(); applySettings(); render(); toast('已恢复默认设置');
        });
      }
    }
    render();
    win.onFocus = function () { render(); };
  }

  /* ---------------- 打开编辑器辅助 ---------------- */
  function openEditorFor(path) {
    openApp('editor', { path: path });
  }

  /* ---------------- 桌面外壳 ---------------- */
  function bindGlobalEvents() {
    root.addEventListener('click', function (e) {
      var icon = e.target.closest('.dt-icon');
      if (icon) {
        $all('.dt-icon', root).forEach(function (i) { i.classList.toggle('selected', i === icon); });
        if (e.detail >= 2) { openApp(icon.dataset.app); }
        return;
      }
      var si = e.target.closest('.dt-start-item');
      if (si) { hideStartMenu(); openApp(si.dataset.app); return; }
      var sbtn = e.target.closest('.dt-start-btn');
      if (sbtn) { toggleStartMenu(); return; }
      var task = e.target.closest('.dt-task');
      if (task) {
        var w = windows[task.dataset.id];
        if (!w) return;
        if (w.minimized) { restoreWin(w); focusWin(w); }
        else if (activeWin === w) minimizeWin(w);
        else focusWin(w);
        return;
      }
      var trayAct = e.target.closest('.dt-startmenu [data-act]');
      if (trayAct) {
        var a = trayAct.dataset.act;
        hideStartMenu();
        if (a === 'lock') lockScreen();
        else if (a === 'logout') logout();
        return;
      }
      var trayBtn = e.target.closest('.dt-tray-btn');
      if (trayBtn) {
        var act2 = trayBtn.dataset.act;
        if (act2 === 'lock') lockScreen();
        else if (act2 === 'settings') openApp('settings');
        else if (act2 === 'menu') {
          var r = trayBtn.getBoundingClientRect(), rr = root.getBoundingClientRect();
          showTrayMenu(r.left - rr.left - 120, rr.bottom - r.top - 8 - 150);
        }
        return;
      }
      var clock = e.target.closest('.dt-clock');
      if (clock) {
        var r2 = clock.getBoundingClientRect(), rr2 = root.getBoundingClientRect();
        showTrayMenu(r2.left - rr2.left - 120, rr2.bottom - r2.top - 8 - 150);
        return;
      }
      if (!e.target.closest('.dt-startmenu') && !e.target.closest('.dt-start-btn')) {
        if (!$('.dt-startmenu', root).classList.contains('dt-hidden')) hideStartMenu();
      }
      if (!e.target.closest('.dt-menu')) hideMenus();
      // 点击桌面空白取消图标选中
      if (e.target.classList.contains('dt-icons') || e.target.classList.contains('dt-wall')) {
        $all('.dt-icon', root).forEach(function (i) { i.classList.remove('selected'); });
      }
    });
    root.addEventListener('dblclick', function (e) {
      var icon = e.target.closest('.dt-icon');
      if (icon) { openApp(icon.dataset.app); }
    });
    root.addEventListener('contextmenu', function (e) {
      if (e.target.closest('.dt-term')) return; // 终端保留右键原生菜单
      if (e.target.closest('.dt-win') || e.target.closest('.dt-startmenu') || e.target.closest('.dt-taskbar') || e.target.closest('.dt-lock')) return;
      e.preventDefault();
      var rr = root.getBoundingClientRect();
      if (e.target.closest('.dt-icon')) return;
      showDesktopContext(e.clientX - rr.left, e.clientY - rr.top);
    });
    root.addEventListener('pointerdown', function (e) {
      if (!e.target.closest('.dt-menu')) hideMenus();
    });
    document.addEventListener('keydown', function (e) {
      if (!root || root.offsetParent === null) return; // 当前不在桌面标签页
      if (session.locked) {
        if (e.key === 'Enter' || e.key === 'Escape') { e.preventDefault(); doUnlock(); }
        return;
      }
      if (e.key === 'Escape') {
        hideStartMenu(); hideMenus();
        if (activeWin) {
          // Esc 交给应用处理，不关闭窗口
        }
      }
    });
    window.addEventListener('resize', function () {
      if (!root) return;
      var area = winArea();
      Object.keys(windows).forEach(function (id) {
        var w = windows[id];
        if (w.closed) return;
        if (w.maximized) { w.rect = { x: 0, y: 0, w: area.w, h: area.h }; applyRect(w); }
        else {
          w.rect.w = Math.min(w.rect.w, Math.max(260, area.w));
          w.rect.h = Math.min(w.rect.h, Math.max(160, area.h));
          w.rect.x = Math.max(0, Math.min(w.rect.x, Math.max(0, area.w - w.rect.w)));
          w.rect.y = Math.max(0, Math.min(w.rect.y, Math.max(0, area.h - w.rect.h)));
          applyRect(w);
        }
        if (w.onBounds) { try { w.onBounds(); } catch (e2) { /* ignore */ } }
      });
    });
  }

  function startDesktop() {
    session.started = true;
    // 清理可能残留的弹层
    hideMenus();
  }

  function init(mount) {
    if (root) return root;
    mountEl = mount;
    root = el('div', 'dt-root');
    root.tabIndex = -1;
    root.innerHTML =
      '<div class="dt-wall"></div>' +
      '<div class="dt-icons"></div>' +
      '<div class="dt-windows"><div class="dt-snap-preview"></div></div>' +
      '<div class="dt-startmenu dt-hidden">' + buildStartMenu() + '</div>' +
      '<div class="dt-taskbar">' +
      '<button class="dt-start-btn" title="开始菜单"><span class="dt-logo">▦</span><span class="dt-start-label">开始</span></button>' +
      '<div class="dt-tasks"></div>' +
      '<div class="dt-tray">' +
      '<button class="dt-tray-btn hide-mobile" data-act="lock" title="锁定屏幕">🔒</button>' +
      '<button class="dt-tray-btn hide-mobile" data-act="settings" title="设置">⚙️</button>' +
      '<button class="dt-tray-btn" data-act="menu" title="会话菜单">👤</button>' +
      '<div class="dt-clock" title="时间"><b>--:--</b><span>—</span></div>' +
      '</div></div>' +
      '<div class="dt-toast"></div>';
    mount.appendChild(root);
    // 桌面图标
    var iconsEl = $('.dt-icons', root);
    iconsEl.innerHTML = Object.keys(APPS).map(function (id) {
      var a = APPS[id];
      return '<button class="dt-icon" data-app="' + id + '" title="双击打开 ' + esc(a.title) + '"><span class="dt-icon-glyph">' + a.icon + '</span><span class="dt-icon-label">' + esc(a.title) + '</span></button>';
    }).join('');
    applySettings();
    bindGlobalEvents();
    // 探测平台（用于终端快捷命令与文件管理器提示）
    fetch('/api/status').then(function (r) { return r.json(); }).then(function (s) {
      session.platform = s.platform || 'windows';
      session.version = s.version || '';
    }).catch(function () { });
    updateClock();
    setInterval(updateClock, 1000);
    // 恢复登录态
    var savedUser = null;
    try { savedUser = sessionStorage.getItem(LOGIN_KEY); } catch (e) { /* ignore */ }
    if (savedUser) {
      session.loggedUser = savedUser;
      startDesktop();
    } else {
      session.loggedUser = null;
      renderLock('login');
    }
    return root;
  }

  function onShow() {
    // 切到桌面标签页时让各窗口重新计算布局（终端等）
    if (!root) return;
    updateClock();
    Object.keys(windows).forEach(function (id) {
      var w = windows[id];
      if (w.onBounds) { try { w.onBounds(); } catch (e) { /* ignore */ } }
    });
  }

  window.Desktop = {
    init: init,
    onShow: onShow,
    open: function (appId) { return openApp(appId); },
    lock: lockScreen
  };
})();
