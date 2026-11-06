(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  var U = TC.util;
  var h = U.h;
  var $ = U.$;

  var A = TC.app = {};
  var state = A.state = {
    version: '',
    appConfig: {},
    folders: [],
    jobs: {},
    profiles: [],
    serverBusy: false,
    busy: false,
    platform: '',
    mode: TC.api.mode,
    sys: null,
    ffWarned: null,
    selected: {},
    batch: null,
    lastResult: null,
    connected: true,
    models: [],
    modelsError: false,
    modelProgress: {},
    apiKey: null,
    cacheBytes: null
  };

  var FINAL = { done: 1, failed: 1, cancelled: 1 };
  var EMPTY_FOLDER_RE = /nenhum v[ií]deo|no video/i;
  var SECTIONS = ['format', 'audio', 'captions', 'headline', 'cut', 'transitions', 'arrow', 'export'];
  var MAX_LOG = 2000;
  var rows = {};
  var lastSeq = 0;
  var catchingUp = false;
  var pollFails = 0;
  var tokenWarned = false;

  function t(key, vars) { return TC.t(key, vars); }

  function normKey(p) { return String(p || '').replace(/[\\/]+$/, '').replace(/\//g, '\\').toLowerCase(); }

  function progressOf(job) {
    var p = Number(job && job.progress) || 0;
    if (p > 1) p = p / 100;
    return U.clamp(p, 0, 1);
  }

  // ================================================================ language

  A.setLang = function (lang) {
    TC.i18n.setLang(lang);
    U.storage.set('lang', TC.i18n.lang);
    document.title = t('app.title');
  };

  function onLangChange() {
    document.title = t('app.title');
    renderFolders();
    updateProcessButton();
    updateStatus();
    updateOutputInfo();
    updateFooter();
    TC.panel.setProfiles(state.profiles);
  }

  // ================================================================ state

  A.setAppConfig = function (cfg) {
    if (!cfg || typeof cfg !== 'object') return;
    if (state.appConfig && cfg.output_dir !== state.appConfig.output_dir) state.outputDir = cfg.output_dir || '';
    state.appConfig = cfg;
    updateOutputInfo();
    updateFooter();
  };

  function applyState(st) {
    st = st || {};
    state.version = st.version || '';
    state.platform = st.platform || '';
    state.mode = TC.api.mode;
    if (typeof st.output_dir === 'string') state.outputDir = st.output_dir;
    state.capcut = st.capcut || state.capcut || null;
    $('#app-version').textContent = state.version ? 'v' + state.version : '';
    A.setAppConfig(st.app_config || {});
    if (state.appConfig.ui_language && state.appConfig.ui_language !== TC.i18n.lang) A.setLang(state.appConfig.ui_language);
    TC.settings.load(st.settings || {});
    setProfiles(st.profiles || [], state.appConfig.last_profile);
    (st.jobs || []).forEach(function (j) { if (j && j.id) state.jobs[j.id] = j; });
    setFolders(st.folders || []);
    state.serverBusy = !!st.busy;
    var active = Object.keys(state.jobs).filter(function (id) { return !FINAL[state.jobs[id].state]; });
    state.batch = active.length ? { ids: {} } : null;
    active.forEach(function (id) { state.batch.ids[id] = 1; });
    recomputeBusy(true);
    updateFooter();
  }

  function setProfiles(list, current) {
    state.profiles = Array.isArray(list) ? list.slice().sort(function (a, b) { return a.localeCompare(b); }) : [];
    TC.panel.setProfiles(state.profiles, current);
    renderFolders();
  }

  function refreshProfiles(result, select) {
    if (Array.isArray(result)) { setProfiles(result, select); return Promise.resolve(); }
    if (result && Array.isArray(result.profiles)) { setProfiles(result.profiles, select); return Promise.resolve(); }
    return TC.api.call('list_profiles').then(function (list) { setProfiles(list, select); }, function (err) { TC.ui.error(err); });
  }

  // ---------------------------------------------------------------- live refresh ("state" events)
  // Any client (this window, another window, the MCP server) changes the backend; every mutation publishes
  // {type: "state", what}. We re-read get_state and apply only the parts that changed, never over local edits.

  var refresh = { want: {}, timer: null, running: false };
  var folderEpoch = 0;
  var folderOpsPending = 0;

  function scheduleRefresh(what, delay) {
    TC.logic.refreshWhat(what).forEach(function (w) { refresh.want[w] = 1; });
    if (refresh.timer || refresh.running) return;
    refresh.timer = setTimeout(runRefresh, delay === undefined ? 120 : delay);
  }
  A.refreshState = function () { scheduleRefresh('all', 0); };

  function runRefresh() {
    refresh.timer = null;
    var want = refresh.want;
    refresh.want = {};
    if (U.isEmpty(want)) return;
    refresh.running = true;
    var seenSettings = TC.settings.editVersion();
    var seenFolders = folderEpoch;
    var retryDelay = 120;
    TC.api.call('get_state').then(function (st) {
      var parts = TC.logic.refreshParts(want);
      if (parts.settings) {
        if (!TC.settings.applyRemote(st.settings, seenSettings)) { refresh.want.settings = 1; retryDelay = 500; }
      }
      if (parts.app_config) {
        A.setAppConfig(st.app_config || {});
        if (state.appConfig.ui_language && state.appConfig.ui_language !== TC.i18n.lang) A.setLang(state.appConfig.ui_language);
        TC.settingsModal.render();
      }
      if (parts.profiles) setProfiles(st.profiles || []);
      if (parts.folders) {
        if (TC.logic.folderSnapshotUsable(seenFolders, folderEpoch, folderOpsPending)) setFolders(st.folders || []);
        else { refresh.want.folders = 1; retryDelay = 300; }
      }
      if (parts.jobs) mergeJobs(st.jobs || []);
      if (typeof st.busy === 'boolean' && parts.jobs) { state.serverBusy = st.busy; recomputeBusy(false); }
    }, function () {
      Object.keys(want).forEach(function (w) { refresh.want[w] = 1; });
      retryDelay = 2000;
    }).then(function () {
      refresh.running = false;
      if (!U.isEmpty(refresh.want) && !refresh.timer) refresh.timer = setTimeout(runRefresh, retryDelay);
    });
  }

  function mergeJobs(list) {
    list.forEach(function (j) {
      if (!j || !j.id) return;
      if (TC.logic.jobMergeAction(state.jobs[j.id], j) === 'update') upsertJob(j, true);
    });
  }

  // ================================================================ folders

  function setFolders(list) {
    if (!Array.isArray(list)) return;
    state.folders = list;
    var keep = {};
    state.folders.forEach(function (f) { keep[f.path] = 1; });
    Object.keys(state.selected).forEach(function (p) { if (!keep[p]) delete state.selected[p]; });
    renderFolders();
    TC.preview.setFolders(state.folders);
    updateProcessButton();
    updateStatus();
  }

  // Folder mutations run one at a time, in the order the user made them (a headline typed and then a profile
  // picked can't reach the backend reversed); flushFolderEdits() resolves once all of them are stored.
  var folderChain = Promise.resolve();

  function folderOp(fn) {
    folderEpoch++;
    folderOpsPending++;
    var p = folderChain.then(fn);
    folderChain = p.then(done, done);
    function done() { folderOpsPending--; }
    return p;
  }

  // R9: the backend reports status ok | empty | missing | unreadable; only the last two are real read errors
  function folderKind(f) {
    if (f.status) return f.status === 'ok' ? 'ok' : f.status === 'empty' ? 'empty' : 'error';
    if (typeof f.takes === 'number' && f.takes > 0 && !f.error) return 'ok';
    if (f.takes === 0 && (!f.error || EMPTY_FOLDER_RE.test(f.error))) return 'empty';
    if (f.error) return 'error';
    return 'ok';
  }

  function processable(f) { return folderKind(f) === 'ok'; }

  function latestJobFor(path) {
    var key = normKey(path);
    var best = null;
    Object.keys(state.jobs).forEach(function (id) {
      var j = state.jobs[id];
      if (normKey(j.folder) !== key) return;
      if (!best || (j.created || 0) >= (best.created || 0)) best = j;
    });
    return best;
  }

  function autosize(ta) {
    if (!ta.isConnected) { requestAnimationFrame(function () { if (ta.isConnected) autosize(ta); }); return; }
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight + 2, 120) + 'px';
  }

  function setFolderOption(path, opts) {
    return folderOp(function () { return TC.api.call('set_folder_options', path, opts); }).then(function (folders) {
      setFolders(folders);
      return folders;
    }, function (err) {
      TC.ui.error(err);
      scheduleRefresh('folders');
      return null;
    });
  }

  A.setFolderOption = setFolderOption;

  function flushFolderEdits() {
    Object.keys(rows).forEach(function (p) {
      if (rows[p].saveHeadline.pending()) rows[p].saveHeadline.flush();
      if (rows[p].saveEmph.pending()) rows[p].saveEmph.flush();
    });
    return folderChain;
  }

  // per-folder emphasis words live in the folder overrides (captions.emphasis_words; a list replaces the global one)
  function folderEmphasis(f) {
    var c = f && f.overrides && f.overrides.captions;
    return c && Array.isArray(c.emphasis_words) ? c.emphasis_words : [];
  }

  function folderStyleHasEmphasis(f) {
    var c = f && f.overrides && f.overrides.captions;
    var style = (c && c.style) || (f && f.profile && f.effective_style) || TC.settings.get('captions.style');
    var st = TC.panel.styleById(style);
    return !!(st && st.controls && st.controls.emphasis);
  }

  function updateEmphasisField(r) {
    var f = r.folder;
    var words = folderEmphasis(f);
    r.emphWrap.hidden = !(words.length || folderStyleHasEmphasis(f));
    if (document.activeElement === r.emph || r.saveEmph.pending()) return;
    if (JSON.stringify(TC.panel.parseWords(r.emph.value)) !== JSON.stringify(words)) r.emph.value = words.join(', ');
  }

  // Everything the user typed (panel settings, per-folder headline/profile/language) is stored before a job starts.
  A.flushEdits = function () {
    return Promise.all([TC.settings.flush(), flushFolderEdits()]);
  };

  function iconButton(icon, labelKey, onClick, cls) {
    var b = h('button', { type: 'button', class: 'btn btn-xs ' + (cls || 'btn-ghost'), 'data-i18n-title': labelKey }, [U.icon(icon, 14), h('span', { 'data-i18n': labelKey })]);
    b.addEventListener('click', onClick);
    return b;
  }

  function overrideSections(f) {
    var o = f && f.overrides;
    if (!o || typeof o !== 'object') return [];
    return SECTIONS.filter(function (k) { return o[k] && typeof o[k] === 'object' && !U.isEmpty(o[k]); });
  }

  A.clearFolderOverrides = function (path) {
    var f = null;
    state.folders.forEach(function (x) { if (x.path === path) f = x; });
    var name = f ? (f.name || path) : path;
    return TC.ui.confirm({
      title: t('folders.overrides_clear_title'), message: t('folders.overrides_clear_msg', { name: name }),
      confirmText: t('folders.overrides_clear')
    }).then(function (ok) {
      if (!ok) return null;
      return setFolderOption(path, { overrides: {} }).then(function (folders) {
        if (folders) TC.ui.toast(t('folders.overrides_cleared', { name: name }), 'success', { timeout: 2500 });
      });
    });
  };

  function buildRow(path) {
    var r = { path: path, savedHeadline: null };
    r.check = h('input', { type: 'checkbox', class: 'check-input' });
    r.check.addEventListener('change', function () {
      if (r.check.checked) state.selected[path] = 1; else delete state.selected[path];
      r.el.classList.toggle('is-selected', r.check.checked);
      updateSelectionUI();
    });
    r.name = h('span', { class: 'folder-name' });
    r.takes = h('span', { class: 'badge' });
    r.overrides = h('span', { class: 'badge badge-accent', hidden: true });
    r.overridesClear = h('button', { type: 'button', class: 'link-btn', 'data-i18n': 'folders.overrides_clear', hidden: true });
    r.overridesClear.addEventListener('click', function () { A.clearFolderOverrides(path); });
    // "Preservar cenas": opens the review of the scenes no silence rule may cut (js/scenes-panel.js)
    r.protectLabel = h('span');
    r.protect = h('button', { type: 'button', class: 'scene-row-btn', 'data-i18n-title': 'scenes.row_title' }, [U.icon('shield', 13), r.protectLabel]);
    r.protect.addEventListener('click', function () { if (r.folder) TC.scenes.open(r.folder); });
    r.pathEl = h('span', { class: 'folder-path' });
    r.lang = h('select', { class: 'select select-sm folder-lang', 'data-i18n-aria': 'folders.language' });
    r.lang.addEventListener('change', function () { setFolderOption(path, { language: r.lang.value }); });
    r.profile = h('select', { class: 'select select-sm folder-profile', 'data-i18n-aria': 'folders.profile', 'data-i18n-title': 'folders.profile' });
    r.profile.addEventListener('change', function () { setFolderOption(path, { profile: r.profile.value }); });
    r.headline = h('textarea', { class: 'input input-sm folder-headline', rows: '1', maxlength: '500', spellcheck: 'true', 'data-i18n-placeholder': 'folders.headline_placeholder', 'data-i18n-aria': 'folders.headline' });
    r.saveHeadline = U.debounce(function () {
      var v = r.headline.value;
      var value = v.trim() ? v : null;
      if (value === r.savedHeadline) return folderChain;
      r.savedHeadline = value;
      return setFolderOption(path, { headline_text: value });
    }, 600);
    r.headline.addEventListener('input', function () { autosize(r.headline); updateHeadlineState(r); r.saveHeadline(); });
    r.headline.addEventListener('blur', function () { r.saveHeadline.flush(); });
    r.headlineNote = h('div', { class: 'row-note row-note-muted', 'data-i18n': 'folders.headline_disabled_note', hidden: true });
    r.emph = h('input', {
      type: 'text', class: 'input input-sm folder-emph', spellcheck: 'false', autocomplete: 'off', maxlength: '2000',
      'data-i18n-placeholder': 'folders.emphasis_placeholder', 'data-i18n-aria': 'folders.emphasis', 'data-i18n-title': 'folders.emphasis_hint'
    });
    r.saveEmph = U.debounce(function () {
      var list = TC.panel.parseWords(r.emph.value);
      if (JSON.stringify(list) === JSON.stringify(folderEmphasis(r.folder))) return folderChain;
      var ov = U.clone((r.folder && r.folder.overrides) || {});
      var cap = ov.captions && typeof ov.captions === 'object' ? ov.captions : {};
      if (list.length) cap.emphasis_words = list; else delete cap.emphasis_words;
      if (U.isEmpty(cap)) delete ov.captions; else ov.captions = cap;
      return setFolderOption(path, { overrides: ov });
    }, 600);
    r.emph.addEventListener('input', function () { r.saveEmph(); });
    r.emph.addEventListener('blur', function () { r.saveEmph.flush(); });
    r.emphWrap = h('label', { class: 'folder-emph-wrap', hidden: true }, [
      h('span', { class: 'folder-opt-label', 'data-i18n': 'folders.emphasis_short' }), r.emph
    ]);
    r.folderNote = h('div', { class: 'row-note', hidden: true });
    r.jobMsg = h('div', { class: 'row-note', hidden: true });
    r.capcutMsg = h('div', { class: 'row-note capcut-note', hidden: true, 'aria-live': 'polite' });
    r.status = h('div', { class: 'job-status' });
    r.actions = h('div', { class: 'row-actions' });
    r.barFill = h('div', { class: 'row-progress-bar' });
    r.bar = h('div', { class: 'row-progress', hidden: true }, r.barFill);
    r.el = h('div', { class: 'folder-row', role: 'listitem' }, [
      h('label', { class: 'check' }, [r.check, h('span', { class: 'check-box' })]),
      h('div', { class: 'folder-main' }, [
        h('div', { class: 'folder-line' }, [h('span', { class: 'folder-ico' }, U.icon('folder', 18)), r.name, r.takes, r.overrides, r.overridesClear, r.status]),
        r.pathEl, r.jobMsg, r.capcutMsg, r.folderNote
      ]),
      h('div', { class: 'folder-side' }, [
        h('label', { class: 'folder-opt' }, [h('span', { class: 'folder-opt-label', 'data-i18n': 'folders.language_short' }), r.lang]),
        h('label', { class: 'folder-opt' }, [h('span', { class: 'folder-opt-label', 'data-i18n': 'folders.profile_short' }), r.profile])
      ]),
      h('div', { class: 'folder-headline-wrap' }, [r.headline, r.headlineNote, r.emphWrap]),
      r.actions,
      r.bar
    ]);
    return r;
  }

  function updateHeadlineState(r) {
    var on = !!TC.settings.get('headline.enabled');
    r.headline.classList.toggle('is-muted', !on);
    r.headline.title = t(on ? 'folders.headline_hint' : 'folders.headline_disabled');
    r.headlineNote.hidden = on || !r.headline.value.trim();
  }

  function inheritedLanguage(f) {
    if (!f.language && f.effective_language) return TC.panel.languageName(f.effective_language);
    if (f.profile) return t('folders.lang_from_profile', { name: f.profile });
    return TC.panel.languageName(TC.settings.get('audio.language'));
  }

  function fillLanguageSelect(sel, f) {
    var value = typeof f.language === 'string' ? f.language : '';
    var inherited = inheritedLanguage(f);
    var key = value + '|' + inherited + '|' + TC.i18n.lang;
    sel.title = t('folders.language_title', { lang: inherited });
    if (sel.dataset.key === key) { if (sel.value !== value) sel.value = value; return; }
    sel.dataset.key = key;
    sel.textContent = '';
    sel.appendChild(h('option', { value: '', text: t('folders.lang_global', { lang: inherited }) }));
    var known = false;
    TC.panel.languages().forEach(function (l) {
      if (l[0] === value) known = true;
      sel.appendChild(h('option', { value: l[0], text: l[1] || t('lang.auto') }));
    });
    if (value && !known) sel.appendChild(h('option', { value: value, text: value }));
    sel.value = value;
  }

  function updateFolderAux() {
    Object.keys(rows).forEach(function (p) {
      var r = rows[p];
      updateHeadlineState(r);
      if (r.folder && document.activeElement !== r.lang) fillLanguageSelect(r.lang, r.folder);
      if (r.folder) updateEmphasisField(r);
    });
  }

  function fillProfileSelect(sel, value) {
    sel.textContent = '';
    sel.appendChild(h('option', { value: '', text: t('folders.profile_global') }));
    state.profiles.forEach(function (p) { sel.appendChild(h('option', { value: p, text: p })); });
    if (value && state.profiles.indexOf(value) < 0) sel.appendChild(h('option', { value: value, text: t('folders.profile_missing', { name: value }) }));
    sel.value = value || '';
  }

  function updateRow(r, f) {
    r.folder = f;
    var name = f.name || f.path.split(/[\\/]/).filter(Boolean).pop() || f.path;
    r.name.textContent = name;
    r.name.title = f.path;
    r.pathEl.textContent = U.middleEllipsis(f.path, 84);
    r.pathEl.title = f.path;
    r.check.checked = !!state.selected[f.path];
    r.check.setAttribute('aria-label', t('folders.select_one', { name: name }));
    r.el.classList.toggle('is-selected', r.check.checked);
    var kind = folderKind(f);
    r.el.dataset.folder = kind;
    r.folderNote.hidden = true;
    if (kind === 'empty') {
      r.takes.textContent = t('folders.no_takes');
      r.takes.className = 'badge badge-warn';
      r.folderNote.textContent = t('folders.empty_note');
      r.folderNote.className = 'row-note row-note-muted';
      r.folderNote.hidden = false;
    } else if (kind === 'error') {
      r.takes.textContent = t('folders.unreadable');
      r.takes.className = 'badge badge-error';
      r.folderNote.textContent = f.error || '';
      r.folderNote.className = 'row-note row-note-error';
      r.folderNote.hidden = !f.error;
    } else if (typeof f.takes === 'number') {
      r.takes.textContent = t(f.takes === 1 ? 'folders.takes_one' : 'folders.takes_other', { n: f.takes });
      r.takes.className = 'badge';
    } else {
      r.takes.textContent = '';
      r.takes.className = 'badge';
    }
    var nProtected = TC.scenes.count(f);
    r.protect.hidden = kind !== 'ok' && !nProtected;
    r.protect.classList.toggle('has-protected', nProtected > 0);
    r.protectLabel.textContent = nProtected ? t(nProtected === 1 ? 'scenes.row_one' : 'scenes.row_other', { n: nProtected }) : t('scenes.row_none');
    var secs = overrideSections(f);
    r.overrides.hidden = r.overridesClear.hidden = !secs.length;
    if (secs.length) {
      r.overrides.textContent = t('folders.overrides');
      r.overrides.title = t('folders.overrides_title', { list: secs.map(function (k) { return t('sec.' + k); }).join(', ') });
    }
    if (document.activeElement !== r.profile) fillProfileSelect(r.profile, f.profile || '');
    if (document.activeElement !== r.lang) fillLanguageSelect(r.lang, f);
    var hv = typeof f.headline_text === 'string' ? f.headline_text : '';
    if (!r.saveHeadline.pending()) r.savedHeadline = hv.trim() ? hv : null;
    if (document.activeElement !== r.headline && !r.saveHeadline.pending() && r.headline.value !== hv) {
      r.headline.value = hv;
      autosize(r.headline);
    }
    updateHeadlineState(r);
    updateEmphasisField(r);
    renderRowJob(r, f, latestJobFor(f.path));
  }

  function chip(cls, text, title) {
    return h('span', { class: 'chip chip-' + cls, title: title || null }, [h('span', { class: 'chip-dot' }), h('span', { text: text })]);
  }

  function stageLabel(stage) {
    var key = 'stage.' + (stage || 'queued');
    return TC.i18n.has(key) ? t(key) : String(stage || '');
  }

  function kindLabel(kind) {
    var key = 'kind.' + (kind || 'internal');
    return TC.i18n.has(key) ? t(key) : String(kind || '');
  }

  function renderRowJob(r, f, job) {
    r.status.textContent = '';
    r.actions.textContent = '';
    r.actions.appendChild(r.protect);
    r.jobMsg.hidden = true;
    r.jobMsg.className = 'row-note';
    r.capcutMsg.hidden = true;
    r.capcutMsg.textContent = '';
    r.bar.hidden = true;
    r.el.dataset.state = job ? job.state : 'idle';
    var processBtn = function (labelKey) {
      var b = iconButton('play', labelKey, function () { A.startProcessing([f.path]); });
      b.disabled = !processable(f);
      return b;
    };
    if (!job) {
      r.actions.appendChild(processBtn('folders.process_one'));
      return;
    }
    var p = progressOf(job);
    switch (job.state) {
      case 'queued':
        r.status.appendChild(chip('queued', t('job.queued')));
        r.actions.appendChild(iconButton('x', 'job.cancel', function () { A.cancelJob(job.id); }));
        break;
      case 'running':
        r.status.appendChild(chip('running', t('job.running', { pct: Math.round(p * 100), stage: stageLabel(job.stage) })));
        r.actions.appendChild(iconButton('x', 'job.cancel', function () { A.cancelJob(job.id); }));
        r.bar.hidden = false;
        r.barFill.style.width = (p * 100).toFixed(1) + '%';
        if (job.message) { r.jobMsg.textContent = job.message; r.jobMsg.hidden = false; }
        break;
      case 'done':
        r.status.appendChild(chip('done', t('job.done'), job.output || ''));
        var kept = job.stats && job.stats.preserved_scenes;
        if (kept > 0) {
          r.status.appendChild(chip('preserved', t(kept === 1 ? 'scenes.job_one' : 'scenes.job_other', { n: kept }),
            t('scenes.job_title', { s: U.fmtNumber(job.stats.preserved_s || 0, 1) })));
        }
        if (job.output) r.actions.appendChild(iconButton('open', 'job.open', function () { A.openPath(job.output); }, 'btn-secondary'));
        if (job.report) r.actions.appendChild(iconButton('file', 'job.report', function () { A.openPath(job.report); }));
        renderCapcut(r, job);
        r.actions.appendChild(processBtn('job.reprocess'));
        if (job.warnings && job.warnings.length) {
          r.jobMsg.textContent = t('job.warnings', { n: job.warnings.length }) + ' ' + job.warnings[0];
          r.jobMsg.className = 'row-note row-note-warn';
          r.jobMsg.hidden = false;
        }
        break;
      case 'failed':
        var err = job.error || {};
        r.status.appendChild(chip('failed', t('job.failed', { kind: kindLabel(err.kind) })));
        r.actions.appendChild(iconButton('retry', 'job.retry', function () { A.retryJob(job.id); }, 'btn-secondary'));
        r.jobMsg.textContent = err.message || job.message || t('error.unknown');
        r.jobMsg.className = 'row-note row-note-error';
        r.jobMsg.hidden = false;
        break;
      case 'cancelled':
        r.status.appendChild(chip('cancelled', t('job.cancelled')));
        r.actions.appendChild(iconButton('retry', 'job.retry', function () { A.retryJob(job.id); }));
        break;
      default:
        r.status.appendChild(chip('queued', String(job.state || '')));
    }
  }

  // ---- optional "Editar no CapCut" (backend: takecut/capcut.py). CapCut has no deep link: we open the app and say
  // which project to pick in its list.
  function capcutInfo() {
    var tip = [t('capcut.info_title'), t('capcut.info_editable'), t('capcut.info_not_editable'), t('capcut.info_open')].join('\n');
    return h('span', { class: 'capcut-info', tabindex: '0', role: 'img', title: tip, 'aria-label': tip }, U.icon('info', 14));
  }

  function capcutNote(r, text, cls) {
    r.capcutMsg.textContent = text;
    r.capcutMsg.className = 'row-note capcut-note' + (cls ? ' ' + cls : '');
    r.capcutMsg.hidden = !text;
  }

  function renderCapcut(r, job) {
    var cc = job.capcut || null;
    var avail = state.capcut ? state.capcut.available !== false : true;
    var st = cc ? cc.state : (avail ? 'none' : 'hidden');
    var wrap = h('span', { class: 'capcut-ctl', 'data-capcut': st });
    var btn;
    switch (st) {
      case 'hidden':
        return;
      case 'preparing':
        btn = h('button', { type: 'button', class: 'btn btn-xs btn-ghost is-loading', disabled: 'disabled' }, [h('span', { class: 'spinner' }), h('span', { 'data-i18n': 'capcut.preparing' })]);
        wrap.appendChild(btn);
        break;
      case 'ready':
        btn = iconButton('open', 'capcut.edit', function () { A.openInCapcut(job.id); }, 'btn-secondary');
        wrap.appendChild(btn);
        if (cc.project) btn.title = t('capcut.ready_title', { name: cc.project });
        break;
      case 'waiting_capcut_closed':
        wrap.appendChild(h('span', { class: 'chip chip-queued' }, [h('span', { class: 'chip-dot' }), h('span', { 'data-i18n': 'capcut.close_to_prepare' })]));
        wrap.appendChild(iconButton('retry', 'capcut.retry', function () { A.prepareCapcut(job.id); }));
        capcutNote(r, t(cc.auto_retry ? 'capcut.waiting_auto' : 'capcut.waiting_manual'), 'row-note-warn');
        break;
      case 'failed':
        wrap.appendChild(iconButton('retry', 'capcut.retry', function () { A.prepareCapcut(job.id); }));
        capcutNote(r, t('capcut.failed') + (cc.error ? ': ' + cc.error : ''), 'row-note-error');
        break;
      case 'unavailable':
        capcutNote(r, t('capcut.unavailable') + (cc.reason ? ': ' + cc.reason : ''), 'row-note-muted');
        wrap.appendChild(capcutInfo());
        r.actions.appendChild(wrap);
        return;
      default:
        wrap.appendChild(iconButton('open', 'capcut.edit', function () { A.prepareCapcut(job.id); }, 'btn-secondary'));
    }
    wrap.appendChild(capcutInfo());
    r.actions.appendChild(wrap);
  }

  function renderFolders() {
    var listEl = $('#folder-list');
    if (!listEl) return;
    var seen = {};
    state.folders.forEach(function (f, idx) {
      var r = rows[f.path] || (rows[f.path] = buildRow(f.path));
      seen[f.path] = 1;
      updateRow(r, f);
      if (listEl.children[idx] !== r.el) listEl.insertBefore(r.el, listEl.children[idx] || null);
    });
    Object.keys(rows).forEach(function (p) {
      if (!seen[p]) {
        if (rows[p].saveHeadline.pending()) rows[p].saveHeadline.cancel();
        if (rows[p].el.parentNode) rows[p].el.parentNode.removeChild(rows[p].el);
        delete rows[p];
      }
    });
    var n = state.folders.length;
    $('#folders-empty').hidden = n > 0;
    listEl.hidden = n === 0;
    $('#folders-count').textContent = n ? t(n === 1 ? 'folders.count_one' : 'folders.count_other', { n: n }) : '';
    $('#btn-clear-folders').disabled = n === 0;
    $('#btn-rescan').disabled = n === 0;
    updateSelectionUI();
  }

  function updateSelectionUI() {
    var n = Object.keys(state.selected).length;
    var total = state.folders.length;
    var all = $('#folders-select-all');
    all.checked = total > 0 && n === total;
    all.indeterminate = n > 0 && n < total;
    all.disabled = total === 0;
    var rm = $('#btn-remove-selected');
    rm.disabled = n === 0;
    $('#btn-remove-label').textContent = n ? t('folders.remove_n', { n: n }) : t('folders.remove');
  }

  function renderRowsForJob(job) {
    var key = normKey(job.folder);
    state.folders.forEach(function (f) {
      if (normKey(f.path) === key && rows[f.path]) renderRowJob(rows[f.path], f, latestJobFor(f.path));
    });
  }

  // ================================================================ folder actions

  function cleanPath(p) {
    return p.trim().replace(/^["']+|["']+$/g, '').trim();
  }

  function addPaths(paths) {
    if (!paths.length) return Promise.resolve();
    var before = state.folders.length;
    return folderOp(function () { return TC.api.call('add_folders', paths); }).then(function (folders) {
      setFolders(folders);
      var added = state.folders.length - before;
      if (added > 0) TC.ui.toast(t(added === 1 ? 'folders.added_one' : 'folders.added_other', { n: added }), 'success', { timeout: 2500 });
      else TC.ui.toast(t('folders.none_added'), 'info');
    }, function (err) { TC.ui.error(err); });
  }

  function promptFolder() {
    return TC.ui.prompt({
      title: t('folders.add_dialog_title'),
      message: t(state.mode === 'browser' ? 'folders.add_browser_msg' : 'folders.add_manual_msg'),
      input: { label: t('folders.path_label'), placeholder: t('folders.path_placeholder'), hint: t('folders.path_hint') },
      confirmText: t('folders.add')
    }).then(function (v) {
      if (!v) return;
      return addPaths(v.split(/[\r\n;]+/).map(cleanPath).filter(Boolean));
    });
  }

  A.addFolder = function () {
    if (!TC.native.available()) { promptFolder(); return; }
    var btn = $('#btn-add-folder');
    btn.disabled = true;
    TC.native.pickFolders().then(function (paths) {
      if (paths.length) return addPaths(paths);
    }, function (err) {
      if (err.code === 'dialog_unavailable') return promptFolder();
      TC.ui.error(err);
    }).then(function () { btn.disabled = false; });
  };

  A.removeSelected = function () {
    var paths = Object.keys(state.selected);
    if (!paths.length) return;
    folderOp(function () { return TC.api.call('remove_folders', paths); }).then(function (folders) {
      paths.forEach(function (p) { delete state.selected[p]; });
      setFolders(folders);
    }, function (err) { TC.ui.error(err); });
  };

  A.clearFolders = function () {
    if (!state.folders.length) return;
    TC.ui.confirm({ title: t('folders.clear_title'), message: t('folders.clear_msg', { n: state.folders.length }), confirmText: t('folders.clear'), danger: true }).then(function (ok) {
      if (!ok) return;
      folderOp(function () { return TC.api.call('clear_folders'); }).then(function (folders) {
        state.selected = {};
        setFolders(folders);
      }, function (err) { TC.ui.error(err); });
    });
  };

  // R2: folders change on disk while they are listed (takes copied in later, files deleted): re-count them when the
  // user comes back to the window and on demand.
  var lastRescan = 0;
  A.rescanFolders = function (manual) {
    if (!state.folders.length) return Promise.resolve();
    var now = Date.now();
    if (!manual && now - lastRescan < 1500) return Promise.resolve();
    lastRescan = now;
    var btn = $('#btn-rescan');
    if (manual) btn.classList.add('is-spinning');
    return folderOp(function () { return TC.api.call('rescan_folders'); }).then(setFolders, function (err) {
      if (manual) TC.ui.error(err);
    }).then(function () { btn.classList.remove('is-spinning'); });
  };

  // ================================================================ drag & drop

  var dragDepth = 0;
  var foldersEventSeq = 0;

  function hasFiles(e) {
    var types = e.dataTransfer && e.dataTransfer.types;
    return !!types && Array.prototype.indexOf.call(types, 'Files') >= 0;
  }

  function showDrop(on) { $('#drop-overlay').classList.toggle('is-visible', on); }

  function handleDrop(dt) {
    var files = Array.prototype.slice.call((dt && dt.files) || []);
    var paths = files.map(function (f) { return f.pywebviewFullPath || ''; }).filter(Boolean);
    if (state.mode !== 'desktop') {
      TC.ui.toast(t('drop.no_path_browser'), 'info', { action: { label: t('folders.add'), fn: promptFolder } });
      return;
    }
    // the app window posts dropped folders to the backend itself; only add them from here when that did not happen
    var mark = foldersEventSeq;
    var before = state.folders.length;
    setTimeout(function () {
      if (foldersEventSeq !== mark) return;
      if (paths.length) { addPaths(paths); return; }
      folderOp(function () { return TC.api.call('get_state'); }).then(function (st) {
        setFolders(st.folders || []);
        if (foldersEventSeq === mark && state.folders.length === before) {
          TC.ui.toast(t('drop.no_path_desktop'), 'warn', { action: { label: t('folders.add'), fn: A.addFolder } });
        }
      }, function () {});
    }, 1500);
  }

  function bindDrop() {
    document.addEventListener('dragenter', function (e) {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth++;
      showDrop(true);
    });
    document.addEventListener('dragover', function (e) {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'copy';
    });
    document.addEventListener('dragleave', function (e) {
      if (!hasFiles(e)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) showDrop(false);
    });
    document.addEventListener('drop', function (e) {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth = 0;
      showDrop(false);
      handleDrop(e.dataTransfer);
    });
  }

  // ================================================================ processing

  function anyActive() {
    return Object.keys(state.jobs).some(function (id) { return !FINAL[state.jobs[id].state]; });
  }

  function recomputeBusy(silent) {
    var was = state.busy;
    state.busy = state.serverBusy || anyActive();
    document.body.classList.toggle('is-busy', state.busy);
    if (was && !state.busy && !silent) finishBatch();
    updateProcessButton();
    updateOverall();
    updateStatus();
  }

  function batchJobs() {
    if (!state.batch) return [];
    return Object.keys(state.batch.ids).map(function (id) { return state.jobs[id]; }).filter(Boolean);
  }

  function finishBatch() {
    var jobs = batchJobs();
    state.batch = null;
    if (!jobs.length) return;
    var c = { done: 0, failed: 0, cancelled: 0 };
    jobs.forEach(function (j) { if (c[j.state] !== undefined) c[j.state]++; });
    state.lastResult = c;
    if (c.done && !c.failed && !c.cancelled) {
      TC.ui.toast(t(c.done === 1 ? 'batch.done_one' : 'batch.done_other', { n: c.done }), 'success', {
        title: t('batch.title'), timeout: 8000, action: { label: t('output.open'), fn: A.openOutput }
      });
    } else {
      TC.ui.toast(t('batch.summary', { done: c.done, failed: c.failed, cancelled: c.cancelled }), c.failed ? 'error' : 'warn', { title: t('batch.title_partial'), timeout: 10000 });
    }
    if (c.done && state.appConfig.play_done_sound !== false) U.beep();
  }

  function upsertJob(job, silent) {
    if (!job || !job.id) return;
    var prev = state.jobs[job.id];
    state.jobs[job.id] = job;
    if (!FINAL[job.state]) {
      if (!state.batch) state.batch = { ids: {} };
      state.batch.ids[job.id] = 1;
    }
    if (!silent && prev && prev.state !== job.state && job.state === 'failed') {
      var err = job.error || {};
      TC.ui.toast(err.message || t('error.unknown'), 'error', { title: t('job.failed_toast', { name: job.name || '' }) });
    }
    renderRowsForJob(job);
    recomputeBusy(silent);
  }

  function updateProcessButton() {
    var btn = $('#btn-process');
    var label = $('#btn-process-label');
    var reason = $('#process-reason');
    var icon = $('#btn-process-icon');
    icon.textContent = '';
    if (state.busy) {
      btn.classList.add('is-cancel');
      btn.disabled = false;
      btn.removeAttribute('title');
      icon.appendChild(U.icon('stop', 18));
      label.textContent = t('process.cancel');
      reason.hidden = true;
      return;
    }
    btn.classList.remove('is-cancel');
    icon.appendChild(U.icon('play', 18));
    var n = state.folders.filter(processable).length;
    label.textContent = t(n === 1 ? 'process.all_one' : 'process.all_other', { n: n });
    var why = '';
    if (!state.folders.length) why = t('process.reason_no_folders');
    else if (!n) why = t('process.reason_no_takes');
    else if (state.sys && state.sys.ffmpeg && state.sys.ffmpeg.ok === false) why = t('process.reason_ffmpeg');
    btn.disabled = !!why;
    if (why) btn.title = why; else btn.removeAttribute('title');
    reason.textContent = why;
    reason.hidden = !why;
  }

  function updateOverall() {
    var bar = $('#overall-progress');
    var fill = $('#overall-progress-bar');
    var jobs = batchJobs();
    var p = 0;
    if (jobs.length) {
      p = jobs.reduce(function (a, j) { return a + (FINAL[j.state] ? 1 : progressOf(j)); }, 0) / jobs.length;
    } else if (state.lastResult) {
      p = 1;
    }
    fill.style.width = (p * 100).toFixed(1) + '%';
    bar.setAttribute('aria-valuenow', String(Math.round(p * 100)));
    bar.classList.toggle('is-active', state.busy);
    bar.classList.toggle('is-error', !state.busy && !!state.lastResult && state.lastResult.failed > 0);
    bar.classList.toggle('is-warn', !state.busy && !!state.lastResult && !state.lastResult.failed && state.lastResult.cancelled > 0);
    $('#overall-pct').textContent = jobs.length || state.lastResult ? Math.round(p * 100) + '%' : '';
  }

  function updateStatus() {
    var el = $('#status-line');
    var text = $('#status-text');
    var cls = 'idle';
    var msg;
    if (!state.connected) { cls = 'error'; msg = t('status.disconnected'); }
    else if (state.busy) {
      var jobs = batchJobs();
      var finished = jobs.filter(function (j) { return FINAL[j.state]; }).length;
      var running = jobs.filter(function (j) { return j.state === 'running'; });
      cls = 'busy';
      msg = t('status.processing', { done: finished, total: jobs.length || 1 });
      if (running[0]) msg += ' · ' + (running[0].name || '') + ': ' + (running[0].message || stageLabel(running[0].stage));
    } else if (state.lastResult) {
      var r = state.lastResult;
      if (r.failed) { cls = 'error'; msg = t('status.done_errors', { done: r.done, failed: r.failed }); }
      else if (r.cancelled && !r.done) { cls = 'warn'; msg = t('status.cancelled'); }
      else { cls = 'ok'; msg = t(r.done === 1 ? 'status.done_one' : 'status.done_other', { n: r.done }); }
    } else if (!state.folders.length) { msg = t('status.no_folders'); }
    else { msg = t('status.ready'); }
    el.dataset.state = cls;
    text.textContent = msg;
  }

  function trackStarted(jobs) {
    jobs = Array.isArray(jobs) ? jobs : [];
    var fresh = jobs.filter(function (j) { return !(state.jobs[j.id] && !FINAL[state.jobs[j.id].state]); });
    if (jobs.length) state.lastResult = null;
    if (!state.batch || !state.busy) state.batch = { ids: {} };
    jobs.forEach(function (j) { state.batch.ids[j.id] = 1; });
    jobs.forEach(function (j) { upsertJob(j, false); });
    return fresh;
  }

  A.startProcessing = function (paths) {
    var btn = $('#btn-process');
    btn.classList.add('is-loading');
    A.flushEdits().then(function () {
      // R5: "Processar tudo" sends exactly the folders it counted (never the unreadable/empty ones)
      var list = paths || state.folders.filter(processable).map(function (f) { return f.path; });
      if (!list.length) return [];
      return TC.api.call('start_processing', list);
    }).then(function (jobs) {
      jobs = Array.isArray(jobs) ? jobs : [];
      if (!jobs.length) { TC.ui.toast(t('process.nothing'), 'info'); return; }
      var fresh = trackStarted(jobs);
      if (!fresh.length) TC.ui.toast(t('process.already_running'), 'info', { timeout: 3000 });
      else TC.ui.toast(t(fresh.length === 1 ? 'process.started_one' : 'process.started_other', { n: fresh.length }), 'info', { timeout: 2500 });
    }, function (err) {
      TC.ui.error(err, t('process.start_failed'));
    }).then(function () { btn.classList.remove('is-loading'); });
  };

  A.cancelAll = function () {
    TC.ui.confirm({ title: t('process.cancel_title'), message: t('process.cancel_msg'), confirmText: t('process.cancel_confirm'), cancelText: t('process.keep_going'), danger: true }).then(function (ok) {
      if (!ok) return;
      TC.api.call('cancel_all').then(function () {
        TC.ui.toast(t('process.cancelling'), 'warn', { timeout: 2500 });
      }, function (err) { TC.ui.error(err); });
    });
  };

  A.cancelJob = function (id) {
    TC.api.call('cancel_job', id).then(function (res) {
      if (res && res.id) upsertJob(res, false);
    }, function (err) { TC.ui.error(err); });
  };

  A.retryJob = function (id) {
    A.flushEdits().then(function () { return TC.api.call('retry_job', id); }).then(function (job) {
      if (job && job.id) trackStarted([job]);
    }, function (err) { TC.ui.error(err); });
  };

  A.prepareCapcut = function (id) {
    TC.api.call('prepare_capcut', id).then(function (cc) {
      var job = state.jobs[id];
      if (job && cc) { var copy = {}; Object.keys(job).forEach(function (k) { copy[k] = job[k]; }); copy.capcut = cc; upsertJob(copy, true); }
      if (cc && cc.state === 'ready') A.openInCapcut(id);
    }, function (err) { TC.ui.error(err); });
  };

  A.openInCapcut = function (id) {
    TC.api.call('open_in_capcut', id).then(function (res) {
      TC.ui.toast(t('capcut.open_toast', { name: (res && res.project) || '' }), 'success', {
        title: t(res && res.opened ? 'capcut.opened_title' : 'capcut.open_title'), timeout: 12000
      });
    }, function (err) { TC.ui.error(err); });
  };

  A.openPath = function (path) {
    TC.api.call('open_path', path).catch(function (err) { TC.ui.error(err); });
  };

  A.openOutput = function () {
    TC.api.call('open_output_folder').catch(function (err) { TC.ui.error(err); });
  };

  // ================================================================ output folder

  function updateOutputInfo() {
    var el = $('#output-path');
    if (!el) return;
    var dir = state.appConfig.output_dir;
    var shown = dir || state.outputDir || (state.sys && state.sys.default_output_dir) || '';
    el.textContent = shown ? U.middleEllipsis(shown, 46) : t('output.default');
    el.title = shown || t('output.default');
    $('#btn-output-reset').disabled = !dir;
  }

  function setOutput(path) {
    return TC.api.call('set_output_folder', path).then(function (cfg) {
      var before = state.appConfig.output_dir;
      A.setAppConfig(cfg);
      if (cfg && cfg.output_dir !== before) TC.ui.toast(t('output.changed'), 'success', { timeout: 2500 });
    }, function (err) { TC.ui.error(err); });
  }

  function promptOutput() {
    return TC.ui.prompt({
      title: t('output.choose_title'),
      input: { label: t('output.path_label'), value: state.appConfig.output_dir || '', placeholder: t('output.path_placeholder') },
      confirmText: t('common.save')
    }).then(function (v) {
      if (!v) return;
      return setOutput(cleanPath(v));
    });
  }

  A.chooseOutput = function () {
    TC.ui.closePopover();
    if (!TC.native.available()) { promptOutput(); return; }
    TC.native.pickOutputFolder(state.appConfig.output_dir || state.outputDir || '').then(function (path) {
      if (path) return setOutput(path);
    }, function (err) {
      if (err.code === 'dialog_unavailable') return promptOutput();
      TC.ui.error(err);
    });
  };

  A.resetOutput = function () {
    TC.ui.closePopover();
    TC.api.call('update_app_config', { output_dir: '' }).then(function (cfg) {
      A.setAppConfig(cfg);
      TC.ui.toast(t('output.changed'), 'success', { timeout: 2500 });
    }, function (err) { TC.ui.error(err); });
  };

  // ================================================================ profiles & settings

  function validateProfileName(v) {
    return TC.logic.isValidProfileName(String(v || '')) ? null : t('profile.name_invalid');
  }
  A.validateProfileName = validateProfileName;

  function findProfile(name, list) {
    var key = String(name || '').trim().toLocaleLowerCase();
    var found = null;
    (list || state.profiles).forEach(function (p) { if (!found && p.toLocaleLowerCase() === key) found = p; });
    return found;
  }

  A.loadProfile = function (name) {
    if (!name) return;
    A.flushEdits().then(function () { return TC.api.call('load_profile', name); }).then(function (settings) {
      TC.settings.load(settings);
      state.appConfig.last_profile = name;
      TC.api.call('update_app_config', { last_profile: name }).then(A.setAppConfig, function () {});
      TC.ui.toast(t('profile.loaded', { name: name }), 'success', { timeout: 2500 });
    }, function (err) { TC.ui.error(err); });
  };

  function confirmOverwrite(existing) {
    return TC.ui.confirm({ title: t('profile.overwrite_title'), message: t('profile.overwrite_msg', { name: existing }), confirmText: t('profile.overwrite') });
  }

  function storeProfile(name, overwrite) {
    return A.flushEdits().then(function () {
      return overwrite ? TC.api.call('save_profile', name, true) : TC.api.call('save_profile', name);
    }).then(function (res) {
      var list = Array.isArray(res) ? res : res && Array.isArray(res.profiles) ? res.profiles : null;
      var saved = (list && findProfile(name, list)) || (res && res.name) || name;
      state.appConfig.last_profile = saved;
      TC.api.call('update_app_config', { last_profile: saved }).then(A.setAppConfig, function () {});
      return refreshProfiles(list, saved).then(function () {
        TC.ui.toast(t('profile.saved', { name: saved }), 'success', { timeout: 2500 });
      });
    }, function (err) {
      if (err.code !== 'profile_exists' || overwrite) throw err;
      // created elsewhere (another window, MCP) after our list was loaded: same confirmation as a local match
      return TC.api.call('list_profiles').then(function (list) {
        setProfiles(list);
        var existing = findProfile(name, list) || name;
        return confirmOverwrite(existing).then(function (ok) { return ok ? storeProfile(existing, true) : null; });
      });
    });
  }

  A.saveProfileAs = function (suggest) {
    TC.ui.prompt({
      title: t('profile.save_title'),
      message: t('profile.save_msg'),
      input: {
        label: t('profile.name_label'), value: suggest || '', placeholder: t('profile.name_placeholder'), hint: t('profile.name_hint'),
        validate: validateProfileName
      },
      confirmText: t('common.save')
    }).then(function (name) {
      if (!name) return null;
      // R4/R20: profile files live on a case-insensitive disk, "ana" and "Ana" are the same profile
      var existing = findProfile(name);
      var go = existing ? confirmOverwrite(existing) : Promise.resolve(true);
      return go.then(function (ok) { return ok ? storeProfile(existing || name, !!existing) : null; });
    }).catch(function (err) { TC.ui.error(err); });
  };

  A.deleteProfile = function (name) {
    if (!name) return;
    TC.ui.confirm({ title: t('profile.delete_title'), message: t('profile.delete_msg', { name: name }), confirmText: t('profile.delete'), danger: true }).then(function (ok) {
      if (!ok) return;
      TC.api.call('delete_profile', name).then(function (res) {
        return refreshProfiles(res).then(function () {
          TC.ui.toast(t('profile.deleted', { name: name }), 'success', { timeout: 2500 });
          scheduleRefresh('folders', 0);
        });
      }, function (err) { TC.ui.error(err); });
    });
  };

  A.resetSettings = function () {
    TC.ui.confirm({ title: t('panel.reset_title'), message: t('panel.reset_msg'), confirmText: t('panel.reset'), danger: true }).then(function (ok) {
      if (!ok) return;
      TC.settings.flush().then(function () { return TC.api.call('reset_settings'); }).then(function (settings) {
        TC.settings.load(settings);
        TC.ui.toast(t('panel.reset_done'), 'success', { timeout: 2500 });
      }, function (err) { TC.ui.error(err); });
    });
  };

  // ================================================================ system info & models

  A.loadSystemInfo = function (refreshInfo) {
    state.sysLoading = true;
    updateFooter();
    return TC.api.call('get_system_info', !!refreshInfo).then(function (info) {
      state.sys = info || {};
      state.sysLoading = false;
      if (typeof info.output_dir === 'string') state.outputDir = info.output_dir;
      updateOutputInfo();
      if (Array.isArray(info.whisper_models)) state.models = info.whisper_models;
      if (info.assemblyai_key !== undefined && !state.apiKey) state.apiKey = { configured: !!info.assemblyai_key, masked: info.assemblyai_key || null };
      TC.panel.setSystemInfo(state.sys);
      TC.preview.sync();
      updateProcessButton();
      updateFooter();
      TC.settingsModal.render();
      if (info.ffmpeg && info.ffmpeg.ok === false) {
        TC.ui.toast(t('sys.ffmpeg_missing'), 'error', { timeout: 0, action: { label: t('menu.settings'), fn: function () { TC.settingsModal.open('performance'); } } });
      } else if (info.ffmpeg && info.ffmpeg.missing_filters && info.ffmpeg.missing_filters.length) {
        TC.ui.toast(t('settings.missing_filters', { list: info.ffmpeg.missing_filters.join(', ') }), 'warn', { timeout: 0 });
      } else if (info.ffmpeg && info.ffmpeg.warning && info.ffmpeg.warning !== state.ffWarned) {
        state.ffWarned = info.ffmpeg.warning;
        TC.ui.toast(info.ffmpeg.warning, 'warn', { timeout: 0, action: { label: t('menu.settings'), fn: function () { TC.settingsModal.open('performance'); } } });
      }
      return info;
    }, function (err) {
      state.sysLoading = false;
      updateFooter();
      TC.ui.error(err, t('sys.info_failed'));
      throw err;
    });
  };

  A.refreshModels = function () {
    return TC.api.call('list_models').then(function (list) {
      state.models = Array.isArray(list) ? list : [];
      state.modelsError = false;
      Object.keys(state.modelProgress).forEach(function (id) {
        if (state.models.some(function (m) { return m.id === id && m.cached; })) delete state.modelProgress[id];
      });
      TC.settingsModal.renderModels();
    }, function (err) {
      state.modelsError = true;
      TC.settingsModal.renderModels();
      TC.ui.error(err);
    });
  };

  A.downloadModel = function (id) {
    state.modelProgress[id] = { state: 'downloading', progress: null };
    TC.settingsModal.renderModels();
    TC.api.call('download_model', id).then(function () {
      TC.ui.toast(t('settings.model_started', { model: id }), 'info', { timeout: 3000 });
    }, function (err) {
      state.modelProgress[id] = { state: 'error', message: err.message };
      TC.settingsModal.renderModels();
      TC.ui.error(err);
    });
  };

  function onModelEvent(ev) {
    var id = ev.model_id || ev.model || ev.id;
    if (!id) return;
    var st = String(ev.state || ev.status || '').toLowerCase();
    var p = typeof ev.progress === 'number' ? (ev.progress > 1 ? ev.progress / 100 : ev.progress) : null;
    if (st === 'done' || st === 'finished' || st === 'complete' || st === 'completed' || st === 'cached' || ev.done === true) {
      delete state.modelProgress[id];
      TC.ui.toast(t('settings.model_ready', { model: id }), 'success');
      A.refreshModels();
    } else if (st === 'cancelled') {
      delete state.modelProgress[id];
      TC.ui.toast(t('settings.model_cancelled', { model: id }), 'warn');
      A.refreshModels();
    } else if (st === 'error' || st === 'failed' || ev.error) {
      var msg = (ev.error && ev.error.message) || ev.message || t('settings.model_failed');
      state.modelProgress[id] = { state: 'error', message: msg };
      TC.ui.toast(msg, 'error', { title: t('settings.model_failed') });
      TC.settingsModal.renderModels();
    } else {
      state.modelProgress[id] = { state: 'downloading', progress: p };
      TC.settingsModal.renderModels();
    }
  }

  // ================================================================ log

  var scrollPending = false;
  var logCounts = { all: 0, visible: 0 };

  function updateLogEmpty() {
    var showDebug = $('#log-debug').checked;
    $('#log-empty').hidden = (showDebug ? logCounts.all : logCounts.visible) > 0;
  }

  function addLog(ev) {
    var logEl = $('#log');
    var lvl = ev.level || 'info';
    logEl.appendChild(h('div', { class: 'log-line lvl-' + lvl }, [
      h('span', { class: 'log-time', text: U.fmtClock(ev.ts) }),
      h('span', { class: 'log-lvl', text: '[' + lvl.toUpperCase() + ']' }),
      ev.job_name ? h('span', { class: 'log-job', text: ev.job_name }) : null,
      h('span', { class: 'log-msg', text: String(ev.message === undefined ? '' : ev.message) })
    ]));
    logCounts.all++;
    if (lvl !== 'debug') logCounts.visible++;
    while (logEl.childElementCount > MAX_LOG) {
      if (!logEl.firstChild.classList.contains('lvl-debug')) logCounts.visible--;
      logCounts.all--;
      logEl.removeChild(logEl.firstChild);
    }
    updateLogEmpty();
    if ($('#log-autoscroll').checked && !scrollPending) {
      scrollPending = true;
      requestAnimationFrame(function () {
        scrollPending = false;
        logEl.scrollTop = logEl.scrollHeight;
      });
    }
  }

  A.clientLog = function (message, level) {
    addLog({ ts: Date.now() / 1000, level: level || 'info', message: message, job_name: 'UI' });
  };

  A.copyDiagnostic = function (btn) {
    btn = btn || $('#btn-copy-diag');
    btn.disabled = true;
    btn.classList.add('is-loading');
    TC.api.call('get_diagnostic').then(function (text) {
      text = String(text || '');
      return U.copyText(text).then(function (ok) {
        if (ok) TC.ui.toast(t('diag.copied'), 'success', { timeout: 2500 });
        else TC.ui.showText(t('diag.title'), text, t('diag.copy_manual'));
      });
    }, function (err) { TC.ui.error(err); }).then(function () {
      btn.disabled = false;
      btn.classList.remove('is-loading');
    });
  };

  // ================================================================ events

  function handleEvent(ev, silent) {
    switch (ev.type) {
      case 'log': addLog(ev); break;
      case 'job': if (ev.job) upsertJob(ev.job, silent); break;
      case 'queue':
        state.serverBusy = !!ev.busy;
        recomputeBusy(silent);
        break;
      case 'model': if (!silent) onModelEvent(ev); break;
      case 'state':
        if (silent) break;
        if (TC.logic.touchesFolders(ev.what)) foldersEventSeq++;
        scheduleRefresh(ev.what);
        break;
      case 'folders':
        // replayed snapshots would bring back folders removed since then (R3)
        if (silent) break;
        foldersEventSeq++;
        if (Array.isArray(ev.folders) && !folderOpsPending) setFolders(ev.folders);
        else scheduleRefresh('folders');
        break;
      case 'settings': if (!silent && ev.settings && !TC.settings.applyRemote(ev.settings)) scheduleRefresh('settings', 500); break;
      case 'app_config': if (!silent && ev.app_config) A.setAppConfig(ev.app_config); break;
      default: break;
    }
  }

  function setConnected(on) {
    if (state.connected === on) return;
    state.connected = on;
    document.body.classList.toggle('is-offline', !on);
    updateStatus();
    updateFooter();
  }

  function poll() {
    TC.api.call('poll_events', lastSeq).then(function (res) {
      var events = (res && res.events) || [];
      var next = TC.logic.afterPoll({ lastSeq: lastSeq, catchingUp: catchingUp }, res);
      events.forEach(function (ev) {
        try { handleEvent(ev, next.silent); } catch (e) { console.error(e); }
      });
      lastSeq = next.lastSeq;
      if (catchingUp && !next.catchingUp) {
        catchingUp = false;
        var active = Object.keys(state.jobs).filter(function (id) { return !FINAL[state.jobs[id].state]; });
        state.batch = active.length ? { ids: {} } : null;
        active.forEach(function (id) { state.batch.ids[id] = 1; });
        recomputeBusy(true);
      }
      if (pollFails > 2) scheduleRefresh('all', 0);
      pollFails = 0;
      setConnected(true);
    }, function (err) {
      pollFails++;
      if (pollFails > 2) setConnected(false);
      if (err && err.code === 'forbidden_token' && !tokenWarned) {
        tokenWarned = true;
        TC.ui.toast(t('error.session_expired'), 'error', { timeout: 0, action: { label: t('common.reload'), fn: function () { window.location.reload(); } } });
      }
    }).then(function () {
      setTimeout(poll, pollFails ? Math.min(400 * (pollFails + 1), 4000) : 400);
    });
  }

  // R3: events published before this page loaded are history, not news. Polling starts at get_state's last_seq;
  // only the recent log lines are shown (no toasts, sounds or folder snapshots are replayed).
  function loadLogHistory(bootSeq) {
    var from = TC.logic.bootPlan({ last_seq: bootSeq }).historyFrom;
    return TC.api.call('poll_events', from).then(function (res) {
      TC.logic.historyLogs(res && res.events, bootSeq).forEach(addLog);
    }, function () {});
  }

  // ================================================================ footer

  function updateFooter() {
    var el = $('#footer-info');
    if (!el) return;
    el.textContent = '';
    var parts = [];
    parts.push(h('span', { text: t('app.name') + ' ' + (state.version ? 'v' + state.version : '') }));
    var sys = state.sys;
    if (state.sysLoading && !sys) parts.push(h('span', { class: 'muted', text: t('footer.detecting') }));
    if (sys) {
      var ff = sys.ffmpeg || {};
      parts.push(h('span', { class: ff.ok ? 'ok' : 'bad', title: ff.version || '', text: ff.ok ? t('footer.ffmpeg_ok', { version: U.shortVersion(ff.version) }) : t('footer.ffmpeg_missing') }));
      if (sys.picked_encoder) parts.push(h('span', { text: t('footer.encoder', { encoder: sys.picked_encoder }) }));
    }
    var engine = state.appConfig.engine === 'assemblyai' ? 'AssemblyAI' : 'Whisper ' + (state.appConfig.whisper_model || 'auto');
    parts.push(h('span', { text: t('footer.engine', { engine: engine }) }));
    parts.forEach(function (p, i) {
      if (i) el.appendChild(h('span', { class: 'sep', text: '·', 'aria-hidden': 'true' }));
      el.appendChild(p);
    });
    var conn = $('#footer-conn');
    conn.dataset.state = state.connected ? 'ok' : 'bad';
    $('#footer-conn-text').textContent = t(state.connected ? (state.mode === 'browser' ? 'mode.browser' : 'mode.desktop') : 'footer.offline');
  }

  // ================================================================ static bindings

  function bindStatic() {
    $('#btn-settings').addEventListener('click', function () { TC.settingsModal.open(); });
    $('#btn-help').addEventListener('click', function () { TC.helpModal.open(); });
    // "Editar na timeline": pagina propria (mesma chave de acesso desta). Dentro do Content Factory o app tem a dele.
    var tl = $('#btn-timeline');
    if (tl) {
      if (window.AUTOCLIP_EMBEDDED) tl.hidden = true;
      else tl.setAttribute('href', 'timeline.html' + window.location.search);
    }
    var outBtn = $('#btn-output-menu');
    outBtn.addEventListener('click', function () { TC.ui.togglePopover(outBtn, $('#output-menu')); });
    $('#output-menu').addEventListener('keydown', function (e) {
      var items = U.$$('[role=menuitem]:not([disabled])', $('#output-menu'));
      var i = items.indexOf(document.activeElement);
      var d = { ArrowDown: 1, ArrowUp: -1 }[e.key];
      if (d && items.length) { e.preventDefault(); items[(i + d + items.length) % items.length].focus(); }
    });
    $('#btn-output-choose').addEventListener('click', A.chooseOutput);
    $('#btn-output-open').addEventListener('click', function () { TC.ui.closePopover(); A.openOutput(); });
    $('#btn-output-reset').addEventListener('click', A.resetOutput);
    $('#btn-add-folder').addEventListener('click', A.addFolder);
    $('#btn-empty-add').addEventListener('click', A.addFolder);
    $('#btn-remove-selected').addEventListener('click', A.removeSelected);
    $('#btn-clear-folders').addEventListener('click', A.clearFolders);
    $('#btn-rescan').addEventListener('click', function () { A.rescanFolders(true); });
    $('#folders-select-all').addEventListener('change', function (e) {
      state.selected = {};
      if (e.target.checked) state.folders.forEach(function (f) { state.selected[f.path] = 1; });
      renderFolders();
    });
    $('#btn-process').addEventListener('click', function () {
      if (state.busy) A.cancelAll(); else A.startProcessing(null);
    });
    $('#btn-open-output').addEventListener('click', A.openOutput);
    $('#btn-copy-diag').addEventListener('click', function () { A.copyDiagnostic(); });
    $('#btn-log-clear').addEventListener('click', function () {
      $('#log').textContent = '';
      logCounts.all = 0;
      logCounts.visible = 0;
      updateLogEmpty();
    });
    var debugToggle = $('#log-debug');
    debugToggle.checked = !!U.storage.get('log.debug', false);
    $('#log').classList.toggle('show-debug', debugToggle.checked);
    debugToggle.addEventListener('change', function () {
      $('#log').classList.toggle('show-debug', debugToggle.checked);
      U.storage.set('log.debug', debugToggle.checked);
      updateLogEmpty();
    });
    var autoToggle = $('#log-autoscroll');
    autoToggle.checked = U.storage.get('log.autoscroll', true) !== false;
    autoToggle.addEventListener('change', function () {
      U.storage.set('log.autoscroll', autoToggle.checked);
      if (autoToggle.checked) $('#log').scrollTop = $('#log').scrollHeight;
    });
    $('#boot-retry').addEventListener('click', function () { window.location.reload(); });

    window.addEventListener('focus', function () { A.rescanFolders(false); });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) A.rescanFolders(false); });

    document.addEventListener('keydown', function (e) {
      if (TC.ui.topModal()) return;
      var mod = e.ctrlKey || e.metaKey;
      // R8: checkboxes/radios/buttons keep the Delete shortcut; only text fields own the key
      var typing = U.isTypingTarget(e.target);
      var key = (e.key || '').toLowerCase();
      if (mod && key === 'o') { e.preventDefault(); A.addFolder(); }
      else if (mod && key === 'enter') {
        e.preventDefault();
        var btn = $('#btn-process');
        if (!btn.disabled) btn.click();
      } else if (mod && key === ',') { e.preventDefault(); TC.settingsModal.open(); }
      else if (key === 'f1') { e.preventDefault(); TC.helpModal.open(); }
      else if (!typing && !mod && key === 'delete' && Object.keys(state.selected).length) { e.preventDefault(); A.removeSelected(); }
    });
    bindDrop();
  }

  // ================================================================ boot

  function showBootError(err) {
    $('#boot-msg').textContent = (err && err.message) || t('error.unknown');
    $('#boot').classList.add('is-error');
  }

  function boot() {
    A.setLang(U.storage.get('lang', 'pt-BR'));
    bindStatic();
    TC.panel.build($('#side-panel'));
    TC.settings.subscribe(updateFolderAux);
    TC.i18n.onChange(onLangChange);
    updateProcessButton();
    updateStatus();
    updateFooter();
    TC.api.ready().then(function () {
      return TC.api.call('get_state');
    }).then(function (st) {
      applyState(st);
      document.body.classList.remove('is-booting');
      $('#boot').hidden = true;
      var plan = TC.logic.bootPlan(st);
      lastSeq = plan.lastSeq;
      catchingUp = plan.catchingUp;
      (plan.catchingUp ? Promise.resolve() : loadLogHistory(plan.lastSeq)).then(poll);
      TC.preview.requestRender(0);
      A.loadSystemInfo(false).catch(function () {});
    }).catch(function (err) {
      showBootError(TC.api.normalizeError(err));
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
