(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  TC.locales = TC.locales || {};

  var FALLBACK = 'pt-BR';
  var current = FALLBACK;
  var warned = {};
  var listeners = [];

  function dict(lang) { return TC.locales[lang] || {}; }

  function lookup(key) {
    var d = dict(current);
    if (Object.prototype.hasOwnProperty.call(d, key)) return d[key];
    var f = dict(FALLBACK);
    if (Object.prototype.hasOwnProperty.call(f, key)) return f[key];
    return null;
  }

  function interpolate(str, vars) {
    if (!vars) return str;
    return str.replace(/\{(\w+)\}/g, function (m, name) {
      return Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== null && vars[name] !== undefined
        ? String(vars[name]) : m;
    });
  }

  TC.t = function (key, vars) {
    var s = lookup(key);
    if (s === null) {
      if (!warned[key]) { warned[key] = true; if (window.console) console.warn('[i18n] missing key', key); }
      return key;
    }
    return interpolate(s, vars);
  };

  var ATTRS = [
    ['data-i18n-title', 'title'],
    ['data-i18n-placeholder', 'placeholder'],
    ['data-i18n-aria', 'aria-label']
  ];

  function applyEl(el) {
    var k = el.getAttribute('data-i18n');
    if (k) el.textContent = TC.t(k);
    var hk = el.getAttribute('data-i18n-html');
    if (hk) el.innerHTML = TC.t(hk);
    for (var i = 0; i < ATTRS.length; i++) {
      var ak = el.getAttribute(ATTRS[i][0]);
      if (ak) el.setAttribute(ATTRS[i][1], TC.t(ak));
    }
  }

  function apply(root) {
    root = root || document;
    var sel = '[data-i18n],[data-i18n-html],[data-i18n-title],[data-i18n-placeholder],[data-i18n-aria]';
    if (root.nodeType === 1 && root.matches(sel)) applyEl(root);
    var nodes = root.querySelectorAll(sel);
    for (var i = 0; i < nodes.length; i++) applyEl(nodes[i]);
  }

  TC.i18n = {
    get lang() { return current; },
    languages: function () { return Object.keys(TC.locales); },
    has: function (key) { return lookup(key) !== null; },
    setLang: function (lang) {
      if (!TC.locales[lang]) lang = FALLBACK;
      var changed = lang !== current;
      current = lang;
      document.documentElement.setAttribute('lang', lang);
      apply(document);
      if (changed) listeners.slice().forEach(function (fn) { try { fn(lang); } catch (e) { console.error(e); } });
      return changed;
    },
    onChange: function (fn) { listeners.push(fn); },
    apply: apply,
    applyEl: applyEl,
    locale: function () { return current === 'en' ? 'en-US' : 'pt-BR'; }
  };
})();
