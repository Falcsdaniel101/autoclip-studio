"""v3 caption styles (serif_clean, bold_reveal, blue_box, editorial): chunking, case/punctuation, per-line layout,
word fades and word boxes timed at the spoken onsets, emphasis selection, fonts/fallbacks, user overrides, and real
libass renders at 1080x1920, 1920x1080 and 720x1280."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from takecut import captions
from takecut.captions import (
    CAPTION_STYLES, DEFAULT_STYLE, build_ass, emphasis_score, font_vmetrics, list_styles, split_balanced,
)
from takecut.ffmpeg_utils import ffmpeg, run_ffmpeg
from takecut.fonts import FontIndex, get_font_index
from takecut.models import Box, CaptionSettings, Word

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import sync_bench  # noqa: E402

FPS = 25
EXAMPLES = Path(__file__).resolve().parent / "output_examples"
FIXTURE_V = ROOT / "tests" / "fixtures" / "Videos" / "01.mp4"
FIXTURE_H = ROOT / "tests" / "fixtures" / "Horizontal" / "take1.mp4"
VERT, HORZ, SMALL = (1080, 1920), (1920, 1080), (720, 1280)
NEW = ["serif_clean", "bold_reveal", "blue_box", "editorial"]
WORD_TIMED = ["bold_reveal", "blue_box", "editorial"]
BS = "\\"


# ---------------------------------------------------------------- helpers


def W_(*items):
    return [Word(t, s, e) for t, s, e in items]


def speech(text: str, start: float = 0.2, pause_after: float = 0.8) -> list[Word]:
    """Deterministic word timings: 0.18-0.30 s words, short joins, a real pause after sentence ends."""
    out, t = [], start
    for tok in text.split():
        d = 0.18 + 0.03 * (len(tok) % 5)
        out.append(Word(tok, round(t, 3), round(t + d, 3)))
        t += d + (pause_after if tok.endswith((".", "!", "?")) else 0.05)
    return out


TEXT = ("Nobody's going to tell you this, but ginger and lemon do magic for your gut. "
        "Even after years your lungs can clean themselves with just one drink. "
        "If your socks leave marks like this, you need to hear this. Wait!")


def sec(ts: str) -> float:
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def events(doc):
    out = []
    for line in doc.text.splitlines():
        if line.startswith("Dialogue:"):
            p = line[len("Dialogue: "):].split(",", 9)
            out.append({"layer": int(p[0]), "start": sec(p[1]), "end": sec(p[2]), "style": p[3], "text": p[9]})
    return out


def is_drawing(e):
    return BS + "p1" in e["text"]


def texts(doc):
    return [e for e in events(doc) if not is_drawing(e)]


def boxes(doc):
    return [e for e in events(doc) if is_drawing(e)]


def plain(t: str) -> str:
    return re.sub(r"\{[^}]*\}", "", t).replace(BS + "N", " ")


def pos(t: str) -> tuple[float, float]:
    m = re.search(r"\\pos\(([-\d.]+),([-\d.]+)\)", t)
    return float(m.group(1)), float(m.group(2))


def style_fields(doc) -> list[str]:
    return next(ln for ln in doc.text.splitlines() if ln.startswith("Style: Default,"))[len("Style: "):].split(",")


def fades(t: str) -> list[tuple[str, int, int]]:
    """(word, t1, t2) for every word that fades in (alpha FF -> 00)."""
    out, pending = [], None
    for piece in re.split(r"(\{[^}]*\})", t):
        if piece.startswith("{"):
            m = re.search(r"\\1a&HFF&.*\\t\((\d+),(\d+),", piece)
            if m:
                pending = (int(m.group(1)), int(m.group(2)))
            continue
        for w in piece.split():
            if pending:
                out.append((w, *pending))
                pending = None
    return out


def italic_words(t: str) -> list[str]:
    out, ital = [], False
    for piece in re.split(r"(\{[^}]*\})", t):
        if piece.startswith("{"):
            m = re.search(r"\\i([01])", piece)
            if m:
                ital = m.group(1) == "1"
            continue
        out += [w for w in piece.split()] if ital else []
    return out


def doc_for(style, words=None, canvas=VERT, fonts=None, emphasis_words=None, **kw):
    return build_ass(words or speech(TEXT), CaptionSettings(style=style, **kw), canvas,
                     duration=(words or speech(TEXT))[-1].end + 1.0, fonts=fonts, emphasis_words=emphasis_words)


def shown(doc, style):
    evs = [(e["start"], e["end"], e["text"]) for e in events(doc)]
    return sync_bench.shown_words(evs, style)


def cap_px(doc) -> float:
    f = style_fields(doc)
    face = next(x for x in get_font_index().faces if str(x.ass_name).replace(",", " ") == f[1])
    return float(f[2]) * font_vmetrics(face.path)[2]


# ---------------------------------------------------------------- presets / settings / MCP


def test_new_styles_listed_with_labels_and_old_keys_kept():
    styles = list_styles()
    json.dumps(styles)
    st = {s["id"]: s for s in styles}
    assert list(st)[:5] == ["tiktok", "karaoke", "box", "word", "classic"]
    assert DEFAULT_STYLE == "tiktok" and CaptionSettings().style == "tiktok"
    labels = {"serif_clean": ("Serifa limpa", "Clean serif"), "bold_reveal": ("Revelação negrito", "Bold reveal"),
              "blue_box": ("Caixa azul", "Blue box"), "editorial": ("Editorial misto", "Editorial mix")}
    old_keys = {"id", "label_pt", "label_en", "fonts", "bold", "base_size", "max_words", "max_lines", "highlight_mode",
                "box", "box_color", "box_opacity", "pop", "strip_punct", "shadow", "defaults"}
    for sid, (pt, en) in labels.items():
        s = st[sid]
        assert (s["label_pt"], s["label_en"]) == (pt, en)
        assert old_keys <= set(s) and s["layout"] == "lines" and s["defaults"]["max_words"] == s["max_words"]
        assert s["base_size"] > 0 and 1 <= s["max_lines"] <= 4
    for sid in ("tiktok", "karaoke", "box", "word", "classic"):
        assert st[sid]["layout"] == "block"
    assert st["blue_box"]["highlight_mode"] == "active" and st["blue_box"]["box"]
    assert st["bold_reveal"]["max_lines"] == 4 and st["editorial"]["max_lines"] == 2


def test_settings_and_mcp_accept_the_new_ids():
    from takecut.mcp_server import CAPTION_STYLE_IDS, CaptionsPatch

    for sid in NEW:
        assert CaptionSettings.from_dict({"style": sid}).style == sid
        assert sid in CAPTION_STYLE_IDS
        assert CaptionsPatch.model_validate({"style": sid}).style == sid


def test_split_balanced():
    assert split_balanced([], 3, 10) == []
    assert split_balanced([3, 3, 3], 5, 0) == [(0, 3)]
    # 7 words with at most 5 per part: 2 parts, as even as possible (not 5 + 2)
    parts = split_balanced([4] * 7, 5, 0)
    assert len(parts) == 2 and sorted(b - a for a, b in parts) == [3, 4]
    # char limit: "Nobody's going to tell you this," (32 chars) with 24 -> 14 / 17 chars
    lens = [len(w) for w in "Nobody's going to tell you this,".split()]
    assert split_balanced(lens, 5, 24) == [(0, 2), (2, 6)]
    # a single word longer than the limit still gets its own part
    assert split_balanced([30, 3], 5, 10) == [(0, 1), (1, 2)]


# ---------------------------------------------------------------- serif_clean


def test_serif_clean_chunks_case_punctuation_and_timing():
    ws = speech(TEXT)
    doc = doc_for("serif_clean", ws)
    ev = texts(doc)
    assert doc.events == len(ev) and not boxes(doc)
    starts = {round(w.start, 2) for w in ws}
    for e in ev:
        t = plain(e["text"])
        assert BS + "N" not in e["text"] and len(t) <= 24 and 1 <= len(t.split()) <= 5
        assert BS + "t(" not in e["text"] and BS + "1a" not in e["text"]  # no animation, no highlight
        assert round(e["start"], 2) in starts  # cuts in exactly at a word onset
    joined = " ".join(plain(e["text"]) for e in ev)
    # default app case is "upper": this style keeps the transcript's sentence case and punctuation
    assert joined == TEXT
    lower = " ".join(plain(e["text"]) for e in texts(doc_for("serif_clean", ws, case="lower")))
    assert lower == TEXT.lower()
    # hidden in pauses: the chunk ending a sentence goes out exactly at the last word's end
    magic = next(e for e in ev if plain(e["text"]).endswith("gut."))
    gut = next(w for w in ws if w.text == "gut.")
    assert magic["end"] == pytest.approx(round(gut.end, 2), abs=0.006)
    nxt = ev[ev.index(magic) + 1]
    assert nxt["start"] - magic["end"] > 0.5


def test_serif_clean_short_gaps_are_bridged_and_min_display():
    ws = W_(("One", 0.0, 0.1), ("two,", 0.1, 0.2), ("three", 0.32, 0.6), ("four.", 0.6, 0.9), ("Five", 2.0, 2.05))
    ev = texts(doc_for("serif_clean", ws, max_words=2))
    assert [plain(e["text"]) for e in ev] == ["One two,", "three four.", "Five"]
    assert ev[0]["end"] == pytest.approx(0.32)  # 0.12 s gap < bridge: no blank frame between chunks
    assert ev[1]["end"] == pytest.approx(0.9)  # hold 0
    assert ev[2]["end"] == pytest.approx(2.25)  # a 50 ms word still stays readable (MIN_SHOW)


# ---------------------------------------------------------------- bold_reveal


def test_bold_reveal_lines_pitch_fades_and_hold():
    ws = speech(TEXT)
    doc = doc_for("bold_reveal", ws)
    ev = texts(doc)
    starts = {round(w.start, 2): w for w in ws}
    by_chunk: dict[float, list] = {}
    for e in ev:
        by_chunk.setdefault(e["end"], []).append(e)
    pitch = CAPTION_STYLES["bold_reveal"].line_pitch * CAPTION_STYLES["bold_reveal"].cap_height
    for chunk in by_chunk.values():
        assert 1 <= len(chunk) <= 4
        assert [e["layer"] for e in chunk] == list(range(1, len(chunk) + 1))  # one event per line
        ys = [pos(e["text"])[1] for e in chunk]
        for a, b in zip(ys, ys[1:]):
            assert b - a == pytest.approx(pitch, abs=0.2)
        for e in chunk:
            assert len(plain(e["text"]).split()) <= 4
            assert abs(pos(e["text"])[0] - 540) < 6
            assert e["start"] == pytest.approx(round(starts[round(e["start"], 2)].start, 2))  # line starts at its first onset
            for word, t1, t2 in fades(e["text"]):
                w = next(x for x in ws if abs(x.start - (e["start"] + t1 / 1000)) < 0.0015)
                assert word == captions._strip_punct(w.text).upper() and t2 - t1 == 100
    words = " ".join(plain(e["text"]) for e in ev).split()
    assert "NOBODY'S" in words and not any(ch in " ".join(words) for ch in ",.!")  # apostrophes kept, . , ! removed
    # hold 0.3 s after the last word, then blank during the pause
    drink = next(w for w in ws if w.text == "drink.")
    last = [e for e in ev if plain(e["text"]).split()[-1] == "DRINK"][0]
    assert last["end"] == pytest.approx(round(drink.end + 0.3, 2), abs=0.006)
    assert min(e["start"] for e in ev if e["start"] > last["end"] - 1e-6) - last["end"] > 0.3


def test_bold_reveal_long_sentence_fills_four_lines_and_splits_evenly():
    ws = speech("Even after years your lungs can clean themselves with just one drink of this every morning before work.")
    ev = texts(doc_for("bold_reveal", ws))
    chunks = {}
    for e in ev:
        chunks.setdefault(e["end"], []).append(plain(e["text"]).split())
    sizes = [sum(len(ln) for ln in c) for c in chunks.values()]
    assert sum(sizes) == len(ws) and len(sizes) == 2 and max(sizes) <= 13 and min(sizes) >= 7
    assert all(len(c) <= 4 for c in chunks.values())


# ---------------------------------------------------------------- blue_box


def test_blue_box_box_jumps_to_each_word_at_its_onset():
    ws = speech(TEXT)
    doc = doc_for("blue_box", ws)
    ev, bx = texts(doc), boxes(doc)
    assert all(e["layer"] == 1 for e in ev) and all(b["layer"] == 0 for b in bx)
    for e in ev:
        t = plain(e["text"])
        assert len(t) <= 26 and t == t.upper() and not re.search(r"[,.!?]", t) and BS + "N" not in e["text"]
        n = len(t.split())
        assert 1 <= n <= 5
        mine = [b for b in bx if e["start"] - 1e-6 <= b["start"] < e["end"]]
        marks = [int(re.match(r"\{box:(\d+)\}", b["text"]).group(1)) for b in mine]
        assert sorted(set(marks)) == list(range(n))
        assert max(b["end"] for b in mine) == pytest.approx(e["end"])
    # the first box of word j starts exactly at its onset (shown_words reads it the same way)
    for t, w in zip([t for t, _ in shown(doc, "blue_box")], ws):
        assert t == pytest.approx(captions._cs(w.start) / 100, abs=0.0015)
    # bridge: 40 ms box spanning the previous and the new word, then the new word alone
    b1 = [b for b in bx if b["text"].startswith("{box:1}")][0]
    assert b1["end"] - b1["start"] == pytest.approx(0.04, abs=0.006)


def _box_x(b):
    nums = [float(v) for v in re.findall(r"-?\d+\.\d", b["text"].split(BS + "p1}", 1)[1])]
    xs = nums[0::2]
    return min(xs), max(xs)


def test_blue_box_colour_mapping_modes_and_geometry():
    ws = speech("Ginger and lemon do magic.")
    doc = doc_for("blue_box", ws)
    bx = boxes(doc)
    assert all(BS + "1c&HE26C07&" in b["text"] for b in bx)  # default: the reference blue #076CE2
    red = boxes(doc_for("blue_box", ws, highlight_color="#FF0000"))
    assert red and all(BS + "1c&H0000FF&" in b["text"] for b in red)  # a user highlight colour paints the box
    assert not boxes(doc_for("blue_box", ws, highlight_mode="none"))
    e3 = boxes(doc_for("blue_box", ws, highlight_mode="every3"))
    assert len(e3) == 1 and e3[0]["text"].count(" m ") + e3[0]["text"].count("}m ") == 2  # GINGER and DO
    # boxes march left to right, each wider than the word inside it is tall
    singles = [b for b in bx if b["end"] - b["start"] > 0.05]
    xs = [_box_x(b) for b in singles]
    assert all(a[0] < b[0] and a[1] < b[1] for a, b in zip(xs, xs[1:]))
    x, _y = pos(texts(doc)[0]["text"])
    assert xs[0][0] < x < xs[-1][1]


# ---------------------------------------------------------------- editorial


def test_emphasis_score_rules():
    for stop in ("the", "your", "something", "years", "você", "porque", "também", "isso", "Nobody's", "you're"):
        assert emphasis_score(stop) == float("-inf"), stop
    assert emphasis_score("inflammation") > emphasis_score("bacterial") > emphasis_score("directly")
    assert max(emphasis_score("directly"), emphasis_score("hits")) < captions.EMPH_MIN_SCORE <= emphasis_score("gut")
    assert emphasis_score("socks") > emphasis_score("leave")  # common verbs rank below nouns
    assert emphasis_score("inflamação") > emphasis_score("gengibre") > emphasis_score("precisa")
    assert emphasis_score("leave", keywords=frozenset({"leave"})) > 100


def test_editorial_emphasis_layout_and_fonts():
    ws = speech("If your socks leave marks like this, you need to hear this. Boil the ginger for ten minutes. "
                "It restores the bacterial balance and hits the inflammation directly.")
    doc = doc_for("editorial", ws)
    assert any(f.endswith("InstrumentSerif-Italic.ttf") for f in doc.font_files)
    assert doc.font_files[0].endswith("PlusJakartaSans-SemiBold.ttf")
    ev = texts(doc)
    ital = [w for e in ev for w in italic_words(e["text"])]
    assert {"socks", "marks", "bacterial", "inflammation"} <= set(ital)  # the reference video's picks
    assert not {"hear", "need", "directly", "the", "this,"} & set(ital)
    assert BS + "fnInstrument Serif" + BS + "b0" + BS + "i1" in doc.text
    for e in ev:
        assert len(italic_words(e["text"])) <= 1  # at most one emphasis per line
        assert 1 <= len(plain(e["text"]).split()) <= 3
        for w in italic_words(e["text"]):
            assert emphasis_score(w) >= captions.EMPH_MIN_SCORE
    assert len(ital) <= 0.35 * len(ws) + 1
    chunks = {}
    for e in ev:
        chunks.setdefault(e["end"], []).append(e)
    assert all(len(c) <= 2 for c in chunks.values())
    assert " ".join(plain(e["text"]) for e in ev).startswith("If your socks")  # sentence case, punctuation kept
    assert doc.text == doc_for("editorial", ws).text  # deterministic
    # user keyword hook
    kw = [w for e in texts(doc_for("editorial", ws, emphasis_words=["hear"])) for w in italic_words(e["text"])]
    assert "hear" in kw


def test_editorial_long_line_shrinks_but_not_below_min_fit():
    ws = speech("Unbelievable transformation everywhere.")
    doc = doc_for("editorial", ws)
    for e in texts(doc):
        m = re.search(r"\\an2\\pos\([^)]*\)[^}]*?\\fs([\d.]+)", e["text"])
        if m:
            assert float(m.group(1)) >= float(style_fields(doc)[2]) * 0.75 - 0.05


# ---------------------------------------------------------------- canvases / overrides / fonts


@pytest.mark.parametrize("style", NEW)
def test_sizes_scale_with_canvas_size_and_stroke(style):
    p = CAPTION_STYLES[style]
    v, h, s = (doc_for(style, canvas=c) for c in (VERT, HORZ, SMALL))
    assert cap_px(v) == pytest.approx(p.cap_height, abs=0.05) and cap_px(h) == pytest.approx(p.cap_height, abs=0.05)
    assert cap_px(s) == pytest.approx(p.cap_height * 720 / 1080, abs=0.05)
    big = doc_for(style, size=1.5, position=Box(0.5, 0.62, 0.72, 1.2))
    assert cap_px(big) == pytest.approx(p.cap_height * 1.8, abs=0.1)
    out0, out5, out10 = (float(style_fields(doc_for(style, stroke=k))[16]) for k in (0, 5, 10))
    assert out0 == 0 and out5 == pytest.approx(p.outline * p.cap_height, abs=0.02) and out10 == pytest.approx(2 * out5, abs=0.02)
    assert BS + "blur" not in "".join(e["text"] for e in texts(doc_for(style, stroke=0)))
    for d, (W, H) in ((v, VERT), (h, HORZ), (s, SMALL)):
        assert f"PlayResX: {W}\n" in d.text and f"PlayResY: {H}\n" in d.text
        for e in texts(d):
            x, y = pos(e["text"])
            assert 0 < x < W and 0 < y < H


@pytest.mark.parametrize("style", NEW)
def test_user_position_colour_and_font_overrides(style):
    ws = speech("Ginger and lemon do magic.")
    d = doc_for(style, ws, position=Box(0.3, 0.4, 0.5, 1.0), text_color="#112233")
    for e in texts(d):
        x, y = pos(e["text"])
        assert abs(x - 0.3 * 1080) < 8 and abs(y - 0.4 * 1920) < 0.1 * 1920
    assert style_fields(d)[3] == "&H00332211"
    f = doc_for(style, ws, font="Verdana")
    assert style_fields(f)[1].lower().startswith("verdana")
    if style == "editorial":
        assert any(x.endswith("InstrumentSerif-Italic.ttf") for x in f.font_files)  # emphasis keeps its serif


@pytest.mark.parametrize("style", WORD_TIMED)
def test_word_timed_styles_never_show_a_word_early(style):
    rng = np.random.default_rng(11)
    t, ws = 0.0, []
    for i in range(80):
        t += float(rng.choice([0.0, 0.03, 0.12, 0.4, 1.1]))
        d = float(rng.uniform(0.06, 0.5))
        ws.append(Word(f"word{i}" + ("." if i % 9 == 8 else ""), round(t, 3), round(t + d, 3)))
        t += d
    doc = build_ass(ws, CaptionSettings(style=style), VERT, duration=t + 1)
    sh = shown(doc, style)
    assert [w for _t, w in sh] == [w.text.rstrip(".").upper() if style != "editorial" else w.text for w in ws]
    for (st, _w), w in zip(sh, ws):  # exactly the onset (ASS centiseconds), never early
        assert st is not None and abs(st - w.start) <= 0.0051  # ASS times are centiseconds; fades are in ms


def test_resolve_italic():
    idx = get_font_index()
    assert idx.resolve_italic("Instrument Serif").path.endswith("InstrumentSerif-Italic.ttf")
    assert idx.resolve_italic("Montserrat") is None and idx.resolve_italic("") is None
    assert idx.resolve_first_italic(["No Such Font", "Instrument Serif"]).italic


WIN_FONTS = Path("C:/Windows/Fonts")
FALLBACK_FILES = ["times.ttf", "timesbd.ttf", "georgia.ttf", "georgiab.ttf", "georgiai.ttf", "seguibl.ttf", "seguisb.ttf",
                  "segoeui.ttf", "BOD_CI.TTF", "arial.ttf", "arialbd.ttf"]


@pytest.mark.skipif(not all((WIN_FONTS / f).exists() for f in FALLBACK_FILES), reason="fontes do Windows ausentes")
def test_fallback_fonts_without_the_bundled_files(tmp_path):
    for f in FALLBACK_FILES:
        shutil.copy(WIN_FONTS / f, tmp_path)
    idx = FontIndex([tmp_path], use_cache=False)
    serif = doc_for("serif_clean", fonts=idx)
    f = style_fields(serif)
    assert f[1] == "Times New Roman" and f[7] == "-1" and f[11] == "84.0"  # Times New Roman Bold, condensed
    assert [Path(p).name for p in serif.font_files] == ["timesbd.ttf"]
    for st in ("bold_reveal", "blue_box"):
        assert style_fields(doc_for(st, fonts=idx))[1] == "Segoe UI Black"
    ed = doc_for("editorial", fonts=idx)
    assert style_fields(ed)[1] == "Segoe UI Semibold"
    assert [Path(p).name for p in ed.font_files] == ["seguisb.ttf", "BOD_CI.TTF"]
    (tmp_path / "BOD_CI.TTF").unlink()
    idx2 = FontIndex([tmp_path], use_cache=False)
    assert [Path(p).name for p in doc_for("editorial", fonts=idx2).font_files] == ["seguisb.ttf", "georgiai.ttf"]


# ---------------------------------------------------------------- real libass renders


def _bg(work: Path, canvas, src: Path | None):
    W, H = canvas
    out = work / "bg.png"
    if src is None:
        Image.new("RGB", (W, H), (110, 110, 110)).save(out)
    else:
        run_ffmpeg(["-ss", "1.0", "-i", str(src), "-frames:v", "1", "-vf",
                    f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}", str(out)], cwd=work)
    return out


def render(work: Path, doc, canvas, times, src: Path | None = None):
    """Burn the ASS with the real libass over a still background; return RGB arrays at the given times."""
    work.mkdir(parents=True, exist_ok=True)
    fd = work / "fonts"
    shutil.rmtree(fd, ignore_errors=True)
    fd.mkdir()
    for f in doc.font_files:
        shutil.copy(f, fd)
    (work / "c.ass").write_text(doc.text, encoding="utf-8")
    bg = _bg(work, canvas, src)
    frames = sorted({int(round(t * FPS)) for t in times})
    sel = "+".join(f"eq(n\\,{n})" for n in frames)
    for old in work.glob("f_*.png"):
        old.unlink()
    run_ffmpeg(["-loop", "1", "-framerate", str(FPS), "-t", f"{frames[-1] / FPS + 0.2:.2f}", "-i", bg.name,
                "-vf", f"format=rgb24,ass=c.ass:fontsdir=fonts,select={sel}", "-fps_mode", "passthrough",
                "-frames:v", str(len(frames)), "f_%03d.png"], cwd=work)
    by_n = {n: np.asarray(Image.open(work / f"f_{i + 1:03d}.png").convert("RGB")).astype(int) for i, n in enumerate(frames)}
    return [by_n[int(round(t * FPS))] for t in times]


def ink(a, bg):
    return np.abs(a - bg).max(axis=2) > 40


def bbox(mask):
    ys, xs = np.nonzero(mask)
    assert len(xs), "no pixels found"
    return xs.min(), ys.min(), xs.max(), ys.max()


def blue(a):
    return (a[..., 2] > 170) & (a[..., 0] < 60) & (a[..., 1] > 70) & (a[..., 1] < 150)


@pytest.mark.parametrize("canvas", [VERT, HORZ, SMALL], ids=["vertical", "horizontal", "720p"])
@pytest.mark.parametrize("style", NEW)
def test_render_position_and_bounds(tmp_path, style, canvas):
    W, H = canvas
    ws = speech("Ginger and lemon do magic for your gut.")
    cap = CaptionSettings(style=style)
    doc = build_ass(ws, cap, canvas, duration=ws[-1].end + 1)
    t_full = ws[3].end  # every word of the first chunk is visible
    gray, a = render(tmp_path / "r", doc, canvas, [0.0, t_full])
    m = ink(a, gray[0, 0])
    x0, y0, x1, y1 = bbox(m)
    assert x0 > 2 and y0 > 2 and x1 < W - 3 and y1 < H - 3  # nothing clipped at the canvas edges
    assert abs((x0 + x1) / 2 - 0.5 * W) < 0.03 * W
    assert abs((y0 + y1) / 2 - 0.62 * H) < 0.05 * H
    assert (x1 - x0) <= 0.72 * W + 12
    assert not ink(gray, gray[0, 0]).any()  # nothing before the first word


def test_render_bold_reveal_word_fades_in_at_its_onset(tmp_path):
    ws = W_(("Even", 0.2, 0.5), ("after", 0.6, 0.9), ("years", 1.4, 1.7))
    doc = build_ass(ws, CaptionSettings(style="bold_reveal"), VERT, duration=4)
    before, mid, after = render(tmp_path / "r", doc, VERT, [1.36, 1.44, 1.56])
    bg = np.array([110, 110, 110])
    diff = np.abs(after - before).max(axis=2) > 60  # what appeared: the word YEARS (in its final place)
    x0, y0, x1, y1 = bbox(diff)
    assert x1 - x0 > 100 and (x0 + x1) / 2 > 540  # the last word of the line: right half
    region = (slice(y0, y1 + 1), slice(x0, x1 + 1))
    assert (np.abs(before[region] - bg).max(axis=2) > 40).sum() < 0.05 * diff.sum()  # invisible before its onset
    lum = [float(np.abs(f[region] - bg).sum()) for f in (before, mid, after)]
    assert lum[0] < lum[1] < lum[2]  # partially faded in at onset + 40 ms, fully at + 160 ms
    save = np.concatenate([f[1050:1350] for f in (before, mid, after)], axis=0)
    EXAMPLES.mkdir(exist_ok=True)
    Image.fromarray(save.astype(np.uint8)).save(EXAMPLES / "style_bold_reveal_fade.png")


def test_render_blue_box_follows_the_active_word(tmp_path):
    ws = W_(("Ginger", 0.2, 0.5), ("and", 0.55, 0.7), ("lemon", 0.75, 1.1), ("do", 1.15, 1.3))
    doc = build_ass(ws, CaptionSettings(style="blue_box"), VERT, duration=3)
    f0, fb, f2, f3 = render(tmp_path / "r", doc, VERT, [0.3, 0.76, 0.9, 1.2])
    b0, b2, b3 = (bbox(blue(f)) for f in (f0, f2, f3))
    assert b0[2] < b2[0] and b2[0] < b3[0] and b2[2] < b3[2]  # the box moves right word by word
    for b in (b0, b2, b3):
        assert 55 < b[3] - b[1] < 90  # cap 36.5 + 2 x 0.45 cap padding
    bb = bbox(blue(fb))  # the bridge frame spans "and" + "lemon"
    assert bb[0] < b2[0] - 20 and abs(bb[2] - b2[2]) < 4
    cols = np.nonzero((f2.min(axis=2) > 225)[b2[1]:b2[3], :].any(axis=0))[0]
    runs, start = [], cols[0]  # white column runs = words (the gap between two words is > 6 px)
    for a, b in zip(cols, cols[1:]):
        if b - a > 6:
            runs.append((start, a))
            start = b
    runs.append((start, cols[-1]))
    lemon = max(runs, key=lambda r: min(r[1], b2[2]) - max(r[0], b2[0]))
    assert b2[0] + 5 < lemon[0] and lemon[1] < b2[2] - 5  # LEMON sits inside its box, with padding
    EXAMPLES.mkdir(exist_ok=True)
    Image.fromarray(np.concatenate([f[1100:1300] for f in (f0, fb, f2, f3)], axis=0).astype(np.uint8)).save(
        EXAMPLES / "style_blue_box_moves.png")


def test_render_serif_clean_hidden_in_pauses(tmp_path):
    ws = W_(("Nobody's", 0.2, 0.6), ("going", 0.6, 0.8), ("to", 0.8, 0.9), ("tell.", 0.9, 1.2), ("You", 2.0, 2.3))
    doc = build_ass(ws, CaptionSettings(style="serif_clean"), VERT, duration=3)
    on, off, back = render(tmp_path / "r", doc, VERT, [1.0, 1.5, 2.1])
    bg = np.array([110, 110, 110])
    assert ink(on, bg).sum() > 2000 and not ink(off, bg).any() and ink(back, bg).sum() > 300


def test_libass_selects_the_italic_and_faux_bold_faces(tmp_path):
    ws = speech("If your socks leave marks like this.")
    for style, want in (("editorial", "(Instrument Serif, 400, 100) -> InstrumentSerif-Italic"),
                        ("serif_clean", "(Instrument Serif, 700, 0) -> InstrumentSerif-Regular")):
        doc = build_ass(ws, CaptionSettings(style=style), VERT, duration=4)
        work = tmp_path / style
        fd = work / "fonts"
        fd.mkdir(parents=True)
        for f in doc.font_files:
            shutil.copy(f, fd)
        (work / "c.ass").write_text(doc.text, encoding="utf-8")
        cp = subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "verbose", "-f", "lavfi", "-i",
                             "color=c=gray:s=1080x1920:r=25:d=2", "-vf", "ass=c.ass:fontsdir=fonts", "-frames:v", "40",
                             "-f", "null", "-"], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert want in cp.stderr, cp.stderr[-2000:]


@pytest.mark.parametrize("style", NEW)
def test_render_examples_on_the_fixture_take(tmp_path, style):
    if not FIXTURE_V.exists() or not FIXTURE_H.exists():
        pytest.skip("fixtures ausentes")
    ws = speech("If your gut feels heavy, this ginger lemon drink restores the bacterial balance.")
    tiles = []
    for canvas, src in ((VERT, FIXTURE_V), (HORZ, FIXTURE_H)):
        doc = build_ass(ws, CaptionSettings(style=style), canvas, duration=ws[-1].end + 1)
        frames = render(tmp_path / f"{canvas[0]}", doc, canvas, [ws[2].start + 0.15, ws[8].start + 0.15], src=src)
        for f in frames:
            im = Image.fromarray(f.astype(np.uint8))
            tiles.append(im.resize((round(im.width * 640 / im.height), 640), Image.LANCZOS))
    sheet = Image.new("RGB", (sum(t.width for t in tiles) + 10 * (len(tiles) - 1), 640), (16, 16, 16))
    x = 0
    for t in tiles:
        sheet.paste(t, (x, 0))
        x += t.width + 10
    EXAMPLES.mkdir(exist_ok=True)
    sheet.save(EXAMPLES / f"style_{style}_fixture.png")
