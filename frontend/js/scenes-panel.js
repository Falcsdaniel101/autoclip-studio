(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  var U = TC.util;
  var L = TC.logic;
  var h = U.h;

  // "Preservar cenas" — review and mark, per folder, the scenes that no silence rule may cut (FolderItem.preserve,
  // applied by the backend in takecut/scenes.py). The list shows what the visual check found and what the person
  // protected; nothing is stored until "Salvar".
  var S = TC.scenes = {};
  var MAX_THUMBS = 8;

  function t(key, vars) { return TC.t(key, vars); }

  S.count = function (folder) {
    return folder && Array.isArray(folder.preserve) ? folder.preserve.length : 0;
  };

  function sameTake(a, b) { return String(a).toLowerCase() === String(b).toLowerCase(); }

  function isWhole(e) { return e.start === null && e.end === null; }

  function span(start, end, duration) {
    var a = start === null || start === undefined ? 0 : start;
    var b = end === null || end === undefined ? duration : end;
    return L.fmtClock(a) + ' – ' + L.fmtClock(b);
  }

  function covered(sc, entries) {
    return entries.some(function (e) {
      var a = e.start === null ? 0 : e.start;
      var b = e.end === null ? Infinity : e.end;
      return a <= sc.start + 0.05 && b >= sc.end - 0.05;
    });
  }

  function thumb(folder, take, at, width, cls) {
    var img = h('img', { class: cls, alt: '', loading: 'lazy', decoding: 'async' });
    TC.api.call('take_frame', folder, take, at, width).then(function (res) {
      if (res && res.image) img.src = res.image;
    }, function () { img.classList.add('is-missing'); });
    return img;
  }

  S.open = function (folder) {
    if (!folder || !folder.path) return;
    var path = folder.path;
    var name = folder.name || path;
    var view = null;
    var draft = (folder.preserve || []).map(function (e) { return { take: e.take, start: e.start, end: e.end }; });
    var dirty = false;
    var busy = false;

    var status = h('p', { class: 'hint scenes-status' });
    var autoNote = h('p', { class: 'note scenes-auto' });
    var missingNote = h('p', { class: 'row-note row-note-warn', hidden: true });
    var list = h('div', { class: 'scenes-list', role: 'list' });
    var detectBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' },
      [U.icon('eye', 14), h('span', { 'data-i18n': 'scenes.detect' })]);
    var saveBtn = h('button', { type: 'button', class: 'btn btn-primary', 'data-i18n': 'scenes.save' });
    var cancelBtn = h('button', { type: 'button', class: 'btn btn-ghost', 'data-i18n': 'common.cancel' });
    var m = TC.ui.buildModal({
      title: t('scenes.title', { name: name }),
      size: 'lg',
      body: [
        h('p', { class: 'hint', 'data-i18n': 'scenes.intro' }),
        h('div', { class: 'scenes-toolbar' }, [autoNote, detectBtn]),
        missingNote,
        status,
        list
      ],
      footer: [cancelBtn, saveBtn]
    });
    TC.i18n.applyEl(m.dialog);

    function setBusy(on, key) {
      busy = !!on;
      detectBtn.disabled = busy;
      detectBtn.classList.toggle('is-loading', busy);
      status.textContent = key ? t(key) : '';
    }

    function setDraft(next) {
      draft = next;
      dirty = true;
      render();
    }

    function renderAuto() {
      if (!view) return;
      var key = view.cut_off ? 'scenes.auto_cut_off' : view.preserve_visual ? 'scenes.auto_on' : 'scenes.auto_off';
      autoNote.textContent = t(key);
      autoNote.className = 'note scenes-auto' + (view.preserve_visual && !view.cut_off ? '' : ' is-off');
      var missing = draft.filter(function (e) {
        return !view.takes.some(function (r) { return sameTake(r.name, e.take); });
      });
      missingNote.hidden = !missing.length;
      if (missing.length) {
        missingNote.textContent = t('scenes.missing', { list: missing.map(function (e) { return e.take; }).join(', ') });
      }
    }

    function takeCard(row) {
      var mine = draft.filter(function (e) { return sameTake(e.take, row.name); });
      var whole = mine.some(isWhole);
      var dur = Number(row.duration) || 0;
      var card = h('div', { class: 'scene-take' + (whole ? ' is-protected' : ''), role: 'listitem' });

      var wholeInput = h('input', { type: 'checkbox', role: 'switch', class: 'switch-input' });
      wholeInput.checked = whole;
      wholeInput.disabled = !!row.error;
      wholeInput.addEventListener('change', function () {
        var rest = draft.filter(function (e) { return !(sameTake(e.take, row.name) && isWhole(e)); });
        setDraft(wholeInput.checked ? L.addPreserve(rest, { take: row.name, start: null, end: null }) : rest);
      });
      var meta = [h('span', { class: 'badge', text: row.error ? t('scenes.unreadable') : L.fmtClock(dur) })];
      if (row.has_audio === false) meta.push(h('span', { class: 'badge badge-warn', text: t('scenes.no_audio') }));
      if (whole) meta.push(h('span', { class: 'scene-shield', title: t('scenes.protected_title') }, [U.icon('shield', 13), h('span', { text: t('scenes.whole_badge') })]));
      card.appendChild(h('div', { class: 'scene-take-head' }, [
        row.error ? h('div', { class: 'scene-thumb is-missing' }) : thumb(path, row.name, Math.min(1, dur * 0.3), 160, 'scene-thumb'),
        h('div', { class: 'scene-take-info' }, [
          h('div', { class: 'scene-take-name', text: row.name, title: row.name }),
          h('div', { class: 'scene-take-meta' }, meta),
          row.error ? h('div', { class: 'row-note row-note-error', text: row.error }) : null
        ]),
        h('label', { class: 'switch scene-whole' }, [wholeInput, h('span', { class: 'switch-track' }, h('span', { class: 'switch-thumb' })),
          h('span', { class: 'switch-label', text: t('scenes.whole') })])
      ]));

      var items = h('div', { class: 'scene-items' });
      var thumbs = 0;
      mine.filter(function (e) { return !isWhole(e); }).sort(function (a, b) { return (a.start || 0) - (b.start || 0); }).forEach(function (e) {
        var rm = h('button', { type: 'button', class: 'icon-btn scene-remove', title: t('scenes.remove'), 'aria-label': t('scenes.remove') }, U.icon('x', 14));
        rm.addEventListener('click', function () { setDraft(draft.filter(function (x) { return x !== e; })); });
        var at = ((e.start || 0) + (e.end === null ? dur : e.end)) / 2;
        items.appendChild(h('div', { class: 'scene-item is-manual' }, [
          thumbs++ < MAX_THUMBS && !row.error ? thumb(path, row.name, at, 96, 'scene-item-thumb') : h('span', { class: 'scene-item-thumb' }),
          h('span', { class: 'scene-shield' }, U.icon('shield', 13)),
          h('span', { class: 'scene-time', text: span(e.start, e.end, dur) }),
          h('span', { class: 'chip chip-preserved', text: t('scenes.manual') }),
          h('span', { class: 'scene-grow' }),
          rm
        ]));
      });
      if (Array.isArray(row.scenes)) {
        row.scenes.forEach(function (sc) {
          var fixed = covered(sc, mine);
          var pin = h('button', { type: 'button', class: 'btn btn-ghost btn-xs', text: fixed ? t('scenes.pinned') : t('scenes.pin'), title: t('scenes.pin_title') });
          pin.disabled = fixed;
          pin.addEventListener('click', function () { setDraft(L.addPreserve(draft, { take: row.name, start: sc.start > 0 ? sc.start : null, end: sc.end })); });
          items.appendChild(h('div', { class: 'scene-item is-auto' + (fixed ? ' is-covered' : '') }, [
            thumbs++ < MAX_THUMBS ? thumb(path, row.name, (sc.start + sc.end) / 2, 96, 'scene-item-thumb') : h('span', { class: 'scene-item-thumb' }),
            h('span', { class: 'scene-shield is-auto' }, U.icon('eye', 13)),
            h('span', { class: 'scene-time', text: span(sc.start, sc.end, dur) }),
            h('span', { class: 'scene-kind', text: t(sc.kind === 'still' ? 'scenes.kind_still' : 'scenes.kind_text') }),
            h('span', { class: 'chip chip-auto', text: t('scenes.auto'), title: t('scenes.auto_title') }),
            h('span', { class: 'scene-grow' }),
            pin
          ]));
        });
        if (!row.scenes.length && !mine.length) items.appendChild(h('p', { class: 'hint', text: t('scenes.none_found') }));
      } else if (!row.error && !mine.length) {
        items.appendChild(h('p', { class: 'hint', text: t('scenes.not_checked') }));
      }
      card.appendChild(items);

      if (!row.error) {
        var a = h('input', { type: 'text', class: 'input input-sm scene-clock', placeholder: '0:00.0', 'aria-label': t('scenes.from'), spellcheck: 'false', autocomplete: 'off' });
        var b = h('input', { type: 'text', class: 'input input-sm scene-clock', placeholder: L.fmtClock(dur), 'aria-label': t('scenes.to'), spellcheck: 'false', autocomplete: 'off' });
        var err = h('span', { class: 'field-error', hidden: true });
        var add = h('button', { type: 'button', class: 'btn btn-secondary btn-xs' }, [U.icon('shield', 13), h('span', { text: t('scenes.add') })]);
        var submit = function () {
          var res = L.preserveRange(row.name, a.value, b.value, dur);
          if (res.error) {
            err.textContent = t('scenes.err_' + res.error);
            err.hidden = false;
            return;
          }
          setDraft(L.addPreserve(draft, res.entry));
        };
        add.addEventListener('click', submit);
        [a, b].forEach(function (inp) {
          inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
          inp.addEventListener('input', function () { err.hidden = true; });
        });
        card.appendChild(h('div', { class: 'scene-add' }, [
          h('span', { class: 'folder-opt-label', text: t('scenes.add_label') }), a,
          h('span', { class: 'hint', text: t('scenes.to') }), b, add, err
        ]));
      }
      return card;
    }

    function render() {
      list.textContent = '';
      if (!view) return;
      renderAuto();
      if (!view.takes.length) {
        list.appendChild(h('p', { class: 'hint', text: t('scenes.no_takes') }));
        return;
      }
      view.takes.forEach(function (row) { list.appendChild(takeCard(row)); });
      saveBtn.disabled = !dirty;
    }

    function load(scan) {
      setBusy(true, scan ? 'scenes.detecting' : 'scenes.loading');
      return TC.api.call('folder_scenes', path, !!scan).then(function (res) {
        view = res;
        setBusy(false, '');
        if (scan) {
          var n = res.takes.reduce(function (acc, r) { return acc + (Array.isArray(r.scenes) ? r.scenes.length : 0); }, 0);
          status.textContent = t(n ? 'scenes.detected' : 'scenes.detected_none', { n: n });
        }
        render();
      }, function (err) {
        setBusy(false, '');
        TC.ui.error(err, t('scenes.load_failed'));
      });
    }

    detectBtn.addEventListener('click', function () { if (!busy) load(true); });
    cancelBtn.addEventListener('click', function () { TC.ui.closeModal(m.modal); });
    saveBtn.addEventListener('click', function () {
      saveBtn.disabled = true;
      TC.app.setFolderOption(path, { preserve: draft }).then(function (folders) {
        if (!folders) { saveBtn.disabled = false; return; }
        dirty = false;
        TC.ui.toast(draft.length ? t('scenes.saved', { n: draft.length, name: name }) : t('scenes.saved_none', { name: name }), 'success', { timeout: 3000 });
        TC.ui.closeModal(m.modal);
      });
    });
    saveBtn.disabled = true;
    TC.ui.openModal(m.modal, {
      onClose: function () { setTimeout(function () { if (m.modal.parentNode) m.modal.parentNode.removeChild(m.modal); }, 0); }
    });
    load(false);
  };
})();
