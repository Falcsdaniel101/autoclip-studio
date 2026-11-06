(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  var U = TC.util;
  var h = U.h;

  var M = TC.settingsModal = {};
  var refs = {};
  var built = null;
  var activeTab = 'transcription';
  var renderers = [];
  var TABS = [
    ['transcription', 'settings.tab_transcription'],
    ['performance', 'settings.tab_performance'],
    ['general', 'settings.tab_general'],
    ['about', 'settings.tab_about']
  ];
  var ENCODERS = ['libx264', 'h264_amf', 'h264_nvenc', 'h264_qsv', 'h264_mf'];

  function st() { return TC.app.state; }
  function cfg() { return st().appConfig || {}; }

  function updateConfig(patch) {
    return TC.api.call('update_app_config', patch).then(function (c) {
      TC.app.setAppConfig(c);
      M.render();
      return c;
    }, function (err) {
      TC.ui.error(err, TC.t('settings.config_failed'));
      M.render();
      throw err;
    });
  }

  function onRender(fn) { renderers.push(fn); }

  function setLoading(btn, on) {
    btn.disabled = !!on;
    btn.classList.toggle('is-loading', !!on);
  }

  // ---------------------------------------------------------------- app-config controls

  function cfgSwitch(key, labelKey) {
    var inp = h('input', { type: 'checkbox', role: 'switch', class: 'switch-input' });
    inp.addEventListener('change', function () { var p = {}; p[key] = inp.checked; updateConfig(p).catch(function () {}); });
    onRender(function () { inp.checked = !!cfg()[key]; });
    return h('label', { class: 'switch' }, [inp, h('span', { class: 'switch-track' }, h('span', { class: 'switch-thumb' })), h('span', { class: 'switch-label', 'data-i18n': labelKey })]);
  }

  function cfgSelect(key, options, numeric, ariaKey) {
    var sel = h('select', { class: 'select', 'data-i18n-aria': ariaKey || null }, options.map(function (o) {
      return h('option', { value: String(o.value), 'data-i18n': o.i18n || null }, o.i18n ? null : o.label);
    }));
    sel.addEventListener('change', function () { var p = {}; p[key] = numeric ? Number(sel.value) : sel.value; updateConfig(p).catch(function () {}); });
    onRender(function () { if (cfg()[key] !== undefined) sel.value = String(cfg()[key]); });
    return sel;
  }

  function cfgNumber(key, min, max, ariaKey) {
    var inp = h('input', { type: 'number', class: 'input input-num', min: String(min), max: String(max), step: '1', 'data-i18n-aria': ariaKey || null });
    inp.addEventListener('change', function () {
      var v = parseInt(inp.value, 10);
      if (isNaN(v)) { inp.value = String(cfg()[key]); return; }
      v = U.clamp(v, min, max);
      inp.value = String(v);
      var p = {};
      p[key] = v;
      updateConfig(p).catch(function () {});
    });
    onRender(function () { if (document.activeElement !== inp && cfg()[key] !== undefined) inp.value = String(cfg()[key]); });
    return inp;
  }

  function cfgPath(key, placeholderKey, ariaKey, after) {
    var inp = h('input', { type: 'text', class: 'input mono', spellcheck: 'false', autocomplete: 'off', 'data-i18n-placeholder': placeholderKey, 'data-i18n-aria': ariaKey });
    var apply = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-i18n': 'common.apply' });
    var clear = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-i18n': 'settings.path_auto' });
    function save(value) {
      var p = {};
      p[key] = value.trim().replace(/^"(.*)"$/, '$1');
      setLoading(apply, true);
      updateConfig(p).then(function () {
        TC.ui.toast(TC.t('settings.saved'), 'success', { timeout: 2500 });
        if (after) return after();
      }).catch(function () {}).then(function () { setLoading(apply, false); });
    }
    apply.addEventListener('click', function () { save(inp.value); });
    clear.addEventListener('click', function () { inp.value = ''; save(''); });
    inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); save(inp.value); } });
    onRender(function () { if (document.activeElement !== inp) inp.value = cfg()[key] || ''; });
    return h('div', { class: 'path-row' }, [inp, apply, clear]);
  }

  function field(labelKey, control, hintKey, extraHint) {
    return h('div', { class: 'field' }, [
      labelKey ? h('div', { class: 'field-head' }, h('span', { class: 'field-label', 'data-i18n': labelKey })) : null,
      control,
      hintKey ? h('p', { class: 'hint', 'data-i18n': hintKey }) : null,
      extraHint || null
    ]);
  }

  // ---------------------------------------------------------------- transcription

  function modelLabel(m) {
    return m.id + ' · ' + U.fmtNumber(m.size_mb || 0) + ' MB' + (m.cached ? ' · ' + TC.t('settings.model_cached') : '');
  }

  M.renderModels = function () {
    if (!built) return;
    var models = st().models || [];
    var rec = null;
    models.forEach(function (m) { if (m.recommended) rec = m.id; });
    var sel = refs.modelSelect;
    var cur = cfg().whisper_model || 'auto';
    sel.textContent = '';
    sel.appendChild(h('option', { value: 'auto', text: TC.t(rec ? 'settings.model_auto_rec' : 'settings.model_auto', { model: rec || '' }) }));
    models.forEach(function (m) { sel.appendChild(h('option', { value: m.id, text: modelLabel(m) })); });
    if (!models.some(function (m) { return m.id === cur; }) && cur !== 'auto') sel.appendChild(h('option', { value: cur, text: cur }));
    sel.value = cur;

    var list = refs.modelList;
    list.textContent = '';
    if (!models.length) {
      list.appendChild(h('p', { class: 'hint', 'data-i18n': st().modelsError ? 'settings.models_error' : 'settings.models_loading' }));
      return;
    }
    models.forEach(function (m) {
      var prog = (st().modelProgress || {})[m.id] || (m.downloading ? { state: 'downloading', progress: typeof m.progress === 'number' ? m.progress : null } : null);
      var right;
      if (m.cached) {
        right = h('span', { class: 'pill pill-success' }, [U.icon('check', 12), h('span', { 'data-i18n': 'settings.model_cached' })]);
      } else if (prog && prog.state === 'downloading') {
        var p = typeof prog.progress === 'number' ? U.clamp(prog.progress, 0, 1) : null;
        right = h('div', { class: 'model-progress' }, [
          h('div', { class: 'progress progress-sm' + (p === null ? ' is-indeterminate' : '') }, h('div', { class: 'progress-bar', style: { width: p === null ? '35%' : (p * 100).toFixed(1) + '%' } })),
          h('span', { class: 'model-pct', text: p === null ? TC.t('settings.model_downloading') : Math.round(p * 100) + '%' })
        ]);
      } else {
        var dl = h('button', { type: 'button', class: 'btn btn-secondary btn-xs' }, [U.icon('download', 14), h('span', { 'data-i18n': 'settings.model_download' })]);
        dl.addEventListener('click', function () { TC.app.downloadModel(m.id); });
        right = h('div', { class: 'model-actions' }, [
          prog && prog.state === 'error' ? h('span', { class: 'model-err', text: prog.message || TC.t('settings.model_failed') }) : null, dl
        ]);
      }
      list.appendChild(h('div', { class: 'model-row' }, [
        h('div', { class: 'model-info' }, [
          h('span', { class: 'model-name', text: m.id }),
          m.recommended ? h('span', { class: 'pill pill-accent', 'data-i18n': 'settings.recommended_short' }) : null,
          h('span', { class: 'model-size', text: U.fmtNumber(m.size_mb || 0) + ' MB' })
        ]),
        right
      ]));
    });
  };

  function renderKey() {
    var k = st().apiKey;
    var el = refs.keyStatus;
    el.textContent = '';
    if (!k) { el.appendChild(h('span', { class: 'muted', 'data-i18n': 'settings.key_checking' })); return; }
    if (k.configured) {
      el.appendChild(h('span', { class: 'pill pill-success' }, [U.icon('check', 12), h('span', { 'data-i18n': 'settings.key_configured' })]));
      if (k.masked) el.appendChild(h('code', { class: 'key-mask', text: k.masked }));
    } else {
      el.appendChild(h('span', { class: 'pill', 'data-i18n': 'settings.key_missing' }));
    }
    refs.keyRemove.disabled = !k.configured;
  }

  function buildTranscription() {
    var pane = h('div', { class: 'pane-inner' });
    pane.appendChild(h('p', { class: 'pane-intro', 'data-i18n': 'settings.engine_intro' }));

    function engineRadio(value) {
      var r = h('input', { type: 'radio', name: 'tc-engine', value: value, class: 'radio-input' });
      r.addEventListener('change', function () {
        if (!r.checked) return;
        updateConfig({ engine: value }).then(function () {
          if (value === 'assemblyai' && !(st().apiKey && st().apiKey.configured)) TC.ui.toast(TC.t('settings.need_key'), 'warn');
        }).catch(function () {});
      });
      onRender(function () {
        r.checked = (cfg().engine || 'whisper') === value;
        r.closest('.engine-card').classList.toggle('is-active', r.checked);
      });
      return r;
    }

    refs.modelSelect = h('select', { class: 'select', 'data-i18n-aria': 'settings.model' });
    refs.modelSelect.addEventListener('change', function () { updateConfig({ whisper_model: refs.modelSelect.value }).catch(function () {}); });
    refs.modelList = h('div', { class: 'model-list' });
    var whisper = h('div', { class: 'engine-card' }, [
      h('label', { class: 'engine-head' }, [
        h('span', { class: 'radio' }, [null]),
        h('span', { class: 'engine-title', 'data-i18n': 'settings.whisper_title' }),
        h('span', { class: 'pill pill-accent', 'data-i18n': 'settings.recommended' })
      ]),
      h('p', { class: 'engine-desc', 'data-i18n': 'settings.whisper_desc' }),
      field('settings.model', refs.modelSelect, 'settings.model_hint'),
      refs.modelList
    ]);
    var whisperRadio = engineRadio('whisper');
    var wHead = whisper.querySelector('.radio');
    wHead.appendChild(whisperRadio);
    wHead.appendChild(h('span', { class: 'radio-dot' }));

    refs.keyStatus = h('div', { class: 'key-status', 'aria-live': 'polite' });
    refs.keyInput = h('input', { type: 'password', class: 'input mono', autocomplete: 'off', spellcheck: 'false', 'data-i18n-placeholder': 'settings.key_placeholder', 'data-i18n-aria': 'settings.key_label' });
    var reveal = h('button', { type: 'button', class: 'icon-btn', 'aria-pressed': 'false', 'data-i18n-aria': 'settings.key_show', 'data-i18n-title': 'settings.key_show' }, U.icon('eye', 16));
    reveal.addEventListener('click', function () {
      var show = refs.keyInput.type === 'password';
      refs.keyInput.type = show ? 'text' : 'password';
      reveal.setAttribute('aria-pressed', show ? 'true' : 'false');
    });
    refs.keyConfirm = h('input', { type: 'checkbox', class: 'check-input' });
    refs.keyError = h('p', { class: 'field-error', hidden: true });
    refs.keySave = h('button', { type: 'submit', class: 'btn btn-primary btn-sm', 'data-i18n': 'settings.key_save' });
    refs.keyRemove = h('button', { type: 'button', class: 'btn btn-ghost btn-sm btn-danger-text', 'data-i18n': 'settings.key_remove' });
    refs.keyInput.addEventListener('input', function () { refs.keyError.hidden = true; });
    refs.keyConfirm.addEventListener('change', function () { refs.keyError.hidden = true; });
    var keyForm = h('form', { class: 'stack key-form', autocomplete: 'off', novalidate: 'novalidate' });
    keyForm.addEventListener('submit', function (e) {
      e.preventDefault();
      if (refs.keySave.disabled) return;
      var key = refs.keyInput.value.trim();
      function fail(msgKey) { refs.keyError.textContent = TC.t(msgKey); refs.keyError.hidden = false; }
      if (!key) return fail('settings.key_empty');
      if (!refs.keyConfirm.checked) return fail('settings.key_confirm_required');
      setLoading(refs.keySave, true);
      TC.api.call('set_api_key', 'assemblyai', key, refs.keyConfirm.checked === true).then(function (res) {
        refs.keyInput.value = '';
        refs.keyConfirm.checked = false;
        st().apiKey = { configured: true, masked: res && res.masked };
        renderKey();
        TC.ui.toast(TC.t('settings.key_saved'), 'success');
      }, function (err) {
        refs.keyError.textContent = err.message || TC.t('error.unknown');
        refs.keyError.hidden = false;
        if (err.detail && TC.app.clientLog) TC.app.clientLog(String(err.detail), 'debug');
      }).then(function () { setLoading(refs.keySave, false); });
    });
    refs.keyRemove.addEventListener('click', function () {
      TC.ui.confirm({ title: TC.t('settings.key_remove_title'), message: TC.t('settings.key_remove_msg'), confirmText: TC.t('settings.key_remove'), danger: true }).then(function (ok) {
        if (!ok) return;
        TC.api.call('delete_api_key', 'assemblyai').then(function (res) {
          st().apiKey = { configured: false, masked: null };
          // R7: without a key the backend switches the engine back to Whisper; show what it actually uses now
          if (res && res.app_config) TC.app.setAppConfig(res.app_config);
          M.render();
          TC.ui.toast(TC.t('settings.key_removed'), 'success');
        }, function (err) { TC.ui.error(err); });
      });
    });
    var cloud = h('div', { class: 'engine-card' }, [
      h('label', { class: 'engine-head' }, [
        h('span', { class: 'radio' }),
        h('span', { class: 'engine-title', 'data-i18n': 'settings.cloud_title' }),
        h('span', { class: 'pill', 'data-i18n': 'settings.optional' })
      ]),
      h('p', { class: 'engine-desc', 'data-i18n': 'settings.cloud_desc' }),
      refs.keyStatus,
      keyForm
    ]);
    [
      h('div', { class: 'field' }, [
        h('div', { class: 'field-head' }, h('span', { class: 'field-label', 'data-i18n': 'settings.key_label' })),
        h('div', { class: 'input-group' }, [refs.keyInput, reveal])
      ]),
      h('label', { class: 'check-row' }, [h('span', { class: 'check' }, [refs.keyConfirm, h('span', { class: 'check-box' })]), h('span', { 'data-i18n': 'settings.key_confirm' })]),
      refs.keyError,
      h('div', { class: 'btn-row' }, [refs.keySave, refs.keyRemove])
    ].forEach(function (el) { keyForm.appendChild(el); });
    var cloudRadio = engineRadio('assemblyai');
    var cHead = cloud.querySelector('.radio');
    cHead.appendChild(cloudRadio);
    cHead.appendChild(h('span', { class: 'radio-dot' }));

    pane.appendChild(h('div', { class: 'engine-cards', role: 'radiogroup', 'data-i18n-aria': 'settings.engine' }, [whisper, cloud]));
    pane.appendChild(h('div', { class: 'settings-block' }, [
      field(null, cfgSwitch('fallback_to_local', 'settings.fallback'), 'settings.fallback_hint'),
      field(null, cfgSwitch('word_alignment', 'settings.word_alignment'), 'settings.word_alignment_hint'),
      h('div', { class: 'field-grid' }, [
        field('settings.timeout', h('div', { class: 'num-wrap' }, [cfgNumber('network_timeout_s', 5, 600, 'settings.timeout'), h('span', { class: 'num-suffix', 'data-i18n': 'unit.seconds' })])),
        field('settings.retries', cfgNumber('network_max_retries', 0, 10, 'settings.retries'))
      ])
    ]));
    return pane;
  }

  // ---------------------------------------------------------------- performance

  function buildPerformance() {
    var pane = h('div', { class: 'pane-inner' });
    var jobs = [{ value: 0, i18n: 'settings.auto' }];
    for (var i = 1; i <= 4; i++) jobs.push({ value: i, label: String(i) });
    var workers = [{ value: 0, i18n: 'settings.auto' }];
    for (var j = 1; j <= 8; j++) workers.push({ value: j, label: String(j) });
    refs.perfHint = h('p', { class: 'hint' });
    onRender(function () {
      var sys = st().sys;
      refs.perfHint.textContent = sys ? TC.t('settings.parallel_hint', { cpu: sys.cpu_count || '?', ram: U.fmtNumber(sys.ram_gb || 0, 1) }) : '';
    });
    pane.appendChild(h('div', { class: 'field-grid' }, [
      field('settings.parallel_jobs', cfgSelect('max_parallel_jobs', jobs, true, 'settings.parallel_jobs')),
      field('settings.ffmpeg_workers', cfgSelect('max_ffmpeg_workers', workers, true, 'settings.ffmpeg_workers'))
    ]));
    pane.appendChild(refs.perfHint);
    refs.ffStatus = h('div', { class: 'status-note' });
    onRender(function () {
      var sys = st().sys;
      var el = refs.ffStatus;
      el.textContent = '';
      if (!sys) { el.appendChild(h('span', { class: 'muted', 'data-i18n': 'settings.detecting' })); return; }
      var ff = sys.ffmpeg || {};
      if (ff.ok) {
        el.className = 'status-note is-ok';
        el.appendChild(U.icon('check', 14));
        el.appendChild(h('span', { title: ff.version || '', text: TC.t('settings.ffmpeg_ok', { version: U.shortVersion(ff.version) || '?', path: ff.path || '' }) }));
      } else {
        el.className = 'status-note is-error';
        el.appendChild(U.icon('warn', 14));
        el.appendChild(h('span', { 'data-i18n': 'settings.ffmpeg_missing' }));
      }
      if (ff.missing_filters && ff.missing_filters.length) {
        el.appendChild(h('div', { class: 'status-sub', text: TC.t('settings.missing_filters', { list: ff.missing_filters.join(', ') }) }));
      }
      if (ff.warning) el.appendChild(h('div', { class: 'status-sub', role: 'alert', text: ff.warning }));
    });
    refs.dfStatus = h('div', { class: 'status-note' });
    onRender(function () {
      var df = (st().sys && st().sys.deepfilter) || {};
      refs.dfStatus.textContent = '';
      if (df.warning) refs.dfStatus.appendChild(h('div', { class: 'status-sub', role: 'alert', text: df.warning }));
    });
    pane.appendChild(field('settings.ffmpeg_path', cfgPath('ffmpeg_path', 'settings.ffmpeg_placeholder', 'settings.ffmpeg_path', function () {
      return TC.app.loadSystemInfo(true);
    }), 'settings.ffmpeg_hint', refs.ffStatus));
    pane.appendChild(field('settings.deepfilter_path', cfgPath('deepfilter_path', 'settings.deepfilter_placeholder', 'settings.deepfilter_path', function () {
      return TC.app.loadSystemInfo(true);
    }), 'settings.deepfilter_hint', refs.dfStatus));
    return pane;
  }

  // ---------------------------------------------------------------- general

  function refreshCache() {
    refs.cacheSize.textContent = TC.t('settings.cache_measuring');
    TC.api.call('cache_size').then(function (res) {
      st().cacheBytes = res && res.bytes;
      refs.cacheSize.textContent = U.fmtBytes(st().cacheBytes || 0);
    }, function () { refs.cacheSize.textContent = '—'; });
  }

  function buildGeneral() {
    var pane = h('div', { class: 'pane-inner' });
    var lang = h('select', { class: 'select', 'data-i18n-aria': 'settings.ui_language' }, [
      h('option', { value: 'pt-BR', text: 'Português (Brasil)' }), h('option', { value: 'en', text: 'English' })
    ]);
    lang.addEventListener('change', function () {
      TC.app.setLang(lang.value);
      updateConfig({ ui_language: lang.value }).catch(function () {});
    });
    onRender(function () { lang.value = cfg().ui_language || TC.i18n.lang; });
    pane.appendChild(field('settings.ui_language', lang));
    var test = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-i18n': 'settings.test_sound' });
    test.addEventListener('click', function () { U.beep(); });
    pane.appendChild(field(null, h('div', { class: 'row-between' }, [cfgSwitch('play_done_sound', 'settings.done_sound'), test]), 'settings.done_sound_hint'));
    pane.appendChild(field(null, cfgSwitch('keep_cache', 'settings.keep_cache'), 'settings.keep_cache_hint'));
    pane.appendChild(h('div', { class: 'settings-block' }, [
      h('div', { class: 'field-head' }, h('span', { class: 'field-label', 'data-i18n': 'settings.capcut_section' })),
      field(null, cfgSwitch('capcut_auto', 'settings.capcut_auto'), 'settings.capcut_auto_hint'),
      field('settings.capcut_mcp_path', cfgPath('capcut_mcp_path', 'settings.capcut_mcp_placeholder', 'settings.capcut_mcp_path')),
      field('settings.capcut_template', cfgPath('capcut_template', 'settings.capcut_template_placeholder', 'settings.capcut_template'), 'settings.capcut_template_hint')
    ]));
    refs.cacheSize = h('strong', { class: 'cache-size', text: '—' });
    var refresh = h('button', { type: 'button', class: 'icon-btn', 'data-i18n-aria': 'settings.cache_refresh', 'data-i18n-title': 'settings.cache_refresh' }, U.icon('refresh', 16));
    refresh.addEventListener('click', refreshCache);
    var clear = h('button', { type: 'button', class: 'btn btn-danger btn-sm', 'data-i18n': 'settings.cache_clear' });
    clear.addEventListener('click', function () {
      if (st().busy) { TC.ui.toast(TC.t('settings.cache_busy'), 'warn'); return; }
      TC.ui.confirm({ title: TC.t('settings.cache_clear_title'), message: TC.t('settings.cache_clear_msg'), confirmText: TC.t('settings.cache_clear'), danger: true }).then(function (ok) {
        if (!ok) return;
        setLoading(clear, true);
        TC.api.call('clear_cache').then(function (res) {
          TC.ui.toast(TC.t('settings.cache_cleared', { size: U.fmtBytes((res && res.freed_bytes) || 0) }), 'success');
          refreshCache();
        }, function (err) { TC.ui.error(err); }).then(function () { setLoading(clear, false); });
      });
    });
    pane.appendChild(h('div', { class: 'field' }, [
      h('div', { class: 'field-head' }, h('span', { class: 'field-label', 'data-i18n': 'settings.cache' })),
      h('div', { class: 'cache-row' }, [h('span', { 'data-i18n': 'settings.cache_used' }), refs.cacheSize, refresh, h('span', { class: 'spacer' }), clear]),
      h('p', { class: 'hint', 'data-i18n': 'settings.cache_hint' })
    ]));
    return pane;
  }

  // ---------------------------------------------------------------- about

  function buildAbout() {
    var pane = h('div', { class: 'pane-inner' });
    refs.about = h('dl', { class: 'about-list' });
    var redetect = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-i18n': 'settings.redetect' });
    redetect.addEventListener('click', function () {
      setLoading(redetect, true);
      TC.app.loadSystemInfo(true).then(function () { setLoading(redetect, false); }, function () { setLoading(redetect, false); });
    });
    var diag = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-i18n': 'log.copy_diag' });
    diag.addEventListener('click', function () { TC.app.copyDiagnostic(diag); });
    onRender(function () {
      var dl = refs.about;
      var sys = st().sys;
      dl.textContent = '';
      function row(labelKey, value) {
        dl.appendChild(h('dt', { 'data-i18n': labelKey }));
        dl.appendChild(h('dd', null, value));
      }
      row('about.version', TC.t('app.name') + ' ' + (st().version || ''));
      row('about.author', 'Daniel Falcão');
      row('about.mode', TC.t(st().mode === 'browser' ? 'mode.browser' : 'mode.desktop') + (st().platform ? ' · ' + st().platform : ''));
      if (!sys) { row('about.ffmpeg', TC.t('settings.detecting')); return; }
      var ff = sys.ffmpeg || {};
      row('about.ffmpeg', ff.ok ? h('span', { title: ff.version || '', text: U.shortVersion(ff.version) || '?' }) : TC.t('settings.ffmpeg_missing'));
      if (ff.path) row('about.ffmpeg_path', h('code', { text: ff.path }));
      var enc = sys.encoders || {};
      row('about.encoders', h('div', { class: 'chips' }, ENCODERS.map(function (id) {
        return h('span', { class: 'pill ' + (enc[id] ? 'pill-success' : 'pill-muted'), title: TC.t(enc[id] ? 'about.available' : 'about.unavailable') }, [
          enc[id] ? U.icon('check', 12) : U.icon('x', 12), h('span', { text: id })
        ]);
      })));
      row('about.picked', sys.picked_encoder ? TC.t('enc.' + sys.picked_encoder) + ' (' + sys.picked_encoder + ')' : '—');
      row('about.cpu', String(sys.cpu_count || '?'));
      row('about.ram', U.fmtNumber(sys.ram_gb || 0, 1) + ' GB');
      if (sys.home_dir) row('about.home', h('code', { text: sys.home_dir }));
    });
    pane.appendChild(h('div', { class: 'about-brand' }, [
      h('div', { class: 'logo-mark logo-lg', 'aria-hidden': 'true' }),
      h('div', null, [
        h('div', { class: 'about-name', 'data-i18n': 'app.name' }),
        h('p', { class: 'hint', 'data-i18n': 'about.tagline' }),
        h('p', { class: 'about-signature' }, ['Made by ', h('strong', { text: 'Daniel Falcão' })])
      ])
    ]));
    pane.appendChild(refs.about);
    pane.appendChild(h('div', { class: 'btn-row' }, [redetect, diag]));
    return pane;
  }

  // ---------------------------------------------------------------- shell

  function selectTab(id, focus) {
    activeTab = id;
    refs.tabs.forEach(function (t) {
      var on = t.dataset.tab === id;
      t.classList.toggle('is-active', on);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.tabIndex = on ? 0 : -1;
      if (on && focus) t.focus();
    });
    refs.panes.forEach(function (p) { p.hidden = p.dataset.tab !== id; });
    if (id === 'general') refreshCache();
  }

  function build() {
    var builders = { transcription: buildTranscription, performance: buildPerformance, general: buildGeneral, about: buildAbout };
    refs.tabs = TABS.map(function (t) {
      var b = h('button', { type: 'button', class: 'tab', role: 'tab', 'aria-selected': 'false', 'aria-controls': 'spane-' + t[0], id: 'stab-' + t[0], dataset: { tab: t[0] }, 'data-i18n': t[1] });
      b.addEventListener('click', function () { selectTab(t[0]); });
      return b;
    });
    var nav = h('div', { class: 'tabs', role: 'tablist', 'aria-orientation': 'vertical' }, refs.tabs);
    nav.addEventListener('keydown', function (e) {
      var d = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
      if (!d) return;
      e.preventDefault();
      var idx = 0;
      TABS.forEach(function (t, i) { if (t[0] === activeTab) idx = i; });
      selectTab(TABS[(idx + d + TABS.length) % TABS.length][0], true);
    });
    refs.panes = TABS.map(function (t) {
      return h('div', { class: 'pane', role: 'tabpanel', id: 'spane-' + t[0], 'aria-labelledby': 'stab-' + t[0], dataset: { tab: t[0] }, hidden: true }, builders[t[0]]());
    });
    var close = h('button', { type: 'button', class: 'btn btn-primary', 'data-i18n': 'common.done' });
    var m = TC.ui.buildModal({ titleKey: 'settings.title', size: 'xl', body: h('div', { class: 'settings-layout' }, [nav, h('div', { class: 'panes' }, refs.panes)]), footer: [close] });
    close.addEventListener('click', function () { TC.ui.closeModal(m.modal); });
    built = m;
    TC.i18n.onChange(function () { M.render(); });
  }

  M.render = function () {
    if (!built) return;
    renderers.forEach(function (fn) { try { fn(); } catch (e) { console.error(e); } });
    M.renderModels();
    renderKey();
  };

  M.open = function (tab) {
    if (!built) build();
    selectTab(tab || activeTab);
    M.render();
    TC.ui.openModal(built.modal, { focus: '.tab.is-active' });
    TC.app.refreshModels();
    TC.api.call('api_key_status', 'assemblyai').then(function (res) {
      st().apiKey = res || { configured: false };
      renderKey();
    }, function () {
      st().apiKey = { configured: false };
      renderKey();
    });
  };

  M.isOpen = function () { return !!built && !built.modal.hidden; };

  // ================================================================ help modal

  var help = null;
  TC.helpModal = {
    open: function () {
      if (!help) {
        var steps = h('ol', { class: 'guide' }, [1, 2, 3, 4, 5, 6].map(function (n) {
          return h('li', null, [h('strong', { 'data-i18n': 'help.step' + n + '_title' }), h('p', { 'data-i18n': 'help.step' + n })]);
        }));
        var keys = [
          ['Ctrl + O', 'help.key_add'], ['Ctrl + Enter', 'help.key_process'], ['Ctrl + ,', 'help.key_settings'], ['F1', 'help.key_help'],
          ['Delete', 'help.key_remove'], ['← ↑ → ↓', 'help.key_nudge'], ['Shift + ← ↑ → ↓', 'help.key_nudge_big'],
          ['+ / −', 'help.key_scale'], ['[ / ]', 'help.key_width'], ['C', 'help.key_center'], ['Alt', 'help.key_nosnap'], ['Esc', 'help.key_esc']
        ];
        var table = h('table', { class: 'keys' }, h('tbody', null, keys.map(function (k) {
          return h('tr', null, [h('td', null, k[0].split(' + ').map(function (part, i) {
            return [i ? ' + ' : null, h('kbd', { text: part })];
          })), h('td', { 'data-i18n': k[1] })]);
        })));
        var close = h('button', { type: 'button', class: 'btn btn-primary', 'data-i18n': 'common.close' });
        help = TC.ui.buildModal({
          titleKey: 'help.title', size: 'lg',
          body: h('div', { class: 'help-layout' }, [
            h('section', null, [h('h3', { class: 'help-h', 'data-i18n': 'help.guide' }), steps]),
            h('section', null, [h('h3', { class: 'help-h', 'data-i18n': 'help.shortcuts' }), table,
              h('h3', { class: 'help-h', 'data-i18n': 'help.tips' }),
              h('ul', { class: 'tips' }, [1, 2, 3, 4].map(function (n) { return h('li', { 'data-i18n': 'help.tip' + n }); }))])
          ]),
          footer: [close]
        });
        close.addEventListener('click', function () { TC.ui.closeModal(help.modal); });
      }
      TC.ui.openModal(help.modal);
    }
  };
})();
