"""Regression guard: the five original caption styles must keep producing byte-identical ASS.

tests/golden/captions_before_v3.json was captured before the v3 caption styles were added (20 documents: 5 styles x
2 canvases x 2 cases, default CaptionSettings otherwise). Any change to these bytes changes what users already
export, so it must be intentional (regenerate the golden file only on purpose)."""
import json
from pathlib import Path

import pytest

from takecut.captions import build_ass
from takecut.models import CaptionSettings, Word

GOLDEN = Path(__file__).resolve().parent / "golden" / "captions_before_v3.json"

# word timings that reproduce the golden documents (chunk ends depend on the last word ends and the 0.35 s rule)
WORDS = [
    ("Nobody's", 0.20, 0.58), ("going", 0.62, 0.78), ("to", 0.80, 0.93), ("tell", 0.95, 1.18), ("you", 1.20, 1.38),
    ("this,", 1.40, 1.70), ("but", 2.40, 2.58), ("ginger", 2.60, 2.95), ("and", 3.00, 3.08), ("lemon", 3.10, 3.45),
    ("do", 3.50, 3.68), ("magic.", 3.70, 4.20), ("Wait!", 5.00, 5.40),
]


def _golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_golden_covers_the_original_styles():
    keys = set(_golden())
    assert len(keys) == 20
    for style in ("tiktok", "karaoke", "box", "word", "classic"):
        for canvas in ("1080x1920", "1920x1080"):
            for case in ("upper", "none"):
                assert f"{style}|{canvas}|{case}" in keys


@pytest.mark.parametrize("key", sorted(json.loads(GOLDEN.read_text(encoding="utf-8"))))
def test_original_styles_are_byte_identical(key):
    expected = _golden()[key]
    style, canvas, case = key.split("|")
    w, h = (int(v) for v in canvas.split("x"))
    words = [Word(t, s, e) for t, s, e in WORDS]
    doc = build_ass(words, CaptionSettings(style=style, case=case), (w, h), duration=10.0)
    assert doc.text == expected
    assert len(doc.font_files) == 1
