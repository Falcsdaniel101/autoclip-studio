(function () {
  'use strict';
  var TC = window.TC = window.TC || {};
  // Pure logic shared by the UI and tests/test_frontend_logic.py (run with node): no DOM, no TC.t, no I/O.
  var L = TC.logic = {};

  // ---------------------------------------------------------------- Python-compatible primitives

  // Python str.isspace() / re \s (str patterns)
  var WS = '\\t\\n\\v\\f\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
  var STRIP_RE = new RegExp('^[' + WS + ']+|[' + WS + ']+$', 'g');
  var DIGIT_RE = /\p{Nd}/u;
  var DIGITS_RE = /\p{Nd}/gu;

  L.pyStrip = function (s) { return String(s).replace(STRIP_RE, ''); };

  // round(x) of Python 3: half to even
  L.pyRound = function (x) {
    var f = Math.floor(x);
    if (x - f === 0.5) return f % 2 === 0 ? f : f + 1;
    return Math.round(x);
  };

  // round(x, 3) of Python 3: correctly rounded on the exact binary value, exact ties to even. Exact ties at 3
  // decimals are the odd multiples of 1/16 (x = (2k+1)/2000 must be a dyadic rational).
  L.round3 = function (x) {
    if (!isFinite(x)) return x;
    if (Number.isInteger(x * 16) && !Number.isInteger(x * 8)) {
      var lo = Math.floor(x * 1000);
      return (lo % 2 === 0 ? lo : lo + 1) / 1000;
    }
    return Number(x.toFixed(3));
  };

  // Unicode decimal digits come in runs of ten starting at zero: value = position in the run
  function asciiDigits(s) {
    return s.replace(DIGITS_RE, function (ch) {
      var cp = ch.codePointAt(0);
      var n = 0;
      while (DIGIT_RE.test(String.fromCodePoint(cp - n - 1))) n++;
      return String(n % 10);
    });
  }

  // ---------------------------------------------------------------- time ranges (models.parse_time_ranges)

  var NUM = '(\\p{Nd}+(?:[.,]\\p{Nd}+)?)';
  var SP = '[' + WS + ']*';
  var RANGE_PART = new RegExp('^' + NUM + SP + '(?:-|–|—|a|até)' + SP + NUM + '$', 'u');
  L.MAX_RANGES = 20;

  function num(s) { return parseFloat(asciiDigits(s).replace(',', '.')); }

  // "5-10, 25-30" → { ranges: [[s, e], ...] sorted, merged, ms }, error: null | { code, vars } }
  L.parseTimeRanges = function (value) {
    var text = value === null || value === undefined ? '' : String(value);
    var pairs = [];
    var parts = text.split(/[;,]/);
    for (var i = 0; i < parts.length; i++) {
      var part = L.pyStrip(parts[i]);
      if (!part) continue;
      var m = RANGE_PART.exec(part);
      if (!m) return { ranges: [], error: { code: 'invalid_part', vars: { part: part } } };
      pairs.push([num(m[1]), num(m[2])]);
    }
    pairs.sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
    var out = [];
    for (var j = 0; j < pairs.length; j++) {
      var s = pairs[j][0];
      var e = pairs[j][1];
      if (s !== s || e !== e || s < 0 || e > 36000) return { ranges: [], error: { code: 'bounds', vars: {} } };
      if (e <= s) return { ranges: [], error: { code: 'order', vars: { s: s, e: e } } };
      var last = out[out.length - 1];
      if (last && s <= last[1]) last[1] = Math.max(last[1], L.round3(e));
      else out.push([L.round3(s), L.round3(e)]);
    }
    if (out.length > L.MAX_RANGES) return { ranges: [], error: { code: 'too_many', vars: { max: L.MAX_RANGES } } };
    return { ranges: out, error: null };
  };

  // ---------------------------------------------------------------- protected scenes ("Preservar cena")

  // "12", "12.5", "12,5", "1:02.5", "1:02:03" → seconds (3 decimals); "" → null; anything else → NaN
  L.parseClock = function (value) {
    var text = L.pyStrip(asciiDigits(value === null || value === undefined ? '' : String(value))).replace(',', '.');
    if (!text) return null;
    if (!/^\d+(?:\.\d*)?$|^\d+(?::\d{1,2}){1,2}(?:\.\d*)?$/.test(text)) return NaN;
    var parts = text.split(':');
    var secs = 0;
    for (var i = 0; i < parts.length; i++) {
      var v = parseFloat(parts[i]);
      if (i > 0 && v >= 60) return NaN;
      secs = secs * 60 + v;
    }
    return secs > 36000 ? NaN : L.round3(secs);
  };

  // seconds → "m:ss.s" (one decimal: the visual check works in 0.2 s steps)
  L.fmtClock = function (s) {
    var x = Math.max(0, Math.round(Number(s) * 10) / 10);
    var m = Math.floor(x / 60);
    var rest = x - m * 60;
    var sec = rest.toFixed(1);
    if (rest < 10) sec = '0' + sec;
    return m + ':' + sec;
  };

  // The entry the review list sends for a range typed by the person (start/end strings); null + error code otherwise.
  L.preserveRange = function (take, startText, endText, duration) {
    var a = L.parseClock(startText);
    var b = L.parseClock(endText);
    if (a !== a || b !== b) return { entry: null, error: 'format' };
    if (a === null && b === null) return { entry: null, error: 'empty' };
    var d = Number(duration) > 0 ? Number(duration) : null;
    if (a !== null && d !== null && a >= d) return { entry: null, error: 'after_end' };
    if (a !== null && b !== null && b - a < 0.05) return { entry: null, error: 'order' };
    if (b !== null && d !== null && b > d) b = L.round3(d);
    return { entry: { take: take, start: a !== null && a > 0 ? a : null, end: b }, error: null };
  };

  // FolderItem.preserve merged with one more entry, as models.clean_preserve_entries keeps it (no duplicates)
  L.addPreserve = function (list, entry) {
    var out = (list || []).slice();
    var key = function (e) { return String(e.take).toLowerCase() + '|' + e.start + '|' + e.end; };
    var k = key(entry);
    if (!out.some(function (e) { return key(e) === k; })) out.push(entry);
    return out;
  };

  // ---------------------------------------------------------------- profile names (api.validate_profile_name)

  // Python \w = letters (any script) + numbers + _ ; plus space . - – — ' ( ) ; 1..60 code points
  var PROFILE_RE = /^[\p{L}\p{N}_ .\-–—'()]{1,60}$/u;
  var RESERVED = ['con', 'prn', 'aux', 'nul'];
  for (var r = 1; r < 10; r++) RESERVED.push('com' + r, 'lpt' + r);

  L.isValidProfileName = function (name) {
    if (typeof name !== 'string') return false;
    var n = L.pyStrip(name);
    if (!n || !PROFILE_RE.test(n) || /[/\\:]/.test(n)) return false;
    if (!n.replace(/^\.+|\.+$/g, '') || n.charAt(n.length - 1) === '.') return false;
    return RESERVED.indexOf(L.pyStrip(n.split('.')[0]).toLowerCase()) < 0;
  };

  // ---------------------------------------------------------------- preview geometry (normalized 0..1 rects)

  L.canvasSize = function (fmt) {
    var small = fmt && fmt.resolution === '720p';
    var shortSide = small ? 720 : 1080;
    var longSide = small ? 1280 : 1920;
    return fmt && fmt.orientation === 'horizontal' ? [longSide, shortSide] : [shortSide, longSide];
  };

  // api.Api._caption_rect + safezones.element_rect
  L.captionRect = function (cap, style, pos, canvas) {
    var W = canvas[0];
    var H = canvas[1];
    var k = Math.min(W, H) / 1080;
    var fs = (Number(style.base_size) || 80) * cap.size * pos.scale * k;
    var words = cap.max_words > 0 ? cap.max_words : (style.max_words || 4);
    var lines = Math.max(1, Math.min(style.max_lines || 2, words));
    var edge = Math.max((cap.stroke || 0) * k, style.box ? fs * 0.16 : 0);
    var hPx = lines * fs + 2 * edge;
    return { x0: pos.x - pos.w / 2, y0: pos.y - hPx / 2 / H, x1: pos.x + pos.w / 2, y1: pos.y + hPx / 2 / H };
  };

  // overlays._normalize_text / _units / _wrap
  L.normalizeHeadline = function (text) {
    var t = String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').replace(/\\n/g, '\n');
    return t.split('\n').map(function (p) { return pySplit(p).join(' '); }).join('\n');
  };

  function pySplit(s) { return L.pyStrip(s).split(new RegExp('[' + WS + ']+')).filter(Boolean); }

  function hasAlnum(tok) { return /[\p{L}\p{N}]/u.test(tok); }

  function units(para) {
    var out = [];
    var lead = '';
    pySplit(para).forEach(function (tok) {
      if (!hasAlnum(tok)) {
        if (out.length) out[out.length - 1] += ' ' + tok;
        else lead = L.pyStrip(lead + ' ' + tok);
        return;
      }
      out.push(lead ? L.pyStrip(lead + ' ' + tok) : tok);
      lead = '';
    });
    if (lead) out.push(lead);
    return out;
  }
  L.headlineUnits = units;

  function wrap(paragraphs, width, maxW) {
    var lines = [];
    paragraphs.forEach(function (para) {
      var words = units(para);
      if (!words.length) { lines.push(''); return; }
      var cur = '';
      words.forEach(function (w) {
        var cand = cur ? cur + ' ' + w : w;
        if (cur && width(cand) > maxW) { lines.push(cur); cur = w; } else cur = cand;
      });
      lines.push(cur);
    });
    while (lines.length && !lines[lines.length - 1]) lines.pop();
    while (lines.length && !lines[0]) lines.shift();
    return lines;
  }

  var PARA_FIT_MIN = 0.85;

  // Mirror of overlays._render_headline's layout. m = { width(text, px), capTop(px), descent(px) } for the bold face
  // (capTop = ink ascent of "H", descent = ink descent of "gjpqy"). Returns the PNG size (imgW/imgH, px) and the
  // estimated opaque height (inkH, px), or null when there is nothing to draw.
  L.headlineLayout = function (o, m) {
    var W = o.canvas[0];
    var H = o.canvas[1];
    var text = L.normalizeHeadline(o.text);
    if (!L.pyStrip(text)) return null;
    var hasBg = !!o.bg_color;
    var px = (H >= W ? 0.040 : 0.060) * H * o.size * o.position.scale;
    var paragraphs = text.split('\n');
    var boxMax = Math.max(10, Math.min(o.position.w * W, W - 8));
    var padx = 0;
    var stroke = 0;
    var maxText = 0;
    var fpx = px;
    function width(s) { return m.width(s, Math.round(fpx * 100) / 100); }
    for (var it = 0; it < 6; it++) {
      fpx = px;
      padx = hasBg ? 0.35 * px : 0;
      stroke = hasBg ? 0 : Math.max(2, L.pyRound(0.08 * px));
      maxText = boxMax - 2 * padx - 2 * stroke;
      var widest = 0;
      var para = 0;
      paragraphs.forEach(function (p) {
        units(p).forEach(function (u) { widest = Math.max(widest, width(u)); });
        para = Math.max(para, width(p));
      });
      var target = px;
      if (widest > maxText) target = px * maxText / widest * 0.98;
      if (para > maxText && para * PARA_FIT_MIN <= maxText) target = Math.min(target, px * maxText / para * 0.995);
      if (target >= px - 0.01 || px <= 6) break;
      px = Math.max(6, target);
    }
    var lines = wrap(paragraphs, width, maxText);
    if (!lines.length) return null;
    var fs = Math.round(fpx * 100) / 100;
    var capTop = m.capTop(fs);
    var desc = Math.max(m.descent(fs), 0.18 * fpx);
    var asc = capTop + 0.12 * fpx;
    var pady = hasBg ? 0.15 * px : 0.04 * px;
    var lineH = asc + desc + 2 * pady;
    var margin = stroke + 2;
    var blockW = 0;
    lines.forEach(function (ln) { var w = width(ln); blockW = Math.max(blockW, w > 0 ? w + 2 * padx : 0); });
    blockW += 2 * stroke;
    var imgW = Math.min(W, L.pyRound(blockW) + 2 * margin);
    var imgH = Math.min(H, L.pyRound(lineH * lines.length) + 2 * margin);
    var inkH = hasBg ? lineH * lines.length : (lines.length - 1) * lineH + capTop + m.descent(fs) + 2 * stroke;
    return { lines: lines, px: fpx, imgW: imgW, imgH: imgH, inkH: Math.min(inkH, imgH), margin: margin };
  };

  // Normalized rect of the headline: the box keeps the wrap width (what the handles resize), its height is the
  // rendered ink and the PNG is kept inside the canvas like the backend does.
  L.headlineRect = function (layout, pos, canvas) {
    var W = canvas[0];
    var H = canvas[1];
    var w = Math.min(1, pos.w);
    var cx = Math.min(Math.max(pos.x, w / 2), 1 - w / 2);
    if (!layout) {
      var hh = Math.min(1, 0.05);
      var cy0 = Math.min(Math.max(pos.y, hh / 2), 1 - hh / 2);
      return { x0: cx - w / 2, y0: cy0 - hh / 2, x1: cx + w / 2, y1: cy0 + hh / 2 };
    }
    var y0 = L.pyRound(pos.y * H - layout.imgH / 2);
    y0 = Math.max(0, Math.min(y0, H - layout.imgH));
    var mid = (y0 + layout.imgH / 2) / H;
    var ih = layout.inkH / H;
    return { x0: cx - w / 2, y0: mid - ih / 2, x1: cx + w / 2, y1: mid + ih / 2 };
  };

  L.ARROW_PULSE_PEAK = 1.12;
  // overlays.BADGE_STYLES geometry (units of the pill height ph)
  L.BADGE_STYLES = {
    pill: { icon: true, side: 0.42, fs: 0.50, gap: 0.16, tipH: 0.80 },
    box: { icon: false, side: 0.45, fs: 0.60, gap: 0.10, tipH: 0.50 },
    bubble: { icon: false, side: 0.42, fs: 0.50, gap: 0, tipH: 0.50 },
    outline: { icon: true, side: 0.42, fs: 0.50, gap: 0.16, tipH: 0.80 }
  };
  L.BADGE_ICON_W = 0.50;

  // overlays._render_arrow: size from the canvas SHORT side, PNG kept inside the canvas; the rect is the visible ink.
  // With a label it is the CTA badge (pill + arrow under it); textRatio = the label's ink width / font px (the server
  // measures the real font; without it the estimate uses 0.74 px per character).
  L.arrowRect = function (pos, canvas, label, textRatio, style) {
    var W = canvas[0];
    var H = canvas[1];
    var shortSide = Math.min(W, H);
    var text = String(label || '').trim().split(/\s+/).join(' ').toUpperCase();
    var imgW, imgH, inkX, inkY, inkW, inkH;
    if (text) {
      var u = Math.max(24, pos.w * shortSide * pos.scale);
      var st = L.BADGE_STYLES[style] || L.BADGE_STYLES.pill;
      var icon = st.icon ? L.BADGE_ICON_W : 0;
      var ratio = Number(textRatio) > 0 ? Number(textRatio) : 0.74 * text.length;
      var ph = Math.min(u * 0.56, (W - 6) / (2 * st.side + icon + st.fs * ratio + 0.46),
        (H - 6) / (1 + st.gap + st.tipH + 0.46));
      var pillW = ph * (2 * st.side + icon) + ratio * ph * st.fs;
      var bpad = 3 * Math.max(2, ph * 0.06) + Math.max(2, ph * 0.05) + 2;
      imgW = L.pyRound(pillW + 2 * bpad);
      imgH = L.pyRound(ph * (1 + st.gap + st.tipH) + 2 * bpad);
      inkX = bpad; inkY = bpad; inkW = pillW; inkH = ph * (1 + st.gap + st.tipH);
    } else {
      var aw = Math.max(12, pos.w * shortSide * pos.scale);
      var t = Math.max(3, aw * 0.07);
      var pad = t + 3 * Math.max(2, aw * 0.05) + Math.max(2, aw * 0.04) + 2;
      imgW = L.pyRound(aw + 2 * pad);
      imgH = L.pyRound(aw * 1.25 + 2 * pad);
      inkX = pad - t; inkY = pad - t; inkW = aw + 2 * t; inkH = aw * 1.25 + 2 * t;
    }
    var x0 = L.pyRound(pos.x * W - imgW / 2);
    var y0 = L.pyRound(pos.y * H - imgH / 2);
    x0 = Math.max(0, Math.min(x0, W - imgW));
    y0 = Math.max(0, Math.min(y0, H - imgH));
    return { x0: (x0 + inkX) / W, y0: (y0 + inkY) / H, x1: (x0 + inkX + inkW) / W, y1: (y0 + inkY + inkH) / H };
  };

  // render_preview max_width: the stage's device pixels (backend clamps to 120..1920 and to the canvas)
  L.previewImageWidth = function (cssWidth, dpr) {
    var w = Number(cssWidth) || 0;
    if (w <= 0) return 540;
    return Math.max(120, Math.min(1920, Math.ceil(w * (Number(dpr) > 0 ? Number(dpr) : 1))));
  };

  // ---------------------------------------------------------------- events

  L.POLL_LIMIT = 500;
  L.LOG_HISTORY = 300;

  // R3: polling starts at get_state's last_seq (history is not news); without it, catch up silently from 0
  L.bootPlan = function (st) {
    var seq = st && st.last_seq;
    if (typeof seq === 'number' && isFinite(seq) && seq >= 0) {
      return { lastSeq: seq, catchingUp: false, historyFrom: Math.max(0, seq - L.LOG_HISTORY) };
    }
    return { lastSeq: 0, catchingUp: true, historyFrom: null };
  };

  // log lines shown at boot: only what happened up to the boot snapshot
  L.historyLogs = function (events, bootSeq) {
    return (events || []).filter(function (ev) { return ev && ev.type === 'log' && ev.seq <= bootSeq; });
  };

  // after a poll: next cursor and whether the silent catch-up is over
  L.afterPoll = function (cursor, res) {
    var events = (res && res.events) || [];
    return {
      lastSeq: res && typeof res.last_seq === 'number' ? res.last_seq : cursor.lastSeq,
      catchingUp: cursor.catchingUp && events.length >= L.POLL_LIMIT,
      silent: !!cursor.catchingUp
    };
  };

  // {type: "state", what} → the parts get_state must refresh
  L.refreshWhat = function (what) {
    var list = Array.isArray(what) ? what : [what || 'all'];
    return list.map(String);
  };

  L.touchesFolders = function (what) {
    return what === 'folders' || (Array.isArray(what) && what.indexOf('folders') >= 0);
  };

  L.refreshParts = function (want) {
    var all = !!(want && want.all);
    var out = {};
    ['settings', 'app_config', 'profiles', 'folders', 'jobs'].forEach(function (k) { out[k] = all || !!(want && want[k]); });
    return out;
  };

  // a folder list read while a local folder mutation was queued or answered in between is stale
  L.folderSnapshotUsable = function (seenEpoch, epoch, opsPending) {
    return seenEpoch === epoch && !opsPending;
  };

  var FINAL = { done: 1, failed: 1, cancelled: 1 };
  L.isFinal = function (st) { return !!FINAL[st]; };

  // get_state jobs merged into the local list: 'skip' (an older run would undo a finished one), 'same' or 'update'
  L.jobMergeAction = function (cur, incoming) {
    if (cur && FINAL[cur.state] && !FINAL[incoming.state] && (cur.finished || 0) >= (incoming.created || 0)) return 'skip';
    if (cur && JSON.stringify(cur) === JSON.stringify(incoming)) return 'same';
    return 'update';
  };
})();
