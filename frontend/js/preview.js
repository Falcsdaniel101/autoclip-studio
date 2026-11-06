(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  var U = TC.util;
  var h = U.h;

  var P = TC.preview = {};
  var KINDS = ['captions', 'headline', 'arrow'];
  var TAG_KEYS = { captions: 'preview.box_captions', headline: 'preview.box_headline', arrow: 'preview.box_arrow' };
  var ARIA_KEYS = { captions: 'preview.aria_captions', headline: 'preview.aria_headline', arrow: 'preview.aria_arrow' };
  var PLATFORM_NAMES = { tiktok: 'TikTok', instagram: 'Instagram', facebook: 'Facebook' };
  var SNAP = 0.012;

  var els = {};
  var boxes = {};
  var local = {};
  var keyTimers = {};
  var drag = null;
  // U5: arrow keys nudge a box only when it was focused from the keyboard (Tab), never after a mouse click
  var keyboardModality = false;
  var armed = {};
  var mounted = false;

  var changeVersion = 0;
  var renderTimer = null;
  var inflight = false;
  var queued = false;
  var server = { conflicts: null, version: -1, warnings: [], boxes: null };
  var hasImage = false;
  var bgFolder = '';
  var autoBgKey = null;
  var sampleText = U.storage.get('preview.sample', '');
  var zonesKey = null;
  var measureCtx = null;
  var hlOverride = '';
  var allFolders = [];
  var requestedWidth = 0;

  // ---------------------------------------------------------------- geometry

  var L = TC.logic;
  var canvasSize = L.canvasSize;
  P.canvasSize = canvasSize;

  function fontCss(px, family, weight) {
    var fam = String(family || 'Arial').replace(/["\\]/g, '');
    return weight + ' ' + Math.max(1, Math.round(px * 100) / 100) + 'px "' + fam + '", "Segoe UI", Arial, sans-serif';
  }

  // canvas text metrics of the face the backend draws with (same system fonts)
  function measurer(family, weight) {
    if (!measureCtx) measureCtx = document.createElement('canvas').getContext('2d');
    var ctx = measureCtx;
    function m(text, px) { ctx.font = fontCss(px, family, weight); return ctx.measureText(text); }
    return {
      width: function (text, px) { return m(text, px).width; },
      capTop: function (px) { var a = m('H', px).actualBoundingBoxAscent; return typeof a === 'number' ? a : 0.7 * px; },
      descent: function (px) { var d = m('gjpqy', px).actualBoundingBoxDescent; return typeof d === 'number' ? d : 0.21 * px; }
    };
  }

  function currentSample() {
    var t = (sampleText || '').trim();
    return t || TC.t('preview.sample_default');
  }

  function captionRect(s, pos, canvas) {
    var st = (TC.panel && TC.panel.styleById(s.captions.style)) || {};
    return L.captionRect(s.captions, st, pos, canvas);
  }

  function headlineText(s) {
    var hd = s.headline;
    return hlOverride || (hd.text && hd.text.trim() ? hd.text : TC.t('preview.headline_empty'));
  }

  function headlineRect(s, pos, canvas) {
    var hd = s.headline;
    var layout = L.headlineLayout({
      canvas: canvas, text: headlineText(s), size: hd.size, position: pos, bg_color: hd.bg_color
    }, measurer(hd.font || 'Segoe UI', 700));
    return L.headlineRect(layout, pos, canvas);
  }

  function arrowRect(pos, canvas) {
    var s = TC.settings.all();
    var label = s && s.arrow ? s.arrow.label : '';
    var style = s && s.arrow ? s.arrow.style : 'pill';
    var text = String(label || '').trim().toUpperCase();
    var ratio = text ? measurer(style === 'box' ? 'Impact' : 'Montserrat', 900).width(text, 100) / 100 : 0;
    return L.arrowRect(pos, canvas, label, ratio, style);
  }

  function imageWidth() {
    return L.previewImageWidth(els.stage ? els.stage.clientWidth : 0, window.devicePixelRatio);
  }
  function serverFresh(kind) {
    if (!server.boxes || server.version !== changeVersion || local[kind]) return null;
    var b = server.boxes[kind];
    return b && b.y1 > b.y0 && b.x1 > b.x0 ? b : null;
  }

  function rectFor(kind, s, pos, canvas) {
    if (kind === 'arrow') return serverFresh('arrow') || arrowRect(pos, canvas);
    if (kind === 'captions') return serverFresh('captions') || captionRect(s, pos, canvas);
    var r = headlineRect(s, pos, canvas);
    // the server measured the real ink; the box keeps the wrap width (what the side handles resize)
    var sb = serverFresh('headline');
    return sb ? { x0: r.x0, y0: sb.y0, x1: r.x1, y1: sb.y1 } : r;
  }  P.rectFor = rectFor;
  // client-side estimate only (no server boxes): what the boxes show while dragging, before a render arrives
  P.localRect = function (kind) {
    var s = TC.settings.all();
    var canvas = canvasSize(s.format);
    var pos = posOf(kind, s);
    if (kind === 'arrow') return arrowRect(pos, canvas);
    return kind === 'captions' ? captionRect(s, pos, canvas) : headlineRect(s, pos, canvas);
  };
  P.arrowRect = arrowRect;

  function posOf(kind, s) { return local[kind] || s[kind].position; }

  function roundPos(p) {
    return {
      x: U.round(U.clamp(p.x, 0, 1), 4),
      y: U.round(U.clamp(p.y, 0, 1), 4),
      w: U.round(U.clamp(p.w, 0.1, 1), 4),
      scale: U.round(U.clamp(p.scale, 0.3, 3), 3)
    };
  }

  // ---------------------------------------------------------------- safe zones

  function currentZones(s) {
    var info = TC.panel && TC.panel.systemInfo();
    var plat = s.captions.safe_zone;
    if (!info || !info.safe_zones || !plat || plat === 'off') return [];
    var byOrient = info.safe_zones[s.format.orientation] || {};
    return byOrient[plat] || [];
  }

  function zoneLabel(z, s) {
    var id = String(z.id || '').replace(/^title_safe.*/, 'title_safe');
    var key = 'zone.id.' + id;
    if (id && TC.i18n.has(key)) return TC.t(key, { platform: PLATFORM_NAMES[s.captions.safe_zone] || '' });
    return z.label || '';
  }

  function localizeLabel(label, zones, s) {
    for (var i = 0; i < zones.length; i++) if (zones[i].label === label) return zoneLabel(zones[i], s);
    return label;
  }

  function drawZones(s, zones) {
    var key = JSON.stringify(zones) + '|' + TC.i18n.lang + '|' + s.captions.safe_zone;
    if (key === zonesKey) return;
    zonesKey = key;
    els.zones.textContent = '';
    var labelled = {};
    zones.forEach(function (z) {
      var text = zoneLabel(z, s);
      var showLabel = !labelled[text];
      labelled[text] = true;
      els.zones.appendChild(h('div', {
        class: 'pv-zone',
        style: { left: (z.x * 100) + '%', top: (z.y * 100) + '%', width: (z.w * 100) + '%', height: (z.h * 100) + '%' }
      }, showLabel ? h('span', { class: 'pv-zone-label', text: text }) : null));
    });
  }

  function clientConflicts(r, zones) {
    var out = [];
    zones.forEach(function (z) {
      if (r.x0 < z.x + z.w && r.x1 > z.x && r.y0 < z.y + z.h && r.y1 > z.y && out.indexOf(z.label) < 0) out.push(z.label);
    });
    return out;
  }

  function unique(list) {
    var out = [];
    (list || []).forEach(function (x) { if (out.indexOf(x) < 0) out.push(x); });
    return out;
  }

  // ---------------------------------------------------------------- rendering of overlays

  function place(el, r) {
    el.style.left = (r.x0 * 100) + '%';
    el.style.top = (r.y0 * 100) + '%';
    el.style.width = ((r.x1 - r.x0) * 100) + '%';
    el.style.height = ((r.y1 - r.y0) * 100) + '%';
  }

  function renderMessages(msgs, s, zones) {
    els.msgs.textContent = '';
    msgs.forEach(function (m) {
      els.msgs.appendChild(h('div', { class: 'pv-msg pv-msg-warn' }, [U.icon('warn', 14), h('span', {
        text: TC.t('preview.conflict', {
          element: TC.t(TAG_KEYS[m.kind]),
          zones: m.labels.map(function (l) { return localizeLabel(l, zones, s); }).join(', ')
        })
      })]));
    });
    var emptyHeadline = s.headline.enabled && !hlOverride && !(s.headline.text || '').trim();
    if (s.headline.enabled && hlOverride) {
      els.msgs.appendChild(h('div', { class: 'pv-msg pv-msg-info' }, [U.icon('info', 14), h('span', { 'data-i18n': 'preview.headline_override' })]));
    } else if (emptyHeadline) {
      els.msgs.appendChild(h('div', { class: 'pv-msg pv-msg-info' }, [U.icon('info', 14), h('span', { 'data-i18n': 'preview.headline_empty_hint' })]));
    }
    if (server.version === changeVersion) {
      (server.warnings || []).forEach(function (w) {
        if (emptyHeadline && /t[ií]tulo.*sem texto/i.test(String(w))) return;
        els.msgs.appendChild(h('div', { class: 'pv-msg pv-msg-info' }, [U.icon('info', 14), h('span', { text: String(w) })]));
      });
    }
    // the pinned preview keeps a fixed-height message slot (see app.css): its height never depends on the messages,
    // so toggling a control can't make the sticky preview grow over the control that was just clicked
    els.msgs.classList.toggle('is-empty', !els.msgs.children.length);
  }

  P.sync = function () {
    if (!mounted) return;
    var s = TC.settings.all();
    if (!s) return;
    var canvas = canvasSize(s.format);
    var vertical = s.format.orientation !== 'horizontal';
    els.stage.style.aspectRatio = canvas[0] + ' / ' + canvas[1];
    els.stage.style.setProperty('--ar', String(canvas[0] / canvas[1]));
    els.frame.classList.toggle('is-vertical', vertical);
    els.frame.classList.toggle('is-horizontal', !vertical);
    els.sec.classList.toggle('pv-vertical', vertical);
    var zones = currentZones(s);
    drawZones(s, zones);
    var useServer = !!server.conflicts && server.version === changeVersion && !drag && U.isEmpty(local);
    var msgs = [];
    KINDS.forEach(function (kind) {
      var b = boxes[kind];
      var sec = s[kind];
      var enabled = !!(sec && sec.enabled);
      b.el.hidden = !enabled;
      if (!enabled) return;
      var r = rectFor(kind, s, posOf(kind, s), canvas);
      b.rect = r;
      place(b.el, r);
      b.el.classList.toggle('is-empty', kind === 'headline' && !hlOverride && !(sec.text || '').trim());
      var labels = unique(useServer ? server.conflicts[kind] : clientConflicts(r, zones));
      b.el.classList.toggle('has-conflict', labels.length > 0);
      if (labels.length) msgs.push({ kind: kind, labels: labels });
    });
    renderMessages(msgs, s, zones);
  };

  // ---------------------------------------------------------------- backend render (debounced, stale-safe)

  function setSpinner(on) { els.spinner.hidden = !on; els.stage.setAttribute('aria-busy', on ? 'true' : 'false'); }

  function showError(err) {
    if (!err) { els.error.hidden = true; return; }
    els.errorMsg.textContent = err.message || TC.t('preview.error');
    els.error.hidden = false;
    if (!hasImage) els.placeholderText.setAttribute('data-i18n', 'preview.unavailable');
    TC.i18n.applyEl(els.placeholderText);
    if (TC.app && TC.app.clientLog && err.detail) TC.app.clientLog('render_preview: ' + err.detail, 'debug');
  }

  P.requestRender = function (delay) {
    if (!mounted) return;
    changeVersion++;
    clearTimeout(renderTimer);
    els.stage.classList.add('is-stale');
    renderTimer = setTimeout(doRender, delay === undefined ? 300 : delay);
  };

  P.settingsChanged = function () {
    P.sync();
    P.requestRender();
  };

  function showPulse(live) {
    if (!els.pulse) return;
    if (!live || !live.image) {
      els.pulse.hidden = true;
      els.pulse.removeAttribute('src');
      return;
    }
    els.pulse.src = live.image;
    var st = els.pulse.style;
    st.left = (live.x * 100) + '%';
    st.top = (live.y * 100) + '%';
    st.width = (live.w * 100) + '%';
    st.height = (live.h * 100) + '%';
    st.setProperty('--pv-pulse-min', String(live.pulse_min || 1));
    st.setProperty('--pv-pulse-dur', (1 / Math.max(0.1, live.pulse_hz || 1.5)).toFixed(3) + 's');
    els.pulse.hidden = false;
  }

  function doRender() {
    renderTimer = null;
    var s = TC.settings.all();
    if (!s) return;
    if (inflight) { queued = true; return; }
    var version = changeVersion;
    inflight = true;
    setSpinner(true);
    var opts = {
      settings: { format: s.format, captions: s.captions, headline: s.headline, arrow: s.arrow },
      sample_text: currentSample(),
      max_width: imageWidth(),
      live_arrow: true
    };
    requestedWidth = opts.max_width;
    var folder = bgFolder || autoBgKey;
    if (folder) opts.folder = folder;
    TC.api.call('render_preview', opts).then(function (res) {
      if (version !== changeVersion) return;
      res = res || {};
      if (res.image) {
        els.img.src = res.image;
        hasImage = true;
        els.placeholder.hidden = true;
      }
      showPulse(res.arrow_live);
      server = { conflicts: res.conflicts || {}, version: version, warnings: res.warnings || [], boxes: res.boxes || null };
      showError(null);
      els.stage.classList.remove('is-stale');
      P.sync();
    }, function (err) {
      if (version !== changeVersion) return;
      server = { conflicts: null, version: -1, warnings: [], boxes: null };
      showError(err);
      els.stage.classList.remove('is-stale');
      P.sync();
    }).then(function () {
      inflight = false;
      if (queued) { queued = false; doRender(); return; }
      if (!renderTimer) {
        setSpinner(false);
        if (version !== changeVersion) doRender();
      }
    });
  }

  // ---------------------------------------------------------------- interaction

  function commit(kind, p) {
    TC.settings.set(kind + '.position', roundPos(p));
    P.sync();
  }

  function readoutText(kind, p, handle) {
    var pc = function (v) { return Math.round(v * 100) + '%'; };
    if (handle === 'l' || handle === 'r') return TC.t('preview.readout_width', { v: pc(kind === 'arrow' ? p.w * p.scale : p.w) });
    if (handle === 'c') return TC.t('preview.readout_scale', { v: U.fmtNumber(p.scale, 2) });
    if (handle === 'move') return TC.t('preview.readout_pos', { x: pc(p.x), y: pc(p.y) });
    return TC.t('preview.readout_all', { x: pc(p.x), y: pc(p.y), w: pc(p.w), s: U.fmtNumber(p.scale, 2) });
  }

  function showReadout(kind, p, handle) {
    els.readout.textContent = readoutText(kind, p, handle);
    els.readout.hidden = false;
  }

  function hideReadout() { els.readout.hidden = true; }

  function primaryDown(e) {
    if (!e.isTrusted || e.isPrimary === false || e.button !== 0) return false;
    return e.pointerType !== 'mouse' || (e.buttons & 1) === 1;
  }

  function onDown(e) {
    if (drag || !primaryDown(e)) return;
    var el = e.currentTarget;
    var kind = el.dataset.kind;
    var s = TC.settings.all();
    if (!s) return;
    flushKey(kind);
    var handle = (e.target && e.target.getAttribute && e.target.getAttribute('data-handle')) || 'move';
    drag = {
      kind: kind, handle: handle, start: U.clone(posOf(kind, s)), sx: e.clientX, sy: e.clientY,
      rect: els.stage.getBoundingClientRect(), id: e.pointerId, moved: false, el: el, canvas: canvasSize(s.format)
    };
    try { el.setPointerCapture(e.pointerId); } catch (err) { /* capture unsupported: the window guards end the drag */ }
    el.classList.add('is-dragging');
    els.stage.classList.add('is-interacting');
    e.preventDefault();
  }

  function onMove(e) {
    if (!drag || e.pointerId !== drag.id) return;
    if (e.pointerType === 'mouse' && (e.buttons & 1) === 0) { endDrag(true); return; }
    var st = drag.start;
    var r = drag.rect;
    var dx = e.clientX - drag.sx;
    var dy = e.clientY - drag.sy;
    if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 3) return;
    drag.moved = true;
    var p = U.clone(st);
    var snapX = false;
    var snapY = false;
    if (drag.handle === 'move') {
      p.x = U.clamp(st.x + dx / r.width, 0, 1);
      p.y = U.clamp(st.y + dy / r.height, 0, 1);
      if (!e.altKey) {
        if (Math.abs(p.x - 0.5) < SNAP) { p.x = 0.5; snapX = true; }
        if (Math.abs(p.y - 0.5) < SNAP) { p.y = 0.5; snapY = true; }
      }
    } else if (drag.handle === 'l' || drag.handle === 'r') {
      var grow = (drag.handle === 'r' ? 1 : -1) * 2 * dx / r.width;
      if (drag.kind === 'arrow') {
        // arrow w is a fraction of the canvas short side; the side handles grow the visible ink by `grow`
        var r0 = arrowRect(st, drag.canvas);
        var inkPerW = Math.max(1e-6, (r0.x1 - r0.x0) / Math.max(1e-6, st.w));
        p.w = U.clamp(st.w + grow / inkPerW, 0.1, 1);
      } else {
        p.w = U.clamp(st.w + grow, 0.1, 1);
      }
    } else {
      var cx = r.left + st.x * r.width;
      var cy = r.top + st.y * r.height;
      var d0 = Math.max(12, Math.hypot(drag.sx - cx, drag.sy - cy));
      var d1 = Math.hypot(e.clientX - cx, e.clientY - cy);
      p.scale = U.clamp(st.scale * d1 / d0, 0.3, 3);
    }
    p = roundPos(p);
    local[drag.kind] = p;
    els.guideV.hidden = !snapX;
    els.guideH.hidden = !snapY;
    showReadout(drag.kind, p, drag.handle);
    P.sync();
  }

  function endDrag(apply) {
    var d = drag;
    if (!d) return;
    drag = null;
    try { d.el.releasePointerCapture(d.id); } catch (err) { /* already released */ }
    d.el.classList.remove('is-dragging');
    els.stage.classList.remove('is-interacting');
    els.guideV.hidden = true;
    els.guideH.hidden = true;
    hideReadout();
    var p = local[d.kind];
    delete local[d.kind];
    // a pointer gesture (drag or plain click) leaves no keyboard focus behind: arrow keys keep scrolling the panel
    if (document.activeElement === d.el) d.el.blur();
    if (apply && d.moved && p) commit(d.kind, p);
    else P.sync();
  }

  function onUp(e) {
    if (!drag || e.pointerId !== drag.id) return;
    endDrag(true);
  }

  function cancelInteraction() {
    if (drag) endDrag(false);
    Object.keys(keyTimers).forEach(function (k) { if (keyTimers[k]) flushKey(k); });
  }

  function flushKey(kind) {
    clearTimeout(keyTimers[kind]);
    keyTimers[kind] = null;
    var p = local[kind];
    if (!p || (drag && drag.kind === kind)) return;
    delete local[kind];
    hideReadout();
    commit(kind, p);
  }

  function onKey(e) {
    var kind = e.currentTarget.dataset.kind;
    if (e.key === 'Escape') {
      if (!drag && document.activeElement !== e.currentTarget) return;
      e.preventDefault();
      e.stopPropagation();
      if (drag) endDrag(false);
      else e.currentTarget.blur();
      return;
    }
    if (drag || !armed[kind]) return;
    if (e.target !== e.currentTarget || e.ctrlKey || e.metaKey) return;
    var s = TC.settings.all();
    if (!s) return;
    var p = U.clone(posOf(kind, s));
    var step = e.shiftKey ? 0.02 : 0.004;
    switch (e.key) {
      case 'ArrowLeft': p.x -= step; break;
      case 'ArrowRight': p.x += step; break;
      case 'ArrowUp': p.y -= step; break;
      case 'ArrowDown': p.y += step; break;
      case '+': case '=': p.scale += 0.05; break;
      case '-': case '_': p.scale -= 0.05; break;
      case ']': case '}': p.w += e.shiftKey ? 0.05 : 0.02; break;
      case '[': case '{': p.w -= e.shiftKey ? 0.05 : 0.02; break;
      case 'c': case 'C': p.x = 0.5; break;
      default: return;
    }
    e.preventDefault();
    p = roundPos(p);
    local[kind] = p;
    showReadout(kind, p, 'key');
    P.sync();
    clearTimeout(keyTimers[kind]);
    keyTimers[kind] = setTimeout(function () { flushKey(kind); }, 400);
  }

  function makeBox(kind) {
    var el = h('div', {
      class: 'pv-box pv-box-' + kind, tabindex: '0', role: 'group', 'data-kind': kind,
      'data-i18n-aria': ARIA_KEYS[kind], hidden: true
    }, [
      h('span', { class: 'pv-tag', 'data-i18n': TAG_KEYS[kind] }),
      h('span', { class: 'pv-handle pv-h-l', 'data-handle': 'l', 'data-i18n-title': 'preview.handle_width' }),
      h('span', { class: 'pv-handle pv-h-r', 'data-handle': 'r', 'data-i18n-title': 'preview.handle_width' }),
      h('span', { class: 'pv-handle pv-h-c', 'data-handle': 'c', 'data-i18n-title': 'preview.handle_scale' })
    ]);
    el.addEventListener('pointerdown', onDown);
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', function (e) { if (drag && e.pointerId === drag.id) endDrag(false); });
    // capture is released right after pointerup; losing it while a drag is still open is abnormal → revert
    el.addEventListener('lostpointercapture', function (e) { if (drag && e.pointerId === drag.id) endDrag(false); });
    el.addEventListener('keydown', onKey);
    el.addEventListener('focus', function () { armed[kind] = keyboardModality; });
    el.addEventListener('blur', function () { armed[kind] = false; flushKey(kind); });
    return { el: el, rect: null };
  }

  // ---------------------------------------------------------------- mount

  function updateScrollPadding() {
    var scroller = els.sec.closest('.panel-scroll');
    if (!scroller) return;
    var pinned = els.sec.classList.contains('is-pinned');
    scroller.style.scrollPaddingTop = pinned ? Math.round(els.sec.offsetHeight + 8) + 'px' : '';
  }

  function setPinned(on) {
    els.sec.classList.toggle('is-pinned', on);
    els.pin.setAttribute('aria-pressed', on ? 'true' : 'false');
    els.pin.classList.toggle('is-active', on);
    U.storage.set('preview.pinned', on);
    updateScrollPadding();
  }

  P.mount = function (sec) {
    els.sec = sec;
    els.bg = h('select', { class: 'select select-sm pv-bg', 'data-i18n-aria': 'preview.background', 'data-i18n-title': 'preview.background' });
    els.bg.appendChild(h('option', { value: '', 'data-i18n': 'preview.bg_auto' }));
    els.bg.addEventListener('change', function () { bgFolder = els.bg.value; updateOverride(); P.sync(); P.requestRender(0); });
    els.refresh = h('button', { type: 'button', class: 'icon-btn', 'data-i18n-aria': 'preview.refresh', 'data-i18n-title': 'preview.refresh' }, U.icon('refresh', 16));
    els.refresh.addEventListener('click', function () { P.requestRender(0); });
    els.pin = h('button', { type: 'button', class: 'icon-btn', 'aria-pressed': 'false', 'data-i18n-aria': 'preview.pin', 'data-i18n-title': 'preview.pin' }, U.icon('pin', 16));
    els.pin.addEventListener('click', function () { setPinned(!els.sec.classList.contains('is-pinned')); });
    var head = h('div', { class: 'psec-head pv-head' }, [
      h('h3', { class: 'psec-title pv-title', 'data-i18n': 'sec.preview' }),
      h('div', { class: 'pv-tools' }, [els.bg, els.refresh, els.pin])
    ]);

    els.img = h('img', { class: 'pv-img', alt: '', draggable: 'false', 'data-i18n-aria': 'preview.alt' });
    // the balloon, apart from the still: it pulses here exactly like in the final video
    els.pulse = h('img', { class: 'pv-pulse', alt: '', draggable: 'false', hidden: true, 'aria-hidden': 'true' });
    els.placeholderText = h('span', { 'data-i18n': 'preview.loading' });
    els.placeholder = h('div', { class: 'pv-placeholder' }, els.placeholderText);
    els.zones = h('div', { class: 'pv-zones', 'aria-hidden': 'true' });
    els.guideV = h('div', { class: 'pv-guide pv-guide-v', hidden: true });
    els.guideH = h('div', { class: 'pv-guide pv-guide-h', hidden: true });
    els.readout = h('div', { class: 'pv-readout', hidden: true, 'aria-live': 'polite' });
    els.spinner = h('div', { class: 'pv-spinner', hidden: true }, [h('span', { class: 'spinner' }), h('span', { 'data-i18n': 'preview.rendering' })]);
    els.errorMsg = h('span', { class: 'pv-error-msg' });
    var retry = h('button', { type: 'button', class: 'btn btn-secondary btn-xs', 'data-i18n': 'common.retry' });
    retry.addEventListener('click', function () { P.requestRender(0); });
    els.error = h('div', { class: 'pv-error', hidden: true, role: 'alert' }, [U.icon('warn', 16), els.errorMsg, retry]);
    els.stage = h('div', { class: 'pv-stage' }, [els.img, els.pulse, els.placeholder, els.zones, els.guideV, els.guideH]);
    KINDS.forEach(function (k) { boxes[k] = makeBox(k); els.stage.appendChild(boxes[k].el); });
    els.stage.appendChild(els.readout);
    els.stage.appendChild(els.spinner);
    els.stage.appendChild(els.error);
    els.frame = h('div', { class: 'pv-frame is-vertical' }, els.stage);

    els.msgs = h('div', { class: 'pv-msgs is-empty', 'aria-live': 'polite' });
    els.sample = h('input', { type: 'text', class: 'input input-sm', maxlength: '80', spellcheck: 'false', 'data-i18n-placeholder': 'preview.sample_placeholder', 'data-i18n-aria': 'preview.sample' });
    els.sample.value = sampleText;
    els.sample.addEventListener('input', function () {
      sampleText = els.sample.value;
      U.storage.set('preview.sample', sampleText);
      P.sync();
      P.requestRender();
    });
    var body = h('div', { class: 'pv-body' }, [
      els.frame,
      h('p', { class: 'hint pv-hint', 'data-i18n': 'preview.hint' }),
      els.msgs,
      h('label', { class: 'field pv-sample' }, [h('span', { class: 'field-label', 'data-i18n': 'preview.sample' }), els.sample])
    ]);
    sec.appendChild(head);
    sec.appendChild(body);
    setPinned(!!U.storage.get('preview.pinned', window.innerHeight >= 860));
    if (window.ResizeObserver) {
      new ResizeObserver(updateScrollPadding).observe(sec);
      // the stage grew (unpinned, wider panel): fetch a sharper image instead of upscaling the small one
      new ResizeObserver(function () { if (hasImage && imageWidth() > requestedWidth * 1.15) P.requestRender(150); }).observe(els.stage);
    }
    // a drag only lives while its primary button is down: whatever ends the gesture outside the box ends the drag
    window.addEventListener('pointerup', function (e) { if (drag && e.pointerId === drag.id) endDrag(true); }, true);
    window.addEventListener('pointercancel', function (e) { if (drag && e.pointerId === drag.id) endDrag(false); }, true);
    window.addEventListener('blur', cancelInteraction);
    document.addEventListener('keydown', function () { keyboardModality = true; }, true);
    document.addEventListener('pointerdown', function (e) {
      keyboardModality = false;
      var a = document.activeElement;
      if (a && a.classList && a.classList.contains('pv-box') && !a.contains(e.target)) a.blur();
    }, true);
    document.addEventListener('visibilitychange', function () { if (document.hidden) cancelInteraction(); });
    mounted = true;

    TC.i18n.onChange(function () {
      zonesKey = null;
      P.sync();
      if (!(sampleText || '').trim()) P.requestRender();
    });
  };

  P.setFolders = function (folders) {
    if (!mounted) return;
    var valid = (folders || []).filter(function (f) { return !f.error && (f.takes === undefined || f.takes > 0); });
    var prev = bgFolder;
    els.bg.textContent = '';
    els.bg.appendChild(h('option', { value: '', 'data-i18n': 'preview.bg_auto' }));
    valid.forEach(function (f) {
      els.bg.appendChild(h('option', { value: f.path, text: f.name || f.path }));
    });
    var stillThere = valid.some(function (f) { return f.path === prev; });
    bgFolder = stillThere ? prev : '';
    els.bg.value = bgFolder;
    allFolders = folders || [];
    // "Auto" = the first folder that has videos (R10): the backend gets that folder explicitly
    var autoKey = valid.length ? valid[0].path : '';
    var autoChanged = !bgFolder && autoKey !== autoBgKey;
    autoBgKey = autoKey;
    var prevOverride = hlOverride;
    updateOverride();
    var changed = (prev !== bgFolder) || autoChanged || prevOverride !== hlOverride;
    if (changed && TC.settings.isLoaded()) { P.sync(); P.requestRender(0); }
  };

  function updateOverride() {
    var target = bgFolder || autoBgKey || '';
    var item = null;
    allFolders.forEach(function (f) { if (f.path === target) item = f; });
    var ht = item && typeof item.headline_text === 'string' ? item.headline_text : '';
    hlOverride = ht.trim() ? ht : '';
  }

  P.isInteracting = function () { return !!drag || !U.isEmpty(local); };
})();
