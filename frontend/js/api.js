(function () {
  'use strict';
  var TC = window.TC = window.TC || {};

  // Every backend call goes over the local HTTP API (desktop window and browser alike). The pywebview bridge is only
  // used for native dialogs in the desktop window.
  var mode = window.TAKECUT_MODE === 'desktop' ? 'desktop' : 'browser';
  var CALL_TIMEOUT_MS = 180000;
  var BRIDGE_TIMEOUT_MS = 8000;
  var bridgePromise = null;

  function tr(key, fallback, vars) {
    if (TC.t && TC.i18n && TC.i18n.has(key)) return TC.t(key, vars);
    return fallback;
  }

  function makeError(kind, code, message, detail, retryable) {
    return { kind: kind, code: code, message: message, detail: detail || '', retryable: !!retryable };
  }

  function normalizeError(err) {
    if (err && typeof err === 'object' && typeof err.message === 'string' && err.kind) {
      return {
        kind: err.kind,
        code: err.code || 'error',
        message: err.message,
        detail: err.detail || '',
        retryable: !!err.retryable
      };
    }
    var raw = err && err.message ? err.message : String(err || '');
    return makeError('internal', (err && err.name) || 'client',
      tr('error.bridge', 'Falha na comunicação com o AutoClip Studio.'), (err && err.stack) || raw, true);
  }

  function unwrap(envelope) {
    if (envelope && typeof envelope === 'object' && 'ok' in envelope) {
      if (envelope.ok) return envelope.data;
      throw normalizeError(envelope.error || {});
    }
    throw makeError('internal', 'bad_response', tr('error.bad_response', 'Resposta inválida do AutoClip Studio.'),
      JSON.stringify(envelope).slice(0, 500), false);
  }

  function trimArgs(args) {
    var out = Array.prototype.slice.call(args);
    while (out.length && out[out.length - 1] === undefined) out.pop();
    for (var i = 0; i < out.length; i++) if (out[i] === undefined) out[i] = null;
    return out;
  }

  function callHttp(method, args) {
    var token = window.TAKECUT_TOKEN || '';
    if (!token) {
      return Promise.reject(makeError('config', 'no_token',
        tr('error.no_token', 'Abra o AutoClip Studio pelo aplicativo para usar a interface.'), '', false));
    }
    var ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, CALL_TIMEOUT_MS) : null;
    return fetch('/api/' + encodeURIComponent(method), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-TakeCut-Token': token },
      body: JSON.stringify({ args: args }),
      cache: 'no-store',
      credentials: 'same-origin',
      signal: ctrl ? ctrl.signal : undefined
    }).then(function (resp) {
      clearTimeout(timer);
      return resp.text().then(function (body) {
        var parsed = null;
        try { parsed = JSON.parse(body); } catch (e) { parsed = null; }
        if (parsed && typeof parsed === 'object' && 'ok' in parsed) return unwrap(parsed);
        throw makeError('internal', 'http_' + resp.status,
          tr('error.http', 'O AutoClip Studio respondeu com erro ({status}).', { status: resp.status }),
          body.slice(0, 500), resp.status >= 500);
      });
    }, function (e) {
      clearTimeout(timer);
      throw makeError('internal', 'server_unreachable',
        tr('error.server_unreachable', 'Sem conexão com o AutoClip Studio. Verifique se o aplicativo ainda está aberto.'),
        String(e && e.message || e), true);
    });
  }

  // ---------------------------------------------------------------- native dialogs (desktop window only)

  function bridgeReady() {
    var pw = window.pywebview;
    return !!(pw && pw.api && typeof pw.api.pick_folders === 'function');
  }

  function waitBridge() {
    if (mode !== 'desktop') {
      return Promise.reject(makeError('input', 'dialog_unavailable',
        tr('error.dialog_unavailable', 'A janela de seleção só existe no aplicativo. Cole o caminho da pasta.'), '', false));
    }
    if (bridgeReady()) return Promise.resolve(window.pywebview.api);
    if (bridgePromise) return bridgePromise;
    bridgePromise = new Promise(function (resolve, reject) {
      var iv = null;
      var to = null;
      function done(ok) {
        clearInterval(iv);
        clearTimeout(to);
        window.removeEventListener('pywebviewready', check);
        if (ok) resolve(window.pywebview.api);
        else {
          bridgePromise = null;
          reject(makeError('input', 'dialog_unavailable',
            tr('error.dialog_unavailable', 'A janela de seleção só existe no aplicativo. Cole o caminho da pasta.'), '', false));
        }
      }
      function check() { if (bridgeReady()) done(true); }
      window.addEventListener('pywebviewready', check);
      iv = setInterval(check, 100);
      to = setTimeout(function () { done(bridgeReady()); }, BRIDGE_TIMEOUT_MS);
    });
    return bridgePromise;
  }

  function native(name, args) {
    return waitBridge().then(function (bridge) {
      if (typeof bridge[name] !== 'function') {
        throw makeError('input', 'dialog_unavailable',
          tr('error.dialog_unavailable', 'A janela de seleção só existe no aplicativo. Cole o caminho da pasta.'), name, false);
      }
      return Promise.resolve(bridge[name].apply(bridge, args || []));
    }).then(null, function (e) { throw normalizeError(e); });
  }

  TC.api = {
    mode: mode,
    isDesktop: mode === 'desktop',
    ready: function () { return Promise.resolve(); },
    call: function (method) {
      var args = trimArgs(Array.prototype.slice.call(arguments, 1));
      try {
        return callHttp(method, args);
      } catch (e) {
        return Promise.reject(normalizeError(e));
      }
    },
    normalizeError: normalizeError
  };

  TC.native = {
    available: function () { return mode === 'desktop'; },
    pickFolders: function () {
      return native('pick_folders').then(function (res) {
        return (Array.isArray(res) ? res : res ? [res] : []).filter(function (p) { return typeof p === 'string' && p; });
      });
    },
    pickOutputFolder: function (startDir) {
      return native('pick_output_folder', typeof startDir === 'string' && startDir ? [startDir] : []).then(function (res) {
        if (Array.isArray(res)) res = res[0];
        return typeof res === 'string' && res ? res : null;
      });
    }
  };
})();
