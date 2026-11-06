"""Word-timing alignment (takecut/align.py) against exact ground truth (tests/fixtures/sync, tools/make_sync_fixtures.py)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pytest

from takecut import align
from takecut.models import Word

ROOT = Path(__file__).resolve().parent.parent
SYNC = ROOT / "tests" / "fixtures" / "sync"
needs_model = pytest.mark.skipif(not align.is_installed("en"), reason="modelo de alinhamento não instalado")


def _norm(w: str) -> str:
    return re.sub(r"[^a-z0-9']", "", w.lower())


def test_viterbi_finds_letter_spans_on_synthetic_emissions():
    vocab = {"<pad>": 0, "|": 4, "A": 7, "B": 24}
    T, V = 30, 32
    lp = np.full((T, V), -20.0)
    lp[:, 0] = -0.01  # blank everywhere ...
    for t in range(5, 8):
        lp[t, 7], lp[t, 0] = -0.01, -20  # ... except "A" at frames 5-7
    for t in range(15, 17):
        lp[t, 4], lp[t, 0] = -0.01, -20  # word separator
    for t in range(20, 24):
        lp[t, 24], lp[t, 0] = -0.01, -20  # "B" at frames 20-23
    spans = align._viterbi(lp, [7, 4, 24], [0, -1, 1], 0)
    assert spans[0][:2] == (5, 7)
    assert spans[1][:2] == (20, 23)


def test_language_support_and_fallbacks(monkeypatch, tmp_path):
    words = [Word("hello", 0.1, 0.4), Word("world", 0.5, 0.9)]
    audio = np.zeros(16000, np.float32)
    r = align.align_words(audio, words, "pt")
    assert r.method == "whisper" and [(w.start, w.end) for w in r.words] == [(0.1, 0.4), (0.5, 0.9)]
    monkeypatch.setenv("AUTOCLIP_ALIGNER_DIR", str(tmp_path / "nada"))
    assert not align.is_installed("en") and not align.can_download()
    r = align.align_words(audio, words, "en-US")
    assert r.method == "whisper" and "não instalado" in r.reason
    assert align.supported("en") and align.supported("en-GB") and not align.supported("es")


@needs_model
def test_alignment_matches_ground_truth_onsets():
    """Whisper's text with deliberately EARLY timestamps (what Whisper base produces) is re-timed onto the audio."""
    from faster_whisper import decode_audio

    errors = []
    for tf in sorted(SYNC.glob("*.truth.json")):
        truth = json.loads(tf.read_text(encoding="utf-8"))["words"]
        audio = decode_audio(str(SYNC / tf.name.replace(".truth.json", ".mp4")), sampling_rate=16000)
        early = [Word(w["text"], max(0.0, w["start"] - 0.25), max(0.0, w["end"] - 0.2)) for w in truth]
        res = align.align_words(audio, early, "en")
        assert res.method == "ctc" and res.aligned == len(truth)
        assert [w.text for w in res.words] == [w.text for w in early]  # the text is never changed
        for got, want in zip(res.words, truth):
            errors.append(got.start - want["start"])
            assert got.end > got.start
        assert all(a.start <= b.start for a, b in zip(res.words, res.words[1:]))
    errors = np.array(errors)
    assert (errors < -0.08).sum() == 0, f"palavras adiantadas: {np.round(errors[errors < -0.08], 3)}"
    assert np.median(np.abs(errors)) < 0.03
    assert np.abs(errors).max() < 0.15


@needs_model
def test_unalignable_tokens_stay_between_their_neighbours():
    from faster_whisper import decode_audio

    tf = SYNC / "04.truth.json"
    truth = json.loads(tf.read_text(encoding="utf-8"))["words"]
    audio = decode_audio(str(SYNC / "04.mp4"), sampling_rate=16000)
    words = [Word(w["text"], w["start"], w["end"]) for w in truth]
    words.insert(3, Word("10", words[2].end, words[2].end + 0.1))  # a digit has no letters to align
    res = align.align_words(audio, words, "en")
    assert res.method == "ctc"
    w = res.words
    assert w[2].end <= w[3].start + 1e-6 and w[3].end <= w[4].start + 1e-6


@needs_model
def test_transcript_that_does_not_match_the_audio_keeps_whisper_timing():
    from faster_whisper import decode_audio

    audio = decode_audio(str(SYNC / "02.mp4"), sampling_rate=16000)
    bogus = [Word(t, 0.5 + i * 0.3, 0.7 + i * 0.3) for i, t in enumerate(
        "zebra quantum xylophone jukebox fizzing vexed whomp blitz".split())]
    res = align.align_words(audio, bogus, "en")
    assert res.method == "whisper"
    assert [(w.start, w.end) for w in res.words] == [(w.start, w.end) for w in bogus]
