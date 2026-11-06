"""Behavioural tests of the web UI logic (frontend/js/logic.js) run with node, plus a static check for undefined helpers."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_DIR = ROOT / "frontend" / "js"
NODE = shutil.which("node")

# ---------------------------------------------------------------- static: bare calls must resolve

JS_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "function", "return", "typeof", "new", "do", "else", "case", "in", "of",
    "delete", "void", "throw", "instanceof", "with", "yield", "await",
}
JS_GLOBALS = {
    "setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame", "cancelAnimationFrame",
    "parseFloat", "parseInt", "isFinite", "isNaN", "Number", "String", "Boolean", "Array", "Object", "Promise", "Date",
    "RegExp", "Error", "TypeError", "JSON", "Math", "encodeURIComponent", "decodeURIComponent", "fetch",
    "AbortController", "ResizeObserver", "Symbol", "Map", "Set", "require", "getComputedStyle", "structuredClone",
    "Event", "CustomEvent", "Image", "Blob", "FileReader",
}
_REGEX_PREV = set("(,=:[!&|?{};+-*%<>~^")
_REGEX_PREV_WORDS = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "instanceof", "new", "else"}


def strip_js(src: str) -> str:
    """Blank out comments, string/template literals and regex literals (keeps offsets and newlines)."""
    out = list(src)
    i, n = 0, len(src)

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    def prev_token(pos: int) -> str:
        k = pos - 1
        while k >= 0 and out[k] in " \t\r\n":
            k -= 1
        if k < 0:
            return ""
        if out[k].isalnum() or out[k] in "_$":
            e = k + 1
            while k >= 0 and (out[k].isalnum() or out[k] in "_$"):
                k -= 1
            return "".join(out[k + 1:e])
        return out[k]

    while i < n:
        c = src[i]
        if src.startswith("//", i):
            e = src.find("\n", i)
            e = n if e < 0 else e
            blank(i, e)
            i = e
        elif src.startswith("/*", i):
            e = src.find("*/", i + 2)
            e = n if e < 0 else e + 2
            blank(i, e)
            i = e
        elif c in "'\"`":
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            blank(i + 1, j)
            i = j + 1
        elif c == "/":
            p = prev_token(i)
            if p == "" or p in _REGEX_PREV or p in _REGEX_PREV_WORDS:
                j, in_class = i + 1, False
                while j < n and src[j] != "\n":
                    ch = src[j]
                    if ch == "\\":
                        j += 2
                        continue
                    if ch == "[":
                        in_class = True
                    elif ch == "]":
                        in_class = False
                    elif ch == "/" and not in_class:
                        break
                    j += 1
                blank(i + 1, j)
                i = j + 1
            else:
                i += 1
        else:
            i += 1
    return "".join(out)


IDENT = r"[A-Za-z_$][\w$]*"


def declared_names(code: str) -> set[str]:
    names = set(re.findall(r"\bfunction\s+(" + IDENT + r")", code))
    for m in re.finditer(r"\b(?:var|let|const)\s+([^;]+)", code):
        names.update(re.findall(r"(?:^|,)\s*(" + IDENT + r")", m.group(1)))
    for m in re.finditer(r"\bfunction\s*(?:" + IDENT + r")?\s*\(([^)]*)\)", code):
        names.update(re.findall(IDENT, m.group(1)))
    names.update(re.findall(r"\bcatch\s*\(\s*(" + IDENT + r")", code))
    for m in re.finditer(r"\(([^()]*)\)\s*=>|(" + IDENT + r")\s*=>", code):
        names.update(re.findall(IDENT, m.group(1) or m.group(2) or ""))
    return names


def undefined_calls(path: Path) -> list[str]:
    code = strip_js(path.read_text(encoding="utf-8"))
    known = declared_names(code) | JS_KEYWORDS | JS_GLOBALS
    bad = []
    for m in re.finditer(r"(?<![\w$.])(" + IDENT + r")\s*\(", code):
        name = m.group(1)
        if name not in known:
            line = code.count("\n", 0, m.start()) + 1
            bad.append(f"{path.name}:{line} {name}()")
    return bad


def _code_files() -> list[Path]:
    return sorted(p for p in JS_DIR.glob("*.js"))


def test_strip_js_handles_regex_and_strings():
    src = "var a = /^[\"']+|[\"']+$/g; var b = 'x(y)'; // c(d)\nfoo(a / 2); /* bar() */ z(`q()`);"
    s = strip_js(src)
    assert "bar" not in s and "x(y)" not in s and "q()" not in s and "c(d)" not in s
    assert "foo(" in s and "z(" in s and "a / 2" in s


def test_undefined_call_check_catches_missing_helper(tmp_path):
    f = tmp_path / "x.js"
    f.write_text("(function () { function ok() { return 1; } var h = ok; ok(); h(); missingHelper(); })();",
                 encoding="utf-8")
    assert undefined_calls(f) == ["x.js:1 missingHelper()"]


@pytest.mark.parametrize("path", _code_files(), ids=lambda p: p.name)
def test_every_bare_call_is_defined(path):
    assert undefined_calls(path) == []


# ---------------------------------------------------------------- node runner for frontend/js/logic.js

NODE_RUNNER = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { window: {}, console };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx, { filename: 'logic.js' });
const L = ctx.window.TC.logic;
const calls = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = calls.map(c => {
  const args = c.args.slice();
  if (c.measure) {
    const m = c.measure;
    args.push({
      width: (s, px) => {
        if (!(s in m.widths)) throw new Error('largura não tabelada: ' + JSON.stringify(s));
        return m.widths[s] * px / m.ref;
      },
      capTop: px => m.capTop * px / m.ref,
      descent: px => m.descent * px / m.ref,
    });
  }
  try { return { ok: true, value: L[c.fn].apply(null, args) }; }
  catch (e) { return { ok: false, error: String(e && e.stack || e) }; }
});
process.stdout.write(JSON.stringify(out));
"""


def run_logic(calls: list[dict], tmp_path: Path) -> list:
    if NODE is None:
        pytest.skip("node não está instalado")
    runner = tmp_path / "logic_runner.js"
    runner.write_text(NODE_RUNNER, encoding="utf-8")
    res = subprocess.run([NODE, str(runner), str(JS_DIR / "logic.js")], input=json.dumps(calls), capture_output=True,
                         text=True, encoding="utf-8", timeout=120)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    for c, r in zip(calls, out):
        assert r["ok"], f"{c['fn']}{c['args']!r}: {r.get('error')}"
    return [r["value"] for r in out]


def call(fn: str, *args, measure: dict | None = None) -> dict:
    d = {"fn": fn, "args": list(args)}
    if measure is not None:
        d["measure"] = measure
    return d


# ---------------------------------------------------------------- time ranges == models.parse_time_ranges

def _py_ranges(text: str):
    from takecut.models import parse_time_ranges

    try:
        return {"ranges": parse_time_ranges(text), "error": None}
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("Intervalo inválido"):
            return {"ranges": [], "error": ["invalid_part", msg.split('"')[1]]}
        if "entre 0 e 36000" in msg:
            return {"ranges": [], "error": ["bounds"]}
        if msg.startswith("O fim precisa"):
            return {"ranges": [], "error": ["order"]}
        if msg.startswith("No máximo"):
            return {"ranges": [], "error": ["too_many"]}
        raise


def _js_ranges(v: dict):
    e = v["error"]
    if e is None:
        return {"ranges": v["ranges"], "error": None}
    return {"ranges": [], "error": [e["code"], e["vars"]["part"]] if e["code"] == "invalid_part" else [e["code"]]}


RANGE_CASES = [
    "", "5-10, 25-30", "25-30;5-10", "5 - 10", "5–10", "5—10", "5 a 10", "5 até 10", "5até10", "1,5-3", "1.5-3",
    "10-5", "5-5", "0-36000", "0-36000.0004", "0-36000.001", "36000-36001", "-1-5", "abc", "5-10,", " , ;5-10",
    "5-10, 8-12, 11-20", "0.0625-1", "0.1875-0.3125", "1.0005-2.0015", "2.00049999-3", "0.0004-0.0006",
    "1" * 400 + "-5", "5-" + "9" * 30, "\x1c5-10\x1c", "\u30005-10\u3000", "\ufeff5-10", "\x855-10", "5\u2003-\u200310",
    "٥-١٠", "５-１０", "५.५-१०", "\U0001d7ce-\U0001d7d7", "5-10 ", "5-10x", "5--10", "5-1e3",
    ", ".join(f"{i}-{i + 0.5}" for i in range(20)), ", ".join(f"{i}-{i + 0.5}" for i in range(21)),
    ", ".join(f"{i}-{i + 1}" for i in range(30)),
]


def _random_range_cases(n: int) -> list[str]:
    import random

    rnd = random.Random(1234)
    nums = ["0", "5", "10", "0.0625", "1.5", "2,5", "36000", "35999.9995", "0.0005", "12.3456", "٣", "７", "9" * 25]
    seps = ["-", "–", "—", " a ", " até ", "--", "~", " "]
    joins = [", ", ";", ",", " ; ", "\u3000,", "\x1f;"]
    out = []
    for _ in range(n):
        parts = [f"{rnd.choice(nums)}{rnd.choice(seps)}{rnd.choice(nums)}" for _ in range(rnd.randint(1, 4))]
        out.append(rnd.choice(joins).join(parts))
    return out


def test_time_ranges_match_python_parser(tmp_path):
    cases = RANGE_CASES + _random_range_cases(400)
    got = run_logic([call("parseTimeRanges", c) for c in cases], tmp_path)
    mismatches = [(c, _py_ranges(c), _js_ranges(v)) for c, v in zip(cases, got) if _py_ranges(c) != _js_ranges(v)]
    assert not mismatches, mismatches[:10]
    assert sum(1 for c in cases if _py_ranges(c)["error"] is None) > 50, "poucos casos válidos"


def test_round3_is_python_round(tmp_path):
    values = [0.0625, 0.1875, 1.0005, 2.0625, 35999.9375, 0.0015, 1.2345, 7.0, 0.0004999, 123.4565]
    got = run_logic([call("round3", v) for v in values], tmp_path)
    assert got == [round(v, 3) for v in values]


# ---------------------------------------------------------------- profile names == api.validate_profile_name

PROFILE_CASES = [
    "Ana — Loja", "Ana – Loja", "Avatar (EN)", "São João", "D'Ávila", "a.", "con", "CON", "con.txt", "Con .x", "com1",
    "com0", "lpt9", "x/y", "x\\y", "x:y", "...", ". .", ".a", "a" * 60, "a" * 61, "", "   ", " ok ", "\x1cok\x1c",
    "\ufeffok", "ok\u3000", "tab\tin", "nova\nlinha", "emoji 😀", "日本語", "١٢٣", "x_y-z", "x+y", "x#y", "Ⅻ", "½ kg",
    "e\u0301", "ǅ", "ﬁ", "café.", " con ", "aux.backup", "nul ", "a" * 59 + "😀",
]


def _py_profile_ok(name: str) -> bool:
    from takecut.api import validate_profile_name
    from takecut.errors import InputError

    try:
        validate_profile_name(name)
        return True
    except InputError:
        return False


def test_profile_name_validator_matches_backend(tmp_path):
    got = run_logic([call("isValidProfileName", c) for c in PROFILE_CASES], tmp_path)
    mismatches = [(c, _py_profile_ok(c), v) for c, v in zip(PROFILE_CASES, got) if _py_profile_ok(c) != v]
    assert not mismatches, mismatches
    assert any(got) and not all(got)


# ---------------------------------------------------------------- preview rects == backend formulas

FORMATS = [
    {"orientation": "vertical", "resolution": "1080p"},
    {"orientation": "horizontal", "resolution": "1080p"},
    {"orientation": "vertical", "resolution": "720p"},
    {"orientation": "horizontal", "resolution": "720p"},
]


def _settings(fmt: dict, **sections):
    from takecut.models import Settings

    return Settings.from_dict({"format": fmt, **sections})


def test_canvas_size_matches_backend(tmp_path):
    from takecut.models import canvas_size

    got = run_logic([call("canvasSize", f) for f in FORMATS], tmp_path)
    assert [tuple(g) for g in got] == [canvas_size(_settings(f).format) for f in FORMATS]


def test_caption_rect_matches_backend(tmp_path):
    from dataclasses import asdict

    from takecut import captions
    from takecut.api import Api
    from takecut.models import canvas_size

    styles = {s["id"]: s for s in captions.list_styles()}
    cases = []
    for fmt in FORMATS:
        for sid in styles:
            for size, scale, stroke, max_words, pos in [(1.0, 1.0, 6, 0, (0.5, 0.7, 0.8)), (1.6, 0.6, 0, 3, (0.3, 0.2, 0.5)),
                                                        (0.7, 2.2, 14, 1, (0.9, 0.95, 0.3))]:
                cap = {"style": sid, "size": size, "stroke": stroke, "max_words": max_words,
                       "position": {"x": pos[0], "y": pos[1], "w": pos[2], "scale": scale}}
                cases.append((fmt, cap))
    calls = []
    expected = []
    for fmt, cap in cases:
        s = _settings(fmt, captions=cap)
        canvas = canvas_size(s.format)
        W, H = canvas
        x0, y0, x1, y1 = Api._caption_rect(s, canvas)
        expected.append([x0 / W, y0 / H, x1 / W, y1 / H])
        c = asdict(s.captions)
        calls.append(call("captionRect", c, styles[s.captions.style], c["position"], list(canvas)))
    got = run_logic(calls, tmp_path)
    for (fmt, cap), g, e in zip(cases, got, expected):
        assert [g["x0"], g["y0"], g["x1"], g["y1"]] == pytest.approx(e, abs=1e-9), (fmt, cap)


ARROW_POSITIONS = [
    {"x": 0.5, "y": 0.5, "w": 0.18, "scale": 1.0},
    {"x": 0.5, "y": 0.0, "w": 0.18, "scale": 1.0},  # kept inside the canvas
    {"x": 0.02, "y": 0.04, "w": 0.3, "scale": 1.4},
    {"x": 0.98, "y": 1.0, "w": 0.25, "scale": 0.7},
    {"x": 0.5, "y": 0.3, "w": 0.1, "scale": 0.3},
    {"x": 0.37, "y": 0.62, "w": 1.0, "scale": 3.0},
]


def test_arrow_rect_matches_rendered_ink(tmp_path):
    from PIL import ImageFont

    from takecut import overlays
    from takecut.api import Api
    from takecut.models import canvas_size

    calls, expected = [], []
    for fmt in FORMATS:
        for label, style in (("", "pill"), ("COMMENT YES", "pill"), ("COMMENT YES", "box"),
                             ("COMMENT YES", "bubble"), ("LINK NA BIO", "outline")):
            for pos in ARROW_POSITIONS:
                s = _settings(fmt, arrow={"enabled": True, "position": pos, "label": label, "style": style})
                canvas = canvas_size(s.format)
                png = tmp_path / f"arrow_{len(calls)}.png"
                spec = overlays.render_arrow(s.arrow, canvas, png, 60.0)
                x0, y0, x1, y1 = Api._ink_rect(spec, png)
                expected.append((canvas, [x0, y0, x1, y1]))
                ratio = 0.0
                if label:
                    font = ImageFont.truetype(overlays._badge_font_path(overlays.badge_style(s.arrow)["font"]), 400)
                    bl, _, br, _ = font.getbbox(label)
                    ratio = (br - bl) / 400
                calls.append(call("arrowRect", pos, list(canvas), label, ratio, style))
    got = run_logic(calls, tmp_path)
    for (canvas, e), g, c in zip(expected, got, calls):
        W, H = canvas
        px = [g["x0"] * W, g["y0"] * H, g["x1"] * W, g["y1"] * H]
        assert px == pytest.approx(e, abs=2.5), (canvas, c["args"][0], px, e)


HEADLINE_CASES = [
    ("vertical", "Como eu triplico as vendas", {"x": 0.5, "y": 0.16, "w": 0.86, "scale": 1.0}, 1.0, "#FFFFFF"),
    ("vertical", "Como eu triplico as vendas", {"x": 0.5, "y": 0.16, "w": 0.86, "scale": 1.0}, 1.0, ""),
    ("vertical", "Título curto", {"x": 0.5, "y": 0.02, "w": 0.6, "scale": 1.3}, 1.4, "#FFFFFF"),
    ("vertical", "Uma frase bem mais longa que precisa quebrar em várias linhas no vídeo", {"x": 0.4, "y": 0.9, "w": 0.7, "scale": 1.0}, 1.0, "#FFD000"),
    ("vertical", "Primeira linha\\nSegunda linha", {"x": 0.5, "y": 0.5, "w": 0.86, "scale": 1.0}, 1.0, ""),
    ("vertical", "Supercalifragilisticexpialidocious", {"x": 0.5, "y": 0.3, "w": 0.4, "scale": 1.0}, 2.0, "#FFFFFF"),
    ("horizontal", "Como eu triplico as vendas", {"x": 0.5, "y": 0.16, "w": 0.86, "scale": 1.0}, 1.0, "#FFFFFF"),
    ("horizontal", "Oferta relâmpago: só hoje! 🔥", {"x": 0.3, "y": 0.8, "w": 0.5, "scale": 1.2}, 1.0, ""),
]


def _headline_measure(face_path: str, emoji_path: str | None, text: str) -> dict:
    from PIL import ImageFont

    from takecut import overlays

    ref = 100.0
    font = ImageFont.truetype(face_path, ref)
    widths = overlays._Fonts(face_path, emoji_path, ref)  # text + colour-emoji runs, like the browser
    norm = overlays._normalize_text(text)
    strings: set[str] = set()
    for para in norm.split("\n"):
        strings.add(para)
        units = overlays._units(para)
        for i in range(len(units)):
            for j in range(i + 1, len(units) + 1):
                strings.add(" ".join(units[i:j]))
    return {
        "ref": ref,
        "widths": {s: widths.width(s) for s in strings},
        "capTop": -font.getbbox("H", anchor="ls")[1],
        "descent": font.getbbox("gjpqy", anchor="ls")[3],
    }


def test_headline_layout_matches_rendered_png(tmp_path):
    from takecut import fonts, overlays
    from takecut.api import Api
    from takecut.models import canvas_size

    index = fonts.get_font_index()
    face = index.resolve_first(overlays.HEADLINE_FONTS, bold=True)
    emoji = index.emoji_font() if hasattr(index, "emoji_font") else None
    calls, expected = [], []
    for orient, text, pos, size, bg in HEADLINE_CASES:
        s = _settings({"orientation": orient, "resolution": "1080p"},
                      headline={"enabled": True, "text": text, "position": pos, "size": size, "bg_color": bg})
        canvas = canvas_size(s.format)
        png = tmp_path / f"hl_{len(calls)}.png"
        spec = overlays.render_headline(s.headline, canvas, png)
        ink = Api._ink_rect(spec, png)
        expected.append((canvas, spec, ink))
        opts = {"canvas": list(canvas), "text": text, "size": size, "position": pos, "bg_color": bg}
        calls.append(call("headlineLayout", opts, measure=_headline_measure(face.path, emoji, text)))
    layouts = run_logic(calls, tmp_path)
    rects = run_logic([call("headlineRect", lay, c["args"][0]["position"], c["args"][0]["canvas"])
                       for lay, c in zip(layouts, calls)], tmp_path)
    for (canvas, spec, ink), lay, r, case in zip(expected, layouts, rects, HEADLINE_CASES):
        W, H = canvas
        assert lay["imgH"] == pytest.approx(spec.h, rel=0.012, abs=2), (case, lay, spec)
        assert lay["imgW"] == pytest.approx(spec.w, rel=0.03, abs=3), (case, lay, spec)
        # the box drawn over the preview: same vertical extent as the rendered ink
        assert r["y0"] * H == pytest.approx(ink[1], abs=0.02 * H), (case, r, ink)
        assert r["y1"] * H == pytest.approx(ink[3], abs=0.02 * H), (case, r, ink)


# ---------------------------------------------------------------- preview image size, boot cursor, live refresh

def test_preview_image_width_is_within_backend_limits(tmp_path):
    cases = [(0, 1), (None, 2), (263, 1), (263, 1.5), (433.6, 2), (50, 1), (5000, 3)]
    got = run_logic([call("previewImageWidth", w, d) for w, d in cases], tmp_path)
    assert got == [540, 540, 263, 395, 868, 120, 1920]


def test_boot_starts_polling_at_last_seq(tmp_path):
    got = run_logic([
        call("bootPlan", {"last_seq": 1234}),
        call("bootPlan", {"last_seq": 120}),
        call("bootPlan", {"last_seq": 0}),
        call("bootPlan", {}),
        call("bootPlan", {"last_seq": "12"}),
        call("historyLogs", [{"type": "log", "seq": 5}, {"type": "job", "seq": 6}, {"type": "log", "seq": 9},
                             {"type": "log", "seq": 11}], 10),
        call("afterPoll", {"lastSeq": 50, "catchingUp": False}, {"events": [{}] * 3, "last_seq": 53}),
        call("afterPoll", {"lastSeq": 0, "catchingUp": True}, {"events": [{}] * 500, "last_seq": 500}),
        call("afterPoll", {"lastSeq": 500, "catchingUp": True}, {"events": [{}] * 20, "last_seq": 520}),
        call("afterPoll", {"lastSeq": 7, "catchingUp": False}, None),
    ], tmp_path)
    assert got[0] == {"lastSeq": 1234, "catchingUp": False, "historyFrom": 934}
    assert got[1] == {"lastSeq": 120, "catchingUp": False, "historyFrom": 0}
    assert got[2] == {"lastSeq": 0, "catchingUp": False, "historyFrom": 0}
    assert got[3] == got[4] == {"lastSeq": 0, "catchingUp": True, "historyFrom": None}
    assert [e["seq"] for e in got[5]] == [5, 9]
    assert got[6] == {"lastSeq": 53, "catchingUp": False, "silent": False}
    assert got[7] == {"lastSeq": 500, "catchingUp": True, "silent": True}
    assert got[8] == {"lastSeq": 520, "catchingUp": False, "silent": True}
    assert got[9] == {"lastSeq": 7, "catchingUp": False, "silent": False}


def test_state_event_refresh_decisions(tmp_path):
    done = {"id": "a", "state": "done", "finished": 100, "created": 50}
    got = run_logic([
        call("refreshWhat", "folders"),
        call("refreshWhat", ["settings", "profiles"]),
        call("refreshWhat", None),
        call("touchesFolders", "folders"),
        call("touchesFolders", ["jobs", "folders"]),
        call("touchesFolders", "settings"),
        call("touchesFolders", None),
        call("refreshParts", {"settings": 1}),
        call("refreshParts", {"all": 1}),
        call("folderSnapshotUsable", 3, 3, 0),
        call("folderSnapshotUsable", 3, 4, 0),
        call("folderSnapshotUsable", 3, 3, 1),
        call("jobMergeAction", done, {"id": "a", "state": "running", "created": 50}),
        call("jobMergeAction", done, {"id": "a", "state": "running", "created": 150}),
        call("jobMergeAction", done, dict(done)),
        call("jobMergeAction", None, {"id": "b", "state": "queued"}),
    ], tmp_path)
    assert got[0] == ["folders"] and got[1] == ["settings", "profiles"] and got[2] == ["all"]
    assert got[3:7] == [True, True, False, False]
    assert got[7] == {"settings": True, "app_config": False, "profiles": False, "folders": False, "jobs": False}
    assert all(got[8].values())
    assert got[9:12] == [True, False, False]
    assert got[12:16] == ["skip", "update", "same", "update"]


def test_preview_requests_an_image_width():
    src = (JS_DIR / "preview.js").read_text(encoding="utf-8")
    assert "max_width: imageWidth()" in src
    assert re.search(r"function imageWidth\(\)", src)


# ---------------------------------------------------------------- "Preservar cenas" (scenes-panel.js)

def test_preserve_clock_and_ranges(tmp_path):
    from takecut.models import clean_preserve_entries

    clocks = ["12", "12.5", "12,5", "1:02.5", "1:02:03", " 0:04,5 ", "", "abc", "1:75", "-3", "١٢"]
    got = run_logic([call("parseClock", c) for c in clocks], tmp_path)
    assert got[:6] == [12, 12.5, 12.5, 62.5, 3723, 4.5]
    assert got[6] is None
    assert all(v is None or v != v for v in got[7:9])  # NaN comes back as null through JSON
    assert got[10] == 12  # Arabic-Indic digits, like the time ranges
    fmt = run_logic([call("fmtClock", v) for v in (0, 4.56, 62.5, 600)], tmp_path)
    assert fmt == ["0:00.0", "0:04.6", "1:02.5", "10:00.0"]
    cases = [("01.mp4", "2", "4,5", 8.9), ("01.mp4", "", "3", 8.9), ("01.mp4", "0", "", 8.9), ("01.mp4", "x", "3", 8.9),
             ("01.mp4", "", "", 8.9), ("01.mp4", "9.5", "", 8.9), ("01.mp4", "3", "3", 8.9), ("01.mp4", "2", "20", 8.9)]
    res = run_logic([call("preserveRange", *c) for c in cases], tmp_path)
    assert [r["error"] for r in res] == [None, None, None, "format", "empty", "after_end", "order", None]
    assert res[0]["entry"] == {"take": "01.mp4", "start": 2, "end": 4.5}
    assert res[1]["entry"] == {"take": "01.mp4", "start": None, "end": 3}
    assert res[7]["entry"]["end"] == 8.9
    for r in res:  # whatever the screen sends is what the backend keeps
        if r["entry"] is not None:
            assert clean_preserve_entries([r["entry"]])[0]["start"] == (r["entry"]["start"] if r["entry"]["start"] else None)
    merged = run_logic([call("addPreserve", [{"take": "a.mp4", "start": None, "end": None}],
                             {"take": "A.MP4", "start": None, "end": None})], tmp_path)[0]
    assert len(merged) == 1
