import dataclasses
import json
import re
import shutil
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from takecut import captions
from takecut.captions import (
    CAPTION_STYLES, apply_case, build_ass, group_words, list_styles, resolve_caption_face, sample_words,
)
from takecut.ffmpeg_utils import run_ffmpeg
from takecut.models import Box, CaptionSettings, Word

FPS = 25
EXAMPLES = Path(__file__).resolve().parent / "output_examples"
VERT = (1080, 1920)
HORZ = (1920, 1080)


# ---------------------------------------------------------------- helpers


def render_ass(work: Path, doc, canvas, times, rgb: bool = True):
    """Burn the ASS with the real libass (ffmpeg ass filter) over a gray canvas; return RGB arrays."""
    work.mkdir(parents=True, exist_ok=True)
    (work / "fonts").mkdir(exist_ok=True)
    for f in doc.font_files:
        shutil.copy(f, work / "fonts")
    (work / "captions.ass").write_text(doc.text, encoding="utf-8")
    W, H = canvas
    frames = sorted({int(round(t * FPS)) for t in times})
    sel = "+".join(f"eq(n\\,{n})" for n in frames)
    dur = frames[-1] / FPS + 0.5
    for old in work.glob("f_*.png"):
        old.unlink()
    run_ffmpeg(["-f", "lavfi", "-i", f"color=c=gray:s={W}x{H}:r={FPS}:d={dur:.2f}",
                "-vf", f"{'format=rgb24,' if rgb else 'format=yuv420p,'}ass=captions.ass:fontsdir=fonts,select={sel}",
                "-fps_mode", "passthrough", "-frames:v", str(len(frames)), "f_%03d.png"], cwd=work)
    by_n = {n: np.asarray(Image.open(work / f"f_{i + 1:03d}.png").convert("RGB")).astype(int)
            for i, n in enumerate(frames)}
    return [by_n[int(round(t * FPS))] for t in times]


def ink(a):
    return np.abs(a - a[0, 0]).max(axis=2) > 40


def bbox(mask):
    ys, xs = np.nonzero(mask)
    assert len(xs), "no pixels found"
    return xs.min(), ys.min(), xs.max(), ys.max()


def yellow(a):
    return (a[..., 0] > 200) & (a[..., 1] > 170) & (a[..., 2] < 90)


def white(a):
    return (a[..., 0] > 225) & (a[..., 1] > 225) & (a[..., 2] > 225)


def save_example(a, name):
    EXAMPLES.mkdir(exist_ok=True)
    Image.fromarray(a.astype(np.uint8)).save(EXAMPLES / name)


def events(doc):
    out = []
    for line in doc.text.splitlines():
        if line.startswith("Dialogue:"):
            parts = line[len("Dialogue: "):].split(",", 9)
            out.append({"layer": int(parts[0]), "start": _sec(parts[1]), "end": _sec(parts[2]),
                        "style": parts[3], "text": parts[9]})
    return out


def _sec(ts):
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def style_fs(doc, name="Default"):
    m = re.search(rf"^Style: {name},([^,]*),([\d.]+),", doc.text, re.M)
    return m.group(1), float(m.group(2))


def style_field(doc, idx, name="Default"):
    line = next(ln for ln in doc.text.splitlines() if ln.startswith(f"Style: {name},"))
    return line.split(",")[idx]


def W_(*items):
    return [Word(t, s, e) for t, s, e in items]


# ---------------------------------------------------------------- pure logic


def test_apply_case():
    assert apply_case("olá mundo, ação", "upper") == "OLÁ MUNDO, AÇÃO"
    assert apply_case("OLÁ Mundo", "lower") == "olá mundo"
    assert apply_case("don't STOP ¿qué tal", "title") == "Don't Stop ¿Qué Tal"
    assert apply_case("MiXeD case", "none") == "MiXeD case"


def test_group_words_rules():
    ws = W_(("a", 0, .2), ("b", .2, .4), ("c", .4, .6), ("d", .6, .8), ("e", .8, 1.0))
    assert [[w.text for w in g] for g in group_words(ws, max_words=2, max_chars=100)] == [["a", "b"], ["c", "d"], ["e"]]
    long = W_(("aaaa", 0, .2), ("bbbb", .2, .4), ("cc", .4, .6), ("dddddddddddd", .6, .8))
    assert [[w.text for w in g] for g in group_words(long, max_words=10, max_chars=9)] == [
        ["aaaa", "bbbb"], ["cc"], ["dddddddddddd"]]
    gap = W_(("a", 0, .2), ("b", .9, 1.0), ("c", 1.0, 1.2))
    assert [[w.text for w in g] for g in group_words(gap, max_words=5, max_chars=100)] == [["a"], ["b", "c"]]
    assert len(group_words(gap, max_words=5, max_chars=100, max_gap=1.0)) == 1
    sent = W_(("Oi.", 0, .2), ("Tudo", .2, .4), ("bem?", .4, .6), ("Sim!", .6, .8), ("ok…", .8, 1), ('"Fim."', 1, 1.2), ("x", 1.2, 1.3))
    assert [[w.text for w in g] for g in group_words(sent, max_words=9, max_chars=100)] == [
        ["Oi."], ["Tudo", "bem?"], ["Sim!"], ["ok…"], ['"Fim."'], ["x"]]
    empties = W_(("", 0, .1), ("  ", .1, .2), ("a", .2, .3))
    assert [[w.text for w in g] for g in group_words(empties, max_words=3, max_chars=10)] == [["a"]]
    assert group_words([], max_words=3, max_chars=10) == []


def test_sample_words():
    ws = sample_words()
    assert [w.text for w in ws] == ["ONE", "LINE", "OF", "TEXT", "HERE"]
    assert ws[0].start == 0 and ws[-1].end == pytest.approx(1.6)
    assert all(abs(b.start - a.end) < 1e-9 for a, b in zip(ws, ws[1:]))
    ws2 = sample_words("a b", start=2.0, word_dur=0.5)
    assert [(w.start, w.end) for w in ws2] == [(2.0, 2.5), (2.5, 3.0)]


def test_list_styles_and_presets():
    styles = list_styles()
    json.dumps(styles)
    ids = [s["id"] for s in styles]
    assert {"tiktok", "karaoke", "box", "word", "classic"} <= set(ids)
    st = {s["id"]: s for s in styles}
    assert st["tiktok"]["highlight_mode"] == "every3" and st["tiktok"]["max_lines"] == 1
    assert 3 <= st["tiktok"]["max_words"] <= 4 and st["tiktok"]["strip_punct"] and st["tiktok"]["bold"]
    assert st["karaoke"]["highlight_mode"] == "active" and st["karaoke"]["max_lines"] == 2 and st["karaoke"]["max_words"] == 6
    assert st["box"]["box"] and st["box"]["highlight_mode"] == "active"
    assert st["word"]["max_words"] == 1 and st["word"]["pop"]
    assert st["classic"]["highlight_mode"] == "none" and not st["classic"]["bold"] and st["classic"]["max_lines"] == 2
    for s in styles:
        assert s["label_pt"] and s["label_en"] and s["fonts"] and s["defaults"]["max_words"] == s["max_words"]


def test_escape():
    assert captions._escape("{a}") == "\\{a\\}"
    assert captions._escape("a\\Nb") == "a\\\u2060Nb"
    assert captions._escape("x\\{") == "x\\\u2060\\{"


# ---------------------------------------------------------------- ASS structure


def test_header_sizes_scale_with_canvas():
    cap = CaptionSettings(style="karaoke", size=1.5, stroke=9, position=Box(0.5, 0.7, 0.8, 1.2))
    for canvas in (VERT, HORZ, (720, 1280), (1280, 720)):
        doc = build_ass(sample_words(), cap, canvas, duration=5)
        W, H = canvas
        k = min(W, H) / 1080
        assert f"PlayResX: {W}\n" in doc.text and f"PlayResY: {H}\n" in doc.text
        assert "ScaledBorderAndShadow: yes" in doc.text and "WrapStyle: 2" in doc.text
        name, fs = style_fs(doc)
        assert fs == pytest.approx(CAPTION_STYLES["karaoke"].base_size * 1.5 * 1.2 * k, abs=0.06)
        assert float(style_field(doc, 16)) == pytest.approx(9 * k, abs=0.06)
        ev = events(doc)[0]
        assert f"\\an5\\pos({round(0.5 * W)},{round(0.7 * H)})" in ev["text"]
        face = resolve_caption_face(cap)
        assert name == face.ass_name and doc.font_files == [face.path] and Path(face.path).exists()


def test_colors_are_bgr():
    cap = CaptionSettings(style="tiktok", text_color="#112233", highlight_color="#AABBCC", stroke_color="#445566")
    doc = build_ass(sample_words(), cap, VERT, duration=5)
    assert style_field(doc, 3) == "&H00332211"
    assert style_field(doc, 5) == "&H00665544"
    assert "{\\1c&HCCBBAA&}ONE{\\1c&H332211&}" in doc.text


def test_ass_header_names_the_app():
    doc = build_ass(sample_words(), CaptionSettings(), VERT, duration=5)
    assert doc.text.startswith("[Script Info]\n; AutoClip Studio\n") and "TakeCut" not in doc.text


def test_chunk_timing_rules_and_duration_clamp():
    ws = W_(("one", 0.0, 0.3), ("two", 0.3, 0.6), ("three", 0.7, 1.0), ("four", 1.0, 1.3), ("five", 2.0, 2.3))
    cap = CaptionSettings(style="classic", max_words=2)
    ev = events(build_ass(ws, cap, VERT, duration=2.4))
    assert [(e["start"], e["end"]) for e in ev] == [(0.0, 0.7), (0.7, 1.45), (2.0, 2.4)]
    assert [e["text"].split("}", 1)[1] for e in ev] == ["ONE TWO", "THREE FOUR", "FIVE"]
    ev2 = events(build_ass(ws, cap, VERT, duration=1.0))
    assert ev2[-1]["end"] <= 1.0 and all(e["start"] < 1.0 for e in ev2)


@pytest.mark.parametrize("style", sorted(CAPTION_STYLES))
def test_events_never_overlap_within_layer(style):
    rng = np.random.default_rng(7)
    t, ws = 0.0, []
    for i in range(60):
        t += float(rng.choice([0.0, 0.05, 0.2, 0.5, 1.2]))
        d = float(rng.uniform(0.05, 0.6))
        ws.append(Word(f"w{i}" + ("." if i % 7 == 6 else ""), t, t + d))
        t += d
    doc = build_ass(ws, CaptionSettings(style=style), VERT, duration=t)
    ev = events(doc)
    assert doc.events == len(ev) > 0
    for layer in {e["layer"] for e in ev}:
        lay = [e for e in ev if e["layer"] == layer]
        for a, b in zip(lay, lay[1:]):
            assert b["start"] >= a["end"] - 1e-9
        assert all(e["end"] > e["start"] for e in lay)
    assert max(e["end"] for e in ev) <= t + 1e-6


def test_active_mode_one_event_per_word_contiguous():
    ws = sample_words("ONE TWO THREE FOUR", word_dur=0.4)
    ev = events(build_ass(ws, CaptionSettings(style="karaoke"), VERT, duration=10))
    assert len(ev) == 4
    assert ev[0]["start"] == 0 and ev[-1]["end"] == pytest.approx(1.6 + 0.15)
    for a, b in zip(ev, ev[1:]):
        assert a["end"] == b["start"]
    for i, e in enumerate(ev):
        assert e["text"].count("\\1c&H00E5FF&") == 1
        assert re.search(r"\{\\1c&H00E5FF&\}(\w+)", e["text"]).group(1) == ["ONE", "TWO", "THREE", "FOUR"][i]


def test_every3_marks_global_index():
    ws = sample_words("a b c d e f g h", word_dur=0.3)
    doc = build_ass(ws, CaptionSettings(style="tiktok"), VERT, duration=10)
    hl = re.findall(r"\{\\1c&H00E5FF&\}(\w+)", doc.text)
    assert hl == ["A", "D", "G"]
    none = build_ass(ws, CaptionSettings(style="tiktok", highlight_mode="none"), VERT, duration=10)
    assert "\\1c" not in none.text


def test_strip_punct_case_and_word_pop():
    ws = W_(("Olá,", 0, .3), ("mundo!", .3, .6), ("(teste)", .6, .9), ("100%", .9, 1.2))
    doc = build_ass(ws, CaptionSettings(style="word", case="title"), VERT, duration=5)
    ev = events(doc)
    assert [e["text"].rsplit("}", 1)[1] for e in ev] == ["Olá", "Mundo", "Teste", "100%"]
    assert all("\\t(" in e["text"] and "\\fscx70" in e["text"] for e in ev)
    classic = build_ass(ws, CaptionSettings(style="classic", case="none"), VERT, duration=5)
    assert [e["text"].split("}", 1)[1] for e in events(classic)] == ["Olá, mundo!", "(teste) 100%"]
    lower = build_ass(ws, CaptionSettings(style="classic", case="lower"), VERT, duration=5)
    assert [e["text"].split("}", 1)[1] for e in events(lower)] == ["olá, mundo!", "(teste) 100%"]


def test_disabled_and_empty():
    doc = build_ass(sample_words(), CaptionSettings(enabled=False), VERT, duration=5)
    assert doc.events == 0 and "Dialogue" not in doc.text and "[Events]" in doc.text
    doc2 = build_ass([Word("...", 0, 1), Word(" ", 1, 2)], CaptionSettings(style="tiktok"), VERT, duration=5)
    assert doc2.events == 0


def test_unknown_style_falls_back_and_custom_font():
    doc = build_ass(sample_words(), CaptionSettings(style="nope"), VERT, duration=5)
    assert doc.events > 0
    doc2 = build_ass(sample_words(), CaptionSettings(style="classic", font="Verdana"), VERT, duration=5)
    name, _ = style_fs(doc2)
    assert name.lower().startswith("verdana")


# ---------------------------------------------------------------- real libass renders


@pytest.mark.parametrize("canvas", [VERT, HORZ], ids=["vertical", "horizontal"])
@pytest.mark.parametrize("style", ["tiktok", "karaoke", "box", "word", "classic"])
def test_render_position_every_style(tmp_path, style, canvas):
    W, H = canvas
    pos = Box(0.5, 0.62, 0.84, 1.0) if W < H else Box(0.42, 0.78, 0.6, 1.0)
    cap = CaptionSettings(style=style, position=pos)
    doc = build_ass(sample_words(), cap, canvas, duration=5)
    (a,) = render_ass(tmp_path / "r", doc, canvas, [0.1])
    x0, y0, x1, y1 = bbox(ink(a))
    assert abs((x0 + x1) / 2 - pos.x * W) < 0.03 * W
    assert abs((y0 + y1) / 2 - pos.y * H) < 0.03 * H
    assert (x1 - x0) <= pos.w * W + 2 * cap.stroke + 6
    assert (y1 - y0) > 0.02 * min(W, H)
    save_example(a, f"captions_{style}_{'vertical' if W < H else 'horizontal'}.png")


def test_render_stroke_changes_outline(tmp_path):
    res = {}
    for stroke in (0, 15):
        cap = CaptionSettings(style="tiktok", stroke=stroke, stroke_color="#000000")
        (a,) = render_ass(tmp_path / f"s{stroke}", build_ass(sample_words(), cap, VERT, duration=5), VERT, [0.1])
        dark = (a.max(axis=2) < 40)
        x0, _, x1, _ = bbox(ink(a))
        res[stroke] = (int(dark.sum()), x1 - x0)
    assert res[0][0] < 500
    assert res[15][0] > 20000
    assert 20 <= res[15][1] - res[0][1] <= 40


def test_render_every3_highlights_first_word(tmp_path):
    cap = CaptionSettings(style="tiktok")
    doc = build_ass(sample_words(), cap, VERT, duration=5)
    a1, a2 = render_ass(tmp_path / "e3", doc, VERT, [0.12, 1.2])
    for a in (a1, a2):
        x0, _, x1, _ = bbox(ink(a))
        y = yellow(a)
        assert y.sum() > 1500
        yx0, _, yx1, _ = bbox(y)
        assert yx0 - x0 < 20 and yx1 < (x0 + x1) / 2
        assert white(a)[:, int((x0 + x1) / 2):].sum() > 1500
    save_example(a1, "captions_tiktok_every3_highlight.png")


def test_render_active_highlight_follows_words(tmp_path):
    ws = sample_words("ONE TWO THREE FOUR", word_dur=0.4)
    doc = build_ass(ws, CaptionSettings(style="karaoke"), VERT, duration=5)
    times = [0.04, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.56]
    frames = render_ass(tmp_path / "act", doc, VERT, times)
    centroids = []
    for a in frames:
        y = yellow(a)
        assert y.sum() > 800, "highlight missing (flicker)"
        centroids.append(float(np.nonzero(y)[1].mean()))
        assert white(a).sum() > 1500
    assert all(b >= a - 1 for a, b in zip(centroids, centroids[1:]))
    assert centroids[-1] - centroids[0] > 250
    words_x = [centroids[0], centroids[2], centroids[4], centroids[6]]
    assert all(b - a > 40 for a, b in zip(words_x, words_x[1:]))
    save_example(frames[4], "captions_karaoke_active.png")


def test_render_box_style_paints_box_with_outline_colour(tmp_path, monkeypatch):
    monkeypatch.setitem(CAPTION_STYLES, "box", dataclasses.replace(CAPTION_STYLES["box"], box_color="#1E64FF"))
    doc = build_ass(sample_words(), CaptionSettings(style="box"), VERT, duration=5)
    assert style_field(doc, 5, "Box") == "&H00FF641E" and style_field(doc, 15, "Box") == "3"
    (a,) = render_ass(tmp_path / "box", doc, VERT, [0.1])
    blue = (a[..., 2] > 200) & (a[..., 0] < 70) & (np.abs(a[..., 1] - 100) < 30)
    bx0, by0, bx1, by1 = bbox(blue)
    assert blue.sum() > 0.5 * (bx1 - bx0) * (by1 - by0)
    tx0, ty0, tx1, ty1 = bbox(white(a) | yellow(a))
    assert bx0 < tx0 and by0 < ty0 and bx1 > tx1 and by1 > ty1
    assert yellow(a).sum() > 500
    plain = build_ass(sample_words(), CaptionSettings(style="tiktok"), VERT, duration=5)
    (p,) = render_ass(tmp_path / "plain", plain, VERT, [0.1])
    px0, py0, px1, py1 = bbox(ink(p))
    box_fill = ink(a)[by0:by1 + 1, bx0:bx1 + 1].mean()
    assert box_fill > 0.97
    assert ink(p)[py0:py1 + 1, px0:px1 + 1].mean() < box_fill - 0.1


def test_render_default_box_two_lines(tmp_path):
    ws = sample_words("PROFESSIONAL MARKETING STRATEGY", word_dur=0.3)
    cap = CaptionSettings(style="box", position=Box(0.5, 0.5, 0.5, 1.0))
    doc = build_ass(ws, cap, VERT, duration=5)
    (a,) = render_ass(tmp_path / "box2", doc, VERT, [0.1])
    black = a.max(axis=2) < 30
    x0, y0, x1, y1 = bbox(black)
    assert (y1 - y0) > 1.6 * style_fs(doc)[1]
    assert (x1 - x0) <= 0.5 * 1080 + 4
    save_example(a, "captions_box_two_lines.png")


def test_render_line_breaking_within_width(tmp_path):
    ws = sample_words("this is a fairly long sentence that should wrap nicely", word_dur=0.25)
    cap = CaptionSettings(style="classic", case="none", position=Box(0.5, 0.5, 0.5, 1.0))
    doc = build_ass(ws, cap, VERT, duration=10)
    ev = events(doc)
    assert all(e["text"].count("\\N") <= 1 for e in ev)
    assert any("\\N" in e["text"] for e in ev)
    single = build_ass(sample_words("this"), cap, VERT, duration=10)
    a, s = render_ass(tmp_path / "wrap", doc, VERT, [0.1]) + render_ass(tmp_path / "one", single, VERT, [0.1])
    x0, y0, x1, y1 = bbox(ink(a))
    _, sy0, _, sy1 = bbox(ink(s))
    assert (x1 - x0) <= 0.5 * 1080 + 2 * cap.stroke + 4
    assert (y1 - y0) > 1.6 * (sy1 - sy0)
    save_example(a, "captions_classic_wrapped.png")


def test_render_long_word_auto_shrinks(tmp_path):
    word = "PNEUMONOULTRAMICROSCOPICSILICOVOLCANOCONIOSIS"
    cap = CaptionSettings(style="tiktok", size=2.0, position=Box(0.5, 0.5, 0.8, 1.0))
    doc = build_ass([Word(word, 0, 1), Word("OK", 1, 2)], cap, VERT, duration=5)
    _, fs = style_fs(doc)
    ev = events(doc)
    m = re.search(r"\\fs([\d.]+)", ev[0]["text"])
    assert m and float(m.group(1)) < fs * 0.6
    assert "\\fs" not in ev[1]["text"]
    a, b = render_ass(tmp_path / "long", doc, VERT, [0.1, 1.1])
    x0, _, x1, _ = bbox(ink(a))
    assert 0.6 * 0.8 * 1080 < (x1 - x0) <= 0.8 * 1080 + 2 * cap.stroke + 6
    bx0, _, bx1, _ = bbox(ink(b))
    assert (bx1 - bx0) < (x1 - x0)


def test_render_escaping_is_literal(tmp_path):
    cap = CaptionSettings(style="classic", case="none")
    tricky = build_ass([Word("{\\fs300}A\\NB", 0, 1)], cap, VERT, duration=5)
    assert "\\{" in tricky.text and "\\}" in tricky.text
    plain = build_ass([Word("A", 0, 1)], cap, VERT, duration=5)
    t, p = render_ass(tmp_path / "esc", tricky, VERT, [0.1]) + render_ass(tmp_path / "pl", plain, VERT, [0.1])
    tx0, ty0, tx1, ty1 = bbox(ink(t))
    px0, py0, px1, py1 = bbox(ink(p))
    assert (ty1 - ty0) < 1.45 * (py1 - py0), "braces/backslash must not change size or break the line"
    assert (tx1 - tx0) > 5 * (px1 - px0), "escaped characters must be drawn literally"


def test_render_case_changes_glyphs(tmp_path):
    ws = sample_words("one more saw")
    up = build_ass(ws, CaptionSettings(style="classic", case="upper"), VERT, duration=5)
    lo = build_ass(ws, CaptionSettings(style="classic", case="lower"), VERT, duration=5)
    ti = build_ass(ws, CaptionSettings(style="classic", case="title"), VERT, duration=5)
    assert "ONE MORE SAW" in up.text and "one more saw" in lo.text and "One More Saw" in ti.text
    u, l = render_ass(tmp_path / "up", up, VERT, [0.1]) + render_ass(tmp_path / "lo", lo, VERT, [0.1])
    _, uy0, _, uy1 = bbox(ink(u))
    _, ly0, _, ly1 = bbox(ink(l))
    assert (ly1 - ly0) < 0.88 * (uy1 - uy0)


def test_render_on_yuv420p_and_720p(tmp_path):
    canvas = (720, 1280)
    cap = CaptionSettings(style="tiktok", position=Box(0.5, 0.6, 0.84, 1.0))
    doc = build_ass(sample_words(), cap, canvas, duration=5)
    (a,) = render_ass(tmp_path / "yuv", doc, canvas, [0.1], rgb=False)
    x0, y0, x1, y1 = bbox(ink(a))
    assert abs((x0 + x1) / 2 - 360) < 0.03 * 720 and abs((y0 + y1) / 2 - 0.6 * 1280) < 0.03 * 1280
    assert (x1 - x0) <= 0.84 * 720 + 2 * cap.stroke + 6
    assert yellow(a).sum() > 400 and white(a).sum() > 400


def test_slightly_too_wide_chunk_shrinks_instead_of_splitting():
    words = [Word("Nobody", 0.0, 0.3), Word("told", 0.3, 0.6), Word("you", 0.6, 0.9)]
    meas = captions.TextMeasurer(captions.resolve_caption_face(CaptionSettings()).path)
    fs = captions.get_style("tiktok").base_size
    full = meas.width("NOBODY TOLD YOU", fs)
    for ratio, split in ((0.95, False), (0.6, True)):  # box ~5 % too narrow -> shrink; 40 % -> split
        w = (full * ratio + 2 * 5 + 2) / 0.985 / 1080
        doc = captions.build_ass(words, CaptionSettings(position=Box(0.5, 0.6, w, 1.0)), (1080, 1920), duration=2.0)
        lines = [ln for ln in doc.text.splitlines() if ln.startswith("Dialogue:")]
        assert (len(lines) > 1) is split, ratio
        if not split:
            assert "NOBODY" in lines[0] and "YOU" in lines[0] and "\\fs" in lines[0]
