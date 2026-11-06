import shutil
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from takecut.captions import build_ass
from takecut.ffmpeg_utils import run_ffmpeg
from takecut.fonts import get_font_index
from takecut.models import ArrowSettings, Box, CaptionSettings, HeadlineSettings, Word
from takecut.overlays import (OverlaySpec, arrow_windows, headline_time_range, render_arrow, render_headline,
                              split_emoji)

EXAMPLES = Path(__file__).resolve().parent / "output_examples"
VERT = (1080, 1920)
HORZ = (1920, 1080)


def load(spec: OverlaySpec) -> np.ndarray:
    im = Image.open(spec.png)
    assert im.mode == "RGBA" and im.size == (spec.w, spec.h)
    return np.asarray(im).astype(int)


def opaque(a, thr=250):
    return a[..., 3] >= thr


def rows_extent(mask):
    out = []
    for row in mask:
        xs = np.nonzero(row)[0]
        out.append((xs.min(), xs.max()) if len(xs) else None)
    return out


def inside(spec, canvas, bounce=0):
    W, H = canvas
    return spec.x >= 0 and spec.y - bounce >= 0 and spec.x + spec.w <= W and spec.y + spec.h <= H


# ---------------------------------------------------------------- timing


def test_headline_time_range():
    h = HeadlineSettings(enabled=True, text="x")
    assert headline_time_range(h, 12.5) == (0.0, 12.5)
    h.duration_mode = "first"
    h.first_seconds = 3
    assert headline_time_range(h, 12.5) == (0.0, 3.0)
    assert headline_time_range(h, 2.0) == (0.0, 2.0)
    h.duration_mode = "custom"
    h.custom_start, h.custom_end = 2.0, 6.0
    assert headline_time_range(h, 12.5) == (2.0, 6.0)
    assert headline_time_range(h, 4.0) == (2.0, 4.0)
    h.custom_start, h.custom_end = 20.0, 30.0
    s, e = headline_time_range(h, 10.0)
    assert 0 <= s < e <= 10.0
    h.custom_start, h.custom_end = 5.0, 1.0
    s, e = headline_time_range(h, 10.0)
    assert s == 5.0 and e > s and e <= 10.0


# ---------------------------------------------------------------- emoji segmentation


def test_split_emoji():
    assert split_emoji("Olá mundo") == [(False, "Olá mundo")]
    assert split_emoji("Oi 🔥!") == [(False, "Oi "), (True, "🔥"), (False, "!")]
    assert split_emoji("❤️ amor") == [(True, "❤"), (False, " amor")]
    assert split_emoji("👍🏽") == [(True, "👍")]
    assert split_emoji("👨‍👩‍👧 família") == [(True, "👨👩👧"), (False, " família")]
    assert split_emoji("1️⃣ passo") == [(False, "1 passo")]
    assert split_emoji("😀😱") == [(True, "😀😱")]
    assert split_emoji("→ seta ©") == [(False, "→ seta ©")]


# ---------------------------------------------------------------- headline


def test_headline_disabled_or_empty(tmp_path):
    out = tmp_path / "h.png"
    assert render_headline(HeadlineSettings(enabled=False, text="Oi"), VERT, out) is None
    assert render_headline(HeadlineSettings(enabled=True, text="  \n "), VERT, out) is None
    assert render_headline(HeadlineSettings(enabled=True, text="Oi"), VERT, out, text_override="   ") is None
    assert not out.exists()


def test_headline_multiline_emoji_boxes(tmp_path):
    h = HeadlineSettings(enabled=True, text="Curta 🔥\nLinha bem mais longa 😱", text_color="#000000",
                         bg_color="#FFFFFF", position=Box(0.5, 0.2, 0.9, 1.0))
    spec = render_headline(h, VERT, tmp_path / "h.png", final_duration=9.0)
    one = render_headline(HeadlineSettings(enabled=True, text="Curta"), VERT, tmp_path / "one.png")
    assert spec.h == pytest.approx(2 * one.h, abs=3), "exactly two lines"
    assert spec is not None and (spec.start, spec.end) == (0.0, 9.0) and spec.motion == "none"
    a = load(spec)
    rgb, alpha = a[..., :3], a[..., 3]
    sat = (rgb.max(axis=2) - rgb.min(axis=2) > 90) & (alpha > 200)
    assert sat.sum() > 1500, "colour emoji pixels expected"
    ys = np.nonzero(sat)[0]
    assert ys.min() < spec.h / 2 < ys.max(), "one emoji per line"
    white_box = opaque(a) & (rgb.min(axis=2) > 245)
    ext = rows_extent(white_box)
    top_rows = [e for e in ext[: spec.h // 2] if e]
    bot_rows = [e for e in ext[spec.h // 2:] if e]
    top_w = max(e[1] - e[0] for e in top_rows)
    bot_w = max(e[1] - e[0] for e in bot_rows)
    assert bot_w > top_w + 100, "each line has its own box"
    cx = spec.w / 2
    for e in top_rows + bot_rows:
        assert abs((e[0] + e[1]) / 2 - cx) < 4
    # rounded corners: the corner of the first line's box is transparent, a bit inside is opaque
    first = next(i for i, e in enumerate(ext) if e)
    x_left = min(e[0] for e in top_rows)
    assert alpha[first, x_left] < 128
    assert alpha[first + 12, x_left + 12] == 255
    dark = opaque(a) & (rgb.max(axis=2) < 40)
    assert dark.sum() > 2000, "black text drawn"
    W, H = VERT
    assert abs(spec.x + spec.w / 2 - 0.5 * W) <= 2 and abs(spec.y + spec.h / 2 - 0.2 * H) <= 2
    assert spec.w <= 0.9 * W + 8
    EXAMPLES.mkdir(exist_ok=True)
    shutil.copy(spec.png, EXAMPLES / "headline_boxes_emoji.png")


def test_headline_text_override_and_literal_newline(tmp_path):
    h = HeadlineSettings(enabled=True, text="Texto global")
    one = render_headline(h, VERT, tmp_path / "a.png")
    two = render_headline(h, VERT, tmp_path / "b.png", text_override="Por vídeo\\nsegunda linha")
    assert 1.8 * one.h < two.h < 2.3 * one.h
    assert (one.start, one.end) == (0.0, None)


def test_headline_no_background_outline(tmp_path):
    h = HeadlineSettings(enabled=True, text="SEM FUNDO", text_color="#FFFFFF", bg_color="")
    spec = render_headline(h, VERT, tmp_path / "n.png")
    a = load(spec)
    rgb = a[..., :3]
    vis = a[..., 3] > 200
    whites = vis & (rgb.min(axis=2) > 240)
    blacks = vis & (rgb.max(axis=2) < 30)
    assert whites.sum() > 1500 and blacks.sum() > 1500
    assert vis.mean() < 0.6, "no box behind the text"
    dark = HeadlineSettings(enabled=True, text="ESCURO", text_color="#101010", bg_color="")
    b = load(render_headline(dark, VERT, tmp_path / "d.png"))
    vis = b[..., 3] > 200
    assert (vis & (b[..., :3].min(axis=2) > 240)).sum() > 1500, "dark text gets a light outline"
    shutil.copy(spec.png, EXAMPLES / "headline_outline.png")


def test_headline_wraps_within_width_and_scales(tmp_path):
    text = "Esse é um título bem comprido que precisa quebrar em várias linhas"
    narrow = render_headline(HeadlineSettings(enabled=True, text=text, position=Box(0.5, 0.5, 0.5, 1.0)), VERT,
                             tmp_path / "n.png")
    wide = render_headline(HeadlineSettings(enabled=True, text=text, position=Box(0.5, 0.5, 0.95, 1.0)), VERT,
                           tmp_path / "w.png")
    assert narrow.w <= 0.5 * 1080 + 8 and wide.w <= 0.95 * 1080 + 8
    assert narrow.h > wide.h
    small = render_headline(HeadlineSettings(enabled=True, text="Oi"), VERT, tmp_path / "s.png")
    big = render_headline(HeadlineSettings(enabled=True, text="Oi", size=2.0), VERT, tmp_path / "b.png")
    assert big.h == pytest.approx(2 * small.h, rel=0.08)
    hz = render_headline(HeadlineSettings(enabled=True, text="Oi"), HORZ, tmp_path / "hz.png")
    # 0.060 x 1080 vs 0.040 x 1920 px font
    assert hz.h == pytest.approx(small.h * (0.060 * 1080) / (0.040 * 1920), rel=0.1)


def test_headline_long_word_shrinks(tmp_path):
    h = HeadlineSettings(enabled=True, text="Inconstitucionalissimamente", size=2.5, position=Box(0.5, 0.5, 0.5, 1.0))
    spec = render_headline(h, VERT, tmp_path / "l.png")
    assert spec.w <= 0.5 * 1080 + 8


@pytest.mark.parametrize("pos", [Box(0.0, 0.0, 0.9, 1.5), Box(1.0, 1.0, 0.9, 1.5), Box(0.98, 0.02, 0.6, 2.0)])
def test_headline_clamped_inside_canvas(tmp_path, pos):
    for canvas in (VERT, HORZ):
        h = HeadlineSettings(enabled=True, text="Título 🚀\nsegunda linha", position=pos)
        spec = render_headline(h, canvas, tmp_path / "c.png")
        assert inside(spec, canvas)


def test_headline_custom_font(tmp_path):
    h = HeadlineSettings(enabled=True, text="Fonte", font="Verdana")
    spec = render_headline(h, VERT, tmp_path / "f.png", fonts=get_font_index())
    assert spec is not None and Path(spec.png).exists()


# ---------------------------------------------------------------- arrow


def test_arrow_disabled():
    assert render_arrow(ArrowSettings(enabled=False), VERT, Path("unused.png"), 10) is None


def test_arrow_render_and_timing(tmp_path):
    a = ArrowSettings(enabled=True, mode="first", first_seconds=4, color="#FF3B5C", label="")
    spec = render_arrow(a, VERT, tmp_path / "arrow.png", 10.0)
    assert (spec.start, spec.end) == (0.0, 4.0)
    assert spec.motion == "pulse" and spec.pulse_hz == pytest.approx(1.5) and spec.pulse_min == pytest.approx(1 / 1.12, abs=1e-3)
    short = render_arrow(a, VERT, tmp_path / "arrow2.png", 2.5)
    assert short.end == 2.5
    a.mode = "entire"
    whole = render_arrow(a, VERT, tmp_path / "arrow3.png", 10.0)
    assert (whole.start, whole.end) == (0.0, 10.0)

    img = load(spec)
    rgb, alpha = img[..., :3], img[..., 3]
    body = (alpha > 250) & (np.abs(rgb - np.array([255, 59, 92])).max(axis=2) < 12)
    outline = (alpha > 250) & (rgb.min(axis=2) > 245)
    shadow = (alpha > 5) & (alpha < 160) & (rgb.max(axis=2) < 40)
    assert body.sum() > 5000 and outline.sum() > 1000 and shadow.sum() > 500
    # size ~ position.w * W * scale
    bx0, by0 = np.nonzero(body)[1].min(), np.nonzero(body)[0].min()
    bx1, by1 = np.nonzero(body)[1].max(), np.nonzero(body)[0].max()
    assert (bx1 - bx0) == pytest.approx(0.16 * 1080, rel=0.05)
    # points down: narrow shaft on top, wide head in the middle, narrow tip at the bottom
    ext = rows_extent(body)
    width = lambda y: (ext[y][1] - ext[y][0]) if ext[y] else 0
    h = by1 - by0
    top_w, head_w, tip_w = width(by0 + int(0.2 * h)), width(by0 + int(0.5 * h)), width(by0 + int(0.95 * h))
    assert head_w > 1.8 * top_w and tip_w < 0.3 * head_w
    # outline surrounds the body
    ox0 = np.nonzero(outline)[1].min()
    oy0 = np.nonzero(outline)[0].min()
    assert ox0 < bx0 and oy0 < by0
    W, H = VERT
    assert abs(spec.x + spec.w / 2 - ArrowSettings().position.x * W) <= 2 and abs(spec.y + spec.h / 2 - ArrowSettings().position.y * H) <= 2
    shutil.copy(spec.png, EXAMPLES / "arrow.png")


def test_arrow_scale_and_clamp(tmp_path):
    for label in ("", "COMMENT YES"):
        base = render_arrow(ArrowSettings(enabled=True, label=label), VERT, tmp_path / "a.png", 5)
        big = render_arrow(ArrowSettings(enabled=True, label=label, position=Box(0.2, 0.74, 0.16, 2.0)), VERT,
                           tmp_path / "b.png", 5)
        assert big.w > 1.8 * base.w
        for pos in (Box(0.0, 0.0, 0.3, 1.0), Box(1.0, 1.0, 0.3, 1.0)):
            for canvas in (VERT, HORZ):
                spec = render_arrow(ArrowSettings(enabled=True, label=label, position=pos), canvas,
                                    tmp_path / "c.png", 5)
                assert inside(spec, canvas)


# ---------------------------------------------------------------- composite through ffmpeg


def _composite(work: Path, canvas, background: list[str], ass_doc, overlays, t: float, out_name: str) -> np.ndarray:
    (work / "fonts").mkdir(parents=True, exist_ok=True)
    for f in ass_doc.font_files:
        shutil.copy(f, work / "fonts")
    (work / "captions.ass").write_text(ass_doc.text, encoding="utf-8")
    W, H = canvas
    args = list(background)
    for i, ov in enumerate(overlays):
        shutil.copy(ov.png, work / f"ov{i}.png")
        args += ["-loop", "1", "-framerate", "25", "-i", f"ov{i}.png"]
    chain = f"[0:v]scale={W}:{H},setsar=1,format=rgb24,ass=captions.ass:fontsdir=fonts[v0]"
    for i, ov in enumerate(overlays, start=1):
        end = ov.end if ov.end is not None else 1e9
        y = f"{ov.y}-{ov.bounce_px}*abs(sin(2*PI*{ov.bounce_hz}*t))" if ov.motion == "bounce" else str(ov.y)
        chain += (f";[v{i - 1}][{i}:v]overlay=x={ov.x}:y='{y}':eval=frame:"
                  f"enable='between(t,{ov.start},{end})'[v{i}]")
    args += ["-filter_complex", chain, "-map", f"[v{len(overlays)}]", "-ss", f"{t:.2f}", "-frames:v", "1", out_name]
    run_ffmpeg(args, cwd=work)
    return np.asarray(Image.open(work / out_name).convert("RGB")).astype(int)


def test_overlays_composite_with_ffmpeg(tmp_path):
    canvas = VERT
    h = HeadlineSettings(enabled=True, text="Meu título 🔥\nem duas linhas ✅", text_color="#000000", bg_color="#FFE500")
    head = render_headline(h, canvas, tmp_path / "headline.png", final_duration=3.0)
    arrow = render_arrow(ArrowSettings(enabled=True, mode="first", first_seconds=1.0, color="#FF3B5C"), canvas,
                         tmp_path / "arrow.png", 3.0)
    doc = build_ass([Word("CAPTION", 0.0, 0.8), Word("HERE", 0.8, 1.6)], CaptionSettings(style="tiktok"), canvas,
                    duration=3.0)
    bg = ["-f", "lavfi", "-i", "color=c=0x406080:s=1080x1920:r=25:d=3"]
    work = tmp_path / "comp"
    a = _composite(work, canvas, bg, doc, [head, arrow], 0.5, "t05.png")
    b = _composite(work, canvas, bg, doc, [head, arrow], 2.0, "t20.png")
    hy = head.y + head.h // 2
    row = a[head.y + 4: head.y + head.h - 4, head.x: head.x + head.w]
    assert ((row[..., 0] > 230) & (row[..., 1] > 200) & (row[..., 2] < 60)).sum() > 3000, "headline box visible"
    arrow_px = (np.abs(a - np.array([255, 59, 92])).max(axis=2) < 25)
    assert arrow_px.sum() > 3000
    assert (np.abs(b - np.array([255, 59, 92])).max(axis=2) < 25).sum() < 50, "arrow hidden after first_seconds"
    assert hy > 0
    EXAMPLES.mkdir(exist_ok=True)
    Image.fromarray(a.astype(np.uint8)).save(EXAMPLES / "composite_vertical.png")


@pytest.mark.slow
def test_example_on_real_take(tmp_path, vertical_takes, horizontal_takes):
    for take, canvas, name in ((vertical_takes[0], VERT, "vertical"), (horizontal_takes[0], HORZ, "horizontal")):
        W, H = canvas
        h = HeadlineSettings(enabled=True, text="3 dicas que ninguém te conta 🤫\nsobre edição 🎬",
                             position=Box(0.5, 0.16 if W < H else 0.14, 0.86 if W < H else 0.6, 1.0))
        head = render_headline(h, canvas, tmp_path / f"h_{name}.png", final_duration=5.0)
        arrow = render_arrow(ArrowSettings(enabled=True), canvas, tmp_path / f"a_{name}.png", 5.0)
        cap = CaptionSettings(style="tiktok", position=Box(0.5, 0.70 if W < H else 0.8, 0.84 if W < H else 0.6, 1.0))
        doc = build_ass([Word("ISSO", 0.0, 0.4), Word("MUDA", 0.4, 0.8), Word("TUDO", 0.8, 1.2)], cap, canvas,
                        duration=5.0)
        a = _composite(tmp_path / f"real_{name}", canvas, ["-i", str(take)], doc, [head, arrow], 0.6, "frame.png")
        assert a.shape == (H, W, 3)
        Image.fromarray(a.astype(np.uint8)).save(EXAMPLES / f"example_take_{name}.png")


def test_headline_emoji_never_alone_on_a_line(tmp_path):
    from takecut import overlays

    assert overlays._units("Nobody told you this \U0001F4AA") == ["Nobody", "told", "you", "this \U0001F4AA"]
    assert overlays._units("\U0001F525 hot take !") == ["\U0001F525 hot", "take !"]
    assert overlays._units("\U0001F525 \U0001F4AA") == ["\U0001F525 \U0001F4AA"]
    one = render_headline(HeadlineSettings(enabled=True, text="High Blood Sugar"), VERT, tmp_path / "one.png")
    # a typed line only slightly wider than the box shrinks a little instead of wrapping the emoji to its own line
    two = render_headline(HeadlineSettings(enabled=True, text="Nobody told you this \U0001F4AA\\nHigh Blood Sugar"),
                          VERT, tmp_path / "two.png")
    assert two.h < 2.2 * one.h
    assert two.w <= 0.86 * VERT[0] + 8  # + transparent margin
    # a long typed line still wraps, and the emoji stays attached to the last word
    long = HeadlineSettings(enabled=True, text="This is a very long headline that has to wrap somewhere \U0001F4AA")
    f = overlays._Fonts(get_font_index().resolve_first(overlays.HEADLINE_FONTS).path, get_font_index().emoji_font(), 77)
    lines = overlays._wrap([long.text], f, 600)
    assert len(lines) > 1 and all(any(c.isalnum() for c in ln) for ln in lines)


# ---------------------------------------------------------------- v2: arrow timing modes + size from min(W, H)


def _arrow(mode, **kw):
    return ArrowSettings(enabled=True, mode=mode, **kw)


def test_arrow_windows_all_modes():
    assert arrow_windows(_arrow("entire"), 30.0) == [(0.0, 30.0)]
    assert arrow_windows(_arrow("first", first_seconds=4), 30.0) == [(0.0, 4.0)]
    assert arrow_windows(_arrow("first", first_seconds=4), 2.5) == [(0.0, 2.5)]
    assert arrow_windows(_arrow("last", last_seconds=10), 30.0) == [(20.0, 30.0)]
    assert arrow_windows(_arrow("last", last_seconds=10), 6.0) == [(0.0, 6.0)]
    custom = _arrow("custom", custom_ranges=[[5, 10], [25, 40], [50, 60]])
    assert arrow_windows(custom, 30.0) == [(5.0, 10.0), (25.0, 30.0)]  # clamped; outside ranges dropped
    assert arrow_windows(custom, 4.0) == []
    assert arrow_windows(_arrow("custom"), 30.0) == []
    assert arrow_windows(_arrow("custom", custom_ranges=[[29.99, 31]]), 30.0) == []  # sliver after clamping
    # unknown final duration (preview): everything that cannot be clamped is shown
    assert arrow_windows(_arrow("entire"), None) is None
    assert arrow_windows(_arrow("last"), None) is None
    assert arrow_windows(_arrow("first", first_seconds=3), None) == [(0.0, 3.0)]
    assert arrow_windows(custom, None) == [(5.0, 10.0), (25.0, 40.0), (50.0, 60.0)]


def test_arrow_spec_windows_and_compat_start_end(tmp_path):
    s = render_arrow(_arrow("last", last_seconds=10), VERT, tmp_path / "a.png", 30.0)
    assert s.windows == [(20.0, 30.0)] and (s.start, s.end) == (20.0, 30.0) and s.warning is None
    s = render_arrow(_arrow("custom", custom_ranges="5-10, 25-30"), VERT, tmp_path / "b.png", 40.0)
    assert s.windows == [(5.0, 10.0), (25.0, 30.0)] and (s.start, s.end) == (5.0, 10.0)
    assert s.to_dict()["windows"] == [[5.0, 10.0], [25.0, 30.0]]
    # no range inside the video: the PNG is still rendered (preview shows it), the final render omits it
    logs = []
    s = render_arrow(_arrow("custom", custom_ranges=[[70, 80]]), VERT, tmp_path / "c.png", 30.0,
                     log=lambda m, lv="info": logs.append((lv, m)))
    assert s is not None and s.windows == [] and Path(s.png).is_file()
    assert s.warning and "seta" in s.warning.lower() and ("warn", s.warning) in logs
    s = render_arrow(_arrow("custom"), VERT, tmp_path / "d.png", 30.0)
    assert s.windows == [] and s.warning


def _body(spec):
    img = load(spec)
    rgb, alpha = img[..., :3], img[..., 3]
    body = (alpha > 250) & (np.abs(rgb - np.array([255, 59, 92])).max(axis=2) < 12)
    xs, ys = np.nonzero(body)[1], np.nonzero(body)[0]
    return xs.max() - xs.min() + 1, ys.max() - ys.min() + 1


@pytest.mark.parametrize("pos", [ArrowSettings().position, Box(0.5, 0.5, 0.3, 1.5)])
def test_arrow_same_size_in_vertical_and_horizontal(tmp_path, pos):
    a = ArrowSettings(enabled=True, position=pos, color="#FF3B5C", label="")
    v = render_arrow(a, VERT, tmp_path / "v.png", 10.0)
    h = render_arrow(a, HORZ, tmp_path / "h.png", 10.0)
    assert (v.w, v.h) == (h.w, h.h)
    bw_v, bh_v = _body(v)
    bw_h, bh_h = _body(h)
    assert (bw_v, bh_v) == (bw_h, bh_h)
    assert bw_v == pytest.approx(pos.w * pos.scale * 1080, rel=0.05)  # fraction of the SHORT side
    # 720p: same proportions on the smaller canvas
    small = render_arrow(a, (1280, 720), tmp_path / "s.png", 10.0)
    assert _body(small)[0] == pytest.approx(pos.w * pos.scale * 720, rel=0.05)


def test_arrow_badge_like_the_gif(tmp_path):
    """Default arrow = the pulsing CTA badge: a pill in the chosen colour with a black border and white text, and the
    arrow (same colour) under it; a light colour gets dark text."""
    spec = render_arrow(ArrowSettings(enabled=True), VERT, tmp_path / "badge.png", 10.0)
    assert spec.motion == "pulse"
    img = load(spec)
    rgb, alpha = img[..., :3], img[..., 3]
    red = (alpha > 250) & (np.abs(rgb - np.array([226, 36, 27])).max(axis=2) < 12)
    black = (alpha > 250) & (rgb.max(axis=2) < 20)
    white = (alpha > 250) & (rgb.min(axis=2) > 245)
    assert red.sum() > 20000 and black.sum() > 2000 and white.sum() > 2000
    pill_rows = np.nonzero(black.any(axis=1))[0]
    assert np.nonzero(red)[0].max() > pill_rows.max() + 10, "the arrow sits under the pill"
    assert spec.w > 2 * spec.h, "a wide pill, like the GIF"
    yellow = render_arrow(ArrowSettings(enabled=True, color="#FFE500"), VERT, tmp_path / "y.png", 10.0)
    yi = load(yellow)
    assert ((yi[..., 3] > 250) & (yi[..., :3].max(axis=2) < 40)).sum() > black.sum(), "dark text on a light badge"
    longer = render_arrow(ArrowSettings(enabled=True, label="COMMENT YES PLEASE"), VERT, tmp_path / "l.png", 10.0)
    assert longer.w > spec.w and longer.h == spec.h
    shutil.copy(spec.png, EXAMPLES / "arrow_badge.png")


@pytest.mark.parametrize("style", ["pill", "box", "bubble", "outline"])
def test_balloon_styles_and_pulse_speed(tmp_path, style):
    """Every balloon style draws the body with the label and a pointer under it, in the chosen colour; the pulse speed
    is the one the person chose."""
    a = ArrowSettings(enabled=True, style=style, color="#36A3FF", pulse_speed=2.5)
    spec = render_arrow(a, VERT, tmp_path / f"{style}.png", 10.0)
    assert spec.motion == "pulse" and spec.pulse_hz == pytest.approx(2.5)
    img = load(spec)
    rgb, alpha = img[..., :3], img[..., 3]
    blue = (alpha > 120) & (np.abs(rgb - np.array([54, 163, 255])).max(axis=2) < 40)
    assert blue.sum() > 3000, style
    rows = np.nonzero(blue.any(axis=1))[0]
    cols_bottom = np.nonzero(blue[rows.max() - 2])[0]
    cols_top = np.nonzero(blue[rows.min() + 6])[0]
    if style != "outline":  # the outline body is dark; its border and text carry the colour
        assert len(cols_bottom) < 0.5 * len(cols_top), "narrow pointer under a wide body"
    assert spec.w > 1.8 * spec.h * 0.9
    shutil.copy(spec.png, EXAMPLES / f"arrow_style_{style}.png")


def test_balloon_defaults_centred():
    a = ArrowSettings()
    assert (a.style, a.pulse_speed, a.position.x, a.position.y) == ("pill", 1.5, 0.5, 0.75)
    assert ArrowSettings.from_dict({"style": "nope", "pulse_speed": 99}).style == "pill"
    assert ArrowSettings.from_dict({"pulse_speed": 99}).pulse_speed == 4.0
