import json

import pytest

from takecut.models import Box
from takecut.safezones import SAFE_ZONES, conflicts, element_rect, zones

V = (1080, 1920)
H = (1920, 1080)


def _rect(z):
    return z["x"], z["y"], z["x"] + z["w"], z["y"] + z["h"]


def _by_id(orientation, platform):
    return {z["id"]: z for z in zones(orientation, platform)}


def test_structure_is_json_and_normalized():
    json.dumps(SAFE_ZONES)
    for orientation in ("vertical", "horizontal"):
        assert set(SAFE_ZONES[orientation]) == {"tiktok", "instagram", "facebook", "off"}
        assert SAFE_ZONES[orientation]["off"] == []
        for platform, zs in SAFE_ZONES[orientation].items():
            for z in zs:
                assert {"x", "y", "w", "h", "label"} <= set(z)
                x0, y0, x1, y1 = _rect(z)
                assert 0 <= x0 < x1 <= 1.0001 and 0 <= y0 < y1 <= 1.0001
                assert z["label"]


@pytest.mark.parametrize("platform,right,bottom,top_h", [
    ("tiktok", (0.865, 0.985, 0.40, 0.86), (0.02, 0.72, 0.80, 0.95), 0.075),
    ("instagram", (0.86, 0.98, 0.50, 0.88), (0.02, 0.80, 0.83, 0.97), 0.07),
    ("facebook", (0.86, 0.98, 0.45, 0.86), (0.02, 0.78, 0.80, 0.96), 0.07),
])
def test_vertical_geometry(platform, right, bottom, top_h):
    z = _by_id("vertical", platform)
    for zid, (x0, x1, y0, y1) in (("right_actions", right), ("bottom_caption", bottom)):
        rx0, ry0, rx1, ry1 = _rect(z[zid])
        assert rx0 == pytest.approx(x0, abs=1e-3) and rx1 == pytest.approx(x1, abs=1e-3)
        assert ry0 == pytest.approx(y0, abs=1e-3) and ry1 == pytest.approx(y1, abs=1e-3)
    tx0, ty0, tx1, ty1 = _rect(z["top_bar"])
    assert (tx0, ty0, tx1) == (0, 0, 1) and ty1 == pytest.approx(top_h, abs=1e-3)


def test_horizontal_title_safe_and_off():
    zs = zones("horizontal", "tiktok")
    assert len(zs) == 4
    assert all(min(z["w"], z["h"]) == pytest.approx(0.05, abs=1e-3) for z in zs)
    assert zones("horizontal", "off") == [] and zones("vertical", "off") == []
    assert zones("diagonal", "tiktok") == [] and zones("vertical", "myspace") == []


def test_zones_returns_copies():
    zs = zones("vertical", "tiktok")
    zs[0]["x"] = 0.5
    zs.clear()
    assert zones("vertical", "tiktok")[0]["x"] == 0.0


def test_element_rect():
    assert element_rect(Box(0.5, 0.5, 0.5, 1.0), V, 200) == pytest.approx((270, 860, 810, 1060))
    x0, y0, x1, y1 = element_rect(Box(0.25, 0.1, 0.2, 2.0), H, 100)
    assert (x0, x1) == pytest.approx((288, 672)) and (y0, y1) == pytest.approx((58, 158))


def test_conflicts_vertical():
    centre = element_rect(Box(0.5, 0.5, 0.6, 1.0), V, 150)
    assert conflicts(centre, "vertical", "tiktok", V) == []
    low = element_rect(Box(0.4, 0.88, 0.6, 1.0), V, 150)
    assert conflicts(low, "vertical", "tiktok", V) == ["Nome e descrição (TikTok)"]
    right = element_rect(Box(0.9, 0.6, 0.15, 1.0), V, 200)
    assert conflicts(right, "vertical", "instagram", V) == ["Botões laterais (Instagram)"]
    top = element_rect(Box(0.5, 0.03, 0.8, 1.0), V, 80)
    assert conflicts(top, "vertical", "facebook", V) == ["Barra superior (Facebook)"]
    big = (0, 0, 1080, 1920)
    assert len(conflicts(big, "vertical", "tiktok", V)) == 3
    assert conflicts(big, "vertical", "off", V) == []
    # instagram's right column starts lower than tiktok's
    mid_right = element_rect(Box(0.92, 0.45, 0.1, 1.0), V, 60)
    assert conflicts(mid_right, "vertical", "tiktok", V) and not conflicts(mid_right, "vertical", "instagram", V)


def test_conflicts_touching_edges_do_not_count_and_reversed_rect():
    z = _by_id("vertical", "tiktok")["bottom_caption"]
    y_top = z["y"] * 1920
    touching = (100, y_top - 100, 300, y_top)
    assert conflicts(touching, "vertical", "tiktok", V) == []
    reversed_rect = (300, y_top + 50, 100, y_top - 50)
    assert conflicts(reversed_rect, "vertical", "tiktok", V) == ["Nome e descrição (TikTok)"]


def test_conflicts_horizontal_border():
    near_edge = element_rect(Box(0.5, 0.97, 0.5, 1.0), H, 60)
    assert conflicts(near_edge, "horizontal", "tiktok", H) == ["Margem de segurança"]
    inside = element_rect(Box(0.5, 0.5, 0.5, 1.0), H, 60)
    assert conflicts(inside, "horizontal", "tiktok", H) == []
