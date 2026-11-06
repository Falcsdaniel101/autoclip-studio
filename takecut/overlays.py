"""Headline (TikTok-style text with per-line rounded boxes + colour emoji) and TikTok-Shop arrow,
rendered with Pillow as transparent PNG overlays placed on the output canvas."""
from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .errors import ConfigError
from .events import null_log
from .models import ArrowSettings, HeadlineSettings, parse_time_ranges

_LOCK = threading.RLock()  # cached FreeType faces are shared between job threads
SS = 4  # supersampling factor for anti-aliased shapes
EMOJI_SCALE = 0.86
HEADLINE_FONTS = ["Segoe UI", "Arial", "Verdana"]
PARA_FIT_MIN = 0.85  # shrink the headline down to this factor before wrapping a typed line
ARROW_BOUNCE = 0.03 * 1920 / 1080  # bounce amplitude as a fraction of the canvas short side (58 px at 1080)
# the arrow PNG is the pulse's PEAK: the final video shrinks it to 1/PEAK and back, ARROW_PULSE_HZ times a second
ARROW_PULSE_PEAK = 1.12
ARROW_PULSE_HZ = 1.5
BADGE_FONT = "Montserrat-Black.ttf"
BADGE_BORDER = (0, 0, 0, 255)
MIN_WINDOW_S = 0.1  # shorter visibility windows (after clamping to the video) are dropped


@dataclass
class OverlaySpec:
    png: str
    x: int
    y: int
    w: int
    h: int
    start: float
    end: float | None
    motion: str = "none"
    bounce_px: int = 0
    bounce_hz: float = 0.0
    # motion "pulse": the PNG is the peak; it shrinks to pulse_min (fraction of the PNG) and back pulse_hz times a second
    pulse_min: float = 1.0
    pulse_hz: float = 0.0
    # visibility windows in final-video seconds; None = [start, end] (end None = until the end). [] = never shown
    # (render_final omits it); start/end mirror the first window for older callers
    windows: list[tuple[float, float]] | None = None
    warning: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        if self.windows is not None:
            d["windows"] = [[float(a), float(b)] for a, b in self.windows]
        return d


def _rgb(hex_color: str, default=(255, 255, 255)) -> tuple[int, int, int]:
    h = (hex_color or "").lstrip("#")
    if len(h) != 6:
        return default
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return default


def _luma(rgb: tuple[int, int, int]) -> float:
    r, g, b = (c / 255.0 for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _font_index(fonts: Any):
    if fonts is not None:
        return fonts
    from .fonts import get_font_index

    return get_font_index()


def headline_time_range(h: HeadlineSettings, final_duration: float) -> tuple[float, float]:
    final = max(0.0, float(final_duration or 0.0))
    if h.duration_mode == "first":
        return 0.0, min(max(0.0, float(h.first_seconds)), final)
    if h.duration_mode == "custom":
        min_len = min(0.1, final) if final > 0 else 0.0
        start = min(max(0.0, float(h.custom_start)), max(0.0, final - min_len))
        end = min(max(float(h.custom_end), start + min_len), final)
        if end <= start:
            end = min(final, start + min_len) if final > start else start + 0.1
        return start, end
    return 0.0, final


# ---------------------------------------------------------------- emoji segmentation

_EMOJI_SINGLES = {
    0x231A, 0x231B, 0x2328, 0x23CF, 0x2934, 0x2935, 0x2B05, 0x2B06, 0x2B07, 0x2B1B, 0x2B1C, 0x2B50, 0x2B55,
    0x3030, 0x303D, 0x3297, 0x3299, 0x24C2,
}
_JOINERS = {0xFE0F, 0xFE0E, 0x20E3}


def _is_emoji(cp: int) -> bool:
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x23E9 <= cp <= 0x23FA
        or cp in _EMOJI_SINGLES
    )


def _is_modifier(cp: int) -> bool:
    return 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F or cp in _JOINERS


def split_emoji(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_emoji, run). ZWJ sequences become their component glyphs side by side
    (no shaping engine available); variation selectors / skin modifiers are dropped."""
    out: list[tuple[bool, str]] = []

    def push(is_emoji: bool, s: str) -> None:
        if not s:
            return
        if out and out[-1][0] == is_emoji:
            out[-1] = (is_emoji, out[-1][1] + s)
        else:
            out.append((is_emoji, s))

    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        cp = ord(ch)
        nxt = ord(text[i + 1]) if i + 1 < n else 0
        if ch in "0123456789#*" and nxt in (0xFE0F, 0x20E3):
            j = i + 1
            while j < n and ord(text[j]) in _JOINERS:
                j += 1
            push(False, ch)
            i = j
            continue
        if _is_emoji(cp) or (nxt == 0xFE0F and not ch.isspace()):
            glyphs = [ch]
            j = i + 1
            if 0x1F1E6 <= cp <= 0x1F1FF and j < n and 0x1F1E6 <= ord(text[j]) <= 0x1F1FF:
                glyphs.append(text[j])
                j += 1
            while j < n:
                c = ord(text[j])
                if _is_modifier(c):
                    j += 1
                elif c == 0x200D and j + 1 < n:
                    glyphs.append(text[j + 1])
                    j += 2
                else:
                    break
            push(True, "".join(glyphs))
            i = j
            continue
        if cp in _JOINERS or cp == 0x200D or 0x1F3FB <= cp <= 0x1F3FF:
            i += 1
            continue
        push(False, ch)
        i += 1
    return out


# ---------------------------------------------------------------- headline


@lru_cache(maxsize=64)
def _font(path: str, size: float) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


class _Fonts:
    def __init__(self, text_path: str, emoji_path: str | None, px: float):
        self.px = px
        self.text = _font(text_path, round(px, 2))
        self.emoji = _font(emoji_path, round(px * EMOJI_SCALE, 2)) if emoji_path else None
        cap_top = -self.text.getbbox("H", anchor="ls")[1]
        desc = self.text.getbbox("gjpqy", anchor="ls")[3]
        self.asc = cap_top + 0.12 * px
        self.desc = max(desc, 0.18 * px)
        self.space = self.text.getlength(" ")
        self.emoji_center = 0.0
        self.e_left, self.e_cell, self.e_gap = 0.0, px, 0.1 * px
        if self.emoji is not None:
            ink = _emoji_ink(emoji_path, round(px * EMOJI_SCALE, 2))
            if ink:
                # emoji glyph advances are much wider than the drawing: lay emoji out by their ink cell
                self.e_left, self.e_cell = ink[0], ink[2] - ink[0]
                self.emoji_center = (ink[1] + ink[3]) / 2.0

    def run_width(self, is_emoji: bool, run: str) -> float:
        if is_emoji and self.emoji is not None:
            return len(run) * (self.e_cell + self.e_gap)
        return self.text.getlength(run)

    def width(self, s: str) -> float:
        return sum(self.run_width(e, r) for e, r in split_emoji(s))

    def draw_run(self, td: ImageDraw.ImageDraw, ed: ImageDraw.ImageDraw, x: float, base: float, center: float,
                 is_emoji: bool, run: str, fill, stroke: int, stroke_fill) -> float:
        if is_emoji and self.emoji is not None:
            for ch in run:
                ed.text((x + self.e_gap / 2 - self.e_left, center - self.emoji_center), ch, font=self.emoji,
                        anchor="ls", embedded_color=True)
                x += self.e_cell + self.e_gap
            return x
        td.text((x, base), run, font=self.text, anchor="ls", fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)
        return x + self.text.getlength(run)


@lru_cache(maxsize=32)
def _emoji_ink(path: str, size: float) -> tuple[float, float, float, float] | None:
    font = _font(path, size)
    dim = int(size * 3) + 10
    im = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    ox, oy = int(size * 0.5), int(size * 2)
    ImageDraw.Draw(im).text((ox, oy), "\U0001F600", font=font, anchor="ls", embedded_color=True)
    bb = im.getchannel("A").getbbox()
    if not bb:
        return None
    return bb[0] - ox, bb[1] - oy, bb[2] - ox, bb[3] - oy


def _units(para: str) -> list[str]:
    """Words for wrapping; emoji/punctuation-only tokens stick to their neighbour so they never sit alone on a line."""
    out: list[str] = []
    lead = ""
    for tok in para.split():
        if not any(c.isalnum() for c in tok):
            if out:
                out[-1] = f"{out[-1]} {tok}"
            else:
                lead = f"{lead} {tok}".strip()
            continue
        out.append(f"{lead} {tok}".strip() if lead else tok)
        lead = ""
    if lead:
        out.append(lead)
    return out


def _wrap(paragraphs: list[str], f: _Fonts, max_w: float) -> list[str]:
    lines: list[str] = []
    for para in paragraphs:
        words = _units(para)
        if not words:
            lines.append("")
            continue
        cur = ""
        for w in words:
            cand = f"{cur} {w}" if cur else w
            if cur and f.width(cand) > max_w:
                lines.append(cur)
                cur = w
            else:
                cur = cand
        lines.append(cur)
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return lines


def _normalize_text(text: str) -> str:
    t = text.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")
    return "\n".join(" ".join(p.split()) for p in t.split("\n"))


def render_headline(h: HeadlineSettings, canvas, out_png: Path, *, fonts=None, text_override: str | None = None,
                    final_duration: float | None = None) -> OverlaySpec | None:
    if not h.enabled:
        return None
    idx = _font_index(fonts)
    with _LOCK:
        return _render_headline(h, canvas, out_png, idx, text_override, final_duration)


def _render_headline(h: HeadlineSettings, canvas, out_png: Path, idx, text_override: str | None,
                     final_duration: float | None) -> OverlaySpec | None:
    if not h.enabled:
        return None
    text = _normalize_text(h.text if text_override is None else str(text_override))
    if not text.strip():
        return None
    W, H = int(canvas[0]), int(canvas[1])
    face = idx.resolve_first(([h.font] if h.font else []) + HEADLINE_FONTS, bold=True)
    if face is None:
        raise ConfigError("Nenhuma fonte disponível para o título.", code="font_missing")
    emoji_path = idx.emoji_font() if hasattr(idx, "emoji_font") else None

    has_bg = bool(h.bg_color)
    text_rgb = _rgb(h.text_color, (0, 0, 0))
    bg_rgb = _rgb(h.bg_color, (255, 255, 255)) if has_bg else (0, 0, 0)
    stroke_rgb = (0, 0, 0) if _luma(text_rgb) >= 0.5 else (255, 255, 255)

    px = (0.040 if H >= W else 0.060) * H * h.size * h.position.scale
    paragraphs = text.split("\n")
    box_max = max(10.0, min(h.position.w * W, W - 8.0))
    for _ in range(6):
        f = _Fonts(face.path, emoji_path, px)
        padx = 0.35 * px if has_bg else 0.0
        stroke = 0 if has_bg else max(2, int(round(0.08 * px)))
        max_text = box_max - 2 * padx - 2 * stroke
        widest = max((f.width(w) for p in paragraphs for w in _units(p)), default=0.0)
        target = px
        if widest > max_text:
            target = px * max_text / widest * 0.98
        # a line the user typed that is only slightly too wide is kept whole (shrink a little instead of wrapping)
        para = max((f.width(p) for p in paragraphs), default=0.0)
        if para > max_text and para * PARA_FIT_MIN <= max_text:
            target = min(target, px * max_text / para * 0.995)
        if target >= px - 0.01 or px <= 6:
            break
        px = max(6.0, target)
    lines = _wrap(paragraphs, f, max_text)
    if not lines:
        return None

    pady = 0.15 * px if has_bg else 0.04 * px
    line_h = f.asc + f.desc + 2 * pady
    radius = 0.28 * line_h
    margin = stroke + 2
    widths = [f.width(ln) for ln in lines]
    box_ws = [(w + 2 * padx) if w > 0 else 0.0 for w in widths]
    block_w = max(box_ws) + 2 * stroke
    img_w = int(round(block_w)) + 2 * margin
    img_h = int(round(line_h * len(lines))) + 2 * margin
    cxl = img_w / 2.0

    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    if has_bg:
        mask = Image.new("L", (img_w * SS, img_h * SS), 0)
        md = ImageDraw.Draw(mask)
        for i, bw in enumerate(box_ws):
            if bw <= 0:
                continue
            top = margin + i * line_h
            md.rounded_rectangle(
                [(cxl - bw / 2) * SS, top * SS, (cxl + bw / 2) * SS, (top + line_h) * SS - 1],
                radius=radius * SS, fill=255,
            )
        mask = mask.reduce(SS)
        bg = Image.new("RGBA", (img_w, img_h), bg_rgb + (255,))
        bg.putalpha(mask)
        img = Image.alpha_composite(img, bg)

    text_layer = Image.new("RGBA", (img_w, img_h), (stroke_rgb if stroke else text_rgb) + (0,))
    emoji_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    td = ImageDraw.Draw(text_layer)
    ed = ImageDraw.Draw(emoji_layer)
    for i, ln in enumerate(lines):
        if not ln:
            continue
        top = margin + i * line_h
        base = top + pady + f.asc
        x = cxl - widths[i] / 2.0
        content_center = base + (f.desc - f.asc) / 2.0
        for is_emoji, run in split_emoji(ln):
            x = f.draw_run(td, ed, x, base, content_center, is_emoji, run, text_rgb + (255,), stroke,
                           stroke_rgb + (255,))
    img = Image.alpha_composite(img, text_layer)
    img = Image.alpha_composite(img, emoji_layer)

    bbox = img.getbbox()
    if bbox is None:
        return None
    cx, cy = h.position.x * W, h.position.y * H
    x0 = int(round(cx - img_w / 2.0))
    y0 = int(round(cy - img_h / 2.0))
    x0 = max(0, min(x0, W - img_w))
    y0 = max(0, min(y0, H - img_h))
    if img_w > W or img_h > H:
        img = img.crop((0, 0, min(img_w, W), min(img_h, H)))
        img_w, img_h = img.size
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png)
    if final_duration is not None:
        start, end = headline_time_range(h, final_duration)
    elif h.duration_mode == "first":
        start, end = 0.0, float(h.first_seconds)
    elif h.duration_mode == "custom":
        start = max(0.0, float(h.custom_start))
        end = max(float(h.custom_end), start + 0.1)
    else:
        start, end = 0.0, None
    return OverlaySpec(png=str(out_png), x=x0, y=y0, w=img_w, h=img_h, start=start, end=end)


# ---------------------------------------------------------------- TikTok Shop arrow


def _arrow_points(w: float, h: float, ox: float, oy: float) -> list[tuple[float, float]]:
    sw, hs = 0.44, 0.47
    return [
        (ox + w * (0.5 - sw / 2), oy),
        (ox + w * (0.5 + sw / 2), oy),
        (ox + w * (0.5 + sw / 2), oy + h * hs),
        (ox + w, oy + h * hs),
        (ox + w * 0.5, oy + h),
        (ox, oy + h * hs),
        (ox + w * (0.5 - sw / 2), oy + h * hs),
    ]


def arrow_windows(a: ArrowSettings, final_duration: float | None) -> list[tuple[float, float]] | None:
    """Visibility windows of the arrow in final-video seconds. None = the whole video (length unknown)."""
    final = float(final_duration) if final_duration is not None and final_duration > 0 else None
    if a.mode == "first":
        end = float(a.first_seconds)
        return [(0.0, min(end, final) if final is not None else end)]
    if a.mode == "last":
        return None if final is None else [(max(0.0, final - float(a.last_seconds)), final)]
    if a.mode == "custom":
        out = []
        for s, e in _ranges(a.custom_ranges):
            s, e = float(s), float(e)
            if final is not None:
                s, e = max(0.0, s), min(e, final)
            if e - s >= MIN_WINDOW_S - 1e-9:
                out.append((s, e))
        return out
    return None if final is None else [(0.0, final)]


def render_arrow(a: ArrowSettings, canvas, out_png: Path, final_duration: float | None, *,
                 log=null_log) -> OverlaySpec | None:
    """The PNG is always rendered when the arrow is enabled (the preview shows it whatever the timing); a spec with
    windows == [] (no range inside the video) is omitted by render_final and carries a pt-BR warning."""
    if not a.enabled:
        return None
    with _LOCK:
        spec = _render_arrow(a, canvas, out_png)
    windows = arrow_windows(a, final_duration)
    spec.windows = windows
    if windows:
        spec.start, spec.end = windows[0]
    elif windows is None:
        spec.start, spec.end = 0.0, None
    else:
        spec.start, spec.end = 0.0, 0.0
        if not _ranges(a.custom_ranges):
            spec.warning = "A seta está no modo Personalizado, mas nenhum intervalo foi informado; ela foi omitida do vídeo."
        else:
            spec.warning = (f"Nenhum intervalo da seta cabe na duração do vídeo ({float(final_duration):.1f} s); "
                            "a seta foi omitida.")
        log(spec.warning, "warn")
    return spec


def _ranges(value) -> list:
    try:
        return parse_time_ranges(value)
    except ValueError:
        return []


def _render_arrow(a: ArrowSettings, canvas, out_png: Path) -> OverlaySpec:
    """With a label: the pulsing CTA badge (pill with the text + arrow below it); without: only the arrow, pulsing."""
    img = _badge_image(a, canvas) if (a.label or "").strip() else _arrow_image(a, canvas)
    W, H = int(canvas[0]), int(canvas[1])
    img_w, img_h = img.size
    x0 = int(round(a.position.x * W - img_w / 2.0))
    y0 = int(round(a.position.y * H - img_h / 2.0))
    x0 = max(0, min(x0, W - img_w))
    y0 = max(0, min(y0, H - img_h))
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png)
    return OverlaySpec(png=str(out_png), x=x0, y=y0, w=img_w, h=img_h, start=0.0, end=None,
                       motion="pulse", pulse_min=round(1.0 / ARROW_PULSE_PEAK, 4),
                       pulse_hz=float(getattr(a, "pulse_speed", ARROW_PULSE_HZ) or ARROW_PULSE_HZ))


# per style, in units of the pill height ph: corner radius, border (0 = none), the pointer under the body ("arrow" =
# shaft + head, "triangle", "tail" = attached speech-bubble tail) with its width/height/gap, side padding, font size,
# the fill opacity, and "dark" = translucent black body with the colour on the border, text and pointer.
# frontend/js/logic.js L.BADGE_STYLES mirrors the geometry (the preview's local estimate).
BADGE_STYLES: dict[str, dict] = {
    "pill": dict(font="montserrat", icon=True, radius=0.5, border=0.07, pointer="arrow", tip_w=0.66, tip_h=0.80,
                 gap=0.16, side=0.42, fs=0.50, alpha=1.0, dark=False),
    "box": dict(font="impact", icon=False, radius=0.08, border=0.0, pointer="triangle", tip_w=0.90, tip_h=0.50,
                gap=0.10, side=0.45, fs=0.60, alpha=0.88, dark=False),
    "bubble": dict(font="montserrat", icon=False, radius=0.30, border=0.07, pointer="tail", tip_w=0.60, tip_h=0.50,
                   gap=0.0, side=0.42, fs=0.50, alpha=1.0, dark=False),
    "outline": dict(font="montserrat", icon=True, radius=0.5, border=0.09, pointer="arrow", tip_w=0.66, tip_h=0.80,
                    gap=0.16, side=0.42, fs=0.50, alpha=1.0, dark=True),
}
BADGE_ICON_W = 0.50  # the ▶ (0.26 ph) plus the space before the text (0.24 ph)


@lru_cache(maxsize=8)
def _badge_font_path(kind: str = "montserrat") -> str | None:
    from .paths import app_root

    names = ["impact.ttf"] if kind == "impact" else []
    p = app_root() / "fonts" / BADGE_FONT
    for name in names:
        try:
            ImageFont.truetype(name, 12)
            return name
        except OSError:
            continue
    if p.is_file():
        return str(p)
    for name in ("ariblk.ttf", "arialbd.ttf", "seguibl.ttf"):
        try:
            ImageFont.truetype(name, 12)
            return name
        except OSError:
            continue
    return None


def _badge_text_color(rgb: tuple[int, int, int]) -> tuple[int, int, int, int]:
    r, g, b = rgb
    lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
    return (17, 17, 17, 255) if lum > 0.62 else (255, 255, 255, 255)


def badge_style(a: ArrowSettings) -> dict:
    return BADGE_STYLES.get(getattr(a, "style", "pill"), BADGE_STYLES["pill"])


def _badge_image(a: ArrowSettings, canvas) -> Image.Image:
    """The CTA balloon at the pulse's peak: the body (pill, box, speech bubble or outline) with the text, and the
    pointer under it. position.w * short side * scale = ph / 0.56 (the default w .16 gives a ~0.5-of-width badge)."""
    st = badge_style(a)
    W, H = int(canvas[0]), int(canvas[1])
    short = min(W, H)
    u = max(24.0, a.position.w * short * a.position.scale)
    label = " ".join((a.label or "").split()).upper()
    path = _badge_font_path(st["font"])
    ref = _font(path, 400) if path else ImageFont.load_default(400)
    rl, _, rr, _ = ref.getbbox(label)
    ratio = (rr - rl) / 400.0  # label ink width per font px (the preview's estimate uses the same number)
    icon = BADGE_ICON_W if st["icon"] else 0.0
    # never wider/taller than the canvas: img = ph*(body + 0.46) + 4 (once ph >= 40)
    ph = min(u * 0.56, (W - 6) / (2 * st["side"] + icon + st["fs"] * ratio + 0.46),
             (H - 6) / (1 + st["gap"] + st["tip_h"] + 0.46))
    color = _rgb(a.color, (226, 36, 27))
    px = ph * st["fs"]
    font = _font(path, px * SS) if path else ImageFont.load_default(px * SS)
    l, t_, r, b = font.getbbox(label)
    tw, th = ratio * px, (b - t_) / SS
    border = max(2.0, ph * st["border"]) if st["border"] else 0.0
    side = ph * st["side"]
    pill_w = 2 * side + icon * ph + tw
    tip_w, tip_h, gap = ph * st["tip_w"], ph * st["tip_h"], ph * st["gap"]
    blur = max(2.0, ph * 0.06)
    off = max(2.0, ph * 0.05)
    pad = 3 * blur + off + 2
    img_w = int(round(pill_w + 2 * pad))
    img_h = int(round(ph + gap + tip_h + 2 * pad))

    S = SS
    sw, sh = img_w * S, img_h * S
    px0, py0 = pad * S, pad * S
    px1, py1 = (pad + pill_w) * S, (pad + ph) * S
    rad = ph * S * st["radius"]
    bi = border * S
    cx = (pad + pill_w / 2) * S
    outer = Image.new("L", (sw, sh), 0)
    inner = Image.new("L", (sw, sh), 0)
    tip = Image.new("L", (sw, sh), 0)
    od, idr, td = ImageDraw.Draw(outer), ImageDraw.Draw(inner), ImageDraw.Draw(tip)
    od.rounded_rectangle([px0, py0, px1, py1], radius=rad, fill=255)
    idr.rounded_rectangle([px0 + bi, py0 + bi, px1 - bi, py1 - bi], radius=max(1.0, rad - bi), fill=255)
    if st["pointer"] == "tail":
        tw2 = tip_w * S / 2
        od.polygon([(cx - tw2, py1 - 1), (cx + tw2, py1 - 1), (cx, py1 + tip_h * S)], fill=255)
        idr.polygon([(cx - tw2 + 1.3 * bi, py1 - bi - 1), (cx + tw2 - 1.3 * bi, py1 - bi - 1),
                     (cx, py1 + tip_h * S - 2.2 * bi)], fill=255)
    elif st["pointer"] == "triangle":
        ty0 = py1 + gap * S
        td.polygon([(cx - tip_w * S / 2, ty0), (cx + tip_w * S / 2, ty0), (cx, ty0 + tip_h * S)], fill=255)
    else:
        td.polygon(_arrow_points(tip_w * S, tip_h * S, cx - tip_w * S / 2, py1 + gap * S), fill=255)
    marks = Image.new("L", (sw, sh), 0)
    md = ImageDraw.Draw(marks)
    tx = px0 + side * S
    ty = (py0 + py1) / 2
    if st["icon"]:
        tri_w, tri_h = ph * 0.26 * S, ph * 0.32 * S
        md.polygon([(tx, ty - tri_h / 2), (tx, ty + tri_h / 2), (tx + tri_w, ty)], fill=255)
        tx += BADGE_ICON_W * ph * S
    md.text((tx - l, ty - th * S / 2 - t_), label, font=font, fill=255)

    outer, inner, tip, marks = (m.reduce(S) for m in (outer, inner, tip, marks))
    silhouette = Image.new("L", (img_w, img_h), 0)
    silhouette.paste(255, (0, 0), outer)
    silhouette.paste(255, (0, 0), tip)
    shadow_mask = Image.new("L", (img_w, img_h), 0)
    shadow_mask.paste(silhouette, (0, int(round(off))))
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * 0.45))

    alpha = int(round(255 * st["alpha"]))
    if st["dark"]:
        body_rgba, edge_rgba, ink, tip_rgba = (0, 0, 0, 184), color + (255,), color + (255,), color + (255,)
    else:
        body_rgba, edge_rgba = color + (alpha,), BADGE_BORDER
        ink, tip_rgba = _badge_text_color(color), color + (alpha,)
    layers = [((0, 0, 0, 255), shadow_mask)]
    if border:
        layers.append((edge_rgba, outer))
        layers.append((body_rgba, inner))
    else:
        layers.append((body_rgba, outer))
    layers += [(tip_rgba, tip), (ink, marks)]
    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    for fill, mask in layers:
        layer = Image.new("RGBA", (img_w, img_h), fill[:3] + (255,))
        layer.putalpha(mask.point(lambda v, k=fill[3]: v * k // 255))
        img = Image.alpha_composite(img, layer)
    return img


def _arrow_image(a: ArrowSettings, canvas) -> Image.Image:
    W, H = int(canvas[0]), int(canvas[1])
    short = min(W, H)
    aw = max(12.0, a.position.w * short * a.position.scale)
    ah = aw * 1.25
    t = max(3.0, aw * 0.07)
    blur = max(2.0, aw * 0.05)
    off = max(2.0, aw * 0.04)
    pad = t + 3 * blur + off + 2
    img_w = int(round(aw + 2 * pad))
    img_h = int(round(ah + 2 * pad))

    pts = [(x * SS, y * SS) for x, y in _arrow_points(aw, ah, pad, pad)]
    shape = Image.new("L", (img_w * SS, img_h * SS), 0)
    ImageDraw.Draw(shape).polygon(pts, fill=255)
    outline = shape.copy()
    od = ImageDraw.Draw(outline)
    r = t * SS
    od.line(pts + [pts[0]], fill=255, width=int(round(2 * r)), joint="curve")
    for x, y in pts:
        od.ellipse([x - r, y - r, x + r, y + r], fill=255)
    shape = shape.reduce(SS)
    outline = outline.reduce(SS)

    shadow_mask = Image.new("L", (img_w, img_h), 0)
    shadow_mask.paste(outline, (0, int(round(off))))
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * 0.45))

    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 255))
    shadow.putalpha(shadow_mask)
    white = Image.new("RGBA", (img_w, img_h), (255, 255, 255, 255))
    white.putalpha(outline)
    body = Image.new("RGBA", (img_w, img_h), _rgb(a.color, (255, 59, 92)) + (255,))
    body.putalpha(shape)
    for layer in (shadow, white, body):
        img = Image.alpha_composite(img, layer)
    return img
