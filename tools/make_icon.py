"""Renders the AutoClip Studio app icon from the header logo geometry (frontend/css/app.css, .logo-mark).

The header logo is a 22 px rounded square (radius 6) with the SAME gradient as the app's main buttons
(110deg, #3388FF -> #2563EB at 55 % -> #3047D5), a 1 px inset white
ring at 18 % opacity (1 px at 22-44 px, scaled above that), a white bar (x 6..9, y 5..17, radius 1) and a white
"play" triangle (11,5)-(16,11)-(11,17).
This script draws exactly that, supersampled, at every icon size:

    .venv\\Scripts\\python.exe tools\\make_icon.py

Outputs: assets/autoclip.ico (16/24/32/48/64/128/256), assets/autoclip.png (256), frontend/favicon.png (64),
frontend/favicon.ico (16/32/48) and frontend/favicon.svg (same geometry, vector).
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)

UNIT = 22.0  # the CSS logo box
RADIUS = 6.0
# o degrade azul do Content Factory (--gradient-logo em app.css): posicao 0..1 e cor
STOPS = ((0.0, (0x33, 0x88, 0xFF)), (0.55, (0x25, 0x63, 0xEB)), (1.0, (0x30, 0x47, 0xD5)))
ANGLE = 110.0  # the --gradient-primary of the buttons
RING_ALPHA = 0.18
BAR = (6.0, 5.0, 9.0, 17.0)
BAR_RADIUS = 1.0
PLAY = ((11.0, 5.0), (16.0, 11.0), (11.0, 17.0))

SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 22 22">'
    '<defs><linearGradient id="g" x1="-0.1025" y1="0.2808" x2="1.1025" y2="0.7192">'
    '<stop offset="0" stop-color="#3388FF"/><stop offset="0.55" stop-color="#2563EB"/>'
    '<stop offset="1" stop-color="#3047D5"/></linearGradient></defs>'
    '<rect width="22" height="22" rx="6" fill="url(#g)"/>'
    '<rect x="0.5" y="0.5" width="21" height="21" rx="5.5" fill="none" stroke="#fff" stroke-opacity="0.18"/>'
    '<rect x="6" y="5" width="3" height="12" rx="1" fill="#fff"/>'
    '<path d="M11 5L16 11L11 17Z" fill="#fff"/></svg>\n'
)


def render(size: int, supersample: int = 8) -> Image.Image:
    """The logo as an RGBA image of size x size."""
    s = size * supersample
    k = s / UNIT
    # CSS linear-gradient(110deg, ...) on a square, as on the buttons: position along the 110deg line
    yy, xx = np.mgrid[0:s, 0:s].astype(np.float32)
    a = np.deg2rad(ANGLE)
    u, v = xx / (s - 1) - 0.5, yy / (s - 1) - 0.5
    t = (0.5 + (u * np.sin(a) - v * np.cos(a)) / (abs(np.sin(a)) + abs(np.cos(a))))[..., None]
    rgb = np.zeros((s, s, 3), np.float32)
    for (a, ca), (b, cb) in zip(STOPS, STOPS[1:]):
        k01 = np.clip((t - a) / (b - a), 0.0, 1.0)
        inside = (t >= a) & (t <= b)
        seg = np.array(ca, np.float32) * (1 - k01) + np.array(cb, np.float32) * k01
        rgb = np.where(inside, seg, rgb)
    rgb = rgb.round().astype(np.uint8)
    grad = Image.fromarray(rgb, "RGB").convert("RGBA")

    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s - 1, s - 1), radius=RADIUS * k, fill=255)
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)

    over = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    # CSS: a 1 px inset box-shadow that does not scale with the logo (22 px and 44 px both use 1 px)
    ring_w = max(1, round(supersample * max(1.0, size / 44.0)))
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=RADIUS * k, outline=(255, 255, 255, round(255 * RING_ALPHA)),
                        width=ring_w)
    img = Image.alpha_composite(img, over)

    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = (v * k for v in BAR)
    d.rounded_rectangle((x0, y0, x1 - 1, y1 - 1), radius=BAR_RADIUS * k, fill=(255, 255, 255, 255))
    d.polygon([(x * k, y * k) for x, y in PLAY], fill=(255, 255, 255, 255))
    return img.resize((size, size), Image.LANCZOS)


def write_all(assets: Path = ASSETS, frontend: Path = ROOT / "frontend") -> list[Path]:
    assets.mkdir(parents=True, exist_ok=True)
    big = render(256)
    png = assets / "autoclip.png"
    big.save(png, optimize=True)
    ico = assets / "autoclip.ico"
    # each size rendered on its own (sharper than letting Pillow downscale the 256 px image)
    frames = [render(n) for n in ICO_SIZES]
    frames[-1].save(ico, format="ICO", sizes=[(n, n) for n in ICO_SIZES], append_images=frames[:-1])
    out = [png, ico]
    if frontend.is_dir():
        fav = frontend / "favicon.png"
        render(64).save(fav, optimize=True)
        svg = frontend / "favicon.svg"
        svg.write_text(SVG, encoding="utf-8")
        favico = frontend / "favicon.ico"  # browsers that ask for /favicon.ico
        small = [render(n) for n in (16, 32, 48)]
        small[-1].save(favico, format="ICO", sizes=[(n, n) for n in (16, 32, 48)], append_images=small[:-1])
        out += [fav, svg, favico]
    return out


if __name__ == "__main__":
    for p in write_all():
        print(p)
    sys.exit(0)
