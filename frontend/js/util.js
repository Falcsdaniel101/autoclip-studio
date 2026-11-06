(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  var U = TC.util = {};

  U.$ = function (sel, root) { return (root || document).querySelector(sel); };
  U.$$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  var BOOL_PROPS = { checked: 1, disabled: 1, selected: 1, hidden: 1, readOnly: 1, multiple: 1 };

  function appendChildren(el, children) {
    if (children === null || children === undefined || children === false) return;
    if (Array.isArray(children)) { children.forEach(function (c) { appendChildren(el, c); }); return; }
    el.appendChild(children instanceof Node ? children : document.createTextNode(String(children)));
  }

  U.h = function (tag, attrs, children) {
    var el = document.createElement(tag);
    var value;
    var hasI18n = false;
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === 'class') el.className = v;
        else if (k === 'text') el.textContent = v;
        else if (k === 'html') el.innerHTML = v;
        else if (k === 'on') Object.keys(v).forEach(function (ev) { el.addEventListener(ev, v[ev]); });
        else if (k === 'style' && typeof v === 'object') Object.keys(v).forEach(function (s) { el.style[s] = v[s]; });
        else if (k === 'dataset') Object.keys(v).forEach(function (d) { el.dataset[d] = v[d]; });
        else if (k === 'value') value = v;
        else if (BOOL_PROPS[k]) el[k] = !!v;
        else {
          if (k.indexOf('data-i18n') === 0) hasI18n = true;
          el.setAttribute(k, v === true ? '' : String(v));
        }
      });
    }
    appendChildren(el, children);
    if (value !== undefined) el.value = value;
    if (hasI18n && TC.i18n) TC.i18n.applyEl(el);
    return el;
  };

  U.svg = function (path, size) {
    var ns = 'http://www.w3.org/2000/svg';
    var s = document.createElementNS(ns, 'svg');
    s.setAttribute('viewBox', '0 0 24 24');
    s.setAttribute('width', size || 16);
    s.setAttribute('height', size || 16);
    s.setAttribute('aria-hidden', 'true');
    s.setAttribute('class', 'ico');
    var p = document.createElementNS(ns, 'path');
    p.setAttribute('d', path);
    s.appendChild(p);
    return s;
  };

  U.ICONS = {
    folder: 'M3 6.5A1.5 1.5 0 0 1 4.5 5h4.38l2 2H19.5A1.5 1.5 0 0 1 21 8.5v9a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 17.5z',
    plus: 'M12 5v14M5 12h14',
    minus: 'M5 12h14',
    trash: 'M4 7h16M9 7V4.5h6V7M6.5 7l1 12.5h9l1-12.5',
    play: 'M8 5.5v13l10.5-6.5z',
    stop: 'M7 7h10v10H7z',
    x: 'M6 6l12 12M18 6L6 18',
    check: 'M5 12.5l4.5 4.5L19 7.5',
    retry: 'M4.5 12a7.5 7.5 0 1 0 2.2-5.3M4.5 4.5v4h4',
    open: 'M14 4h6v6M20 4l-9 9M18 14v5H5V6h5',
    refresh: 'M19.5 12a7.5 7.5 0 1 1-2.2-5.3M19.5 4.5v4h-4',
    pin: 'M9 4h6l-1 5 3 3H7l3-3zM12 12v8',
    chevron: 'M6 9l6 6 6-6',
    left: 'M15 6l-6 6 6 6',
    right: 'M9 6l6 6-6 6',
    copy: 'M8 8h11v11H8zM5 16V5h11',
    gear: 'M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2.1 2.1M16.6 16.6l2.1 2.1M5.3 18.7l2.1-2.1M16.6 7.4l2.1-2.1',
    help: 'M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14M12 17.5v.5',
    eye: 'M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12zM12 9.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z',
    download: 'M12 4v11M7 10.5l5 5 5-5M5 19.5h14',
    smile: 'M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17zM8.5 14s1.2 2 3.5 2 3.5-2 3.5-2M9 9.5h.01M15 9.5h.01',
    file: 'M6 3.5h8l4 4v13H6zM14 3.5v4h4',
    warn: 'M12 4l9 16H3zM12 10v4.5M12 17.5v.5',
    info: 'M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17zM12 11v5.5M12 7.5v.5',
    shield: 'M12 3.5l7 2.8v5.4c0 4.3-2.9 7.6-7 8.8-4.1-1.2-7-4.5-7-8.8V6.3zM9 12l2.2 2.2L15.5 10'
  };

  U.icon = function (name, size) { return U.svg(U.ICONS[name] || U.ICONS.info, size); };

  U.debounce = function (fn, ms) {
    var timer = null;
    var lastArgs = null;
    var self = null;
    function run() {
      timer = null;
      var a = lastArgs;
      lastArgs = null;
      return fn.apply(self, a || []);
    }
    function d() {
      lastArgs = arguments;
      self = this;
      clearTimeout(timer);
      timer = setTimeout(run, ms);
    }
    d.cancel = function () { clearTimeout(timer); timer = null; lastArgs = null; };
    d.flush = function () { if (timer) { clearTimeout(timer); return run(); } };
    d.pending = function () { return timer !== null; };
    return d;
  };

  var NON_TEXT_INPUTS = { checkbox: 1, radio: 1, button: 1, submit: 1, reset: 1, range: 1, color: 1, file: 1, image: 1 };
  U.isTypingTarget = function (el) {
    if (!el || !el.tagName) return false;
    var tag = el.tagName.toLowerCase();
    if (tag === 'textarea' || tag === 'select' || el.isContentEditable) return true;
    return tag === 'input' && !NON_TEXT_INPUTS[String(el.type || 'text').toLowerCase()];
  };

  U.clamp = function (v, lo, hi) { return Math.max(lo, Math.min(hi, v)); };
  U.round = function (v, n) { var f = Math.pow(10, n === undefined ? 4 : n); return Math.round(v * f) / f; };
  U.clone = function (o) { return o === undefined ? undefined : JSON.parse(JSON.stringify(o)); };
  U.isEmpty = function (o) { return !o || Object.keys(o).length === 0; };

  U.deepGet = function (obj, path) {
    var parts = path.split('.');
    var cur = obj;
    for (var i = 0; i < parts.length; i++) {
      if (cur === null || cur === undefined) return undefined;
      cur = cur[parts[i]];
    }
    return cur;
  };

  U.deepSet = function (obj, path, value) {
    var parts = path.split('.');
    var cur = obj;
    for (var i = 0; i < parts.length - 1; i++) {
      if (cur[parts[i]] === null || typeof cur[parts[i]] !== 'object' || Array.isArray(cur[parts[i]])) cur[parts[i]] = {};
      cur = cur[parts[i]];
    }
    cur[parts[parts.length - 1]] = value;
    return obj;
  };

  U.pathPatch = function (path, value) { return U.deepSet({}, path, U.clone(value)); };

  U.mergeInto = function (target, patch) {
    Object.keys(patch || {}).forEach(function (k) {
      var v = patch[k];
      if (v && typeof v === 'object' && !Array.isArray(v) && target[k] && typeof target[k] === 'object' && !Array.isArray(target[k])) {
        U.mergeInto(target[k], v);
      } else {
        target[k] = U.clone(v);
      }
    });
    return target;
  };

  U.fmtNumber = function (n, digits) {
    try {
      return Number(n).toLocaleString(TC.i18n ? TC.i18n.locale() : 'pt-BR',
        { minimumFractionDigits: digits || 0, maximumFractionDigits: digits || 0 });
    } catch (e) { return String(n); }
  };

  U.fmtBytes = function (n) {
    n = Number(n) || 0;
    var units = ['B', 'KB', 'MB', 'GB', 'TB'];
    var i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return U.fmtNumber(n, i === 0 ? 0 : 1) + ' ' + units[i];
  };

  U.fmtClock = function (tsSeconds) {
    var d = tsSeconds ? new Date(tsSeconds * 1000) : new Date();
    function p(x) { return x < 10 ? '0' + x : '' + x; }
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  };

  U.shortVersion = function (v) {
    var m = /version\s+(\S+)/i.exec(String(v || ''));
    var tok = m ? m[1] : String(v || '').split(/\s+/)[0];
    return /^\d/.test(tok) ? tok.split('-')[0] : tok;
  };

  U.middleEllipsis = function (text, max) {
    text = String(text || '');
    max = Math.max(8, max || 48);
    if (text.length <= max) return text;
    var keepEnd = Math.ceil((max - 1) * 0.6);
    var keepStart = max - 1 - keepEnd;
    return text.slice(0, keepStart) + '…' + text.slice(text.length - keepEnd);
  };

  U.fmtSeconds = function (s) {
    s = Math.max(0, Math.round(Number(s) || 0));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m ? m + 'min ' + (r < 10 ? '0' : '') + r + 's' : r + 's';
  };

  // Same rules as models.parse_time_ranges (TC.logic.parseTimeRanges): "5-10, 25-30" → sorted, merged [[s, e], ...].
  function fmtSec(v) { return String(TC.logic.round3(v)); }

  U.timeRanges = {
    max: TC.logic.MAX_RANGES,
    parse: function (value) {
      var res = TC.logic.parseTimeRanges(value);
      if (!res.error) return { ranges: res.ranges, error: null };
      var e = res.error;
      var msg;
      if (e.code === 'invalid_part') msg = TC.t('range.invalid_part', { part: e.vars.part });
      else if (e.code === 'order') msg = TC.t('range.order', { range: fmtSec(e.vars.s) + '-' + fmtSec(e.vars.e) });
      else if (e.code === 'too_many') msg = TC.t('range.too_many', { max: e.vars.max });
      else msg = TC.t('range.bounds');
      return { ranges: [], error: msg };
    },
    format: function (ranges) {
      return (Array.isArray(ranges) ? ranges : []).filter(function (r) { return Array.isArray(r) && r.length === 2; })
        .map(function (r) { return fmtSec(r[0]) + '-' + fmtSec(r[1]); }).join(', ');
    }
  };

  U.storage = {
    get: function (key, def) {
      try {
        var v = window.localStorage.getItem('takecut.' + key);
        return v === null ? def : JSON.parse(v);
      } catch (e) { return def; }
    },
    set: function (key, value) {
      try { window.localStorage.setItem('takecut.' + key, JSON.stringify(value)); } catch (e) { /* storage unavailable */ }
    }
  };

  U.copyText = function (text) {
    function legacy() {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      return ok;
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { return true; }, function () { return legacy(); });
    }
    return Promise.resolve(legacy());
  };

  var audioCtx = null;
  U.beep = function () {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      audioCtx = audioCtx || new Ctx();
      if (audioCtx.state === 'suspended') audioCtx.resume();
      var t0 = audioCtx.currentTime;
      [[880, 0], [1318.5, 0.14]].forEach(function (n) {
        var osc = audioCtx.createOscillator();
        var gain = audioCtx.createGain();
        osc.type = 'sine';
        osc.frequency.value = n[0];
        gain.gain.setValueAtTime(0.0001, t0 + n[1]);
        gain.gain.exponentialRampToValueAtTime(0.18, t0 + n[1] + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, t0 + n[1] + 0.32);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(t0 + n[1]);
        osc.stop(t0 + n[1] + 0.35);
      });
    } catch (e) { /* audio unavailable */ }
  };

  // ---------------------------------------------------------------- toasts

  var ui = TC.ui = {};

  ui.toast = function (message, type, opts) {
    opts = opts || {};
    type = type || 'info';
    var root = document.getElementById('toasts');
    if (!root) return null;
    var iconName = { success: 'check', error: 'warn', warn: 'warn', info: 'info' }[type] || 'info';
    var close = U.h('button', { type: 'button', class: 'toast-close', 'data-i18n-aria': 'common.close' }, U.icon('x', 14));
    var body = U.h('div', { class: 'toast-body' }, [
      opts.title ? U.h('div', { class: 'toast-title', text: opts.title }) : null,
      U.h('div', { class: 'toast-msg', text: message })
    ]);
    var actions = null;
    if (opts.action) {
      actions = U.h('button', { type: 'button', class: 'toast-action', text: opts.action.label, on: { click: function () { opts.action.fn(); dismiss(); } } });
    }
    var el = U.h('div', { class: 'toast toast-' + type, role: type === 'error' ? 'alert' : 'status' },
      [U.h('span', { class: 'toast-icon' }, U.icon(iconName, 16)), body, actions, close]);
    var timer = null;
    function dismiss() {
      clearTimeout(timer);
      el.classList.add('is-leaving');
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 180);
    }
    close.addEventListener('click', dismiss);
    el.addEventListener('mouseenter', function () { clearTimeout(timer); });
    el.addEventListener('mouseleave', function () { timer = setTimeout(dismiss, 2500); });
    root.appendChild(el);
    while (root.children.length > 5) root.removeChild(root.firstChild);
    var timeout = opts.timeout !== undefined ? opts.timeout : (type === 'error' ? 9000 : 4500);
    if (timeout > 0) timer = setTimeout(dismiss, timeout);
    return { dismiss: dismiss, el: el };
  };

  ui.error = function (err, context) {
    err = err || {};
    var title = err.kind && TC.i18n && TC.i18n.has('kind.' + err.kind) ? TC.t('kind.' + err.kind) : null;
    ui.toast(err.message || TC.t('error.unknown'), err.kind === 'cancelled' ? 'warn' : 'error', { title: context || title });
    if (TC.app && TC.app.clientLog) {
      TC.app.clientLog((context ? context + ': ' : '') + (err.message || ''), 'error');
      if (err.detail) TC.app.clientLog(String(err.detail), 'debug');
    }
  };

  // ---------------------------------------------------------------- modals

  var stack = [];
  var FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

  function visibleFocusable(root) {
    return U.$$(FOCUSABLE, root).filter(function (el) { return el.offsetParent !== null || el === document.activeElement; });
  }

  ui.openModal = function (modal, opts) {
    opts = opts || {};
    if (stack.some(function (m) { return m.el === modal; })) return;
    var entry = { el: modal, restore: document.activeElement, onClose: opts.onClose || null };
    stack.push(entry);
    modal.hidden = false;
    modal.classList.add('is-open');
    document.body.classList.add('has-modal');
    var target = opts.focus ? U.$(opts.focus, modal) : null;
    target = target || visibleFocusable(U.$('.modal-body', modal) || modal)[0] || U.$('.modal-dialog', modal);
    setTimeout(function () { if (target && target.focus) target.focus(); }, 30);
  };

  ui.closeModal = function (modal) {
    var idx = -1;
    for (var i = stack.length - 1; i >= 0; i--) if (stack[i].el === modal) { idx = i; break; }
    if (idx < 0) return;
    var entry = stack.splice(idx, 1)[0];
    modal.classList.remove('is-open');
    modal.hidden = true;
    if (!stack.length) document.body.classList.remove('has-modal');
    if (entry.onClose) entry.onClose();
    if (entry.restore && entry.restore.focus && document.contains(entry.restore)) entry.restore.focus();
  };

  ui.topModal = function () { return stack.length ? stack[stack.length - 1].el : null; };

  document.addEventListener('keydown', function (e) {
    var top = ui.topModal();
    if (!top) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      ui.closeModal(top);
    } else if (e.key === 'Tab') {
      var items = visibleFocusable(top);
      if (!items.length) return;
      var first = items[0];
      var last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      else if (!top.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    }
  }, true);

  document.addEventListener('mousedown', function (e) {
    var top = ui.topModal();
    if (top && e.target === top && !top.hasAttribute('data-static')) ui.closeModal(top);
  });

  ui.buildModal = function (opts) {
    var titleId = 'mt-' + Math.random().toString(36).slice(2, 8);
    var closeBtn = U.h('button', { type: 'button', class: 'icon-btn modal-close', 'data-i18n-aria': 'common.close', 'data-i18n-title': 'common.close' }, U.icon('x', 18));
    var title = U.h('h2', { class: 'modal-title', id: titleId, text: opts.title || '' });
    if (opts.titleKey) { title.setAttribute('data-i18n', opts.titleKey); TC.i18n.applyEl(title); }
    var body = U.h('div', { class: 'modal-body' }, opts.body || null);
    var foot = opts.footer ? U.h('div', { class: 'modal-foot' }, opts.footer) : null;
    var dialog = U.h('div', { class: 'modal-dialog' + (opts.size ? ' modal-' + opts.size : ''), role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, tabindex: '-1' },
      [U.h('div', { class: 'modal-head' }, [title, closeBtn]), body, foot]);
    var modal = U.h('div', { class: 'modal', hidden: true }, dialog);
    closeBtn.addEventListener('click', function () { ui.closeModal(modal); });
    document.getElementById('modal-root').appendChild(modal);
    return { modal: modal, body: body, foot: foot, title: title, dialog: dialog };
  };

  ui.dialog = function (opts) {
    return new Promise(function (resolve) {
      var result = null;
      var input = null;
      var errorEl = U.h('p', { class: 'field-error', hidden: true });
      var bodyParts = [];
      if (opts.message) bodyParts.push(U.h('p', { class: 'dialog-msg', text: opts.message }));
      if (opts.input) {
        input = U.h('input', { type: 'text', class: 'input', value: opts.input.value || '', placeholder: opts.input.placeholder || '', spellcheck: 'false', autocomplete: 'off' });
        bodyParts.push(U.h('label', { class: 'field' }, [
          opts.input.label ? U.h('span', { class: 'field-label', text: opts.input.label }) : null, input, errorEl
        ]));
        if (opts.input.hint) bodyParts.push(U.h('p', { class: 'hint', text: opts.input.hint }));
      }
      var cancel = U.h('button', { type: 'button', class: 'btn btn-ghost', text: opts.cancelText || TC.t('common.cancel') });
      var ok = U.h('button', { type: 'button', class: 'btn ' + (opts.danger ? 'btn-danger' : 'btn-primary'), text: opts.confirmText || TC.t('common.ok') });
      var m = ui.buildModal({ title: opts.title, body: bodyParts, footer: opts.alert ? [ok] : [cancel, ok], size: 'sm' });
      function submit() {
        if (input) {
          var v = input.value.trim();
          var err = opts.input.validate ? opts.input.validate(v) : (v ? null : TC.t('common.required'));
          if (err) { errorEl.textContent = err; errorEl.hidden = false; input.classList.add('is-invalid'); input.focus(); return; }
          result = v;
        } else {
          result = true;
        }
        ui.closeModal(m.modal);
      }
      ok.addEventListener('click', submit);
      cancel.addEventListener('click', function () { ui.closeModal(m.modal); });
      if (input) {
        input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
        input.addEventListener('input', function () { errorEl.hidden = true; input.classList.remove('is-invalid'); });
      }
      ui.openModal(m.modal, {
        focus: input ? 'input' : null,
        onClose: function () {
          setTimeout(function () { if (m.modal.parentNode) m.modal.parentNode.removeChild(m.modal); }, 0);
          resolve(input ? result : !!result);
        }
      });
      if (!input) setTimeout(function () { ok.focus(); }, 40);
      if (input) setTimeout(function () { input.select(); }, 40);
    });
  };

  ui.confirm = function (opts) { return ui.dialog(opts); };
  ui.prompt = function (opts) { return ui.dialog(opts); };

  ui.showText = function (title, text, hint) {
    var ta = U.h('textarea', { class: 'input mono diag-text', readOnly: true, rows: '16', spellcheck: 'false' });
    ta.value = text;
    var copyBtn = U.h('button', { type: 'button', class: 'btn btn-primary', text: TC.t('common.copy') });
    var closeBtn = U.h('button', { type: 'button', class: 'btn btn-ghost', text: TC.t('common.close') });
    var m = ui.buildModal({ title: title, body: [hint ? U.h('p', { class: 'hint', text: hint }) : null, ta], footer: [closeBtn, copyBtn], size: 'lg' });
    copyBtn.addEventListener('click', function () {
      ta.focus();
      ta.select();
      U.copyText(text).then(function (ok) { if (ok) ui.toast(TC.t('diag.copied'), 'success'); });
    });
    closeBtn.addEventListener('click', function () { ui.closeModal(m.modal); });
    ui.openModal(m.modal, {
      focus: 'textarea',
      onClose: function () { setTimeout(function () { if (m.modal.parentNode) m.modal.parentNode.removeChild(m.modal); }, 0); }
    });
    setTimeout(function () { ta.select(); }, 40);
  };

  // ---------------------------------------------------------------- popovers

  var openPopover = null;

  ui.closePopover = function () {
    if (!openPopover) return;
    var p = openPopover;
    openPopover = null;
    p.el.hidden = true;
    if (p.anchor) p.anchor.setAttribute('aria-expanded', 'false');
    if (p.onClose) p.onClose();
  };

  ui.togglePopover = function (anchor, el, opts) {
    if (openPopover && openPopover.el === el) { ui.closePopover(); return false; }
    ui.closePopover();
    el.hidden = false;
    anchor.setAttribute('aria-expanded', 'true');
    openPopover = { el: el, anchor: anchor, onClose: opts && opts.onClose };
    var first = U.$(FOCUSABLE, el);
    if (first && !(opts && opts.noFocus)) setTimeout(function () { first.focus(); }, 0);
    return true;
  };

  document.addEventListener('mousedown', function (e) {
    if (!openPopover) return;
    if (openPopover.el.contains(e.target) || openPopover.anchor.contains(e.target)) return;
    ui.closePopover();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && openPopover) {
      var anchor = openPopover.anchor;
      ui.closePopover();
      if (anchor) anchor.focus();
      e.stopPropagation();
    }
  });
})();
