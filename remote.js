/* 远程控制标签页：浏览器内远程桌面（屏幕截图流 + 鼠标键盘注入） */
(function(){
  'use strict';

  var SPECIAL = {
    Enter:1, NumpadEnter:1, Backspace:1, Tab:1, Escape:1, Delete:1, Insert:1,
    Home:1, End:1, PageUp:1, PageDown:1, ArrowUp:1, ArrowDown:1, ArrowLeft:1, ArrowRight:1,
    F1:1, F2:1, F3:1, F4:1, F5:1, F6:1, F7:1, F8:1, F9:1, F10:1, F11:1, F12:1,
    CapsLock:1, NumLock:1, ScrollLock:1, PrintScreen:1, Pause:1,
    ShiftLeft:1, ShiftRight:1, ControlLeft:1, ControlRight:1, AltLeft:1, AltRight:1,
    MetaLeft:1, MetaRight:1
  };
  var QUALITY_OPTS = [['0.35','流畅 35%'],['0.5','标准 50%'],['0.65','清晰 65%'],['0.8','高清 80%'],['1','原始 100%']];
  var FPS_OPTS = [['6','6 fps'],['10','10 fps'],['15','15 fps'],['24','24 fps'],['30','30 fps']];
  var OV_ICON = {
    error: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5M12 16.2v.3"/></svg>',
    idle: '<svg viewBox="0 0 24 24"><rect x="2.5" y="4" width="19" height="12.5" rx="2"/><path d="M8 20.5h8M12 16.5v4"/></svg>'
  };

  var S = {
    inited: false, active: false, ws: null, connected: false,
    info: null, viewOk: false, controlAvail: false, controlling: false,
    monitors: [], monitor: 0, scale: 0.5, fps: 15, quality: 70, fit: true,
    prefsLoaded: false, monitorPref: false,
    pendingMeta: null, decoding: false, queued: null,
    overlayKind: null, gotFrame: false, metaW: 0, metaH: 0,
    reconnectTimer: 0, reconnectDelay: 1500, pingTimer: 0, statTimer: 0,
    pressed: {}, mouseDown: {}, mousePos: null, movePos: null, moveRaf: 0,
    wheelX: 0, wheelY: 0, wheelTimer: 0, wheelLast: 0,
    lastHintTip: 0, composing: false,
    stat: { frames: 0, bytes: 0, fps: 0, rate: 0, drawMs: 0, lastStat: 0 }
  };

  var rootEl, stage, canvas, ctx, ime, els = {};

  function esc(s){
    return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  }
  function clamp01(v){ return v < 0 ? 0 : (v > 1 ? 1 : v); }
  function now(){ return (window.performance && performance.now) ? performance.now() : Date.now(); }

  // ------------------------------------------------------------------ DOM
  function buildDom(mount){
    mount.innerHTML = [
      '<div class="rm-root">',
      '  <div class="rm-bar">',
      '    <div class="rm-status"><span class="rm-dot" data-role="dot"></span>',
      '      <span data-role="status">未连接</span>',
      '      <span class="rm-meta" data-role="meta"></span></div>',
      '    <div class="rm-spacer"></div>',
      '    <label class="rm-field hidden" data-role="monField"><span class="rm-lbl">屏幕</span>',
      '      <select class="rm-select" data-role="monitor" aria-label="选择屏幕"></select></label>',
      '    <label class="rm-field"><span class="rm-lbl">画质</span>',
      '      <select class="rm-select" data-role="quality" aria-label="画质"></select></label>',
      '    <label class="rm-field"><span class="rm-lbl">帧率</span>',
      '      <select class="rm-select" data-role="fps" aria-label="帧率"></select></label>',
      '    <button type="button" class="rm-btn" data-act="fit" data-role="fit" title="切换 适应窗口 / 原始大小">适应窗口</button>',
      '    <button type="button" class="rm-btn" data-act="fullscreen" data-role="fullscreen" title="全屏显示">全屏</button>',
      '    <button type="button" class="rm-btn" data-act="reconnect" title="重新连接远程桌面">重连</button>',
      '    <button type="button" class="rm-btn primary" data-act="control" data-role="ctrlBtn" disabled>启用控制</button>',
      '  </div>',
      '  <div class="rm-stage" data-role="stage">',
      '    <canvas class="rm-canvas" data-role="canvas" width="1280" height="720" tabindex="-1"></canvas>',
      '    <textarea class="rm-ime" data-role="ime" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" aria-label="远程输入"></textarea>',
      '    <div class="rm-hint hidden" data-role="hint"></div>',
      '    <div class="rm-toast" data-role="toast"></div>',
      '    <div class="rm-overlay hidden" data-role="overlay"></div>',
      '  </div>',
      '</div>'
    ].join('');
    rootEl = mount.querySelector('.rm-root');
    stage = rootEl.querySelector('[data-role="stage"]');
    canvas = rootEl.querySelector('[data-role="canvas"]');
    ctx = canvas.getContext('2d');
    ime = rootEl.querySelector('[data-role="ime"]');
    ['dot','status','meta','monField','monitor','quality','fps','fit','fullscreen','ctrlBtn','hint','toast','overlay'].forEach(function(k){
      els[k] = rootEl.querySelector('[data-role="' + k + '"]');
    });
    els.prefsNote = null;

    els.quality.innerHTML = QUALITY_OPTS.map(function(o){
      return '<option value="' + o[0] + '">' + esc(o[1]) + '</option>';
    }).join('');
    els.fps.innerHTML = FPS_OPTS.map(function(o){
      return '<option value="' + o[0] + '">' + esc(o[1]) + '</option>';
    }).join('');
  }

  // ------------------------------------------------------------- settings
  function loadPrefs(){
    try {
      var p = JSON.parse(localStorage.getItem('sm_remote_prefs') || 'null');
      if (p && typeof p === 'object'){
        if (typeof p.scale === 'number' && isFinite(p.scale)){ S.scale = p.scale; S.prefsLoaded = true; }
        if (typeof p.fps === 'number' && isFinite(p.fps)){ S.fps = p.fps; S.prefsLoaded = true; }
        if (typeof p.fit === 'boolean') S.fit = p.fit;
        if (typeof p.monitor === 'number' && isFinite(p.monitor)){ S.monitor = Math.max(0, p.monitor | 0); S.monitorPref = true; }
      }
    } catch (e) {}
  }
  function savePrefs(){
    try {
      localStorage.setItem('sm_remote_prefs', JSON.stringify({
        scale: S.scale, fps: S.fps, fit: S.fit, monitor: S.monitor
      }));
    } catch (e) {}
  }
  function nearestOption(sel, value){
    if (!sel || !sel.options.length) return null;
    var best = null, bestDiff = Infinity;
    for (var i = 0; i < sel.options.length; i++){
      var v = parseFloat(sel.options[i].value);
      var d = Math.abs(v - value);
      if (d < bestDiff){ bestDiff = d; best = sel.options[i]; }
    }
    if (!best) return null;
    sel.value = best.value;
    return parseFloat(best.value);
  }
  function applyPrefsToControls(){
    var q = nearestOption(els.quality, S.scale);
    if (q != null) S.scale = q;
    var f = nearestOption(els.fps, S.fps);
    if (f != null) S.fps = f;
    setFit(S.fit, true);
  }

  // ------------------------------------------------------------- status / overlay
  function setStatus(kind, text){
    if (!els.dot) return;
    els.dot.className = 'rm-dot' + (kind ? ' ' + kind : '');
    els.status.textContent = text;
  }
  var toastTimer = 0;
  function toast(text, detail){
    if (!els.toast) return;
    els.toast.innerHTML = esc(text) + (detail ? '<small>' + esc(detail) + '</small>' : '');
    els.toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function(){ els.toast.classList.remove('show'); }, detail ? 3200 : 2200);
  }
  function showOverlay(kind, title, sub){
    S.overlayKind = kind;
    var html = '';
    if (kind === 'spin'){
      html += '<div class="rm-spinner"></div>';
    } else {
      html += '<div class="rm-ov-icon' + (kind === 'error' ? ' err' : '') + '">' + (OV_ICON[kind] || OV_ICON.idle) + '</div>';
    }
    html += '<h3>' + esc(title) + '</h3>';
    if (sub) html += '<p>' + esc(sub).replace(/\n/g, '<br>') + '</p>';
    if (kind === 'error'){
      html += '<div class="rm-ov-actions"><button type="button" class="rm-btn primary" data-act="retry">重新连接</button></div>';
    }
    els.overlay.innerHTML = html;
    els.overlay.classList.remove('hidden');
    els.hint.classList.add('hidden');
  }
  function hideOverlay(){
    if (S.overlayKind !== 'spin' && S.overlayKind !== 'idle' && S.overlayKind !== 'error') return;
    S.overlayKind = null;
    els.overlay.classList.add('hidden');
    renderHint();
  }
  function renderHint(){
    if (!els.hint) return;
    if (!S.active || !S.connected || (S.overlayKind && S.overlayKind !== 'spin')){
      els.hint.classList.add('hidden');
      return;
    }
    if (S.overlayKind === 'spin'){ els.hint.classList.add('hidden'); return; }
    els.hint.classList.remove('hidden');
    els.hint.classList.toggle('controlling', S.controlling);
    if (S.controlling){
      els.hint.innerHTML = '<b>正在控制远程桌面</b> · 鼠标 / 键盘直接操作 · 点击「退出控制」释放';
    } else if (S.controlAvail){
      els.hint.innerHTML = '<b>仅查看</b> · 点击「启用控制」后即可用鼠标键盘操作远程桌面';
    } else {
      els.hint.innerHTML = '<b>仅查看</b> · 当前环境不支持鼠标键盘控制' +
        ((S.info && S.info.hint) ? '：' + esc(S.info.hint) : '');
    }
  }
  function renderMeta(){
    if (!els.meta) return;
    if (!S.connected || !S.metaW){ els.meta.textContent = ''; return; }
    var parts = [S.metaW + '×' + S.metaH, S.stat.fps.toFixed(1) + ' fps', fmtRate(S.stat.rate)];
    if (S.stat.drawMs > 0.5) parts.push('解码 ' + Math.round(S.stat.drawMs) + ' ms');
    els.meta.textContent = parts.join(' · ');
  }
  function fmtRate(bps){
    if (bps >= 1024 * 1024) return (bps / 1024 / 1024).toFixed(1) + ' MB/s';
    if (bps >= 1024) return Math.round(bps / 1024) + ' KB/s';
    return Math.round(bps) + ' B/s';
  }

  // ------------------------------------------------------------- websocket
  function wsUrl(){
    var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    return proto + location.host + '/ws/remote';
  }
  function send(obj){
    if (!S.ws || S.ws.readyState !== 1) return;
    try { S.ws.send(JSON.stringify(obj)); } catch (e) {}
  }
  function sendConfig(){
    send({ type: 'config', monitor: S.monitor, scale: S.scale, fps: S.fps, quality: S.quality });
  }
  function ack(seq){
    send({ type: 'ack', seq: seq });
  }
  function startTimers(){
    stopTimers();
    S.stat.lastStat = now();
    S.stat.frames = 0; S.stat.bytes = 0;
    S.statTimer = setInterval(tickStat, 400);
    S.pingTimer = setInterval(function(){ send({ type: 'ping', t: Date.now() }); }, 20000);
  }
  function stopTimers(){
    if (S.statTimer){ clearInterval(S.statTimer); S.statTimer = 0; }
    if (S.pingTimer){ clearInterval(S.pingTimer); S.pingTimer = 0; }
  }
  function tickStat(){
    var t = now();
    var dt = (t - S.stat.lastStat) / 1000;
    if (dt <= 0.2) return;
    S.stat.fps = S.stat.frames / dt;
    S.stat.rate = S.stat.bytes / dt;
    S.stat.frames = 0; S.stat.bytes = 0; S.stat.lastStat = t;
    renderMeta();
  }

  function closeSocket(){
    var ws = S.ws;
    S.ws = null;
    S.connected = false;
    if (ws){
      try { ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null; ws.close(); } catch (e) {}
    }
    stopTimers();
    clearTimeout(S.reconnectTimer); S.reconnectTimer = 0;
    if (S.wheelTimer){ clearTimeout(S.wheelTimer); S.wheelTimer = 0; }
    S.wheelX = 0; S.wheelY = 0;
    S.pendingMeta = null; S.queued = null; S.decoding = false;
    if (S.moveRaf){ try { cancelAnimationFrame(S.moveRaf); } catch (e) {} S.moveRaf = 0; }
    S.movePos = null;
  }

  function connect(){
    if (!S.active || !S.inited) return;
    closeSocket();
    S.reconnectTimer = 0;
    S.gotFrame = false;
    setStatus('warn', '连接中…');
    els.meta.textContent = '';
    els.ctrlBtn.disabled = true;
    showOverlay('spin', '正在连接远程桌面…', '');
    var ws;
    try {
      ws = new WebSocket(wsUrl());
    } catch (e) {
      setStatus('err', '连接失败');
      showOverlay('error', '无法创建连接', String(e && e.message || e));
      scheduleReconnect();
      return;
    }
    ws.binaryType = 'arraybuffer';
    S.ws = ws;
    ws.onopen = function(){
      if (S.ws !== ws) return;
      S.connected = true;
      S.reconnectDelay = 1500;
      startTimers();
    };
    ws.onmessage = function(ev){
      if (S.ws !== ws) return;
      if (typeof ev.data === 'string'){
        var msg = null;
        try { msg = JSON.parse(ev.data); } catch (e) {}
        if (msg) handleText(msg);
      } else {
        onBinary(ev.data);
      }
    };
    ws.onclose = function(){
      if (S.ws !== ws) return;
      S.ws = null;
      S.connected = false;
      stopTimers();
      setControl(false);
      setStatus('err', '连接已断开');
      els.meta.textContent = '';
      if (!S.active) return;
      showOverlay('error', '与远程桌面的连接已断开', '正在自动重新连接…');
      scheduleReconnect();
    };
    ws.onerror = function(){ /* onclose 会接管后续处理 */ };
  }

  function scheduleReconnect(){
    if (!S.active) return;
    clearTimeout(S.reconnectTimer);
    var delay = S.reconnectDelay;
    S.reconnectDelay = Math.min(8000, Math.round(delay * 1.5));
    S.reconnectTimer = setTimeout(function(){
      S.reconnectTimer = 0;
      if (S.active && !S.ws) connect();
    }, delay);
  }

  // ------------------------------------------------------------- messages
  function handleText(msg){
    var t = msg.type;
    if (t === 'info') return handleInfo(msg);
    if (t === 'frame'){ S.pendingMeta = msg; return; }
    if (t === 'config_ok'){
      if (typeof msg.monitor === 'number' && msg.monitor < S.monitors.length){
        S.monitor = msg.monitor;
        if (els.monitor) els.monitor.value = String(S.monitor);
      }
      return;
    }
    if (t === 'error'){
      if (msg.fatal){
        S.fatal = true;
        setStatus('err', '出错');
        showOverlay('error', '远程桌面不可用', String(msg.error || '未知错误'));
        closeSocket();
      } else {
        toast(String(msg.error || '发生错误'));
      }
      return;
    }
    if (t === 'pong') return;
  }

  function handleInfo(m){
    S.info = m;
    S.connected = true;
    S.controlAvail = !!m.control;
    S.viewOk = !!m.view;
    if (els.status) els.status.title = '采集: ' + (m.capture || '无') + ' · 注入: ' + (m.input || '无');
    if (!m.view){
      setStatus('err', '不可用');
      els.ctrlBtn.disabled = true;
      showOverlay('error', '无法采集远程屏幕', (m.error || '当前环境不支持屏幕采集') + (m.hint ? '\n' + m.hint : ''));
      renderHint();
      return;
    }
    S.monitors = m.monitors || [];
    if (!S.monitorPref){
      for (var i = 0; i < S.monitors.length; i++){
        if (S.monitors[i] && S.monitors[i].primary){ S.monitor = i; break; }
      }
    }
    renderMonitors();
    if (!S.prefsLoaded){
      if (typeof m.scale === 'number') S.scale = m.scale;
      if (typeof m.fps === 'number') S.fps = m.fps;
      if (typeof m.quality === 'number') S.quality = m.quality;
      applyPrefsToControls();
    }
    els.ctrlBtn.disabled = !S.controlAvail;
    els.ctrlBtn.title = S.controlAvail ? '' : (m.hint || '当前环境不支持鼠标键盘控制');
    setStatus('ok', '已连接');
    sendConfig();
    if (m.hint) toast(m.hint);
    if (!S.gotFrame) showOverlay('spin', '等待远程画面…', '正在采集屏幕');
    renderHint();
  }

  function renderMonitors(){
    var mons = S.monitors || [];
    if (mons.length <= 1){
      els.monField.classList.add('hidden');
      els.monitor.innerHTML = '';
      S.monitor = 0;
      return;
    }
    els.monField.classList.remove('hidden');
    els.monitor.innerHTML = mons.map(function(mm, i){
      var label = (mm.name || ('屏幕 ' + (i + 1))) + ' · ' + mm.w + '×' + mm.h;
      if (mm.primary) label += '（主屏）';
      return '<option value="' + i + '">' + esc(label) + '</option>';
    }).join('');
    if (S.monitor >= mons.length) S.monitor = 0;
    els.monitor.value = String(S.monitor);
  }

  // ------------------------------------------------------------- frames
  function onBinary(buf){
    var meta = S.pendingMeta;
    if (!meta) return;
    S.pendingMeta = null;
    S.stat.bytes += (buf && buf.byteLength) || 0;
    if (S.decoding){ S.queued = { buf: buf, meta: meta }; return; }
    decodeAndDraw(buf, meta);
  }

  function decodeBlob(blob, cb){
    if (window.createImageBitmap){
      window.createImageBitmap(blob).then(function(bmp){ cb(bmp); }, function(){ cb(null); });
      return;
    }
    var url = URL.createObjectURL(blob);
    var img = new Image();
    img.onload = function(){ URL.revokeObjectURL(url); cb(img); };
    img.onerror = function(){ URL.revokeObjectURL(url); cb(null); };
    img.src = url;
  }

  function decodeAndDraw(buf, meta){
    if (!S.connected){ return; }
    S.decoding = true;
    var t0 = now();
    var blob = new Blob([buf], { type: meta.mime || 'image/png' });
    decodeBlob(blob, function(bmp){
      if (bmp){
        try {
          var w = bmp.width || meta.w || 1280;
          var h = bmp.height || meta.h || 720;
          if (canvas.width !== w || canvas.height !== h){
            canvas.width = w;
            canvas.height = h;
          }
          ctx.drawImage(bmp, 0, 0);
          if (bmp.close){ try { bmp.close(); } catch (e) {} }
        } catch (e) {}
      }
      S.stat.frames++;
      S.stat.drawMs = S.stat.drawMs * 0.75 + (now() - t0) * 0.25;
      S.gotFrame = true;
      S.metaW = meta.w || canvas.width;
      S.metaH = meta.h || canvas.height;
      S.decoding = false;
      ack(meta.seq);
      if (S.overlayKind === 'spin') hideOverlay();
      var q = S.queued;
      S.queued = null;
      if (q) decodeAndDraw(q.buf, q.meta);
    });
  }

  // ------------------------------------------------------------- control state
  function focusIme(){
    if (!ime) return;
    try { ime.focus({ preventScroll: true }); } catch (e) { try { ime.focus(); } catch (e2) {} }
  }
  function blurIme(){
    if (ime){ try { ime.blur(); } catch (e) {} }
  }
  function releaseAll(){
    Object.keys(S.pressed).forEach(function(code){
      send({ type: 'key', action: 'up', code: code, key: S.pressed[code] });
    });
    S.pressed = {};
    Object.keys(S.mouseDown).forEach(function(b){
      if (S.mouseDown[b]){
        send({ type: 'mouse', action: 'up', button: parseInt(b, 10), nx: 0, ny: 0 });
      }
    });
    S.mouseDown = {};
  }
  function setControl(on){
    if (on && (!S.connected || !S.controlAvail || !S.viewOk)){
      if (!S.connected) return;
      if (!S.controlAvail){
        toast('无法启用控制', (S.info && S.info.hint) || '当前环境不支持鼠标键盘控制');
      }
      return;
    }
    if (S.controlling === on) return;
    S.controlling = on;
    if (!on){
      releaseAll();
      S.movePos = null;
      if (S.moveRaf){ try { cancelAnimationFrame(S.moveRaf); } catch (e) {} S.moveRaf = 0; }
    }
    rootEl.classList.toggle('rm-controlling', on);
    els.ctrlBtn.classList.toggle('danger', on);
    els.ctrlBtn.classList.toggle('primary', !on);
    els.ctrlBtn.textContent = on ? '退出控制' : '启用控制';
    els.ctrlBtn.disabled = !S.controlAvail || !S.connected;
    if (on){
      focusIme();
      toast('已启用远程控制', '鼠标 / 键盘将直接作用于远程桌面 · 点击「退出控制」或切换标签页释放');
    } else {
      blurIme();
    }
    renderHint();
  }
  function hintViewOnly(){
    if (!S.connected) return;
    var t = Date.now();
    if (t - S.lastHintTip < 2500) return;
    S.lastHintTip = t;
    if (S.controlAvail){
      toast('当前为仅查看模式', '点击右上角「启用控制」后即可用鼠标键盘操作远程桌面');
    } else {
      toast('当前环境不支持鼠标控制', (S.info && S.info.hint) || '');
    }
  }

  // ------------------------------------------------------------- fit / fullscreen
  function setFit(on, silent){
    S.fit = !!on;
    stage.classList.toggle('rm-actual', !S.fit);
    els.fit.classList.toggle('on', S.fit);
    els.fit.textContent = S.fit ? '适应窗口' : '原始大小';
    if (!silent) savePrefs();
  }
  function toggleFullscreen(){
    try {
      if (document.fullscreenElement){
        document.exitFullscreen();
      } else if (rootEl.requestFullscreen){
        rootEl.requestFullscreen();
      }
    } catch (e) {}
  }
  function onFullscreenChange(){
    if (!els.fullscreen) return;
    var on = !!document.fullscreenElement;
    els.fullscreen.textContent = on ? '退出全屏' : '全屏';
    els.fullscreen.classList.toggle('on', on);
  }

  // ------------------------------------------------------------- input events
  function canvasPos(ev){
    var r = canvas.getBoundingClientRect();
    if (!r.width || !r.height) return null;
    return {
      nx: clamp01((ev.clientX - r.left) / r.width),
      ny: clamp01((ev.clientY - r.top) / r.height)
    };
  }
  function flushMove(){
    S.moveRaf = 0;
    if (!S.controlling || !S.movePos) return;
    var p = S.movePos;
    S.movePos = null;
    send({ type: 'mouse', action: 'move', nx: p.nx, ny: p.ny });
  }
  function scheduleWheel(){
    if (S.wheelTimer) return;
    var wait = Math.max(0, 55 - (now() - (S.wheelLast || 0)));
    S.wheelTimer = setTimeout(function(){
      S.wheelTimer = 0;
      S.wheelLast = now();
      var dx = S.wheelX, dy = S.wheelY;
      S.wheelX = 0; S.wheelY = 0;
      if (!S.controlling || (!dx && !dy)) return;
      send({ type: 'mouse', action: 'wheel', dx: dx, dy: dy });
    }, wait);
  }

  function bindCanvas(){
    canvas.addEventListener('contextmenu', function(ev){ ev.preventDefault(); });
    canvas.addEventListener('auxclick', function(ev){ ev.preventDefault(); });

    canvas.addEventListener('pointerdown', function(ev){
      if (!S.controlling){ hintViewOnly(); return; }
      if (ev.button > 2) return;
      ev.preventDefault();
      focusIme();
      try { canvas.setPointerCapture(ev.pointerId); } catch (e) {}
      var p = canvasPos(ev);
      if (!p) return;
      // 把输入代理移动到点击处，让输入法候选窗出现在光标附近
      var sr = stage.getBoundingClientRect();
      ime.style.left = Math.max(0, Math.round(ev.clientX - sr.left)) + 'px';
      ime.style.top = Math.max(0, Math.round(ev.clientY - sr.top)) + 'px';
      S.mousePos = p;
      S.movePos = null;
      S.mouseDown[ev.button] = true;
      send({ type: 'mouse', action: 'down', button: ev.button, nx: p.nx, ny: p.ny });
    });
    canvas.addEventListener('pointermove', function(ev){
      if (!S.controlling) return;
      var p = canvasPos(ev);
      if (!p) return;
      S.mousePos = p;
      S.movePos = p;
      if (!S.moveRaf) S.moveRaf = requestAnimationFrame(flushMove);
    });
    function endPointer(ev){
      if (ev && ev.button > 2) return;
      var b = ev ? ev.button : 0;
      if (!S.mouseDown[b]) return;
      delete S.mouseDown[b];
      if (!S.controlling) return;
      var p = canvasPos(ev) || S.mousePos || { nx: 0, ny: 0 };
      send({ type: 'mouse', action: 'up', button: b, nx: p.nx, ny: p.ny });
      try {
        if (ev && canvas.hasPointerCapture && canvas.hasPointerCapture(ev.pointerId)){
          canvas.releasePointerCapture(ev.pointerId);
        }
      } catch (e) {}
    }
    canvas.addEventListener('pointerup', endPointer);
    canvas.addEventListener('pointercancel', endPointer);
    canvas.addEventListener('lostpointercapture', function(){
      Object.keys(S.mouseDown).forEach(function(b){
        if (!S.mouseDown[b]) return;
        delete S.mouseDown[b];
        if (S.controlling) send({ type: 'mouse', action: 'up', button: parseInt(b, 10), nx: 0, ny: 0 });
      });
    });
    canvas.addEventListener('wheel', function(ev){
      ev.preventDefault();
      if (!S.controlling) return;
      var k = ev.deltaMode === 1 ? 32 : (ev.deltaMode === 2 ? 400 : 1);
      S.wheelX += ev.deltaX * k;
      S.wheelY += ev.deltaY * k;
      scheduleWheel();
    }, { passive: false });
  }

  function bindKeyboard(){
    rootEl.addEventListener('keydown', function(ev){
      if (!S.controlling) return;
      if (ev.isComposing || ev.keyCode === 229) return;  // 输入法组合中，交给输入法
      var code = ev.code || '';
      var special = !!SPECIAL[code];
      var shortcut = ev.ctrlKey || ev.altKey || ev.metaKey;
      if (!special && !shortcut) return;  // 可打印字符走 input 事件
      ev.preventDefault();
      ev.stopPropagation();
      if (ev.repeat) return;
      if (!(code in S.pressed)) S.pressed[code] = ev.key || '';
      send({ type: 'key', action: 'down', code: code, key: ev.key || '' });
    }, true);
    rootEl.addEventListener('keyup', function(ev){
      if (!S.controlling) return;
      var code = ev.code || '';
      if (!(code in S.pressed)) return;
      ev.preventDefault();
      ev.stopPropagation();
      var key = S.pressed[code];
      delete S.pressed[code];
      send({ type: 'key', action: 'up', code: code, key: key });
    }, true);

    ime.addEventListener('input', function(ev){
      if (ev.isComposing || S.composing) return;
      var v = ime.value;
      if (v){
        ime.value = '';
        if (S.controlling && S.connected) send({ type: 'text', text: v });
      }
    });
    ime.addEventListener('compositionstart', function(){ S.composing = true; });
    ime.addEventListener('compositionend', function(){
      S.composing = false;
      var v = ime.value;
      if (v){
        ime.value = '';
        if (S.controlling && S.connected) send({ type: 'text', text: v });
      }
    });
  }

  // ------------------------------------------------------------- init / lifecycle
  function bindChrome(){
    rootEl.addEventListener('click', function(ev){
      var target = ev.target;
      var btn = target && target.closest ? target.closest('[data-act]') : null;
      if (!btn || !rootEl.contains(btn)) return;
      var act = btn.getAttribute('data-act');
      if (act === 'retry' || act === 'reconnect'){
        S.reconnectDelay = 1500;
        connect();
      } else if (act === 'fit'){
        setFit(!S.fit);
      } else if (act === 'fullscreen'){
        toggleFullscreen();
      } else if (act === 'control'){
        setControl(!S.controlling);
        return;
      }
      if (S.controlling) focusIme();
    });

    els.monitor.addEventListener('change', function(){
      S.monitor = parseInt(els.monitor.value, 10) || 0;
      S.monitorPref = true;
      savePrefs();
      sendConfig();
      if (S.controlling) focusIme();
    });
    els.quality.addEventListener('change', function(){
      S.scale = parseFloat(els.quality.value) || 0.5;
      savePrefs();
      sendConfig();
      if (S.controlling) focusIme();
    });
    els.fps.addEventListener('change', function(){
      S.fps = parseInt(els.fps.value, 10) || 15;
      savePrefs();
      sendConfig();
      if (S.controlling) focusIme();
    });

    document.addEventListener('fullscreenchange', onFullscreenChange);
    window.addEventListener('blur', function(){
      if (S.controlling) releaseAll();
    });
    document.addEventListener('visibilitychange', function(){
      if (!S.active) return;
      if (document.hidden){
        releaseAll();
        send({ type: 'pause', paused: true });
      } else {
        send({ type: 'pause', paused: false });
        if (S.controlling) focusIme();
      }
    });
  }

  function init(mount){
    if (S.inited || !mount) return;
    S.inited = true;
    buildDom(mount);
    loadPrefs();
    applyPrefsToControls();
    bindCanvas();
    bindKeyboard();
    bindChrome();
    setStatus('', '未连接');
    setFit(S.fit, true);
  }

  function onShow(){
    if (!S.inited) return;
    S.active = true;
    if (!S.ws) connect();
  }

  function onHide(){
    if (!S.inited) return;
    S.active = false;
    setControl(false);
    S.fatal = false;
    closeSocket();
    setStatus('', '未连接');
    els.meta.textContent = '';
    showOverlay('idle', '已离开远程控制', '切换回「远程控制」标签页时会自动重新连接');
  }

  window.RemoteControl = {
    init: init,
    onShow: onShow,
    onHide: onHide
  };
})();
