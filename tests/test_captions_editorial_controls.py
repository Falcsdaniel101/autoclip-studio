"""User controls of the "lines" caption styles (editorial emphasis font/words/auto, word reveal speed, one word at a
time): settings validation, ASS output, defaults unchanged, per-folder words, MCP schema, UI wiring and real libass
renders at 1080x1920 (saved to tests/output_examples/editorial_controls_*.png)."""
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from takecut import captions
from takecut.captions import CAPTION_STYLES, build_ass, list_styles
from takecut.ffmpeg_utils import ffmpeg, run_ffmpeg
from takecut.fonts import get_font_index
from takecut.models import CaptionSettings, FolderItem, Settings, Word

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = Path(__file__).resolve().parent / "output_examples"
FIXTURE_V = ROOT / "tests" / "fixtures" / "sync" / "01.mp4"  # real footage (closest to the reference frame)
VERT = (1080, 1920)
FPS = 25
BS = "\\"
LINES_STYLES = [k for k, p in CAPTION_STYLES.items() if p.layout == "lines"]
REF_TEXT = "If your socks leave marks like"
CONTROL_DEFAULTS = {"emphasis_font": "", "emphasis_words": [], "emphasis_auto": True, "reveal_ms": 0, "one_word": False}


# ---------------------------------------------------------------- helpers


def speech(text: str, start: float = 0.2, pause_after: float = 0.8) -> list[Word]:
    out, t = [], start
    for tok in text.split():
        d = 0.18 + 0.03 * (len(tok) % 5)
        out.append(Word(tok, round(t, 3), round(t + d, 3)))
        t += d + (pause_after if tok.endswith((".", "!", "?")) else 0.05)
    return out


def sec(ts: str) -> float:
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def text_events(doc):
    out = []
    for line in doc.text.splitlines():
        if line.startswith("Dialogue:"):
            p = line[len("Dialogue: "):].split(",", 9)
            if BS + "p1" not in p[9]:
                out.append({"layer": int(p[0]), "start": sec(p[1]), "end": sec(p[2]), "text": p[9]})
    return out


def plain(t: str) -> str:
    return re.sub(r"\{[^}]*\}", "", t).replace(BS + "N", " ")


def italic_words(t: str) -> list[str]:
    out, ital = [], False
    for piece in re.split(r"(\{[^}]*\})", t):
        if piece.startswith("{"):
            m = re.search(r"\\i([01])", piece)
            if m:
                ital = m.group(1) == "1"
            continue
        out += piece.split() if ital else []
    return out


def emphasized(doc) -> list[str]:
    return [w for e in text_events(doc) for w in italic_words(e["text"])]


def fade_lengths(doc) -> set[int]:
    return {int(b) - int(a) for a, b in re.findall(r"\\1a&HFF&\\3a&HFF&\\4a&HFF&\\t\((\d+),(\d+),", doc.text)}


def doc_for(style="editorial", words=None, extra_words=None, **kw):
    """kw = caption settings; extra_words = the build_ass(emphasis_words=...) argument."""
    ws = words or speech(REF_TEXT)
    cap = CaptionSettings.from_dict({"style": style, **kw})
    return build_ass(ws, cap, VERT, duration=ws[-1].end + 1.0, emphasis_words=extra_words)


LONG = ("Nobody's going to tell you this, but ginger and lemon do magic for your gut. "
        "If your socks leave marks like this, you need to hear this. Boil the ginger for ten minutes.")


# ---------------------------------------------------------------- settings


def test_caption_settings_defaults_and_validation():
    c = CaptionSettings()
    assert {k: getattr(c, k) for k in CONTROL_DEFAULTS} == CONTROL_DEFAULTS
    assert CaptionSettings.from_dict({}) == c
    d = CaptionSettings.from_dict({
        "emphasis_font": "  Cormorant Garamond  ", "emphasis_words": ["Socks", "socks", "  marks  ", "", 7, "x" * 60],
        "emphasis_auto": False, "reveal_ms": 250, "one_word": True})
    assert d.emphasis_font == "Cormorant Garamond"
    assert d.emphasis_words == ["Socks", "marks", "x" * 40]  # case-insensitive dedupe, trimmed, <= 40 chars
    assert d.emphasis_auto is False and d.reveal_ms == 250 and d.one_word is True
    assert CaptionSettings.from_dict({"emphasis_words": "meias, marcas;  bacterial   balance\nleave"}).emphasis_words == \
        ["meias", "marcas", "bacterial balance", "leave"]
    assert len(CaptionSettings.from_dict({"emphasis_words": [f"w{i}" for i in range(150)]}).emphasis_words) == 100
    for raw, want in ((0, 0), (-5, 0), (10, 30), (30, 30), (600, 600), (900, 600), ("abc", 0), (True, 0), (None, 0)):
        assert CaptionSettings.from_dict({"reveal_ms": raw}).reveal_ms == want, raw
    for bad in ("yes", 1, None):
        assert CaptionSettings.from_dict({"emphasis_auto": bad, "one_word": bad}).emphasis_auto is True
    assert CaptionSettings.from_dict({"emphasis_words": {"a": 1}}).emphasis_words == []
    assert CaptionSettings.from_dict({"emphasis_font": 5}).emphasis_font == ""


def test_folder_overrides_replace_the_word_list():
    base = Settings.from_dict({"captions": {"style": "editorial", "emphasis_words": ["socks", "marks"], "reveal_ms": 200}})
    item = FolderItem.from_dict({"path": "C:/x", "overrides": {"captions": {"emphasis_words": ["leave"]}}})
    eff = item.effective_settings(base)
    assert eff.captions.emphasis_words == ["leave"]  # replaced, not merged
    assert eff.captions.reveal_ms == 200 and eff.captions.style == "editorial"
    assert base.captions.emphasis_words == ["socks", "marks"]
    none = FolderItem.from_dict({"path": "C:/x", "overrides": {"captions": {"emphasis_words": []}}}).effective_settings(base)
    assert none.captions.emphasis_words == []
    assert FolderItem.from_dict({"path": "C:/x"}).effective_settings(base).captions.emphasis_words == ["socks", "marks"]


def test_list_styles_flags_the_controls():
    st = {s["id"]: s for s in list_styles()}
    assert st["editorial"]["controls"] == {"emphasis": True, "reveal": "fade", "one_word": True}
    assert st["bold_reveal"]["controls"]["reveal"] == "fade" and not st["bold_reveal"]["controls"]["emphasis"]
    for sid in ("tiktok", "karaoke", "box", "word", "classic", "serif_clean", "blue_box"):
        assert not st[sid]["controls"]["emphasis"] and st[sid]["controls"]["reveal"] == "none", sid
    assert st["editorial"]["defaults"]["emphasis_font"] == "Instrument Serif"
    assert st["editorial"]["defaults"]["reveal_ms"] == 100 and st["tiktok"]["defaults"]["reveal_ms"] == 0


# ---------------------------------------------------------------- defaults keep every style's output


@pytest.mark.parametrize("style", list(CAPTION_STYLES))
def test_explicit_default_controls_change_nothing(style):
    ws = speech(LONG)
    plain_doc = build_ass(ws, CaptionSettings(style=style), VERT, duration=ws[-1].end + 1)
    explicit = build_ass(ws, CaptionSettings.from_dict({"style": style, **CONTROL_DEFAULTS}), VERT, duration=ws[-1].end + 1)
    assert explicit.text == plain_doc.text and explicit.font_files == plain_doc.font_files


@pytest.mark.parametrize("style", [s for s in CAPTION_STYLES if s != "editorial"])
def test_emphasis_controls_do_not_touch_styles_without_emphasis(style):
    ws = speech(LONG)
    ref = build_ass(ws, CaptionSettings(style=style), VERT, duration=ws[-1].end + 1)
    cap = CaptionSettings.from_dict({"style": style, "emphasis_font": "Cormorant Garamond", "emphasis_words": ["socks"],
                                     "emphasis_auto": False})
    assert build_ass(ws, cap, VERT, duration=ws[-1].end + 1).text == ref.text
    if CAPTION_STYLES[style].reveal != "fade":  # reveal speed only exists for the fade styles
        cap = CaptionSettings.from_dict({"style": style, "reveal_ms": 400})
        assert build_ass(ws, cap, VERT, duration=ws[-1].end + 1).text == ref.text


# ---------------------------------------------------------------- emphasis


def test_manual_words_are_emphasized_case_and_punctuation_insensitive():
    auto = emphasized(doc_for())
    assert auto == ["socks", "marks"]  # the automatic choice on the reference sentence
    got = emphasized(doc_for(emphasis_words=["LEAVE!"]))
    assert "leave" in got
    ws = speech("Ginger, lemon and inflammation. Inflamação no intestino.")
    got = emphasized(doc_for(words=ws, emphasis_words=["ginger", "inflamacao"], emphasis_auto=False))
    assert got == ["Ginger,", "Inflamação"]
    # a phrase emphasizes its words only where they appear in a row
    ws = speech("The bacterial balance is a bacterial thing and balance matters.")
    got = emphasized(doc_for(words=ws, emphasis_words=["bacterial balance"], emphasis_auto=False))
    assert got == ["bacterial", "balance"]
    # the build_ass argument still works and adds to the settings list
    got = emphasized(doc_for(extra_words=["like"], emphasis_words=["your"], emphasis_auto=False))
    assert got == ["your", "like"]


def test_manual_words_are_never_dropped_and_own_their_line():
    ws = speech("Ginger and lemon do magic for your gut.")
    doc = doc_for(words=ws, emphasis_words=["ginger", "lemon", "magic"])
    got = emphasized(doc)
    assert {"Ginger", "lemon", "magic"} <= set(got)
    for e in text_events(doc):
        ital = italic_words(e["text"])
        manual = [w for w in ital if w.strip(".,").lower() in ("ginger", "lemon", "magic")]
        if manual:
            assert ital == manual  # no automatic pick next to a user word on the same line


def test_auto_off_only_manual_words():
    assert emphasized(doc_for(emphasis_auto=False)) == []
    assert BS + "i1" not in doc_for(emphasis_auto=False).text
    assert emphasized(doc_for(emphasis_auto=False, emphasis_words=["leave"])) == ["leave"]
    with_auto = emphasized(doc_for(emphasis_auto=True, emphasis_words=["leave"]))
    assert "leave" in with_auto and len(with_auto) >= 2  # manual + automatic


def test_emphasis_font_change():
    idx = get_font_index()
    if idx.resolve_italic("Cormorant Garamond") is None:
        pytest.skip("Cormorant Garamond não instalada")
    doc = doc_for(emphasis_font="Cormorant Garamond")
    assert any(Path(p).name == "CormorantGaramond-Italic.ttf" for p in doc.font_files)
    assert not any(Path(p).name == "InstrumentSerif-Italic.ttf" for p in doc.font_files)
    assert BS + "fnCormorant Garamond" + BS + "b0" + BS + "i1" in doc.text
    assert emphasized(doc) == ["socks", "marks"]
    both = doc_for(font="Inter", emphasis_font="Cormorant Garamond")
    assert [Path(p).name for p in both.font_files] == ["Inter-ExtraBold.ttf", "CormorantGaramond-Italic.ttf"]
    # a family without an italic file is slanted by libass; an unknown family keeps the style's serif
    upright = doc_for(emphasis_font="Montserrat")
    assert BS + "fnMontserrat" in upright.text and BS + "i1" in upright.text
    unknown = doc_for(emphasis_font="No Such Font 123")
    assert any(Path(p).name == "InstrumentSerif-Italic.ttf" for p in unknown.font_files)


# ---------------------------------------------------------------- reveal speed / one word


@pytest.mark.parametrize("style", ["editorial", "bold_reveal"])
def test_reveal_ms_changes_the_fade_durations(style):
    assert fade_lengths(doc_for(style, words=speech(LONG))) == {CAPTION_STYLES[style].fade_ms}
    for ms in (30, 250, 600):
        doc = doc_for(style, words=speech(LONG), reveal_ms=ms)
        assert fade_lengths(doc) == {ms}
        # the fade still starts at the word's own onset
        ref = doc_for(style, words=speech(LONG))
        starts = lambda d: re.findall(r"\\t\((\d+),\d+,\\1a&H00&", d.text)  # noqa: E731
        assert starts(doc) == starts(ref)


@pytest.mark.parametrize("style", LINES_STYLES + ["tiktok", "classic"])
def test_one_word_shows_one_word_per_event_at_its_onset(style):
    ws = speech(LONG)
    doc = build_ass(ws, CaptionSettings.from_dict({"style": style, "one_word": True}), VERT, duration=ws[-1].end + 1)
    evs = sorted(text_events(doc), key=lambda e: e["start"])
    assert len(evs) == len(ws)
    for e, w in zip(evs, ws):
        assert len(plain(e["text"]).split()) == 1
        assert e["start"] == pytest.approx(round(w.start * 100) / 100, abs=0.0051)  # exactly at the onset
        assert e["end"] > e["start"]
    for a, b in zip(evs, evs[1:]):
        assert a["end"] <= b["start"] + 1e-9  # never two words on screen
    shown = [plain(e["text"]).strip() for e in evs]
    want = [captions.apply_case(captions._strip_punct(w.text) if CAPTION_STYLES[style].strip_punct else w.text,
                                CAPTION_STYLES[style].natural_case or "upper"
                                if CAPTION_STYLES[style].natural_case != "none" else "none") for w in ws]
    assert [s.lower() for s in shown] == [w.lower() for w in want]
    if style == "editorial":  # the chunk's emphasis is kept
        assert {"socks", "marks"} <= set(emphasized(doc))
    if CAPTION_STYLES[style].reveal == "fade":
        assert fade_lengths(doc) == {CAPTION_STYLES[style].fade_ms}
        assert fade_lengths(build_ass(ws, CaptionSettings.from_dict({"style": style, "one_word": True, "reveal_ms": 300}),
                                      VERT, duration=ws[-1].end + 1)) == {300}


def test_one_word_never_early_in_sync_bench():
    import sys

    sys.path.insert(0, str(ROOT / "tools"))
    import sync_bench

    ws = speech(LONG)
    doc = build_ass(ws, CaptionSettings.from_dict({"style": "editorial", "one_word": True}), VERT, duration=ws[-1].end + 1)
    sh = sync_bench.shown_words([(e["start"], e["end"], e["text"]) for e in text_events(doc)], "editorial")
    assert [w for _t, w in sh] == [w.text for w in ws]
    for (st, _w), w in zip(sh, ws):
        assert st is not None and abs(st - w.start) <= 0.0051


# ---------------------------------------------------------------- MCP / UI


def test_mcp_patch_accepts_the_new_fields():
    from pydantic import ValidationError

    from takecut.mcp_server import CaptionsPatch, SettingsPatch, patch_dict

    p = SettingsPatch.model_validate({"captions": {"emphasis_font": "Cormorant Garamond", "emphasis_words": ["socks"],
                                                   "emphasis_auto": False, "reveal_ms": 250, "one_word": True}})
    assert patch_dict(p)["captions"] == {"emphasis_font": "Cormorant Garamond", "emphasis_words": ["socks"],
                                         "emphasis_auto": False, "reveal_ms": 250, "one_word": True}
    for bad in ({"reveal_ms": 700}, {"reveal_ms": -1}, {"emphasis_words": ["x" * 41]},
                {"emphasis_words": [f"w{i}" for i in range(101)]}, {"emphasis_words": "socks"}, {"one_word": "maybe"}):
        with pytest.raises(ValidationError):
            CaptionsPatch.model_validate(bad)
    for name in CONTROL_DEFAULTS:
        assert CaptionsPatch.model_fields[name].description, name


def test_ui_wiring_and_locales():
    js = (ROOT / "frontend" / "js" / "settings-panel.js").read_text(encoding="utf-8")
    for path in ("captions.emphasis_font", "captions.emphasis_words", "captions.emphasis_auto", "captions.reveal_ms",
                 "captions.one_word"):
        assert f"'{path}'" in js, path
    assert "styleControl(d, 'emphasis')" in js and "styleControl(d, 'reveal') === 'fade'" in js
    app = (ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    assert "emphasis_words" in app and "saveEmph" in app
    pt = (ROOT / "frontend" / "js" / "locales" / "pt-BR.js").read_text(encoding="utf-8")
    for key, text in (("captions.emphasis_font", "Fonte de destaque"), ("captions.emphasis_words", "Palavras em destaque"),
                      ("captions.emphasis_auto", "Escolha automática de destaque"),
                      ("captions.reveal_ms", "Velocidade da animação"), ("captions.one_word", "Uma palavra por vez")):
        assert f"'{key}': '{text}'" in pt, key


# ---------------------------------------------------------------- real libass renders


def _render(work: Path, doc, times, src: Path | None):
    W, H = VERT
    work.mkdir(parents=True, exist_ok=True)
    fd = work / "fonts"
    shutil.rmtree(fd, ignore_errors=True)
    fd.mkdir()
    for f in doc.font_files:
        shutil.copy(f, fd)
    (work / "c.ass").write_text(doc.text, encoding="utf-8")
    bg = work / "bg.png"
    if src is None:
        Image.new("RGB", (W, H), (110, 110, 110)).save(bg)
    else:
        run_ffmpeg(["-ss", "1.0", "-i", str(src), "-frames:v", "1", "-vf",
                    f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}", str(bg)], cwd=work)
    frames = sorted({int(round(t * FPS)) for t in times})
    sel = "+".join(f"eq(n\\,{n})" for n in frames)
    for old in work.glob("f_*.png"):
        old.unlink()
    run_ffmpeg(["-loop", "1", "-framerate", str(FPS), "-t", f"{frames[-1] / FPS + 0.2:.2f}", "-i", bg.name,
                "-vf", f"format=rgb24,ass=c.ass:fontsdir=fonts,select={sel}", "-fps_mode", "passthrough",
                "-frames:v", str(len(frames)), "f_%03d.png"], cwd=work)
    by_n = {n: np.asarray(Image.open(work / f"f_{i + 1:03d}.png").convert("RGB")) for i, n in enumerate(frames)}
    return [by_n[int(round(t * FPS))] for t in times]


def _fontselect(work: Path, doc) -> str:
    work.mkdir(parents=True, exist_ok=True)
    fd = work / "fonts"
    shutil.rmtree(fd, ignore_errors=True)
    fd.mkdir()
    for f in doc.font_files:
        shutil.copy(f, fd)
    (work / "c.ass").write_text(doc.text, encoding="utf-8")
    cp = subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "verbose", "-f", "lavfi", "-i",
                         "color=c=gray:s=1080x1920:r=25:d=3", "-vf", "ass=c.ass:fontsdir=fonts", "-frames:v", "70",
                         "-f", "null", "-"], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return cp.stderr


def test_libass_selects_inter_and_cormorant(tmp_path):
    idx = get_font_index()
    if idx.resolve("Inter", bold=False) is None or idx.resolve_italic("Cormorant Garamond") is None:
        pytest.skip("fontes Inter / Cormorant Garamond ausentes")
    log = _fontselect(tmp_path, doc_for(font="Inter", emphasis_font="Cormorant Garamond"))
    assert re.search(r"\(Inter ExtraBold, \d+, 0\) -> Inter-ExtraBold", log), log[-2000:]
    assert re.search(r"\(Cormorant Garamond, \d+, 100\) -> CormorantGaramond-Italic", log), log[-2000:]


def _ink(a, bg):
    return np.abs(a.astype(int) - bg.astype(int)).max(axis=2) > 40


@pytest.mark.parametrize("name,kw", [
    ("default", {}),
    ("inter_cormorant", {"font": "Inter", "emphasis_font": "Cormorant Garamond"}),
    ("manual_words", {"emphasis_words": ["leave", "like"], "emphasis_auto": False}),
])
def test_render_reference_sentence(tmp_path, name, kw):
    if "font" in kw and get_font_index().resolve_italic("Cormorant Garamond") is None:
        pytest.skip("fontes bundled ausentes")
    ws = speech(REF_TEXT)
    doc = doc_for(words=ws, **kw)
    t_full = ws[-1].start + 0.3  # every word faded in
    gray, full = _render(tmp_path / "gray", doc, [0.05, t_full], None)
    bg = gray[0, 0]
    assert not _ink(gray, bg).any()
    ys, xs = np.nonzero(_ink(full, bg))
    assert len(xs) > 5000
    assert xs.min() > 2 and xs.max() < 1077 and abs((xs.min() + xs.max()) / 2 - 540) < 0.04 * 1080
    assert abs((ys.min() + ys.max()) / 2 - 0.62 * 1920) < 0.06 * 1920
    if FIXTURE_V.exists():
        (frame,) = _render(tmp_path / "video", doc, [t_full], FIXTURE_V)
        EXAMPLES.mkdir(exist_ok=True)
        Image.fromarray(frame).save(EXAMPLES / f"editorial_controls_{name}.png")
        crop = frame[ys.min() - 60:ys.max() + 60, max(0, xs.min() - 60):min(1080, xs.max() + 60)]
        Image.fromarray(np.ascontiguousarray(crop)).save(EXAMPLES / f"editorial_controls_{name}_crop.png")


def test_render_one_word_sequence(tmp_path):
    ws = speech(REF_TEXT)
    doc = doc_for(words=ws, one_word=True, reveal_ms=200)
    times = [w.start + 0.12 for w in ws]
    frames = _render(tmp_path / "r", doc, [0.05] + times, None)
    bg = frames[0][0, 0]
    boxes = []
    for f in frames[1:]:
        ys, xs = np.nonzero(_ink(f, bg))
        assert len(xs) > 300
        boxes.append((xs.min(), xs.max()))
    # one centred word at a time: every frame's ink is a single word around the centre (never the whole sentence)
    full = doc_for(words=ws)
    (whole,) = _render(tmp_path / "full", full, [ws[-1].start + 0.3], None)
    ys, xs = np.nonzero(_ink(whole, bg))
    for x0, x1 in boxes:
        assert abs((x0 + x1) / 2 - 540) < 40 and (x1 - x0) < 0.8 * (xs.max() - xs.min())
    tiles = [f[1000:1450] for f in frames[1:]]
    EXAMPLES.mkdir(exist_ok=True)
    Image.fromarray(np.concatenate(tiles, axis=0)).save(EXAMPLES / "editorial_controls_one_word.png")


def test_preview_instant_shows_the_whole_first_chunk():
    from takecut.api import _first_chunk_complete_at

    ws = captions.sample_words(REF_TEXT)
    doc = build_ass(ws, CaptionSettings(style="editorial"), VERT, duration=ws[-1].end + 1)
    evs = text_events(doc)
    first_end = min(e["end"] for e in evs)
    at = _first_chunk_complete_at(doc.text, ws)
    shown = [plain(e["text"]).strip() for e in evs if e["start"] <= at < e["end"]]
    assert " ".join(shown) == REF_TEXT and at < first_end  # both lines of the chunk, all words faded in
    assert all(w.start + CAPTION_STYLES["editorial"].fade_ms / 1000 <= at for w in ws)
