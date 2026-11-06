"""Dynamic caption styles rendered as ASS subtitles (burned by libass)."""
from __future__ import annotations

import math
import re
import struct
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any, Iterable

from PIL import ImageFont

from .errors import ConfigError
from .models import CaptionSettings, Word


@dataclass
class StylePreset:
    id: str
    label_pt: str
    label_en: str
    fonts: list
    bold: bool
    base_size: float
    max_words: int
    max_lines: int
    highlight_mode: str
    box: bool
    box_color: str
    box_opacity: float
    pop: bool
    strip_punct: bool
    shadow: float
    # ---- v3 ("lines" layout) fields. Their defaults keep the original renderer, so the 5 original styles are
    # untouched. Lengths marked "x cap" are multiples of the cap height, so every fallback font gets the same visual
    # size; tracking is a fraction of the em.
    layout: str = "block"  # "block": original renderer; "lines": measured per-line events (styles below)
    natural_case: str = ""  # case used while the user keeps the app default case ("upper"); "" = cap.case as is
    cap_height: float = 0.0  # cap height in 1080-px units (base_size is then only the line-height estimate)
    tracking: float = 0.0  # letter spacing of the style's first font, fraction of the em (\fsp)
    scale_x: float = 1.0  # horizontal scale of the style's first font (\fscx)
    font_tweaks: dict = field(default_factory=dict)  # other families: {"family": [scale_x, tracking]}
    faux_bold: bool = False  # ask libass for bold even when the family only has a regular face (synthetic bold)
    words_per_line: int = 0  # 0 = no per-line word limit
    max_chars: int = 0  # characters per chunk (0 = only the width limits it)
    clause_break: bool = False  # a chunk also ends after , ; :
    max_gap: float = 0.6  # a pause longer than this always starts a new chunk
    wrap: float = 1.0  # wrap width = position.w x canvas width x wrap
    fit: str = "chunk"  # too-wide text shrinks the whole "chunk" or each "line" on its own
    min_fit: float = 0.85  # smallest shrink factor before a chunk is split instead
    balance_lines: bool = False  # two-line chunks get the most even split instead of a greedy fill
    line_pitch: float = 0.0  # baseline-to-baseline distance (x cap)
    outline: float = 0.0  # outline width at the default stroke (x cap); scales with captions.stroke / 5
    outline_alpha: int = 0  # 0 = opaque .. 255 = invisible
    blur: float = 0.0  # edge blur (x cap)
    shadow_x: float = 0.0  # shadow offset (x cap)
    shadow_y: float = 0.0
    shadow_alpha: int = 0
    reveal: str = "none"  # "fade": every word fades in at its own onset (the chunk is laid out in advance)
    fade_ms: int = 100
    hold_after: float = 0.0  # seconds a chunk stays after its last word (until the next chunk at most)
    box_word: bool = False  # rounded box behind the active word (colour: highlight colour, default box_color)
    box_radius: float = 0.0  # x cap
    box_pad_x: float = 0.0  # x cap
    box_pad_y: float = 0.0  # x cap
    box_bridge: float = 0.0  # seconds the box spans the old and the new word when it jumps
    emphasis: str = "none"  # "auto": salient words in an italic serif
    emphasis_fonts: list = field(default_factory=list)
    emphasis_scale: float = 1.0  # emphasis cap height / base cap height
    emphasis_tracking: float = 0.0


CAPTION_STYLES: dict[str, StylePreset] = {
    "tiktok": StylePreset(
        "tiktok", "TikTok", "TikTok", ["Arial Black", "Arial", "Segoe UI", "Impact"], True,
        100.0, 3, 1, "every3", False, "#000000", 0.0, False, True, 2.0,
    ),
    "karaoke": StylePreset(
        "karaoke", "Karaokê", "Karaoke", ["Segoe UI", "Arial", "Verdana"], True,
        84.0, 6, 2, "active", False, "#000000", 0.0, False, True, 2.0,
    ),
    "box": StylePreset(
        "box", "Caixa", "Box", ["Segoe UI", "Arial", "Verdana"], True,
        76.0, 4, 2, "active", True, "#000000", 1.0, False, True, 0.0,
    ),
    "word": StylePreset(
        "word", "Palavra única", "Single word", ["Impact", "Arial Black", "Arial"], True,
        140.0, 1, 1, "none", False, "#000000", 0.0, True, True, 3.0,
    ),
    "classic": StylePreset(
        "classic", "Clássico", "Classic", ["Arial", "Segoe UI", "Verdana"], False,
        62.0, 10, 2, "none", False, "#000000", 0.0, False, False, 2.0,
    ),
    # ---- v3 styles, measured on the user's reference videos (sizes in 1080-px units, i.e. on a 1080x1920 canvas)
    "serif_clean": StylePreset(
        "serif_clean", "Serifa limpa", "Clean serif", ["Instrument Serif", "Times New Roman", "Georgia"], True,
        78.0, 5, 1, "none", False, "#000000", 0.0, False, False, 0.0,
        layout="lines", natural_case="none", cap_height=43.0, tracking=-0.02, scale_x=1.12, faux_bold=True,
        font_tweaks={"Times New Roman": [0.84, -0.025], "Georgia": [0.8, -0.01]},
        max_chars=24, clause_break=True, outline=0.04, blur=0.015, shadow_x=0.036, shadow_y=0.036,
        shadow_alpha=0x80, hold_after=0.0,
    ),
    "bold_reveal": StylePreset(
        "bold_reveal", "Revelação negrito", "Bold reveal",
        ["Montserrat Black", "Montserrat ExtraBold", "Segoe UI Black", "Arial Black"], True,
        71.0, 13, 4, "none", False, "#000000", 0.0, False, True, 0.0,
        layout="lines", cap_height=48.0, tracking=-0.085,
        font_tweaks={"Montserrat ExtraBold": [1.0, -0.08], "Segoe UI Black": [1.0, -0.032], "Arial Black": [0.9, -0.03]},
        words_per_line=4, clause_break=True, line_pitch=1.48, outline=0.067, shadow_x=0.031, shadow_y=0.125,
        reveal="fade", fade_ms=100, hold_after=0.3,
    ),
    "blue_box": StylePreset(
        "blue_box", "Caixa azul", "Blue box", ["Montserrat ExtraBold", "Montserrat Black", "Segoe UI Black", "Arial Black"],
        True, 70.0, 5, 1, "active", True, "#076CE2", 1.0, False, True, 0.0,
        layout="lines", cap_height=36.5, tracking=-0.045, scale_x=0.84,
        font_tweaks={"Montserrat Black": [0.82, -0.045], "Segoe UI Black": [0.91, -0.03], "Arial Black": [0.88, -0.03]},
        max_chars=26, clause_break=True, outline=0.049, outline_alpha=0x8C, blur=0.025, hold_after=0.4,
        box_word=True, box_radius=0.2, box_pad_x=0.36, box_pad_y=0.45, box_bridge=0.04,
    ),
    "editorial": StylePreset(
        "editorial", "Editorial misto", "Editorial mix",
        ["Plus Jakarta Sans SemiBold", "Plus Jakarta Sans", "Segoe UI Semibold", "Segoe UI"], False,
        130.0, 6, 2, "none", False, "#000000", 0.0, False, False, 0.0,
        layout="lines", natural_case="none", cap_height=67.0, tracking=-0.065,
        font_tweaks={"Segoe UI Semibold": [1.0, -0.055], "Segoe UI": [1.0, -0.05], "Georgia": [0.85, -0.01],
                     "Bodoni MT Condensed": [1.0, 0.0], "Inter ExtraBold": [1.0, -0.05]},
        words_per_line=3, clause_break=True, wrap=0.55 / 0.72, fit="line", min_fit=0.75, balance_lines=True,
        line_pitch=1.92, outline=0.067, outline_alpha=0xB3, blur=0.123, reveal="fade", fade_ms=100, hold_after=0.5,
        emphasis="auto", emphasis_fonts=["Instrument Serif", "Bodoni MT Condensed", "Georgia"], emphasis_scale=1.45,
        emphasis_tracking=-0.02,
    ),
}
DEFAULT_STYLE = "tiktok"


@dataclass
class AssDocument:
    text: str
    font_files: list
    events: int


def list_styles() -> list[dict]:
    out = []
    for p in CAPTION_STYLES.values():
        d = asdict(p)
        d["defaults"] = {"highlight_mode": p.highlight_mode, "max_words": p.max_words, "font": p.fonts[0] if p.fonts else "",
                         "emphasis_font": p.emphasis_fonts[0] if p.emphasis_fonts else "",
                         "reveal_ms": int(p.fade_ms) if p.reveal == "fade" else 0}
        # which of the per-style caption controls apply (the UI shows only these)
        d["controls"] = {"emphasis": p.layout == "lines" and p.emphasis != "none",
                         "reveal": p.reveal if p.layout == "lines" else "none",
                         "one_word": True}
        out.append(d)
    return out


def get_style(style_id: str) -> StylePreset:
    return CAPTION_STYLES.get(style_id) or CAPTION_STYLES[DEFAULT_STYLE]


# ---------------------------------------------------------------- text helpers

_CASE_FIRST = re.compile(r"\S+")


def _title_token(m: re.Match) -> str:
    tok = m.group(0).lower()
    for i, ch in enumerate(tok):
        if ch.isalpha():
            return tok[:i] + ch.upper() + tok[i + 1:]
    return tok


def apply_case(text: str, case: str) -> str:
    if case == "upper":
        return text.upper()
    if case == "lower":
        return text.lower()
    if case == "title":
        return _CASE_FIRST.sub(_title_token, text)
    return text


_KEEP_EDGE = set("%#@&*'’/\\{}$€£+=<>")


def _strip_punct(text: str) -> str:
    def strip_edge(s: str) -> str:
        i, j = 0, len(s)
        while i < j and s[i] not in _KEEP_EDGE and unicodedata.category(s[i]).startswith("P"):
            i += 1
        while j > i and s[j - 1] not in _KEEP_EDGE and unicodedata.category(s[j - 1]).startswith("P"):
            j -= 1
        return s[i:j]

    return " ".join(t for t in (strip_edge(p) for p in text.split()) if t)


_CLOSERS = "\"'”’»)]"


def _ends_sentence(text: str) -> bool:
    t = text.rstrip().rstrip(_CLOSERS)
    return t.endswith((".", "!", "?", "…"))


def group_words(words: list[Word], *, max_words: int, max_chars: int, max_gap: float = 0.6) -> list[list[Word]]:
    max_words = max(1, int(max_words or 1))
    chunks: list[list[Word]] = []
    cur: list[Word] = []
    cur_len = 0
    for w in words:
        text = str(w.text).strip()
        if not text:
            continue
        if cur:
            prev = cur[-1]
            new_len = cur_len + 1 + len(text)
            if (
                len(cur) >= max_words
                or (max_chars > 0 and new_len > max_chars)
                or (w.start - prev.end) > max_gap
                or _ends_sentence(str(prev.text))
            ):
                chunks.append(cur)
                cur, cur_len = [], 0
        cur.append(w)
        cur_len = len(text) if len(cur) == 1 else cur_len + 1 + len(text)
    if cur:
        chunks.append(cur)
    return chunks


def sample_words(text: str = "ONE LINE OF TEXT HERE", start: float = 0.0, word_dur: float = 0.32) -> list[Word]:
    out = []
    t = float(start)
    for tok in text.split():
        out.append(Word(tok, round(t, 4), round(t + word_dur, 4), 1.0))
        t += word_dur
    return out


def _escape(text: str) -> str:
    # a backslash followed by a word joiner can never start an ASS escape sequence
    return text.replace("\\", "\\⁠").replace("{", "\\{").replace("}", "\\}")


# ---------------------------------------------------------------- colours / fonts


def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = (hex_color or "#FFFFFF").lstrip("#")
    if len(h) != 6:
        h = "FFFFFF"
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def ass_color(hex_color: str, alpha: int = 0) -> str:
    r, g, b = _rgb(hex_color)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


def ass_inline_color(hex_color: str) -> str:
    r, g, b = _rgb(hex_color)
    return f"&H{b:02X}{g:02X}{r:02X}&"


@lru_cache(maxsize=128)
def em_ratio(path: str) -> float:
    """em size / ASS font size. libass sizes fonts by usWinAscent+usWinDescent (GDI compatible)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            base = 0
            if head[:4] == b"ttcf":
                fh.seek(12)
                base = struct.unpack(">I", fh.read(4))[0]
                fh.seek(base)
                head = fh.read(12)
            num = struct.unpack(">H", head[4:6])[0]
            fh.seek(base + 12)
            directory = fh.read(16 * num)
            tables = {}
            for i in range(num):
                tag, _cs, off, _ln = struct.unpack(">4sIII", directory[16 * i:16 * i + 16])
                tables[tag] = off
            fh.seek(tables[b"head"] + 18)
            upem = struct.unpack(">H", fh.read(2))[0]
            fh.seek(tables[b"OS/2"] + 74)
            wa, wd = struct.unpack(">hh", fh.read(4))
        if upem > 0 and wa + wd > 0:
            return upem / float(wa + wd)
    except (OSError, KeyError, struct.error, IndexError):
        pass
    try:
        f = ImageFont.truetype(path, 1000)
        a, d = f.getmetrics()
        if a + d > 0:
            return 1000.0 / (a + d)
    except OSError:
        pass
    return 1.0 / 1.15


_REF_EM = 200.0
_FONT_LOCK = threading.Lock()  # cached FreeType faces are shared between job threads


@lru_cache(maxsize=32)
def _ref_font(path: str) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, _REF_EM)


class TextMeasurer:
    """Measures text exactly as libass will size it for a given ASS font size."""

    def __init__(self, path: str):
        self.path = path
        self.ratio = em_ratio(path)
        self.font = _ref_font(path)
        self._cache: dict[str, float] = {}

    def width(self, text: str, ass_size: float) -> float:
        w = self._cache.get(text)
        if w is None:
            with _FONT_LOCK:
                w = self.font.getlength(text)
            self._cache[text] = w
        return w * ass_size * self.ratio / _REF_EM


def _font_index(fonts: Any):
    if fonts is not None:
        return fonts
    from .fonts import get_font_index

    return get_font_index()


def resolve_caption_face(cap: CaptionSettings, fonts: Any = None):
    preset = get_style(cap.style)
    cands = ([cap.font] if cap.font else []) + list(preset.fonts)
    face = _font_index(fonts).resolve_first(cands, bold=preset.bold)
    if face is None:
        raise ConfigError("Nenhuma fonte disponível para as legendas.", code="font_missing")
    return face


# ---------------------------------------------------------------- ASS builder


def _ts(cs: int) -> str:
    cs = max(0, int(cs))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _cs(t: float) -> int:
    return int(round(t * 100))


_POP = r"\fscx70\fscy70\t(0,90,\fscx110\fscy110)\t(90,160,\fscx100\fscy100)"
FIT_STEPS = (0.95, 0.9, 0.85)  # font-size factors tried before a chunk is split over more events


def build_ass(words: list[Word], cap: CaptionSettings, canvas: tuple[int, int], *, duration: float, fonts=None,
              emphasis_words: Iterable[str] | None = None) -> AssDocument:
    """emphasis_words: optional extra user words for styles with emphasis (added to cap.emphasis_words; always
    emphasized when present). cap.emphasis_font / emphasis_auto / reveal_ms / one_word tune the "lines" styles;
    one_word also works for the original styles (one word per caption)."""
    if get_style(cap.style).layout == "lines":
        return _build_lines(words, cap, canvas, duration=duration, fonts=fonts, emphasis_words=emphasis_words)
    W, H = int(canvas[0]), int(canvas[1])
    k = min(W, H) / 1080.0
    preset = get_style(cap.style)
    face = resolve_caption_face(cap, fonts)
    meas = TextMeasurer(face.path)

    fs = max(6.0, preset.base_size * cap.size * cap.position.scale * k)
    border = round(max(0.0, cap.stroke * k), 1)
    shadow = round(max(0.0, preset.shadow * k), 1)
    box_pad = round(max(2.0, fs * 0.16), 1) if preset.box else 0.0
    box_col = ass_color(preset.box_color, int(round((1.0 - max(0.0, min(1.0, preset.box_opacity))) * 255)))
    back_col = ass_color("#000000", 0x70)
    mode = cap.highlight_mode or preset.highlight_mode
    max_words = 1 if cap.one_word else (cap.max_words if cap.max_words > 0 else preset.max_words)
    max_lines = max(1, preset.max_lines)
    avail = max(fs * 0.5, (cap.position.w * W - 2 * max(border, box_pad) - shadow) * 0.985)
    limit = float(duration) if duration and duration > 0 else float("inf")
    cx, cy = int(round(cap.position.x * W)), int(round(cap.position.y * H))
    txt_col = ass_inline_color(cap.text_color)
    hl_col = ass_inline_color(cap.highlight_color)

    fontname = str(face.ass_name).replace(",", " ")
    bold = -1 if face.ass_bold else 0
    header = "\n".join([
        "[Script Info]",
        "; AutoClip Studio",
        "ScriptType: v4.00+",
        f"PlayResX: {W}",
        f"PlayResY: {H}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 2",
        "YCbCr Matrix: None",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        f"Style: Default,{fontname},{fs:.1f},{ass_color(cap.text_color)},{ass_color(cap.highlight_color)},"
        f"{ass_color(cap.stroke_color)},{back_col},{bold},0,0,0,100,100,0,0,1,{border:.1f},{shadow:.1f},5,10,10,10,1",
        # libass paints a BorderStyle 3 box with OutlineColour (verified by rendering); text itself is transparent
        f"Style: Box,{fontname},{fs:.1f},&HFF000000,&HFF000000,{box_col},&HFF000000,{bold},0,0,0,100,100,0,0,3,"
        f"{box_pad:.1f},0.0,5,10,10,10,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])
    if not cap.enabled:
        return AssDocument(header + "\n", [face.path], 0)

    items: list[Word] = []
    texts: list[str] = []
    for w in sorted(words, key=lambda w: (float(w.start), float(w.end))):
        t = " ".join(str(w.text).split())
        if preset.strip_punct:
            t = _strip_punct(t)
        t = apply_case(t, cap.case)
        if not t:
            continue
        s = float(w.start)
        items.append(Word(" ".join(str(w.text).split()), s, max(s, float(w.end)), w.prob))
        texts.append(t)

    sample = apply_case("Texto de exemplo para medir", cap.case)
    avg = max(1.0, meas.width(sample, fs) / len(sample))
    max_chars = max(1, int(max_lines * avail / avg))
    pos = {id(w): i for i, w in enumerate(items)}
    groups = [[pos[id(w)] for w in g] for g in group_words(items, max_words=max_words, max_chars=max_chars)]

    def line_w(idxs: list[int], size: float) -> float:
        return meas.width(" ".join(texts[i] for i in idxs), size)

    def wrap(idxs: list[int], size: float) -> list[list[int]]:
        lines: list[list[int]] = []
        cur: list[int] = []
        for i in idxs:
            if cur and line_w(cur + [i], size) > avail:
                lines.append(cur)
                cur = [i]
            else:
                cur.append(i)
        if cur:
            lines.append(cur)
        if len(lines) == 2 and len(idxs) > 2:
            best, best_w = lines, max(line_w(ln, size) for ln in lines)
            for cut in range(1, len(idxs)):
                a, b = idxs[:cut], idxs[cut:]
                mw = max(line_w(a, size), line_w(b, size))
                if mw <= avail and mw < best_w - 0.5:
                    best, best_w = [a, b], mw
            lines = best
        return lines

    def layout(idxs: list[int]) -> list[tuple[list[int], list[list[int]], float]]:
        widest = max(meas.width(texts[i], fs) for i in idxs)
        size = fs if widest <= avail else max(4.0, fs * avail / widest * 0.99)
        lines = wrap(idxs, size)
        if len(lines) <= max_lines:
            return [(idxs, lines, size)]
        # slightly too long for max_lines: shrink this event a little rather than splitting the chunk
        for f in FIT_STEPS:
            lines_f = wrap(idxs, size * f)
            if len(lines_f) <= max_lines:
                return [(idxs, lines_f, size * f)]
        out = []
        for j in range(0, len(lines), max_lines):
            part = [i for ln in lines[j:j + max_lines] for i in ln]
            out.extend(layout(part))
        return out

    chunks: list[tuple[list[int], list[list[int]], float]] = []
    for g in groups:
        chunks.extend(layout(g))

    def compose(lines: list[list[int]], hl: set, size: float, pop: bool, extra: str = "") -> str:
        tag = f"{{\\an5\\pos({cx},{cy})"
        if abs(size - fs) > 0.05:
            tag += f"\\fs{size:.1f}"
        tag += extra
        if pop:
            tag += _POP
        tag += "}"
        rows = []
        for ln in lines:
            parts = []
            for i in ln:
                t = _escape(texts[i])
                if i in hl:
                    t = f"{{\\1c{hl_col}}}{t}{{\\1c{txt_col}}}"
                parts.append(t)
            rows.append(" ".join(parts))
        return tag + "\\N".join(rows)

    # line boxes are asc+desc+2*ybord tall but lines advance by asc+desc: translucent boxes get ybord 0 so
    # overlapping areas are not double-darkened
    box_ybord = round(box_pad * 0.35, 1) if preset.box_opacity >= 0.999 else 0.0
    box_tag = f"\\xbord{box_pad:.1f}\\ybord{box_ybord:.1f}"
    events: list[str] = []
    prev_end = 0
    limit_cs = _cs(limit) if limit != float("inf") else None
    for ci, (idxs, lines, size) in enumerate(chunks):
        first, last = items[idxs[0]], items[idxs[-1]]
        if ci + 1 < len(chunks):
            nxt = items[chunks[ci + 1][0][0]].start
            end = nxt if (nxt - last.end) < 0.35 else min(nxt, last.end + 0.15)
        else:
            end = last.end + 0.15
        s_cs = max(_cs(first.start), prev_end)
        e_cs = _cs(min(end, limit))
        if limit_cs is not None and s_cs >= limit_cs:
            break
        if e_cs <= s_cs:
            continue
        if preset.box:
            events.append(f"Dialogue: 0,{_ts(s_cs)},{_ts(e_cs)},Box,,0,0,0,,{compose(lines, set(), size, preset.pop, box_tag)}")
        if mode == "active":
            bounds = [s_cs] + [_cs(items[i].start) for i in idxs[1:]] + [e_cs]
            for j in range(1, len(bounds)):
                bounds[j] = min(max(bounds[j], bounds[j - 1]), e_cs)
            popped = False
            for j, i in enumerate(idxs):
                a, b = bounds[j], bounds[j + 1]
                if b <= a:
                    continue
                pop = preset.pop and not popped
                popped = True
                events.append(f"Dialogue: 1,{_ts(a)},{_ts(b)},Default,,0,0,0,,{compose(lines, {i}, size, pop)}")
        else:
            hl = {i for i in idxs if i % 3 == 0} if mode == "every3" else set()
            events.append(f"Dialogue: 1,{_ts(s_cs)},{_ts(e_cs)},Default,,0,0,0,,{compose(lines, hl, size, preset.pop)}")
        prev_end = e_cs

    text = header + "\n" + "\n".join(events) + ("\n" if events else "")
    return AssDocument(text, [face.path], len(events))


# ================================================================ v3 styles: measured "lines" layout
#
# One event per text line, positioned with \an2\pos from metrics read from the font files (libass sizes a font so
# usWinAscent+usWinDescent == the ASS size), so lines get an exact pitch, word boxes land on the words and a chunk is
# laid out in advance (words that are not spoken yet are already in place, only transparent).

DEFAULT_CASE = CaptionSettings().case  # "upper": styles with a natural case use it while the user keeps this default
DEFAULT_HIGHLIGHT = CaptionSettings().highlight_color  # the box styles keep their own colour until the user picks one
DEFAULT_STROKE = CaptionSettings().stroke  # preset outlines are designed for the default stroke
MIN_SHOW = 0.25  # shortest time a chunk stays on screen (never past the next chunk)
CHUNK_BRIDGE = 0.2  # gaps between chunks shorter than this are bridged: no one-frame blank between them
EMPH_MIN_SCORE = 3.0


@lru_cache(maxsize=128)
def font_vmetrics(path: str) -> tuple[float, float, float]:
    """(ascent, descent, cap height) as fractions of the ASS font size, as libass lays out a line."""
    wa = wd = cap = None
    upem = 0
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            base = 0
            if head[:4] == b"ttcf":
                fh.seek(12)
                base = struct.unpack(">I", fh.read(4))[0]
                fh.seek(base)
                head = fh.read(12)
            num = struct.unpack(">H", head[4:6])[0]
            fh.seek(base + 12)
            directory = fh.read(16 * num)
            tables = {}
            for i in range(num):
                tag, _cs, off, ln = struct.unpack(">4sIII", directory[16 * i:16 * i + 16])
                tables[tag] = (off, ln)
            fh.seek(tables[b"head"][0] + 18)
            upem = struct.unpack(">H", fh.read(2))[0]
            off, ln = tables[b"OS/2"]
            fh.seek(off)
            os2 = fh.read(min(ln, 96))
            wa, wd = struct.unpack(">hh", os2[74:78])
            if len(os2) >= 90 and struct.unpack(">H", os2[0:2])[0] >= 2:
                c = struct.unpack(">h", os2[88:90])[0]
                cap = float(c) if c > 0 else None
    except (OSError, KeyError, struct.error, IndexError):
        wa = wd = None
    if wa is None or wd is None or wa + wd <= 0 or upem <= 0:
        try:
            a, d = ImageFont.truetype(path, 1000).getmetrics()
        except OSError:
            a, d = 800, 200
        wa, wd, upem, cap = a, d, 1000, None
    if cap is None:
        try:
            with _FONT_LOCK:
                bb = _ref_font(path).getbbox("H")
            cap = (bb[3] - bb[1]) * upem / _REF_EM
        except (OSError, ValueError):
            cap = 0.7 * upem
        if cap <= 0:
            cap = 0.7 * upem
    tot = float(wa + wd)
    return wa / tot, wd / tot, cap / tot


def _nname(s: str) -> str:
    return " ".join(str(s or "").lower().replace("-", " ").split())


@dataclass
class _Face:
    """A resolved font file plus the style's tuning for it (metrics are fractions of the ASS font size)."""
    face: Any
    meas: TextMeasurer
    asc: float
    desc: float
    cap: float
    em: float
    scale_x: float
    tracking: float  # fraction of the em
    bold_flag: int  # ASS bold field / \b value (-1 bold, 0 regular)

    @property
    def name(self) -> str:
        return str(self.face.ass_name).replace(",", " ")

    @property
    def path(self) -> str:
        return self.face.path

    def size_for(self, cap_px: float) -> float:
        return cap_px / self.cap

    def fsp(self, size: float) -> float:
        return self.tracking * self.em * size

    def width(self, text: str, size: float) -> float:
        """Advance width as libass lays the run out (\\fsp follows every glyph, \\fscx scales the whole run)."""
        if not text:
            return 0.0
        return self.scale_x * (self.meas.width(text, size) + len(text) * self.fsp(size))


def _face_names(face: Any) -> set:
    return {_nname(face.ass_name), _nname(getattr(face, "full_name", "")), _nname(f"{face.family} {face.style}")}


def _tuning(preset: StylePreset, face: Any, primary: str, sx: float, trk: float) -> tuple[float, float]:
    """The preset's scale/tracking are tuned for its first font; other families use font_tweaks (or neutral)."""
    if primary and (_nname(primary) in _face_names(face) or _nname(primary) == _nname(face.family)):
        return sx, trk
    for names in (_face_names(face), {_nname(face.family)}):
        for name, val in (preset.font_tweaks or {}).items():
            if _nname(name) in names:
                try:
                    return float(val[0]), float(val[1])
                except (TypeError, ValueError, IndexError):
                    return 1.0, 0.0
    return 1.0, 0.0


def _make_face(face: Any, sx: float, trk: float, bold_flag: int) -> _Face:
    asc, desc, capr = font_vmetrics(face.path)
    return _Face(face, TextMeasurer(face.path), asc, desc, capr, em_ratio(face.path), sx, trk, bold_flag)


def _v3_faces(cap: CaptionSettings, preset: StylePreset, fonts: Any) -> tuple[_Face, _Face | None]:
    index = _font_index(fonts)
    bf = resolve_caption_face(cap, index)
    sx, trk = _tuning(preset, bf, preset.fonts[0] if preset.fonts else "", preset.scale_x, preset.tracking)
    base = _make_face(bf, sx, trk, -1 if (bf.ass_bold or preset.faux_bold) else 0)
    emph = None
    if preset.emphasis != "none":
        user = str(cap.emphasis_font or "").strip()
        # the user's family wins: its italic file, else its upright face slanted by libass (\i1); an unknown family
        # falls back to the style's emphasis fonts
        ef = index.resolve_italic(user) if user else None
        if ef is None and user:
            ef = index.resolve(user, bold=False)
        if ef is None:
            ef = index.resolve_first_italic(list(preset.emphasis_fonts))
        if ef is None:  # no italic file anywhere: libass slants the upright face (\i1)
            ef = index.resolve_first(list(preset.emphasis_fonts), bold=False)
        first = preset.emphasis_fonts[0] if preset.emphasis_fonts else ""
        esx, etrk = _tuning(preset, ef, first, 1.0, preset.emphasis_tracking)
        emph = _make_face(ef, esx, etrk, -1 if ef.ass_bold else 0)
    return base, emph


# ---------------------------------------------------------------- emphasis (salient words in the italic serif)

_EMPH_STOP = frozenset("""
a about above after again against all almost also although always am an and another any anybody anyone anything
are around as at away back be because been before being below between both but by can cannot could did do does
doing done down during each either else enough even ever every everybody everyone everything few for from further
had has have having he her here hers herself him himself his how however i if in instead into is it its itself
just least less let lets like many may maybe me might mine more most much must my myself neither never next no
nobody none nor not nothing now of off often oh ok okay on once one only onto or other others our ours ourselves
out over own per please quite rather really right same several shall she should since so some somebody someone
something sometimes still such than that the their theirs them themselves then there these they thing things this
those though through thus till to too toward towards two three under unless until up upon us very via was way we
well were what whatever when where whether which while who whom whose why will with within without would yeah yes
yet you your yours yourself yourselves actually basically literally totally gonna wanna gotta kind sort lot lots
stuff bit first second last new old good great big little small bad best better sure hey
year years day days time times week weeks month months minute minutes hour hours today tonight tomorrow yesterday
morning night ago
o os um uma uns umas de do da dos das dum duma em no na nos nas num numa por pelo pela pelos pelas para pra pro
pras pros com sem sob sobre entre até após desde contra e ou mas nem que se porque pois porém quando como onde
quanto quanta quantos quantas qual quais quem cujo cuja eu tu você vocês ele ela eles elas nós vós me te lhe lhes
vos mim ti si comigo contigo meu minha meus minhas teu tua teus tuas seu sua seus suas nosso nossa nossos nossas
dele dela deles delas este esta estes estas esse essa esses essas aquele aquela aqueles aquelas isto isso aquilo
aqui aí ali lá cá já ainda só também muito muita muitos muitas pouco pouca poucos poucas mais menos bem mal tão
tanto tanta todo toda todos todas tudo nada algo alguém ninguém algum alguma alguns algumas nenhum nenhuma outro
outra outros outras mesmo mesma cada então agora depois antes sempre nunca hoje ontem amanhã sim não né tá daí
assim coisa coisas vez vezes ser é são era eram foi foram sou somos seja sejam estar está estão estava estou ter
tem têm tinha tenho temos haver há havia ir vai vão vou ia fazer faz fazem fez fiz poder pode podem posso dar dá
dão deu ver vê vi viu saber sabe sei querer quer quero ficar fica ficou deixar deixa precisa precisar preciso
dizer diz disse olha olhe vem veio gente cara tipo dois duas três primeiro primeira ano anos dia dias hora horas
minuto minutos semana semanas mês meses
""".split())
_EMPH_WEAK = frozenset("""
get gets got getting make makes made making go goes going went gone know knows knew known take takes took taking
taken see sees saw seen come comes came coming think thinks thought look looks looking looked want wants wanted
give gives gave given use uses used using find finds found tell tells told ask asks asked work works seem seems
feel feels felt try tries tried leave leaves left call calls called need needs needed keep keeps kept put puts
mean means meant show shows showed start starts started help helps helped turn turns run runs move moves live
lives believe hold holds bring brings happen happens happened write sit stand lose loses pay meet include set
learn change lead understand watch follow stop create speak read allow add spend grow open walk win offer remember
love consider appear buy wait serve send expect build stay fall cut reach remain say says said saying
hear hears heard listen listens talk talks hit hits went does doing tells telling
""".split())
_LY_NOUNS = frozenset("family belly jelly assembly supply butterfly anomaly rally ally bully lily fly holy ugly reply "
                      "italy july monopoly melancholy".split())
_NOUN_SUFFIX = ("tion", "tions", "sion", "sions", "ment", "ments", "ness", "ity", "ities", "ism", "ance", "ence",
                "ogy", "itis", "osis", "ção", "ções", "são", "sões", "mento", "mentos", "dade", "dades", "ismo",
                "ância", "ência", "gia", "ite")
_CONTRACTION = {"s", "re", "ve", "ll", "d", "t", "m"}


def _emph_core(text: str) -> str:
    core = _strip_punct(" ".join(str(text).split())).replace("’", "'").casefold()
    if "'" in core:
        head, _sep, tail = core.rpartition("'")
        if tail in _CONTRACTION and head:
            core = head
    return core


def emphasis_score(text: str, *, proper: bool = False, keywords: frozenset = frozenset()) -> float:
    """Deterministic salience of a word for the editorial emphasis: content words, longer/rarer first, never
    stopwords (English + Portuguese lists). Words in the user keyword list always win."""
    core = _emph_core(text)
    if not core or " " in core:
        return -math.inf
    if core in keywords:
        return 100.0 + len(core)
    letters = sum(ch.isalpha() for ch in core)
    if letters < 3 or letters < len(core) - 1 or core in _EMPH_STOP:
        return -math.inf
    s = float(letters)
    if letters >= 8 and core.endswith(_NOUN_SUFFIX):
        s += 2.0
    if core in _EMPH_WEAK:
        s -= 3.0
    elif core.endswith("ly") and core not in _LY_NOUNS and letters >= 5:
        s -= 6.0
    elif core.endswith("mente") and letters >= 8:
        s -= 6.0
    if proper:
        s += 2.0
    return s


def _match_key(text: str) -> str:
    """Comparison key of a word for the user's emphasis list: case, edge punctuation, contractions and accents
    are ignored ("Socks," == "socks", "inflamacao" == "inflamação")."""
    core = _emph_core(text)
    return "".join(ch for ch in unicodedata.normalize("NFKD", core) if not unicodedata.combining(ch))


def _manual_phrases(entries: Iterable[str] | None) -> list[tuple[str, ...]]:
    """User emphasis entries as word-key sequences (an entry with spaces is a phrase: its words in a row)."""
    out: list[tuple[str, ...]] = []
    for e in entries or []:
        if not isinstance(e, str):
            continue
        keys = tuple(k for k in (_match_key(p) for p in e.split()) if k)
        if keys and keys not in out:
            out.append(keys)
    return out


def _emph_allow(n_words: int, max_lines: int) -> int:
    """Emphasized words allowed in a chunk: one for short chunks, ~35 % (and at most one per line) otherwise."""
    if n_words <= 3:
        return 1
    return max(1, min(max_lines, int(0.35 * n_words + 0.5)))


# ---------------------------------------------------------------- chunking


@dataclass
class _Tok:
    raw: str  # transcript text (its punctuation decides the chunk breaks)
    text: str  # displayed text
    start: float
    end: float
    emph: bool = False
    score: float = -math.inf
    manual: bool = False  # in the user's emphasis list: always emphasized, never demoted


def _ends_clause(text: str) -> bool:
    t = text.rstrip().rstrip(_CLOSERS)
    return t.endswith((",", ";", ":", "—", "–"))


def split_balanced(lens: list[int], max_words: int, max_chars: int) -> list[tuple[int, int]]:
    """Fewest parts that respect max_words/max_chars and, among those, the most even one (smallest longest part).
    lens = displayed length of every word; returns [start, end) index ranges."""
    n = len(lens)
    if n == 0:
        return []
    max_words = max(1, int(max_words))
    pre = [0]
    for ln in lens:
        pre.append(pre[-1] + ln)

    def chars(a: int, b: int) -> int:
        return pre[b] - pre[a] + (b - a - 1)

    def ok(a: int, b: int) -> bool:
        return b - a <= max_words and (max_chars <= 0 or b - a == 1 or chars(a, b) <= max_chars)

    if ok(0, n):
        return [(0, n)]
    inf = float("inf")
    prev = [0.0] + [inf] * n
    back: list[list[int]] = []
    for _p in range(1, n + 1):
        cur = [inf] * (n + 1)
        arg = [-1] * (n + 1)
        for j in range(1, n + 1):
            for i in range(max(0, j - max_words), j):
                if prev[i] < inf and ok(i, j):
                    v = max(prev[i], chars(i, j))
                    if v < cur[j]:
                        cur[j], arg[j] = v, i
        back.append(arg)
        if cur[n] < inf:
            out, j = [], n
            for arg_p in reversed(back):
                i = arg_p[j]
                out.append((i, j))
                j = i
            return out[::-1]
        prev = cur
    return [(i, i + 1) for i in range(n)]


# ---------------------------------------------------------------- builder


def _rrect(x1: float, y1: float, x2: float, y2: float, r: float) -> str:
    r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    k = 0.45 * r  # bezier handle (1 - 0.552) * r from the corner
    return (f"m {x1 + r:.1f} {y1:.1f} l {x2 - r:.1f} {y1:.1f} b {x2 - k:.1f} {y1:.1f} {x2:.1f} {y1 + k:.1f} {x2:.1f} {y1 + r:.1f} "
            f"l {x2:.1f} {y2 - r:.1f} b {x2:.1f} {y2 - k:.1f} {x2 - k:.1f} {y2:.1f} {x2 - r:.1f} {y2:.1f} "
            f"l {x1 + r:.1f} {y2:.1f} b {x1 + k:.1f} {y2:.1f} {x1:.1f} {y2 - k:.1f} {x1:.1f} {y2 - r:.1f} "
            f"l {x1:.1f} {y1 + r:.1f} b {x1:.1f} {y1 + k:.1f} {x1 + k:.1f} {y1:.1f} {x1 + r:.1f} {y1:.1f}")


def _alpha(a: int) -> str:
    return f"&H{max(0, min(255, int(a))):02X}&"


def _build_lines(words: list[Word], cap: CaptionSettings, canvas: tuple[int, int], *, duration: float, fonts=None,
                 emphasis_words: Iterable[str] | None = None) -> AssDocument:
    W, H = int(canvas[0]), int(canvas[1])
    k = min(W, H) / 1080.0
    preset = get_style(cap.style)
    base, emph = _v3_faces(cap, preset, fonts)
    font_files = [base.path] + ([emph.path] if emph is not None and emph.path != base.path else [])

    scale = max(0.05, float(cap.size) * float(cap.position.scale) * k)
    cap_px = max(4.0, preset.cap_height * scale)
    fs = base.size_for(cap_px)
    efs = emph.size_for(cap_px * preset.emphasis_scale) if emph is not None else fs
    stroke_k = max(0.0, float(cap.stroke)) / float(DEFAULT_STROKE or 5)
    outline = round(preset.outline * cap_px * stroke_k, 2)
    blur = round(preset.blur * cap_px, 2) if outline > 0 else 0.0  # without an outline \blur would soften the letters
    shx, shy = round(preset.shadow_x * cap_px, 2), round(preset.shadow_y * cap_px, 2)
    mode = cap.highlight_mode or preset.highlight_mode
    case = preset.natural_case if (preset.natural_case and cap.case == DEFAULT_CASE) else cap.case
    max_words = cap.max_words if cap.max_words > 0 else preset.max_words
    max_lines = max(1, preset.max_lines)
    wpl = preset.words_per_line if preset.words_per_line > 0 else max_words
    wrap_w = max(2.0 * cap_px, cap.position.w * W * preset.wrap - 2 * outline - abs(shx))
    limit = float(duration) if duration and duration > 0 else float("inf")
    limit_cs = _cs(limit) if limit != float("inf") else None
    cx, cy = cap.position.x * W, cap.position.y * H
    txt_col = ass_inline_color(cap.text_color)
    hl_col = ass_inline_color(cap.highlight_color)
    box_hex = preset.box_color if cap.highlight_color.upper() == DEFAULT_HIGHLIGHT.upper() else cap.highlight_color
    box_alpha = int(round((1.0 - max(0.0, min(1.0, preset.box_opacity))) * 255))
    fade = preset.reveal == "fade"
    fade_ms = max(1, int(cap.reveal_ms if cap.reveal_ms > 0 else preset.fade_ms))
    oa, sa = preset.outline_alpha, preset.shadow_alpha
    pitch = preset.line_pitch * cap_px if preset.line_pitch > 0 else (base.asc + base.desc) * fs

    header = "\n".join([
        "[Script Info]",
        "; AutoClip Studio",
        "ScriptType: v4.00+",
        f"PlayResX: {W}",
        f"PlayResY: {H}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 2",
        "YCbCr Matrix: None",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        f"Style: Default,{base.name},{fs:.2f},{ass_color(cap.text_color)},{ass_color(cap.highlight_color)},"
        f"{ass_color(cap.stroke_color, oa)},{ass_color('#000000', sa)},{base.bold_flag},0,0,0,{base.scale_x * 100:.1f},"
        f"100,{base.fsp(fs):.2f},0,1,{outline:.2f},0.00,2,10,10,10,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])
    if not cap.enabled:
        return AssDocument(header + "\n", font_files, 0)

    # ---- words -> tokens -> clauses -> chunks
    toks: list[_Tok] = []
    for w in sorted(words, key=lambda w: (float(w.start), float(w.end))):
        raw = " ".join(str(w.text).split())
        t = _strip_punct(raw) if preset.strip_punct else raw
        t = apply_case(t, case)
        if not t:
            continue
        s = float(w.start)
        toks.append(_Tok(raw, t, s, max(s, float(w.end))))
    clauses: list[list[int]] = []
    cur: list[int] = []
    for i, tk in enumerate(toks):
        if cur:
            prev = toks[cur[-1]]
            if ((tk.start - prev.end) > preset.max_gap or _ends_sentence(prev.raw)
                    or (preset.clause_break and _ends_clause(prev.raw))):
                clauses.append(cur)
                cur = []
        cur.append(i)
    if cur:
        clauses.append(cur)
    groups: list[list[int]] = []
    for cl in clauses:
        for a, b in split_balanced([len(toks[i].text) for i in cl], max_words, preset.max_chars):
            groups.append(cl[a:b])

    # ---- emphasis: <= 1 per line, <= 35 % of the words (one word of slack), deterministic
    # user words (cap.emphasis_words + the emphasis_words argument) are always emphasized and count towards the
    # budget; with emphasis_auto off they are the only emphasized words
    if emph is not None and preset.emphasis == "auto":
        phrases = _manual_phrases(list(cap.emphasis_words or []) + list(emphasis_words or []))
        if phrases:
            keys = [_match_key(tk.raw) for tk in toks]
            for ph in phrases:
                for a in range(len(toks) - len(ph) + 1):
                    if tuple(keys[a:a + len(ph)]) == ph:
                        for i in range(a, a + len(ph)):
                            toks[i].emph = toks[i].manual = True
                            toks[i].score = 100.0 + len(toks[i].text)
        emph_total = words_total = 0
        for g in groups:
            words_total += len(g)
            n_manual = sum(1 for i in g if toks[i].manual)
            emph_total += n_manual
            if not cap.emphasis_auto:
                continue
            allow = min(_emph_allow(len(g), max_lines) - n_manual, int(0.35 * words_total + 1) - emph_total)
            if allow <= 0:
                continue
            scored = []
            for i in g:
                if toks[i].manual:
                    continue
                prev_raw = toks[i - 1].raw if i > 0 else ""
                proper = (i > 0 and not _ends_sentence(prev_raw) and toks[i].raw[:1].isupper()
                          and _emph_core(toks[i].raw) != "i")
                sc = emphasis_score(toks[i].raw, proper=proper)
                toks[i].score = sc
                if sc >= EMPH_MIN_SCORE:
                    scored.append((-sc, i))
            for _neg, i in sorted(scored)[:allow]:
                toks[i].emph = True
                emph_total += 1

    def tok_w(i: int) -> float:  # advance at fit 1.0 (everything scales linearly with the fit factor)
        tk = toks[i]
        return emph.width(tk.text, efs) if (tk.emph and emph is not None) else base.width(tk.text, fs)

    space_w = base.width(" ", fs)

    def line_w(line: list[int]) -> float:
        return sum(tok_w(i) for i in line) + space_w * max(0, len(line) - 1)

    def greedy(idxs: list[int], limit_w: float) -> list[list[int]]:
        lines: list[list[int]] = []
        cur_l: list[int] = []
        for i in idxs:
            if cur_l and (len(cur_l) >= wpl or line_w(cur_l + [i]) > limit_w):
                lines.append(cur_l)
                cur_l = [i]
            else:
                cur_l.append(i)
        if cur_l:
            lines.append(cur_l)
        if preset.balance_lines and len(lines) == 2 and len(idxs) > 2:
            best, best_w = lines, max(line_w(ln) for ln in lines)
            for c in range(1, len(idxs)):
                a, b = idxs[:c], idxs[c:]
                if len(a) > wpl or len(b) > wpl:
                    continue
                mw = max(line_w(a), line_w(b))
                if mw <= limit_w and mw < best_w - 0.5:
                    best, best_w = [a, b], mw
            lines = best
        return lines

    def one_emphasis_per_line(lines: list[list[int]]) -> None:
        for ln in lines:
            marked = [i for i in ln if toks[i].emph and not toks[i].manual]
            if marked and any(toks[i].manual for i in ln):  # a user word owns the line
                for i in marked:
                    toks[i].emph = False
            elif len(marked) > 1:
                keep = max(marked, key=lambda i: (toks[i].score, -i))
                for i in marked:
                    toks[i].emph = i == keep

    def demote(idxs: list[int], keep: int) -> bool:
        """Keep at most `keep` emphasized words (user words always stay); True when one was demoted."""
        keep = max(0, keep - sum(1 for i in idxs if toks[i].manual))
        marked = sorted((i for i in idxs if toks[i].emph and not toks[i].manual), key=lambda i: (toks[i].score, -i))
        for i in marked[:max(0, len(marked) - keep)]:
            toks[i].emph = False
        return len(marked) > keep

    def try_layout(idxs: list[int]):
        widest = max(tok_w(i) for i in idxs)
        f0 = 1.0 if widest <= wrap_w else max(0.2, wrap_w / widest * 0.995)
        if preset.fit == "line":
            for limit_w in (wrap_w, wrap_w / max(0.3, preset.min_fit)):
                lines = greedy(idxs, limit_w)
                if len(lines) <= max_lines:
                    one_emphasis_per_line(lines)
                    fits = [min(1.0, wrap_w / max(1e-6, line_w(ln)) * 0.995) for ln in lines]
                    if all(f >= preset.min_fit - 1e-9 or len(ln) == 1 for f, ln in zip(fits, lines)):
                        return [(idxs, lines, fits)], f0
        else:
            for step in (1.0, 0.95, 0.9, 0.85):
                f = f0 * step
                if step < 1.0 and f < preset.min_fit - 1e-9:
                    break
                lines = greedy(idxs, wrap_w / f)
                if len(lines) <= max_lines:
                    one_emphasis_per_line(lines)
                    return [(idxs, lines, [f] * len(lines))], f0
        return None, f0

    def layout(idxs: list[int]) -> list[tuple[list[int], list[list[int]], list[float]]]:
        demote(idxs, _emph_allow(len(idxs), max_lines))
        while True:
            res, f0 = try_layout(idxs)
            if res is not None:
                return res
            if not demote(idxs, max(1, sum(toks[i].emph for i in idxs) - 1)):  # wide emphasis first, then split
                break
        if len(idxs) == 1:
            return [(idxs, [idxs], [f0])]
        tot = sum(len(toks[i].text) + 1 for i in idxs)
        acc, cut, best = 0, 1, None
        for c in range(1, len(idxs)):
            acc += len(toks[idxs[c - 1]].text) + 1
            d = abs(tot - 2 * acc)
            if best is None or d < best:
                best, cut = d, c
        return layout(idxs[:cut]) + layout(idxs[cut:])

    chunks: list[tuple[list[int], list[list[int]], list[float]]] = []
    for g in groups:
        chunks.extend(layout(g))
    if cap.one_word:  # same words, emphasis and size as the chunks, but every word is its own event
        chunks = [c for cidx, _lines, _fits in chunks for i in cidx for c in layout([i])]

    # ---- events
    def font_tags(face: _Face, size: float, italic: bool) -> str:
        return (f"\\fn{face.name}\\b{1 if face.bold_flag else 0}\\i{1 if italic else 0}\\fs{size:.2f}"
                f"\\fsp{face.fsp(size):.2f}\\fscx{face.scale_x * 100:.1f}")

    events: list[str] = []
    prev_end = 0
    for ci, (cidx, lines, fits) in enumerate(chunks):
        first, last = toks[cidx[0]], toks[cidx[-1]]
        nxt = toks[chunks[ci + 1][0][0]].start if ci + 1 < len(chunks) else None
        end = last.end + max(0.0, preset.hold_after)
        if nxt is not None:
            if nxt - end < CHUNK_BRIDGE:
                end = nxt
            end = max(min(end, nxt), min(first.start + MIN_SHOW, nxt))
        else:
            end = max(end, first.start + MIN_SHOW)
        s_cs = max(_cs(first.start), prev_end)
        e_cs = _cs(min(end, limit))
        if limit_cs is not None and s_cs >= limit_cs:
            break
        if e_cs <= s_cs:
            continue
        order = [i for ln in lines for i in ln]  # reading order == time order
        onset = {i: min(max(_cs(toks[i].start), s_cs), e_cs) for i in order}

        # vertical block: from the caps of the first line to the baseline of the last one, centred on the position
        n = len(lines)
        b0 = cy - ((n - 1) * pitch - cap_px) / 2.0
        has_emph = emph is not None and any(toks[i].emph for i in order)
        top = b0 - cap_px * (preset.emphasis_scale if has_emph else 1.0) * 1.12 - outline
        bottom = b0 + (n - 1) * pitch + max(base.desc * fs, cap_px * 0.3) + outline + max(0.0, shy)
        margin = 0.01 * H
        if bottom - top < H - 2 * margin:  # keep the whole block on the canvas
            if top < margin:
                b0 += margin - top
            elif bottom > H - margin:
                b0 -= bottom - (H - margin)

        geo: dict[int, tuple[float, float, float, float]] = {}
        for li, (ln, f) in enumerate(zip(lines, fits)):
            baseline = b0 + li * pitch
            bsize, esize = fs * f, efs * f
            runs = [(emph, esize) if (toks[i].emph and emph is not None) else (base, bsize) for i in ln]
            metric_runs = runs + ([(base, bsize)] if len(ln) > 1 else [])
            desc = max(face.desc * size for face, size in metric_runs)
            lw = line_w(ln) * f
            half = lw / 2.0
            x = cx
            if lw + 2 * margin < W:
                x = min(max(x, half + margin), W - half - margin)
            last_face, last_size = runs[-1]
            pos_x = x + last_face.scale_x * last_face.fsp(last_size) / 2.0  # centre the ink, not the trailing \fsp
            pos_y = baseline + desc
            # word geometry for the boxes: libass lays the line out over [pos_x - lw/2, pos_x + lw/2]
            xx = pos_x - half
            sp = base.width(" ", bsize)
            for (face, size), i in zip(runs, ln):
                adv = face.width(toks[i].text, size)
                geo[i] = (xx, xx + adv - face.scale_x * face.fsp(size), baseline - cap_px * f, baseline)
                xx += adv + sp

            line_start = max(s_cs, onset[ln[0]]) if fade else s_cs
            if line_start >= e_cs:
                continue
            lead = f"{{\\an2\\pos({pos_x:.1f},{pos_y:.1f})"
            if blur > 0:
                lead += f"\\blur{blur:.2f}"
            if shx or shy:
                lead += f"\\xshad{shx:.2f}\\yshad{shy:.2f}"
            if abs(f - 1.0) > 1e-6:
                lead += f"\\fs{bsize:.2f}"
            if base.tracking:  # the style's Spacing field is ignored by libass: tracking must be an override
                lead += f"\\fsp{base.fsp(bsize):.2f}"
            lead += "}"
            parts = []
            for i in ln:
                tk = toks[i]
                tags = ""
                is_e = tk.emph and emph is not None
                if is_e:
                    tags += font_tags(emph, esize, True)
                if fade:  # ms from the event start; the word is in place but transparent until its onset
                    a = min(max(0, int(round((tk.start - line_start / 100.0) * 1000))), (e_cs - line_start) * 10)
                    tags += (f"\\1a&HFF&\\3a&HFF&\\4a&HFF&\\t({a},{a + fade_ms},"
                             f"\\1a&H00&\\3a{_alpha(oa)}\\4a{_alpha(sa)})")
                if not preset.box_word:
                    if mode == "every3":
                        tags += f"\\1c{hl_col if i % 3 == 0 else txt_col}"
                    elif mode == "active":
                        j = order.index(i)
                        a0 = max(0, (onset[i] - line_start) * 10)
                        tags += f"\\1c{txt_col}\\t({a0},{a0 + 1},\\1c{hl_col})"
                        if j + 1 < len(order):
                            a1 = max(a0 + 1, (onset[order[j + 1]] - line_start) * 10)
                            tags += f"\\t({a1},{a1 + 1},\\1c{txt_col})"
                piece = (f"{{{tags}}}" if tags else "") + _escape(tk.text)
                if is_e and i != ln[-1]:
                    piece += f"{{{font_tags(base, bsize, False)}}}"
                parts.append(piece)
            events.append(f"Dialogue: {1 + li},{_ts(line_start)},{_ts(e_cs)},Default,,0,0,0,,{lead}{' '.join(parts)}")

        # ---- word boxes behind the text (layer 0); "{box:j}" names the chunk word the box marks
        if preset.box_word and mode in ("active", "every3") and geo:
            px, py, rad = preset.box_pad_x * cap_px, preset.box_pad_y * cap_px, preset.box_radius * cap_px
            bblur = round(max(0.3, preset.blur * cap_px), 2)
            tag = (f"{{\\an7\\pos(0,0)\\fscx100\\fscy100\\bord0\\shad0\\blur{bblur:.2f}"
                   f"\\1c{ass_inline_color(box_hex)}\\1a{_alpha(box_alpha)}\\p1}}")

            def rect(i0: int, i1: int) -> str:
                g0, g1 = geo[i0], geo[i1]
                return _rrect(min(g0[0], g1[0]) - px, min(g0[2], g1[2]) - py, max(g0[1], g1[1]) + px,
                              max(g0[3], g1[3]) + py, rad)

            if mode == "every3":
                marked = [i for i in order if i % 3 == 0 and i in geo]
                if marked:
                    events.append(f"Dialogue: 0,{_ts(s_cs)},{_ts(e_cs)},Default,,0,0,0,,{tag}"
                                  f"{' '.join(rect(i, i) for i in marked)}")
            else:
                line_of = {i: li for li, ln in enumerate(lines) for i in ln}
                bridge = max(1, _cs(preset.box_bridge)) if preset.box_bridge > 0 else 0
                for j, i in enumerate(order):
                    a = onset[i] if j else s_cs
                    b = onset[order[j + 1]] if j + 1 < len(order) else e_cs
                    if b <= a or i not in geo:
                        continue
                    if bridge and j and line_of[order[j - 1]] == line_of[i] and order[j - 1] in geo:
                        m = min(b, a + bridge)  # one frame where the box spans the old and the new word
                        events.append(f"Dialogue: 0,{_ts(a)},{_ts(m)},Default,,0,0,0,,{{box:{j}}}{tag}"
                                      f"{rect(order[j - 1], i)}")
                        a = m
                    if b > a:
                        events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Default,,0,0,0,,{{box:{j}}}{tag}{rect(i, i)}")
        prev_end = e_cs

    text = header + "\n" + "\n".join(events) + ("\n" if events else "")
    return AssDocument(text, font_files, len(events))
