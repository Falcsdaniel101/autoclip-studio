"""Platform UI safe zones (areas covered by app buttons/text) in normalized TOP-LEFT rects."""
from __future__ import annotations

import copy

from .models import Box


def _z(id_: str, x0: float, y0: float, x1: float, y1: float, label: str) -> dict:
    return {"id": id_, "x": round(x0, 4), "y": round(y0, 4), "w": round(x1 - x0, 4), "h": round(y1 - y0, 4), "label": label}


def _title_safe(margin: float = 0.05) -> list[dict]:
    lbl = "Margem de segurança"
    return [
        _z("title_safe_top", 0.0, 0.0, 1.0, margin, lbl),
        _z("title_safe_bottom", 0.0, 1.0 - margin, 1.0, 1.0, lbl),
        _z("title_safe_left", 0.0, margin, margin, 1.0 - margin, lbl),
        _z("title_safe_right", 1.0 - margin, margin, 1.0, 1.0 - margin, lbl),
    ]


SAFE_ZONES: dict[str, dict[str, list[dict]]] = {
    "vertical": {
        "tiktok": [
            _z("top_bar", 0.0, 0.0, 1.0, 0.075, "Barra superior (TikTok)"),
            _z("right_actions", 0.865, 0.40, 0.985, 0.86, "Botões laterais (TikTok)"),
            _z("bottom_caption", 0.02, 0.80, 0.72, 0.95, "Nome e descrição (TikTok)"),
        ],
        "instagram": [
            _z("top_bar", 0.0, 0.0, 1.0, 0.07, "Barra superior (Instagram)"),
            _z("right_actions", 0.86, 0.50, 0.98, 0.88, "Botões laterais (Instagram)"),
            _z("bottom_caption", 0.02, 0.83, 0.80, 0.97, "Nome e legenda (Instagram)"),
        ],
        "facebook": [
            _z("top_bar", 0.0, 0.0, 1.0, 0.07, "Barra superior (Facebook)"),
            _z("right_actions", 0.86, 0.45, 0.98, 0.86, "Botões laterais (Facebook)"),
            _z("bottom_caption", 0.02, 0.80, 0.78, 0.96, "Nome e descrição (Facebook)"),
        ],
        "off": [],
    },
    "horizontal": {
        "tiktok": _title_safe(),
        "instagram": _title_safe(),
        "facebook": _title_safe(),
        "off": [],
    },
}


def zones(orientation: str, platform: str) -> list[dict]:
    return copy.deepcopy(SAFE_ZONES.get(orientation, {}).get(platform, []))


def element_rect(box: Box, canvas: tuple[int, int], height_px: float) -> tuple[float, float, float, float]:
    W, H = canvas
    cx, cy = box.x * W, box.y * H
    half_w = box.w * W / 2.0
    half_h = max(0.0, float(height_px)) / 2.0
    return (cx - half_w, cy - half_h, cx + half_w, cy + half_h)


def conflicts(rect_px, orientation: str, platform: str, canvas: tuple[int, int]) -> list[str]:
    W, H = canvas
    x0, y0, x1, y1 = (float(v) for v in rect_px)
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    out: list[str] = []
    for z in zones(orientation, platform):
        zx0, zy0 = z["x"] * W, z["y"] * H
        zx1, zy1 = zx0 + z["w"] * W, zy0 + z["h"] * H
        if min(x1, zx1) - max(x0, zx0) > 0.5 and min(y1, zy1) - max(y0, zy0) > 0.5 and z["label"] not in out:
            out.append(z["label"])
    return out
