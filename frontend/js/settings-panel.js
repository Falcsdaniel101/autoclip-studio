(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  var U = TC.util;
  var h = U.h;

  // ================================================================ settings store

  // Saves are strictly sequential (one update_settings in flight): the backend may run concurrent requests in any
  // order, and adopting the reply of a later unrelated save used to bring back a stale caption position.
  var S = TC.settings = {};
  var data = null;
  var pending = {};
  var inflight = null;
  var editVersion = 0;
  var bindings = [];
  var conditions = [];
  var listeners = [];
  var VISUAL = ['format', 'captions', 'headline', 'arrow'];

  function visualKey() {
    if (!data) return '';
    return JSON.stringify(VISUAL.map(function (k) { return data[k]; }));
  }

  function notifyVisual() { if (TC.preview) TC.preview.settingsChanged(); }

  function setSaving(state) {
    var el = document.getElementById('panel-save-state');
    if (!el) return;
    el.dataset.state = state;
    if (state) {
      el.setAttribute('data-i18n', 'panel.' + state);
      TC.i18n.applyEl(el);
    } else {
      el.removeAttribute('data-i18n');
      el.textContent = '';
    }
  }

  function adopt(full) {
    var before = visualKey();
    data = U.clone(full);
    refresh();
    if (visualKey() !== before) notifyVisual();
  }

  function send() {
    if (inflight) return inflight;
    if (U.isEmpty(pending)) return Promise.resolve(data);
    var patch = pending;
    pending = {};
    var sentAt = editVersion;
    setSaving('saving');
    inflight = TC.api.call('update_settings', patch).then(function (full) {
      inflight = null;
      if (!U.isEmpty(pending)) return send();
      setSaving('saved');
      // the reply is only authoritative when nothing was edited after this patch left
      if (editVersion === sentAt && !sendLater.pending() && full && typeof full === 'object' && full.captions) adopt(full);
      return full;
    }, function (err) {
      inflight = null;
      setSaving('save_error');
      TC.ui.error(err, TC.t('settings.save_failed'));
      if (!U.isEmpty(pending)) return send();
      return null;
    });
    return inflight;
  }

  var sendLater = U.debounce(send, 250);

  S.all = function () { return data; };
  S.get = function (path) { return data ? U.deepGet(data, path) : undefined; };
  S.isLoaded = function () { return !!data; };
  S.isDirty = function () { return !!inflight || !U.isEmpty(pending) || sendLater.pending(); };
  S.editVersion = function () { return editVersion; };

  S.load = function (full) {
    if (!full || typeof full !== 'object') return;
    pending = {};
    sendLater.cancel();
    editVersion++;
    adopt(full);
  };

  // Settings changed by someone else (MCP, another window). Never overrides local edits that are not saved yet;
  // returns false so the caller can try again once the local saves are done.
  S.applyRemote = function (full, seenVersion) {
    if (!full || typeof full !== 'object' || !full.captions) return true;
    if (S.isDirty() || (seenVersion !== undefined && seenVersion !== editVersion)) return false;
    if (TC.preview && TC.preview.isInteracting()) return false;
    if (JSON.stringify(full) !== JSON.stringify(data)) adopt(full);
    return true;
  };

  S.set = function (path, value) {
    if (!data) return;
    var prev = JSON.stringify(U.deepGet(data, path));
    if (prev === JSON.stringify(value)) return;
    editVersion++;
    U.deepSet(data, path, U.clone(value));
    U.mergeInto(pending, U.pathPatch(path, value));
    sendLater();
    refresh();
    if (VISUAL.indexOf(path.split('.')[0]) >= 0) notifyVisual();
  };

  S.flush = function () { sendLater.cancel(); return send(); };

  function bind(path, update) { bindings.push({ path: path, update: update }); }
  function when(el, test) { conditions.push({ el: el, test: test }); }

  function refresh() {
    if (!data) return;
    bindings.forEach(function (b) {
      try { b.update(U.deepGet(data, b.path), data); } catch (e) { console.error(e); }
    });
    conditions.forEach(function (c) { c.el.hidden = !c.test(data); });
    listeners.forEach(function (fn) {
      try { fn(data); } catch (e) { console.error(e); }
    });
  }
  S.refresh = refresh;
  S.subscribe = function (fn) { listeners.push(fn); };

  // ================================================================ controls

  function field(labelKey, control, opts) {
    opts = opts || {};
    var head = h('div', { class: 'field-head' }, [
      labelKey ? h('span', { class: 'field-label', 'data-i18n': labelKey }) : null,
      opts.chip || null
    ]);
    return h('div', { class: 'field' + (opts.cls ? ' ' + opts.cls : '') }, [
      labelKey || opts.chip ? head : null,
      control,
      opts.hint ? h('p', { class: 'hint', 'data-i18n': opts.hint }) : null
    ]);
  }

  function seg(path, options, opts) {
    opts = opts || {};
    var wrap = h('div', { class: 'seg' + (opts.cls ? ' ' + opts.cls : ''), role: 'radiogroup' });
    if (opts.aria) wrap.setAttribute('data-i18n-aria', opts.aria);
    var btns = options.map(function (o) {
      var b = h('button', {
        type: 'button', class: 'seg-btn', role: 'radio', 'aria-checked': 'false', tabindex: '-1',
        'data-i18n': o.i18n || null, 'data-i18n-title': o.title || null
      }, o.i18n ? null : o.label);
      b.addEventListener('click', function () { S.set(path, o.value); });
      wrap.appendChild(b);
      return b;
    });
    wrap.addEventListener('keydown', function (e) {
      var dir = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
      if (!dir) return;
      e.preventDefault();
      var cur = 0;
      for (var i = 0; i < options.length; i++) if (options[i].value === S.get(path)) cur = i;
      var next = (cur + dir + options.length) % options.length;
      S.set(path, options[next].value);
      btns[next].focus();
    });
    bind(path, function (v) {
      var any = false;
      btns.forEach(function (b, i) {
        var on = options[i].value === v;
        any = any || on;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-checked', on ? 'true' : 'false');
        b.tabIndex = on ? 0 : -1;
      });
      if (!any && btns[0]) btns[0].tabIndex = 0;
    });
    return wrap;
  }

  function switchCtl(path, labelKey, ariaKey) {
    var inp = h('input', { type: 'checkbox', role: 'switch', class: 'switch-input', 'data-i18n-aria': ariaKey || null });
    var el = h('label', { class: 'switch' }, [
      inp,
      h('span', { class: 'switch-track' }, h('span', { class: 'switch-thumb' })),
      labelKey ? h('span', { class: 'switch-label', 'data-i18n': labelKey }) : null
    ]);
    inp.addEventListener('change', function () { S.set(path, inp.checked); });
    bind(path, function (v) { inp.checked = !!v; });
    return el;
  }

  function selectCtl(path, options, opts) {
    opts = opts || {};
    var sel = h('select', { class: 'select' });
    if (opts.aria) sel.setAttribute('data-i18n-aria', opts.aria);
    var current = options;
    function fill(list) {
      current = list;
      sel.textContent = '';
      list.forEach(function (o) {
        sel.appendChild(h('option', { value: String(o.value), disabled: !!o.disabled, 'data-i18n': o.i18n || null }, o.i18n ? null : o.label));
      });
      sync(S.get(path));
    }
    function sync(v) {
      if (v === undefined) return;
      var sv = String(v);
      var found = current.some(function (o) { return String(o.value) === sv; });
      if (!found && sv !== '') {
        var extra = h('option', { value: sv, text: sv });
        sel.appendChild(extra);
        current = current.concat([{ value: v, label: sv }]);
      }
      sel.value = sv;
    }
    sel.addEventListener('change', function () {
      S.set(path, opts.numeric ? Number(sel.value) : sel.value);
    });
    bind(path, sync);
    sel.setOptions = fill;
    fill(options);
    return sel;
  }

  function slider(path, o) {
    var input = h('input', { type: 'range', class: 'range', min: String(o.min), max: String(o.max), step: String(o.step) });
    if (o.aria) input.setAttribute('data-i18n-aria', o.aria);
    var chip = h('span', { class: 'value-chip' });
    function paint(v) {
      chip.textContent = o.format(v);
      input.style.setProperty('--pct', ((v - o.min) / (o.max - o.min) * 100) + '%');
    }
    input.addEventListener('input', function () {
      var v = U.round(parseFloat(input.value), 3);
      paint(v);
      S.set(path, o.int ? Math.round(v) : v);
    });
    bind(path, function (v) {
      if (typeof v !== 'number') return;
      if (parseFloat(input.value) !== v) input.value = String(v);
      paint(v);
    });
    var ticks = o.ticks ? h('div', { class: 'range-ticks' }, o.ticks.map(function (t) {
      return h('span', t.i18n ? { 'data-i18n': t.i18n } : { text: t.label });
    })) : null;
    return { el: h('div', { class: 'range-wrap' }, [input, ticks]), chip: chip, input: input };
  }

  function numberCtl(path, o) {
    var inp = h('input', { type: 'number', class: 'input input-num', min: String(o.min), max: String(o.max), step: String(o.step || 1), inputmode: 'decimal' });
    if (o.aria) inp.setAttribute('data-i18n-aria', o.aria);
    inp.addEventListener('change', function () {
      var v = parseFloat(String(inp.value).replace(',', '.'));
      if (isNaN(v)) v = S.get(path);
      v = U.clamp(v, o.min, o.max);
      if (o.int) v = Math.round(v);
      v = U.round(v, 2);
      inp.value = String(v);
      S.set(path, v);
    });
    bind(path, function (v) { if (document.activeElement !== inp && v !== undefined) inp.value = String(v); });
    var wrap = h('div', { class: 'num-wrap' }, [inp, o.suffix ? h('span', { class: 'num-suffix', 'data-i18n': o.suffix }) : null]);
    return wrap;
  }

  function swatches(path, colors, opts) {
    opts = opts || {};
    var wrap = h('div', { class: 'swatches', role: 'radiogroup' });
    if (opts.aria) wrap.setAttribute('data-i18n-aria', opts.aria);
    var items = [];
    if (opts.allowNone) items.push({ value: '', none: true });
    colors.forEach(function (c) { items.push({ value: c }); });
    var btns = items.map(function (it) {
      var b = h('button', {
        type: 'button', role: 'radio', class: 'swatch' + (it.none ? ' swatch-none' : ''),
        'data-i18n-aria': it.none ? 'color.none' : null, 'data-i18n-title': it.none ? 'color.none' : null,
        'aria-label': it.none ? null : it.value, title: it.none ? null : it.value
      });
      if (!it.none) b.style.setProperty('--sw', it.value);
      b.addEventListener('click', function () { S.set(path, it.value); });
      wrap.appendChild(b);
      return b;
    });
    var picker = h('input', { type: 'color', class: 'swatch-input', 'data-i18n-aria': 'color.custom', tabindex: '-1' });
    var custom = h('label', { class: 'swatch swatch-custom', 'data-i18n-title': 'color.custom', tabindex: '0', role: 'radio' }, [picker, U.icon('plus', 12)]);
    custom.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); picker.click(); }
    });
    picker.addEventListener('input', function () { S.set(path, picker.value.toUpperCase()); });
    wrap.appendChild(custom);
    bind(path, function (v) {
      var V = String(v || '').toUpperCase();
      var matched = false;
      btns.forEach(function (b, i) {
        var on = items[i].value.toUpperCase() === V;
        matched = matched || on;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-checked', on ? 'true' : 'false');
      });
      var customOn = !matched && !!V;
      custom.classList.toggle('is-active', customOn);
      custom.setAttribute('aria-checked', customOn ? 'true' : 'false');
      if (customOn) custom.style.setProperty('--sw', V); else custom.style.removeProperty('--sw');
      if (/^#[0-9A-F]{6}$/.test(V)) picker.value = V.toLowerCase();
    });
    return wrap;
  }

  // ================================================================ sections

  var collapsed = U.storage.get('collapsed', {});

  function section(id, titleKey, opts) {
    opts = opts || {};
    var body = h('fieldset', { class: 'psec-body' });
    var toggleBtn = h('button', { type: 'button', class: 'psec-toggle', 'aria-expanded': 'true', 'aria-controls': 'psec-body-' + id }, [
      U.icon('chevron', 14), h('h3', { class: 'psec-title', 'data-i18n': titleKey })
    ]);
    body.id = 'psec-body-' + id;
    var head = h('div', { class: 'psec-head' }, [toggleBtn, opts.enablePath ? switchCtl(opts.enablePath, null, titleKey) : null]);
    var sec = h('section', { class: 'psec', id: 'psec-' + id }, [head, body]);
    function setCollapsed(c) {
      sec.classList.toggle('is-collapsed', c);
      toggleBtn.setAttribute('aria-expanded', c ? 'false' : 'true');
    }
    setCollapsed(!!collapsed[id]);
    toggleBtn.addEventListener('click', function () {
      var c = !sec.classList.contains('is-collapsed');
      setCollapsed(c);
      collapsed[id] = c;
      U.storage.set('collapsed', collapsed);
    });
    if (opts.enablePath) {
      bind(opts.enablePath, function (v) {
        body.disabled = !v;
        sec.classList.toggle('is-off', !v);
      });
    }
    return { el: sec, body: body };
  }

  // ================================================================ panel

  var P = TC.panel = {};
  var refs = {};
  var sys = null;

  var TEXT_COLORS = ['#FFFFFF', '#000000', '#FFE500', '#FF3B5C', '#36A3FF', '#2BD96B'];
  var HL_COLORS = ['#FFE500', '#A3FF12', '#FF3B5C', '#36A3FF', '#FF4FD8', '#FF8A00'];
  var STROKE_COLORS = ['#000000', '#FFFFFF', '#1A1A2E', '#FF3B5C'];
  var BG_COLORS = ['#FFFFFF', '#000000', '#FF3B5C', '#36A3FF', '#FFE500'];
  var ARROW_COLORS = ['#E2241B', '#FF3B5C', '#FFE500', '#FFFFFF', '#36A3FF', '#2BD96B', '#FF8A00'];
  var PAD_COLORS = ['#000000', '#FFFFFF', '#14161C', '#2B2F3A'];
  var EMOJIS = ['🔥', '😱', '😂', '🤯', '💪', '👀', '✅', '❌', '⚠️', '💡', '🚀', '⭐', '❤️', '👇', '👉', '👆', '💰', '🎯', '📌', '📣',
    '🙌', '👏', '😍', '🤔', '😎', '🥳', '💥', '⚡', '🛒', '🎁', '📦', '💸', '📈', '🧠', '⏰', '🆕', '💯', '🤑', '🙏', '✨'];
  var LANGS = [['auto', null], ['pt', 'Português'], ['en', 'English'], ['es', 'Español'], ['fr', 'Français'], ['de', 'Deutsch'],
    ['it', 'Italiano'], ['ja', '日本語'], ['ko', '한국어'], ['zh', '中文'], ['ru', 'Русский'], ['nl', 'Nederlands'],
    ['pl', 'Polski'], ['tr', 'Türkçe'], ['ar', 'العربية'], ['hi', 'हिन्दी']];
  var TRANSITIONS = ['cut', 'dissolve', 'flash', 'slideleft', 'slideright', 'slideup', 'zoomin', 'zoomout', 'hblur'];
  var ENCODERS = ['libx264', 'h264_amf', 'h264_nvenc', 'h264_qsv', 'h264_mf'];

  function pct(v) { return Math.round(v * 100) + '%'; }
  function secs(v) { return U.fmtNumber(v, 2) + ' s'; }

  function buildProfile() {
    var s = section('profile', 'sec.profile');
    var sel = h('select', { class: 'select', id: 'profile-select', 'data-i18n-aria': 'profile.label' });
    var load = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-i18n': 'profile.load' });
    var save = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-i18n': 'profile.save_as' });
    var del = h('button', { type: 'button', class: 'btn btn-ghost btn-sm btn-danger-text', 'data-i18n': 'profile.delete' });
    load.addEventListener('click', function () { TC.app.loadProfile(sel.value); });
    save.addEventListener('click', function () { TC.app.saveProfileAs(sel.value); });
    del.addEventListener('click', function () { TC.app.deleteProfile(sel.value); });
    sel.addEventListener('change', updateProfileButtons);
    refs.profileSelect = sel;
    refs.profileLoad = load;
    refs.profileDelete = del;
    s.body.appendChild(field('profile.label', sel, { hint: 'profile.hint' }));
    s.body.appendChild(h('div', { class: 'btn-row' }, [load, save, del]));
    return s.el;
  }

  function updateProfileButtons() {
    var has = !!(refs.profileSelect && refs.profileSelect.value);
    refs.profileLoad.disabled = !has;
    refs.profileDelete.disabled = !has;
  }

  P.setProfiles = function (profiles, current) {
    var sel = refs.profileSelect;
    if (!sel) return;
    var prev = current !== undefined ? current : sel.value;
    sel.textContent = '';
    if (!profiles || !profiles.length) {
      sel.appendChild(h('option', { value: '', 'data-i18n': 'profile.none' }));
      sel.disabled = true;
    } else {
      sel.disabled = false;
      profiles.forEach(function (p) { sel.appendChild(h('option', { value: p, text: p })); });
      sel.value = profiles.indexOf(prev) >= 0 ? prev : profiles[0];
    }
    updateProfileButtons();
  };

  P.selectedProfile = function () { return refs.profileSelect ? refs.profileSelect.value : ''; };

  function buildFormat() {
    var s = section('format', 'sec.format');
    s.body.appendChild(field('format.orientation', seg('format.orientation', [
      { value: 'vertical', i18n: 'format.vertical' }, { value: 'horizontal', i18n: 'format.horizontal' }
    ], { aria: 'format.orientation' })));
    var fitHint = h('p', { class: 'hint' });
    bind('format.fit_mode', function (v) {
      fitHint.setAttribute('data-i18n', 'format.fit_hint_' + v);
      TC.i18n.applyEl(fitHint);
    });
    s.body.appendChild(field('format.fit', h('div', null, [seg('format.fit_mode', [
      { value: 'blur', i18n: 'format.fit_blur' }, { value: 'pad', i18n: 'format.fit_pad' }, { value: 'crop', i18n: 'format.fit_crop' }
    ], { aria: 'format.fit' }), fitHint])));
    var pad = field('format.pad_color', swatches('format.pad_color', PAD_COLORS, { aria: 'format.pad_color' }));
    when(pad, function (d) { return d.format.fit_mode === 'pad'; });
    s.body.appendChild(pad);
    s.body.appendChild(h('div', { class: 'field-grid' }, [
      field('format.resolution', seg('format.resolution', [
        { value: '1080p', label: '1080p' }, { value: '720p', label: '720p' }
      ], { aria: 'format.resolution' })),
      field('format.fps', selectCtl('format.fps', [24, 25, 30, 50, 60].map(function (f) {
        return { value: f, label: f + ' fps' };
      }), { numeric: true, aria: 'format.fps' }))
    ]));
    return s.el;
  }

  function buildAudio() {
    var s = section('audio', 'sec.audio');
    s.body.appendChild(field('audio.language', selectCtl('audio.language', LANGS.map(function (l) {
      return l[1] ? { value: l[0], label: l[1] } : { value: l[0], i18n: 'lang.auto' };
    }), { aria: 'audio.language' }), { hint: 'audio.language_hint' }));
    var strength = seg('audio.noise_strength', [
      { value: 'light', i18n: 'audio.noise_light' }, { value: 'medium', i18n: 'audio.noise_medium' }, { value: 'strong', i18n: 'audio.noise_strong' }
    ], { aria: 'audio.noise_strength' });
    var strengthWrap = h('fieldset', { class: 'subfield' }, strength);
    bind('audio.noise_reduction', function (v) { strengthWrap.disabled = !v; });
    s.body.appendChild(field(null, h('div', { class: 'stack' }, [
      switchCtl('audio.noise_reduction', 'audio.noise'), strengthWrap
    ]), { hint: 'audio.noise_hint' }));
    s.body.appendChild(field(null, switchCtl('audio.normalize_loudness', 'audio.loudness'), { hint: 'audio.loudness_hint' }));
    return s.el;
  }

  function styleList() { return (sys && sys.caption_styles) || []; }

  function styleLabel(st) {
    if (!st) return '';
    var en = TC.i18n.lang === 'en';
    return (en ? st.label_en : st.label_pt) || st.label_pt || st.label_en || st.id;
  }

  function styleMeta(st) {
    if (!st) return '';
    var parts = [];
    if (st.max_lines) parts.push(TC.t(st.max_lines === 1 ? 'style.meta_lines_one' : 'style.meta_lines_other', { n: st.max_lines }));
    if (st.max_words) parts.push(TC.t('style.meta_words', { n: st.max_words }));
    if (st.highlight_mode === 'active') parts.push(TC.t('style.meta_hl_active'));
    else if (st.highlight_mode === 'every3') parts.push(TC.t('style.meta_hl_every3'));
    if (st.box) parts.push(TC.t('style.meta_box'));
    if (st.pop) parts.push(TC.t('style.meta_pop'));
    return parts.join(' · ');
  }

  function renderCarousel() {
    var list = styleList();
    var cur = S.get('captions.style');
    var idx = -1;
    for (var i = 0; i < list.length; i++) if (list[i].id === cur) idx = i;
    var st = idx >= 0 ? list[idx] : null;
    refs.carName.textContent = st ? styleLabel(st) : (cur || '');
    refs.carName.style.fontFamily = st && st.fonts && st.fonts.length ? '"' + st.fonts[0] + '", "Segoe UI", sans-serif' : '';
    refs.carName.style.fontWeight = st && st.bold === false ? '500' : '900';
    refs.carMeta.textContent = st ? styleMeta(st) : (list.length ? '' : TC.t('captions.styles_loading'));
    refs.carDots.textContent = '';
    list.forEach(function (x, i) {
      var dot = h('button', { type: 'button', class: 'dot-btn' + (i === idx ? ' is-active' : ''), 'aria-label': styleLabel(x), title: styleLabel(x), 'aria-pressed': i === idx ? 'true' : 'false' });
      dot.addEventListener('click', function () { S.set('captions.style', x.id); });
      refs.carDots.appendChild(dot);
    });
    var hlDefault = st ? st.highlight_mode : '';
    refs.hlHint.textContent = hlDefault ? TC.t('captions.hl_default_is', { mode: TC.t('hl.' + hlDefault) }) : '';
    refs.carPrev.disabled = refs.carNext.disabled = list.length < 2;
  }

  function stepStyle(dir) {
    var list = styleList();
    if (!list.length) return;
    var cur = S.get('captions.style');
    var idx = 0;
    for (var i = 0; i < list.length; i++) if (list[i].id === cur) idx = i;
    S.set('captions.style', list[(idx + dir + list.length) % list.length].id);
  }

  function fontOptions() {
    var fonts = (sys && sys.fonts) || [];
    return [{ value: '', i18n: 'font.style_default' }].concat(fonts.map(function (f) { return { value: f, label: f }; }));
  }

  function buildCaptions() {
    var s = section('captions', 'sec.captions', { enablePath: 'captions.enabled' });
    refs.carPrev = h('button', { type: 'button', class: 'icon-btn car-nav', 'data-i18n-aria': 'captions.style_prev', 'data-i18n-title': 'captions.style_prev' }, U.icon('left', 18));
    refs.carNext = h('button', { type: 'button', class: 'icon-btn car-nav', 'data-i18n-aria': 'captions.style_next', 'data-i18n-title': 'captions.style_next' }, U.icon('right', 18));
    refs.carName = h('div', { class: 'car-name', 'aria-live': 'polite' });
    refs.carMeta = h('div', { class: 'car-meta' });
    refs.carDots = h('div', { class: 'car-dots' });
    refs.carPrev.addEventListener('click', function () { stepStyle(-1); });
    refs.carNext.addEventListener('click', function () { stepStyle(1); });
    var car = h('div', { class: 'carousel' }, [refs.carPrev, h('div', { class: 'car-body' }, [refs.carName, refs.carMeta]), refs.carNext]);
    car.addEventListener('keydown', function (e) {
      if (e.target.tagName === 'BUTTON' && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
        e.preventDefault();
        stepStyle(e.key === 'ArrowLeft' ? -1 : 1);
      }
    });
    bind('captions.style', renderCarousel);
    s.body.appendChild(field('captions.style', h('div', null, [car, refs.carDots])));

    refs.capFont = selectCtl('captions.font', fontOptions(), { aria: 'captions.font' });
    s.body.appendChild(field('captions.font', refs.capFont));
    s.body.appendChild(field('captions.text_color', swatches('captions.text_color', TEXT_COLORS, { aria: 'captions.text_color' })));
    s.body.appendChild(field('captions.highlight_color', swatches('captions.highlight_color', HL_COLORS, { aria: 'captions.highlight_color' })));
    refs.hlHint = h('p', { class: 'hint' });
    s.body.appendChild(field('captions.highlight_mode', h('div', null, [selectCtl('captions.highlight_mode', [
      { value: '', i18n: 'hl.default' }, { value: 'active', i18n: 'hl.active' }, { value: 'every3', i18n: 'hl.every3' }, { value: 'none', i18n: 'hl.none' }
    ], { aria: 'captions.highlight_mode' }), refs.hlHint])));

    var stroke = slider('captions.stroke', { min: 0, max: 15, step: 1, int: true, format: function (v) { return String(v); }, ticks: [{ label: '0' }, { label: '15' }], aria: 'captions.stroke' });
    s.body.appendChild(field('captions.stroke', stroke.el, { chip: stroke.chip }));
    s.body.appendChild(field('captions.stroke_color', swatches('captions.stroke_color', STROKE_COLORS, { aria: 'captions.stroke_color' })));
    var size = slider('captions.size', { min: 0.4, max: 2, step: 0.05, format: pct, ticks: [{ label: '40%' }, { label: '100%' }, { label: '200%' }], aria: 'captions.size' });
    s.body.appendChild(field('captions.size', size.el, { chip: size.chip }));
    s.body.appendChild(field('captions.case', seg('captions.case', [
      { value: 'upper', label: 'AA', title: 'case.upper' }, { value: 'lower', label: 'aa', title: 'case.lower' },
      { value: 'title', label: 'Aa', title: 'case.title' }, { value: 'none', i18n: 'case.none', title: 'case.none' }
    ], { aria: 'captions.case' })));
    s.body.appendChild(field('captions.safe_zone', seg('captions.safe_zone', [
      { value: 'tiktok', label: 'TikTok' }, { value: 'instagram', label: 'Instagram' },
      { value: 'facebook', label: 'Facebook' }, { value: 'off', i18n: 'zone.off' }
    ], { cls: 'seg-4', aria: 'captions.safe_zone' }), { hint: 'captions.safe_zone_hint' }));
    var mw = [{ value: 0, i18n: 'captions.max_words_auto' }];
    for (var i = 1; i <= 8; i++) mw.push({ value: i, label: String(i) });
    s.body.appendChild(field('captions.max_words', selectCtl('captions.max_words', mw, { numeric: true, aria: 'captions.max_words' })));

    // ---- per-style controls (emphasis font/words for the editorial style, word reveal speed, one word at a time)
    refs.emphFont = selectCtl('captions.emphasis_font', fontOptions(), { aria: 'captions.emphasis_font' });
    var emphBox = h('div', { class: 'subpanel' }, [
      field('captions.emphasis_font', refs.emphFont, { hint: 'captions.emphasis_font_hint' }),
      field('captions.emphasis_words', wordsCtl('captions.emphasis_words', 'captions.emphasis_words'), { hint: 'captions.emphasis_words_hint' }),
      field(null, switchCtl('captions.emphasis_auto', 'captions.emphasis_auto'), { hint: 'captions.emphasis_auto_hint' })
    ]);
    when(emphBox, function (d) { return styleControl(d, 'emphasis'); });
    s.body.appendChild(emphBox);
    var reveal = revealCtl('captions.reveal_ms');
    var revealField = field('captions.reveal_ms', reveal.el, { chip: reveal.chip, hint: 'captions.reveal_ms_hint' });
    when(revealField, function (d) { return styleControl(d, 'reveal') === 'fade'; });
    s.body.appendChild(revealField);
    s.body.appendChild(field(null, switchCtl('captions.one_word', 'captions.one_word'), { hint: 'captions.one_word_hint' }));
    return s.el;
  }

  // controls flag of the chosen caption style (list_styles()[i].controls); false until the styles are known
  function styleControl(d, key) {
    var st = P.styleById(d && d.captions ? d.captions.style : '');
    return st && st.controls ? st.controls[key] : false;
  }

  // fade duration of every word: 0 = the style default (shown at its position), 30..600 ms otherwise
  function revealCtl(path) {
    var MIN = 30, MAX = 600;
    var input = h('input', { type: 'range', class: 'range', min: String(MIN), max: String(MAX), step: '10', 'data-i18n-aria': 'captions.reveal_ms' });
    var chip = h('span', { class: 'value-chip' });
    var reset = h('button', { type: 'button', class: 'link-btn', 'data-i18n': 'captions.reveal_reset', hidden: true });
    reset.addEventListener('click', function () { S.set(path, 0); });
    function styleDefault(d) {
      var st = P.styleById(d && d.captions ? d.captions.style : '');
      return (st && st.defaults && st.defaults.reveal_ms) || 100;
    }
    function paint(v, d) {
      var shown = U.clamp(v || styleDefault(d), MIN, MAX);
      if (parseFloat(input.value) !== shown) input.value = String(shown);
      input.style.setProperty('--pct', ((shown - MIN) / (MAX - MIN) * 100) + '%');
      chip.textContent = v ? v + ' ms' : TC.t('captions.reveal_default_ms', { ms: shown });
      reset.hidden = !v;
    }
    input.addEventListener('input', function () {
      var v = U.clamp(Math.round(parseFloat(input.value)), MIN, MAX);
      S.set(path, v);
      paint(v, S.all());
    });
    bind(path, function (v, d) { paint(typeof v === 'number' ? v : 0, d); });
    var ticks = h('div', { class: 'range-ticks' }, [h('span', { 'data-i18n': 'captions.reveal_fast' }), h('span', { 'data-i18n': 'captions.reveal_slow' })]);
    return { el: h('div', { class: 'stack' }, [h('div', { class: 'range-wrap' }, [input, ticks]), reset]), chip: chip };
  }

  function parseWords(text) {
    var out = [];
    var seen = {};
    String(text || '').split(/[,;\n]+/).forEach(function (w) {
      w = w.replace(/\s+/g, ' ').trim().slice(0, 40).trim();
      var k = w.toLowerCase();
      if (w && !seen[k] && out.length < 100) { seen[k] = 1; out.push(w); }
    });
    return out;
  }
  P.parseWords = parseWords;

  // comma-separated word list stored as an array; the text is only rewritten while the field is not being edited
  function wordsCtl(path, ariaKey) {
    var inp = h('input', {
      type: 'text', class: 'input', spellcheck: 'false', autocomplete: 'off', maxlength: '2000',
      'data-i18n-placeholder': 'captions.emphasis_words_placeholder', 'data-i18n-aria': ariaKey
    });
    inp.addEventListener('input', function () { S.set(path, parseWords(inp.value)); });
    inp.addEventListener('change', function () { inp.value = parseWords(inp.value).join(', '); });
    bind(path, function (v) {
      if (document.activeElement === inp) return;
      var list = Array.isArray(v) ? v : [];
      if (JSON.stringify(parseWords(inp.value)) !== JSON.stringify(list)) inp.value = list.join(', ');
    });
    return inp;
  }

  function buildPreviewSection() {
    var sec = h('section', { class: 'psec psec-preview', id: 'psec-preview' });
    TC.preview.mount(sec);
    return sec;
  }

  function insertAtCursor(ta, text) {
    var start = ta.selectionStart;
    var end = ta.selectionEnd;
    if (typeof start !== 'number') { start = end = ta.value.length; }
    ta.value = ta.value.slice(0, start) + text + ta.value.slice(end);
    var pos = start + text.length;
    ta.focus();
    ta.setSelectionRange(pos, pos);
    ta.dispatchEvent(new Event('input', { bubbles: true }));
  }

  function buildHeadline() {
    var s = section('headline', 'sec.headline', { enablePath: 'headline.enabled' });
    var ta = h('textarea', { class: 'input textarea', rows: '3', maxlength: '500', spellcheck: 'true', 'data-i18n-placeholder': 'headline.placeholder', 'data-i18n-aria': 'headline.text' });
    ta.addEventListener('input', function () { S.set('headline.text', ta.value); });
    bind('headline.text', function (v) { if (document.activeElement !== ta && ta.value !== (v || '')) ta.value = v || ''; });
    var emojiBtn = h('button', { type: 'button', class: 'icon-btn emoji-btn', 'aria-haspopup': 'true', 'aria-expanded': 'false', 'data-i18n-aria': 'headline.emoji', 'data-i18n-title': 'headline.emoji' }, U.icon('smile', 20));
    var grid = h('div', { class: 'emoji-pop', role: 'dialog', hidden: true, 'data-i18n-aria': 'headline.emoji' },
      EMOJIS.map(function (em) {
        return h('button', { type: 'button', class: 'emoji', text: em, 'aria-label': em, on: { click: function () { insertAtCursor(ta, em); } } });
      }));
    grid.addEventListener('keydown', function (e) {
      var items = U.$$('.emoji', grid);
      var i = items.indexOf(document.activeElement);
      if (i < 0) return;
      var d = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: 8, ArrowUp: -8 }[e.key];
      if (d) { e.preventDefault(); items[U.clamp(i + d, 0, items.length - 1)].focus(); }
    });
    emojiBtn.addEventListener('click', function () { TC.ui.togglePopover(emojiBtn, grid); });
    s.body.appendChild(field('headline.text', h('div', { class: 'headline-input' }, [ta, h('div', { class: 'emoji-wrap' }, [emojiBtn, grid])]), { hint: 'headline.enter_hint' }));
    s.body.appendChild(field('headline.text_color', swatches('headline.text_color', TEXT_COLORS, { aria: 'headline.text_color' })));
    s.body.appendChild(field('headline.bg_color', swatches('headline.bg_color', BG_COLORS, { allowNone: true, aria: 'headline.bg_color' })));
    refs.hlFont = selectCtl('headline.font', [{ value: '', i18n: 'font.default' }].concat(fontOptions().slice(1)), { aria: 'headline.font' });
    s.body.appendChild(field('headline.font', refs.hlFont));
    var size = slider('headline.size', { min: 0.4, max: 2.5, step: 0.05, format: pct, ticks: [{ label: '40%' }, { label: '250%' }], aria: 'headline.size' });
    s.body.appendChild(field('headline.size', size.el, { chip: size.chip }));
    var first = h('div', { class: 'inline-field' }, [h('span', { 'data-i18n': 'headline.first_seconds' }),
      numberCtl('headline.first_seconds', { min: 0.5, max: 600, step: 0.5, suffix: 'unit.seconds', aria: 'headline.first_seconds' })]);
    when(first, function (d) { return d.headline.duration_mode === 'first'; });
    var custom = h('div', { class: 'inline-field' }, [
      h('span', { 'data-i18n': 'headline.custom_start' }), numberCtl('headline.custom_start', { min: 0, max: 36000, step: 0.5, suffix: 'unit.seconds', aria: 'headline.custom_start' }),
      h('span', { 'data-i18n': 'headline.custom_end' }), numberCtl('headline.custom_end', { min: 0, max: 36000, step: 0.5, suffix: 'unit.seconds', aria: 'headline.custom_end' })
    ]);
    when(custom, function (d) { return d.headline.duration_mode === 'custom'; });
    var customErr = h('p', { class: 'field-error', 'data-i18n': 'headline.custom_invalid' });
    when(customErr, function (d) { return d.headline.duration_mode === 'custom' && !(d.headline.custom_end > d.headline.custom_start); });
    s.body.appendChild(field('headline.duration', h('div', { class: 'stack' }, [seg('headline.duration_mode', [
      { value: 'entire', i18n: 'dur.entire' }, { value: 'first', i18n: 'dur.first' }, { value: 'custom', i18n: 'dur.custom' }
    ], { aria: 'headline.duration' }), first, custom, customErr]), { hint: 'headline.hint' }));
    return s.el;
  }

  function buildCut() {
    var s = section('cut', 'sec.cut');
    s.body.appendChild(field('cut.preset', selectCtl('cut.preset', [
      { value: 'aggressive', i18n: 'cut.aggressive' }, { value: 'medium', i18n: 'cut.medium' },
      { value: 'conservative', i18n: 'cut.conservative' }, { value: 'custom', i18n: 'cut.custom' }, { value: 'off', i18n: 'cut.off' }
    ], { aria: 'cut.preset' }), { hint: 'cut.hint' }));
    var offNote = h('p', { class: 'note', 'data-i18n': 'cut.off_hint' });
    when(offNote, function (d) { return d.cut.preset === 'off'; });
    s.body.appendChild(offNote);
    var thr = slider('cut.vad_threshold', { min: 0.1, max: 0.95, step: 0.05, format: function (v) { return U.fmtNumber(v, 2); }, aria: 'cut.threshold' });
    var sil = slider('cut.min_silence_ms', { min: 100, max: 5000, step: 50, int: true, format: function (v) { return v + ' ms'; }, aria: 'cut.min_silence' });
    var pad = slider('cut.speech_pad_ms', { min: 0, max: 1000, step: 10, int: true, format: function (v) { return v + ' ms'; }, aria: 'cut.padding' });
    var seg_ = slider('cut.min_segment_ms', { min: 0, max: 2000, step: 10, int: true, format: function (v) { return v + ' ms'; }, aria: 'cut.min_segment' });
    var customBox = h('div', { class: 'subpanel' }, [
      field('cut.threshold', thr.el, { chip: thr.chip, hint: 'cut.threshold_hint' }),
      field('cut.min_silence', sil.el, { chip: sil.chip, hint: 'cut.min_silence_hint' }),
      field('cut.padding', pad.el, { chip: pad.chip, hint: 'cut.padding_hint' }),
      field('cut.min_segment', seg_.el, { chip: seg_.chip }),
      field(null, switchCtl('cut.keep_unmatched_speech', 'cut.keep_unmatched'), { hint: 'cut.keep_unmatched_hint' })
    ]);
    when(customBox, function (d) { return d.cut.preset === 'custom'; });
    s.body.appendChild(customBox);
    var visual = field(null, switchCtl('cut.preserve_visual', 'cut.preserve_visual'), { hint: 'cut.preserve_visual_hint' });
    when(visual, function (d) { return d.cut.preset !== 'off'; });
    s.body.appendChild(visual);
    return s.el;
  }

  function buildTransitions() {
    var s = section('transitions', 'sec.transitions');
    var btns = {};
    var grid = h('div', { class: 'trans-grid', role: 'group', 'data-i18n-aria': 'sec.transitions' }, TRANSITIONS.map(function (id) {
      var badge = h('span', { class: 'trans-badge', 'aria-hidden': 'true' });
      var b = h('button', { type: 'button', class: 'trans-btn', 'aria-pressed': 'false', dataset: { id: id } }, [
        h('span', { class: 'trans-name', 'data-i18n': 'trans.' + id }), badge
      ]);
      b.addEventListener('click', function () {
        var order = (S.get('transitions.order') || []).slice();
        var i = order.indexOf(id);
        if (i >= 0) order.splice(i, 1); else order.push(id);
        if (!order.length) order = ['cut'];
        S.set('transitions.order', order);
      });
      btns[id] = { btn: b, badge: badge };
      return b;
    }));
    refs.transBtns = btns;
    bind('transitions.order', function (order) {
      order = order || [];
      TRANSITIONS.forEach(function (id) {
        var i = order.indexOf(id);
        var r = btns[id];
        r.btn.classList.toggle('is-active', i >= 0);
        r.btn.setAttribute('aria-pressed', i >= 0 ? 'true' : 'false');
        r.badge.textContent = i >= 0 ? String(i + 1) : '';
        r.badge.hidden = i < 0;
      });
    });
    s.body.appendChild(field(null, grid, { hint: 'trans.hint' }));
    var dur = slider('transitions.duration', { min: 0.1, max: 1.5, step: 0.05, format: secs, ticks: [{ i18n: 'trans.tick_min' }, { i18n: 'trans.tick_max' }], aria: 'trans.duration' });
    s.body.appendChild(field('trans.duration', dur.el, { chip: dur.chip }));
    return s.el;
  }

  function buildSpeed() {
    var s = section('speed', 'sec.speed');
    var sp = slider('export.speed', {
      min: 1, max: 2, step: 0.05, aria: 'speed.label',
      format: function (v) { return v === 1 ? TC.t('speed.normal') : U.fmtNumber(v, 2) + '×'; },
      ticks: [{ i18n: 'speed.normal' }, { i18n: 'speed.tick_mid' }, { label: '2×' }]
    });
    sp.chip.classList.add('value-chip-lg');
    s.body.appendChild(field('speed.label', sp.el, { chip: sp.chip, hint: 'speed.hint' }));
    return s.el;
  }

  function rangesCtl() {
    var inp = h('input', {
      type: 'text', class: 'input', spellcheck: 'false', autocomplete: 'off', maxlength: '400',
      'data-i18n-placeholder': 'arrow.ranges_placeholder', 'data-i18n-aria': 'arrow.ranges'
    });
    var err = h('p', { class: 'field-error', hidden: true, 'aria-live': 'polite' });
    function validate(showError) {
      var res = U.timeRanges.parse(inp.value);
      var msg = res.error || (!res.ranges.length ? TC.t('range.empty') : '');
      var bad = !!msg && (showError || !err.hidden);
      err.textContent = bad ? msg : '';
      err.hidden = !bad;
      inp.classList.toggle('is-invalid', bad);
      return res;
    }
    inp.addEventListener('input', function () {
      var res = validate(false);
      if (!res.error) S.set('arrow.custom_ranges', res.ranges);
    });
    inp.addEventListener('change', function () {
      var res = validate(true);
      if (!res.error) {
        S.set('arrow.custom_ranges', res.ranges);
        if (res.ranges.length) inp.value = U.timeRanges.format(res.ranges);
      }
    });
    inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); inp.dispatchEvent(new Event('change')); } });
    bind('arrow.custom_ranges', function (v) {
      if (document.activeElement === inp) return;
      var cur = U.timeRanges.parse(inp.value);
      if (!cur.error && JSON.stringify(cur.ranges) === JSON.stringify(v || [])) return;
      inp.value = U.timeRanges.format(v || []);
      validate(false);
    });
    return h('div', { class: 'stack ranges-ctl' }, [inp, err, h('p', { class: 'hint', 'data-i18n': 'arrow.ranges_hint' })]);
  }

  function buildArrow() {
    var s = section('arrow', 'sec.arrow', { enablePath: 'arrow.enabled' });
    var first = h('div', { class: 'inline-field' }, [h('span', { 'data-i18n': 'arrow.first_seconds' }),
      numberCtl('arrow.first_seconds', { min: 0.5, max: 600, step: 0.5, suffix: 'unit.seconds', aria: 'arrow.first_seconds' })]);
    when(first, function (d) { return d.arrow.mode === 'first'; });
    var last = h('div', { class: 'inline-field' }, [h('span', { 'data-i18n': 'arrow.last_seconds' }),
      numberCtl('arrow.last_seconds', { min: 0.5, max: 600, step: 0.5, suffix: 'unit.seconds', aria: 'arrow.last_seconds' })]);
    when(last, function (d) { return d.arrow.mode === 'last'; });
    var custom = rangesCtl();
    when(custom, function (d) { return d.arrow.mode === 'custom'; });
    s.body.appendChild(field('arrow.duration', h('div', { class: 'stack' }, [seg('arrow.mode', [
      { value: 'entire', i18n: 'arrow.mode_entire' }, { value: 'first', i18n: 'arrow.mode_first' },
      { value: 'last', i18n: 'arrow.mode_last' }, { value: 'custom', i18n: 'arrow.mode_custom' }
    ], { cls: 'seg-4', aria: 'arrow.duration' }), first, last, custom]), { hint: 'arrow.timing_hint' }));
    var label = h('input', { class: 'input', type: 'text', maxlength: '40', spellcheck: 'false', 'data-i18n-placeholder': 'arrow.label_placeholder', 'data-i18n-aria': 'arrow.label' });
    label.addEventListener('input', function () { S.set('arrow.label', label.value); });
    bind('arrow.label', function (v) { if (document.activeElement !== label && label.value !== (v || '')) label.value = v || ''; });
    s.body.appendChild(field('arrow.label', label, { hint: 'arrow.label_hint' }));
    s.body.appendChild(field('arrow.style', seg('arrow.style', [
      { value: 'pill', i18n: 'arrow.style_pill' }, { value: 'box', i18n: 'arrow.style_box' },
      { value: 'bubble', i18n: 'arrow.style_bubble' }, { value: 'outline', i18n: 'arrow.style_outline' }
    ], { cls: 'seg-4', aria: 'arrow.style' })));
    var pulse = slider('arrow.pulse_speed', {
      min: 0.3, max: 4, step: 0.1, aria: 'arrow.pulse_speed',
      format: function (v) { return TC.t('arrow.pulse_value', { v: U.fmtNumber(v, 1) }); },
      ticks: [{ i18n: 'arrow.pulse_slow' }, { i18n: 'arrow.pulse_fast' }]
    });
    s.body.appendChild(field('arrow.pulse_speed', pulse.el, { chip: pulse.chip, hint: 'arrow.pulse_hint' }));
    s.body.appendChild(field('arrow.color', swatches('arrow.color', ARROW_COLORS, { aria: 'arrow.color' }), { hint: 'arrow.hint' }));
    return s.el;
  }

  function encoderOptions() {
    var enc = (sys && sys.encoders) || null;
    var picked = sys && sys.picked_encoder;
    var opts = [{ value: 'auto', label: TC.t(picked ? 'export.auto_picked' : 'export.auto', { encoder: picked ? TC.t('enc.' + picked) : '' }) }];
    ENCODERS.forEach(function (id) {
      var ok = enc ? !!enc[id] : true;
      opts.push({ value: id, label: TC.t('enc.' + id) + (enc && !ok ? ' — ' + TC.t('export.unavailable') : ''), disabled: enc ? !ok : false });
    });
    return opts;
  }

  function buildExport() {
    var s = section('export', 'sec.export');
    refs.encSelect = selectCtl('export.encoder', encoderOptions(), { aria: 'export.encoder' });
    refs.encHint = h('p', { class: 'hint' });
    s.body.appendChild(field('export.encoder', h('div', null, [refs.encSelect, refs.encHint])));
    s.body.appendChild(field('export.quality', seg('export.quality', [
      { value: 'standard', i18n: 'q.standard' }, { value: 'high', i18n: 'q.high' }, { value: 'max', i18n: 'q.max' }
    ], { aria: 'export.quality' }), { hint: 'export.quality_hint' }));
    return s.el;
  }

  function updateEncoderHint() {
    if (!refs.encHint) return;
    if (!sys) { refs.encHint.textContent = TC.t('export.detecting'); return; }
    var enc = sys.encoders || {};
    var ok = ENCODERS.filter(function (id) { return enc[id]; }).map(function (id) { return TC.t('enc.' + id); });
    refs.encHint.textContent = ok.length ? TC.t('export.available', { list: ok.join(', ') }) : '';
  }

  P.build = function (root) {
    var resetBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-i18n': 'panel.reset', 'data-i18n-title': 'panel.reset_title' });
    resetBtn.addEventListener('click', function () { TC.app.resetSettings(); });
    var head = h('div', { class: 'panel-head' }, [
      h('h2', { class: 'panel-title', 'data-i18n': 'panel.title' }),
      h('span', { class: 'save-state', id: 'panel-save-state', 'aria-live': 'polite' }),
      resetBtn
    ]);
    var scroll = h('div', { class: 'panel-scroll', id: 'panel-scroll' }, [
      buildProfile(), buildFormat(), buildAudio(), buildCaptions(), buildPreviewSection(),
      buildHeadline(), buildCut(), buildTransitions(), buildSpeed(), buildArrow(), buildExport()
    ]);
    root.textContent = '';
    root.appendChild(head);
    root.appendChild(scroll);
    updateEncoderHint();
    TC.i18n.onChange(function () {
      if (refs.encSelect) refs.encSelect.setOptions(encoderOptions());
      updateEncoderHint();
      if (S.isLoaded()) renderCarousel();
      refresh();
    });
  };

  P.setSystemInfo = function (info) {
    sys = info;
    if (refs.capFont) refs.capFont.setOptions(fontOptions());
    if (refs.emphFont) refs.emphFont.setOptions(fontOptions());
    if (refs.hlFont) refs.hlFont.setOptions([{ value: '', i18n: 'font.default' }].concat(fontOptions().slice(1)));
    if (refs.encSelect) refs.encSelect.setOptions(encoderOptions());
    updateEncoderHint();
    if (refs.transBtns && info && Array.isArray(info.transitions) && info.transitions.length) {
      TRANSITIONS.forEach(function (id) {
        var supported = info.transitions.indexOf(id) >= 0;
        refs.transBtns[id].btn.disabled = !supported;
        refs.transBtns[id].btn.title = supported ? '' : TC.t('trans.unsupported');
      });
    }
    if (S.isLoaded()) { renderCarousel(); refresh(); }
  };

  P.systemInfo = function () { return sys; };
  P.languages = function () { return LANGS.slice(); };
  P.languageName = function (code) {
    for (var i = 0; i < LANGS.length; i++) if (LANGS[i][0] === code) return LANGS[i][1] || TC.t('lang.auto');
    return String(code || '');
  };
  P.styleById = function (id) {
    var list = styleList();
    for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return null;
  };
})();
