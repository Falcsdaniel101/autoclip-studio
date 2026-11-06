import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from takecut import fonts as F
from takecut.errors import ConfigError
from takecut.ffmpeg_utils import ffmpeg
from takecut.paths import app_root, cache_dir

WIN_FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
needs_windows_fonts = pytest.mark.skipif(not (WIN_FONTS / "arial.ttf").exists(), reason="fontes do Windows ausentes")

EXPECTED = {
    "Arial Black": ("ariblk.ttf", "Arial", "Black", "Arial Black", False, 900),
    "Impact": ("impact.ttf", "Impact", "Regular", "Impact", False, 400),
    "Segoe UI Black": ("seguibl.ttf", "Segoe UI", "Black", "Segoe UI Black", False, 900),
    "Arial Bold": ("arialbd.ttf", "Arial", "Bold", "Arial", True, 700),
    "Verdana Bold": ("verdanab.ttf", "Verdana", "Bold", "Verdana", True, 700),
}


@pytest.fixture(scope="module")
def index():
    if not WIN_FONTS.exists():
        pytest.skip("sem pasta de fontes do Windows")
    return F.FontIndex(use_cache=False)


def test_heuristic_ass_name():
    assert F.heuristic_ass_name("Arial", "Black") == "Arial Black"
    assert F.heuristic_ass_name("Arial", "Bold") == "Arial"
    assert F.heuristic_ass_name("Arial", "Regular") == "Arial"
    assert F.heuristic_ass_name("Segoe UI", "Bold Italic") == "Segoe UI"
    assert F.heuristic_ass_name("Segoe UI", "Semibold") == "Segoe UI Semibold"


def test_default_dirs_include_app_fonts():
    dirs = F.default_font_dirs()
    assert app_root() / "fonts" in dirs
    if os.name == "nt":
        assert any(d.name.lower() == "fonts" and d.parent.name.lower() == "windows" for d in dirs)


@needs_windows_fonts
@pytest.mark.parametrize("name", list(EXPECTED))
def test_resolve_named_fonts(index, name):
    fname, family, style, ass_name, ass_bold, weight = EXPECTED[name]
    face = index.resolve(name)
    assert face is not None
    assert Path(face.path).name.lower() == fname
    assert (face.family, face.style, face.ass_name, face.ass_bold, face.weight) == (family, style, ass_name, ass_bold,
                                                                                    weight)
    assert index.resolve(name.lower(), bold=False).path == face.path
    assert index.resolve_first(["Fonte Inexistente", name]).path == face.path


@needs_windows_fonts
def test_resolve_bold_rule(index):
    heavy = index.resolve("Arial", bold=True)
    arial_weights = [f.weight for f in index.faces if f.family == "Arial" and not f.italic]
    assert heavy.weight == max(arial_weights) and heavy.weight >= 700 and not heavy.italic
    regular = index.resolve("arial", bold=False)
    assert Path(regular.path).name.lower() == "arial.ttf" and regular.style == "Regular"
    assert index.resolve("Segoe UI", bold=True).style in ("Black", "Bold")
    assert index.resolve("Segoe UI", bold=False).style == "Regular"
    assert index.resolve("Impact", bold=True).style == "Regular"
    assert index.resolve("Fonte Que Nao Existe") is None
    assert index.resolve("") is None


@needs_windows_fonts
def test_resolve_first_fallbacks(index, tmp_path):
    assert index.resolve_first(["Nada", "Impact"]).family == "Impact"
    assert index.resolve_first(["Nada"], bold=False).path == index.resolve("Arial", bold=False).path
    assert index.resolve_first([]).family == "Arial"

    only_verdana = tmp_path / "v"
    only_verdana.mkdir()
    shutil.copy(WIN_FONTS / "verdana.ttf", only_verdana)
    shutil.copy(WIN_FONTS / "verdanab.ttf", only_verdana)
    ix = F.FontIndex([only_verdana], use_cache=False)
    assert ix.resolve_first(["Nada"]).style == "Bold"
    assert ix.resolve_first(["Nada"], bold=False).style == "Regular"

    only_impact = tmp_path / "i"
    only_impact.mkdir()
    shutil.copy(WIN_FONTS / "impact.ttf", only_impact)
    assert F.FontIndex([only_impact], use_cache=False).resolve_first(["Nada"]).family == "Impact"

    empty = tmp_path / "e"
    empty.mkdir()
    with pytest.raises(ConfigError):
        F.FontIndex([empty], use_cache=False).resolve_first(["Arial"])


@needs_windows_fonts
def test_families_and_emoji(index):
    fams = index.families()
    assert fams == sorted(set(fams), key=str.casefold)
    for f in ("Arial", "Impact", "Segoe UI", "Verdana"):
        assert f in fams
    for f in ("Wingdings", "Webdings", "Segoe MDL2 Assets"):
        assert f not in fams
    emoji = index.emoji_font()
    assert emoji and Path(emoji).name.lower() == "seguiemj.ttf"


def test_skips_unreadable_and_bitmap_fonts(tmp_path):
    (tmp_path / "broken.ttf").write_bytes(b"garbage" * 50)
    (tmp_path / "old.fon").write_bytes(b"MZ" + b"\x00" * 100)
    if (WIN_FONTS / "impact.ttf").exists():
        shutil.copy(WIN_FONTS / "impact.ttf", tmp_path / "IMPACT.TTF")
    ix = F.FontIndex([tmp_path], use_cache=False)
    assert all(Path(f.path).suffix.lower() != ".fon" for f in ix.faces)
    assert all("broken" not in f.path for f in ix.faces)
    if (WIN_FONTS / "impact.ttf").exists():
        assert [f.family for f in ix.faces] == ["Impact"]


@needs_windows_fonts
def test_ttc_index_zero(tmp_path):
    ttcs = sorted(WIN_FONTS.glob("*.ttc"))
    if not ttcs:
        pytest.skip("sem .ttc")
    info = F.read_sfnt_info(ttcs[0])
    face = F.scan_font_file(str(ttcs[0]))
    assert face is not None and info.names.get(1)
    assert face.ass_name == info.names[1] or face.ass_name == info.names.get(4)


@needs_windows_fonts
def test_cache_written_and_invalidated(tmp_path, monkeypatch):
    d = tmp_path / "fonts"
    d.mkdir()
    shutil.copy(WIN_FONTS / "impact.ttf", d)
    ix = F.FontIndex([d])
    assert len(ix.faces) == 1
    cache = cache_dir() / "fonts.json"
    assert cache.exists()

    def boom(path):
        raise AssertionError("não deveria reescanear")

    monkeypatch.setattr(F, "scan_font_file", boom)
    again = F.FontIndex([d])
    assert [f.to_dict() for f in again.faces] == [f.to_dict() for f in ix.faces]
    monkeypatch.undo()

    shutil.copy(WIN_FONTS / "verdana.ttf", d)
    grown = F.FontIndex([d])
    assert sorted(f.family for f in grown.faces) == ["Impact", "Verdana"]


@needs_windows_fonts
def test_get_font_index_singleton_threadsafe():
    F.reset_font_index()
    got = []
    threads = [threading.Thread(target=lambda: got.append(F.get_font_index())) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 6 and all(g is got[0] for g in got)
    assert F.get_font_index() is got[0]
    assert (cache_dir() / "fonts.json").exists()
    assert got[0].resolve("Arial Black") is not None


def test_ambiguous_legacy_family_uses_full_name(tmp_path):
    ix = F.FontIndex([tmp_path], use_cache=False)
    ix.faces = [
        F.FontFace("Foo", "Regular", "a.ttf", "Foo", False, 400, False, "Foo", "Foo-Regular"),
        F.FontFace("Foo", "Medium", "b.ttf", "Foo", False, 500, False, "Foo Medium", "Foo-Medium"),
        F.FontFace("Foo", "Bold", "c.ttf", "Foo", True, 700, False, "Foo Bold", "Foo-Bold"),
    ]
    ix._finalize()
    names = {f.style: f.ass_name for f in ix.faces}
    assert names == {"Regular": "Foo", "Medium": "Foo Medium", "Bold": "Foo"}
    assert ix.resolve("Foo Medium").path == "b.ttf"
    assert ix.resolve("foo", bold=True).path == "c.ttf"
    assert ix.resolve("foo", bold=False).path == "a.ttf"


ASS_TEMPLATE = """[Script Info]
ScriptType: v4.00+
PlayResX: 480
PlayResY: 270
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{name},64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,{bold},{italic},0,0,100,100,0,0,1,0,0,5,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:05.00,Default,,0,0,0,,{{\\an5\\pos(240,135)}}HELLO
"""

FONTSELECT = re.compile(r"fontselect: \((.+), (\d+), (\d+)\) -> (.+), (\d+), (.+)$", re.M)


def libass_select(face: F.FontFace, work: Path) -> tuple[tuple[str, int, int], str, Path]:
    work.mkdir(parents=True, exist_ok=True)
    (work / "fonts").mkdir(exist_ok=True)
    shutil.copy(face.path, work / "fonts" / Path(face.path).name)
    (work / "captions.ass").write_text(ASS_TEMPLATE.format(name=face.ass_name, bold=-1 if face.ass_bold else 0,
                                                            italic=-1 if face.italic else 0), encoding="utf-8")
    cp = subprocess.run([ffmpeg(), "-hide_banner", "-nostdin", "-y", "-loglevel", "verbose", "-f", "lavfi", "-i",
                         "color=gray:s=480x270:d=0.2", "-vf", "ass=captions.ass:fontsdir=fonts", "-frames:v", "1",
                         "frame.png"], cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=60)
    assert cp.returncode == 0, cp.stderr[-2000:]
    assert f"Loading font file 'fonts" in cp.stderr
    hits = FONTSELECT.findall(cp.stderr)
    assert hits, cp.stderr[-2000:]
    req_name, req_w, req_i, _src, _idx, ps = hits[-1]
    return (req_name, int(req_w), int(req_i)), ps.strip(), work / "frame.png"


def _ps(s: str) -> str:
    return s.replace(" ", "").lower()


@needs_windows_fonts
@pytest.mark.parametrize("name", list(EXPECTED))
def test_libass_selects_the_intended_file(index, name, tmp_path):
    face = index.resolve(name)
    request, ps, png = libass_select(face, tmp_path / "job")
    assert request == (face.ass_name, 700 if face.ass_bold else 400, 0)
    assert face.postscript and _ps(ps) == _ps(face.postscript), (name, ps, face.postscript)
    with Image.open(png) as im:
        arr = np.asarray(im.convert("RGB"))
    white = int((arr > 240).all(axis=2).sum())
    assert white > 300


@needs_windows_fonts
def test_libass_heavy_resolutions_select_exact_faces(index, tmp_path):
    for i, (fam, bold) in enumerate([("Arial", True), ("Arial", False), ("Segoe UI", True), ("Segoe UI", False),
                                     ("Verdana", True), ("Segoe UI Semibold", True)]):
        face = index.resolve(fam, bold)
        _req, ps, _png = libass_select(face, tmp_path / f"j{i}")
        assert _ps(ps) == _ps(face.postscript), (fam, bold, ps, face.postscript)
