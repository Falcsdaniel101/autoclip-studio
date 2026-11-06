"""App icon: the .ico/.png assets match the header logo, and app.py gives the window its own taskbar identity and
icon. No window is opened here."""
import ast
import importlib.util
import os
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
ICO = ROOT / "assets" / "autoclip.ico"
PNG = ROOT / "assets" / "autoclip.png"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def make_icon():
    return _load("make_icon_under_test", ROOT / "tools" / "make_icon.py")


def test_ico_has_all_sizes_and_png_exists():
    im = Image.open(ICO)
    assert sorted(im.info["sizes"]) == [(n, n) for n in (16, 24, 32, 48, 64, 128, 256)]
    png = Image.open(PNG)
    assert png.size == (256, 256) and png.mode == "RGBA"


def test_icon_matches_header_logo_geometry(make_icon):
    img = np.asarray(Image.open(PNG).convert("RGBA")).astype(int)
    k = 256 / 22
    assert img[0, 0, 3] == 0  # rounded corner is transparent
    bar = img[int(11 * k), int(7.5 * k)]
    assert tuple(bar[:3]) == (255, 255, 255)  # white bar
    tri = img[int(11 * k), int(12.5 * k)]
    assert tuple(tri[:3]) == (255, 255, 255)  # white play triangle
    tl, br = img[int(3 * k), int(3 * k)], img[int(19 * k), int(19 * k)]
    assert tl[2] >= 240 and br[2] >= 200 and tl[1] > br[1] and max(tl[0], br[0]) < 90  # blue #3388FF -> #3047D5, no violet
    # the committed files are exactly what the generator renders
    ico = Image.open(ICO)
    ico.size = (32, 32)
    assert np.array_equal(np.asarray(ico.convert("RGBA")), np.asarray(make_icon.render(32)))


def test_frontend_favicons_present():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'href="favicon.svg"' in html and 'href="favicon.png"' in html
    for name in ("favicon.svg", "favicon.png", "favicon.ico"):
        assert (ROOT / "frontend" / name).is_file()


def test_app_sets_app_user_model_id_before_creating_the_window():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_desktop")
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]

    def line_of(name):
        return min(c.lineno for c in calls
                   if (isinstance(c.func, ast.Name) and c.func.id == name)
                   or (isinstance(c.func, ast.Attribute) and c.func.attr == name))

    assert line_of("set_app_user_model_id") < line_of("create_window") < line_of("start")
    assert 'APP_USER_MODEL_ID = "AutoClipStudio.App"' in src
    assert "SetCurrentProcessExplicitAppUserModelID" in src


def test_start_kwargs_pass_the_icon_when_supported(tmp_path):
    sys.path.insert(0, str(ROOT))
    import app

    class WithIcon:
        @staticmethod
        def start(func=None, debug=False, private_mode=True, storage_path=None, icon=None):
            pass

    class WithoutIcon:
        @staticmethod
        def start(func=None, debug=False, private_mode=True, storage_path=None):
            pass

    kw = app._start_kwargs(WithIcon, False, tmp_path)
    assert Path(kw["icon"]) == ICO and kw["private_mode"] is False and kw["storage_path"] == str(tmp_path)
    assert "icon" not in app._start_kwargs(WithoutIcon, True, tmp_path)


def test_installed_pywebview_applies_the_icon_on_windows():
    """pywebview's WinForms backend sets Form.Icon from webview.start(icon=...) (read from its source)."""
    try:
        import webview
    except Exception:
        pytest.skip("pywebview ausente")
    src = Path(webview.__file__).with_name("platforms") / "winforms.py"
    if not src.is_file():
        pytest.skip("pywebview sem backend WinForms")
    text = src.read_text(encoding="utf-8")
    assert "_state['icon']" in text and "self.Icon = Icon(_state['icon'])" in text


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_set_app_user_model_id_in_a_subprocess():
    import subprocess

    code = ("import sys, ctypes; sys.path.insert(0, sys.argv[1]); import app; ok = app.set_app_user_model_id(); "
            "p = ctypes.c_wchar_p(); ctypes.windll.shell32.GetCurrentProcessExplicitAppUserModelID(ctypes.byref(p)); "
            "print(ok, p.value)")
    out = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["True", "AutoClipStudio.App"], out.stderr
