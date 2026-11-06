import random

import numpy as np
import pytest

from takecut.models import CutSettings, Segment, Word
from takecut.vad import PRESET_PARAMS, detect_speech, load_audio_16k, refine, resolve_cut_params

MED = CutSettings(preset="medium")  # pad 0.2, min_silence 0.5, min_segment 0.15


def S(a, b):
    return Segment(a, b)


def W(text, a, b, p=0.95):
    return Word(text, a, b, p)


def spans(segs):
    return [(round(s.start, 3), round(s.end, 3)) for s in segs]


def assert_invariants(r, duration):
    tiles = sorted([(s.start, s.end, "k") for s in r.keep] + [(s.start, s.end, "r") for s in r.removed])
    t = 0.0
    for a, b, _kind in tiles:
        assert a == pytest.approx(t, abs=1e-9)
        assert b > a
        t = b
    if tiles:
        assert t == pytest.approx(duration, abs=1e-9)
    for a, b in zip(r.keep, r.keep[1:]):
        assert b.start > a.end
    for g in r.removed:
        assert g.duration >= 0.01 - 1e-9
    for w in r.words:
        assert any(k.start - 1e-6 <= w.start and w.end <= k.end + 1e-6 for k in r.keep), w
    assert r.stats["kept_s"] + r.stats["removed_s"] == pytest.approx(duration, abs=2e-3)


# ---------------------------------------------------------------- parameters


def test_resolve_cut_params_presets_custom_off():
    for name, params in PRESET_PARAMS.items():
        assert resolve_cut_params(CutSettings(preset=name)) == params
    assert resolve_cut_params(CutSettings(preset="aggressive"))["min_silence_ms"] == 300
    assert resolve_cut_params(CutSettings(preset="conservative"))["threshold"] == 0.45
    custom = CutSettings(preset="custom", vad_threshold=0.35, min_silence_ms=700, speech_pad_ms=90, min_segment_ms=333)
    assert resolve_cut_params(custom) == dict(threshold=0.35, min_silence_ms=700, speech_pad_ms=90, min_segment_ms=333)
    assert resolve_cut_params(CutSettings(preset="off")) is None
    returned = resolve_cut_params(CutSettings(preset="medium"))
    returned["threshold"] = 0.99
    assert PRESET_PARAMS["medium"]["threshold"] == 0.5


# ---------------------------------------------------------------- refine rules


def test_off_keeps_everything_and_words_unchanged():
    words = [W("a", 0.5, 0.9, 0.1), W("b", 3.0, 3.4)]
    r = refine([S(0.4, 1.0)], words, 6.0, CutSettings(preset="off"))
    assert spans(r.keep) == [(0.0, 6.0)]
    assert r.removed == []
    assert [(w.text, w.start, w.end, w.prob) for w in r.words] == [(w.text, w.start, w.end, w.prob) for w in words]
    assert r.stats["words_dropped"] == 0 and r.stats["kept_s"] == 6.0


def test_whisper_first_word_at_zero_artifact_is_fixed():
    speech = [S(1.0, 2.0), S(3.0, 4.0)]
    words = [W("The", 0.0, 1.4, 0.55), W("second", 1.4, 1.9), W("sign", 3.1, 3.8)]
    r = refine(speech, words, 5.0, MED)
    first = r.words[0]
    assert first.text == "The"
    assert first.start == pytest.approx(1.2)  # the VAD start already includes the pad: real onset = seg.start + pad
    assert first.end == pytest.approx(1.4)
    assert r.keep[0].start == pytest.approx(1.0)  # keep starts at the (padded) VAD start, not one pad earlier
    assert spans(r.removed)[0] == (0.0, 1.0)
    assert_invariants(r, 5.0)


def test_whisper_trailing_stretch_is_fixed_symmetrically():
    speech = [S(1.0, 2.0)]
    words = [W("hello", 1.1, 1.5), W("there", 1.5, 3.5)]
    r = refine(speech, words, 5.0, MED)
    assert r.words[1].end == pytest.approx(1.8)  # seg.end - pad = real end of the voice
    assert r.keep[-1].end == pytest.approx(2.0)
    assert spans(r.removed)[-1] == (2.0, 5.0)


def test_short_or_well_aligned_words_are_not_moved():
    speech = [S(1.0, 2.0)]
    words = [W("short", 0.5, 1.05 + 0.04), W("long", 1.05, 1.8)]
    r = refine(speech, words, 3.0, MED)
    by = {w.text: w for w in r.words}
    assert by["long"].start == pytest.approx(1.05)  # starts inside the padded VAD speech: untouched
    assert by["short"].start == pytest.approx(0.5)  # < 0.6 s, untouched (kept as spoken/quiet)


def test_words_are_never_split():
    speech = [S(1.0, 2.0), S(4.0, 5.0)]
    words = [W("edge", 1.9, 2.3), W("pre", 3.85, 4.1), W("in", 4.2, 4.6)]
    r = refine(speech, words, 6.0, MED)
    assert len(r.words) == 3
    assert r.keep[0].start == pytest.approx(1.0) and r.keep[0].end == pytest.approx(2.35)
    assert r.keep[1].start == pytest.approx(3.8)
    assert_invariants(r, 6.0)


def test_hallucination_in_silence_is_dropped():
    speech = [S(1.0, 2.0)]
    words = [W("real", 1.2, 1.8), W("thanks", 4.0, 4.6, 0.3)]
    r = refine(speech, words, 6.0, MED)
    assert [w.text for w in r.words] == ["real"]
    assert r.stats["words_in"] == 2 and r.stats["words_kept"] == 1 and r.stats["words_dropped"] == 1
    assert spans(r.keep) == [(1.0, 2.0)]
    assert any(g.start <= 4.0 and g.end >= 4.6 for g in r.removed)


def test_quiet_word_missed_by_vad_is_kept():
    speech = [S(1.0, 2.0)]
    words = [W("real", 1.2, 1.8), W("psst", 4.0, 4.4, 0.75)]
    r = refine(speech, words, 6.0, MED)
    assert [w.text for w in r.words] == ["real", "psst"]
    assert spans(r.keep) == [(1.0, 2.0), (3.95, 4.45)]
    assert_invariants(r, 6.0)


def test_spoken_threshold_absolute_and_fraction():
    speech = [S(1.0, 2.0)]
    words = [
        W("abs", 1.93, 2.4, 0.2),    # overlap 70 ms >= 60 ms
        W("frac", 0.965, 1.065, 0.2),  # overlap 65 ms of 100 ms
        W("tiny", 0.97, 1.02, 0.2),    # overlap 20 ms of 50 ms = 40 %
        W("miss", 2.96, 3.5, 0.2),     # no overlap, low prob
        W("edge", 0.5, 1.05, 0.2),     # overlap 50 ms of 550 ms (< 60 ms and < 30 %)
    ]
    r = refine(speech, words, 4.0, MED)
    assert sorted(w.text for w in r.words) == ["abs", "frac", "tiny"]


def test_zero_length_word_only_kept_inside_speech_or_confident():
    speech = [S(1.0, 2.0)]
    words = [W("in", 1.5, 1.5, 0.1), W("out", 3.0, 3.0, 0.1), W("sure", 3.5, 3.5, 0.9)]
    r = refine(speech, words, 4.0, MED)
    assert sorted(w.text for w in r.words) == ["in", "sure"]


def test_unmatched_short_vad_is_dropped_long_is_kept():
    speech = [S(1.0, 2.0), S(3.0, 3.5), S(5.0, 6.0)]
    words = [W("hello", 1.2, 1.8)]
    r = refine(speech, words, 7.0, MED)
    assert spans(r.keep) == [(1.0, 2.0), (5.0, 6.0)]  # 0.5 s blip dropped, 1.0 s kept
    r2 = refine(speech, words, 7.0, CutSettings(preset="medium", keep_unmatched_speech=True))
    assert spans(r2.keep) == [(1.0, 2.0), (3.0, 3.5), (5.0, 6.0)]
    assert_invariants(r, 7.0)
    assert_invariants(r2, 7.0)


def test_merge_gaps_shorter_than_min_silence():
    words = [W("a", 1.0, 1.5), W("b", 1.9, 2.4), W("c", 3.2, 3.6)]
    speech = [S(0.95, 1.55), S(1.85, 2.45), S(3.15, 3.65)]
    r = refine(speech, words, 5.0, MED)  # gaps 0.30 (merged) and 0.70 (kept apart)
    assert spans(r.keep) == [(0.95, 2.45), (3.15, 3.65)]
    r_aggr = refine(speech, words, 5.0, CutSettings(preset="aggressive"))  # 0.3 s threshold: 0.30 gap stays
    assert len(r_aggr.keep) == 3
    r_cons = refine(speech, words, 5.0, CutSettings(preset="conservative"))  # 0.9 s: everything merges
    assert spans(r_cons.keep) == [(0.95, 3.65)]
    assert r_aggr.stats["removed_s"] > r.stats["removed_s"] > r_cons.stats["removed_s"]


def test_merge_always_below_80ms_even_with_tiny_min_silence():
    cut = CutSettings(preset="custom", min_silence_ms=10, speech_pad_ms=0, min_segment_ms=0)
    speech = [S(1.0, 2.0), S(2.07, 3.0), S(3.09, 4.0)]
    words = [W("a", 1.2, 1.8), W("b", 2.3, 2.7), W("c", 3.3, 3.7)]
    r = refine(speech, words, 5.0, cut)
    assert spans(r.keep) == [(1.0, 3.0), (3.09, 4.0)]


def test_drop_short_wordless_intervals_after_merge():
    cut = CutSettings(preset="custom", vad_threshold=0.5, min_silence_ms=200, speech_pad_ms=100, min_segment_ms=600,
                      keep_unmatched_speech=True)
    speech = [S(1.0, 2.0), S(4.0, 4.4)]
    words = [W("x", 1.2, 1.4), W("y", 6.0, 6.2)]  # "y" is a quiet word: 0.3 s interval < min_segment but has a word
    r = refine(speech, words, 8.0, cut)
    assert spans(r.keep) == [(1.0, 2.0), (5.95, 6.25)]


def test_custom_preset_uses_its_own_pad_for_artifact_fix():
    cut = CutSettings(preset="custom", vad_threshold=0.5, min_silence_ms=500, speech_pad_ms=50, min_segment_ms=100)
    r = refine([S(1.0, 2.0)], [W("The", 0.0, 1.5)], 3.0, cut)
    assert r.words[0].start == pytest.approx(1.05)
    assert r.keep[0].start == pytest.approx(1.0)


def test_clamps_to_duration_and_complement_is_exact():
    speech = [S(-0.5, 0.004), S(0.5, 3.2)]
    words = [W("go", 0.6, 3.5)]
    r = refine(speech, words, 3.0, MED)
    assert r.keep[-1].end == 3.0
    assert all(0.0 <= s.start < s.end <= 3.0 for s in r.keep)
    assert r.words[0].end <= 3.0
    assert_invariants(r, 3.0)


def test_boundary_slivers_are_absorbed():
    r = refine([S(0.006, 2.995)], [W("hi", 0.5, 1.0)], 3.0, MED)
    assert spans(r.keep) == [(0.0, 3.0)]
    assert r.removed == []


def test_nothing_spoken():
    r = refine([], [], 4.0, MED)
    assert r.keep == [] and spans(r.removed) == [(0.0, 4.0)]
    assert r.stats == {"speech_segments": 0, "kept_segments": 0, "kept_s": 0, "removed_s": 4.0, "words_in": 0,
                       "words_kept": 0, "words_dropped": 0}
    r0 = refine([S(0, 1)], [W("a", 0.1, 0.2)], 0.0, MED)
    assert r0.keep == [] and r0.removed == []


def test_refine_is_deterministic_and_does_not_mutate_inputs():
    speech = [S(1.0, 2.0)]
    words = [W("The", 0.0, 1.4)]
    a = refine(speech, words, 3.0, MED)
    b = refine(speech, words, 3.0, MED)
    assert a.to_dict() == b.to_dict()
    assert words[0].start == 0.0 and speech[0].start == 1.0


@pytest.mark.parametrize("preset", ["aggressive", "medium", "conservative", "custom"])
def test_refine_random_invariants(preset):
    rng = random.Random(1234 + len(preset))
    cut = CutSettings(preset=preset, min_silence_ms=400, speech_pad_ms=150, min_segment_ms=200)
    for _ in range(150):
        duration = rng.uniform(1.0, 20.0)
        speech, t = [], rng.uniform(-0.2, 1.0)
        while t < duration + 0.5:
            d = rng.uniform(0.05, 2.0)
            speech.append(S(t, t + d))
            t += d + rng.uniform(0.05, 1.5)
        words, t = [], rng.uniform(0.0, 1.0)
        while t < duration:
            d = rng.uniform(0.0, 1.2)
            words.append(W(f"w{len(words)}", t, t + d, rng.random()))
            t += d + rng.uniform(0.0, 0.8)
        r = refine(speech, words, duration, cut)
        assert_invariants(r, duration)
        assert r.stats["words_kept"] == len(r.words)
        assert r.stats["words_kept"] + r.stats["words_dropped"] == len(words)


# ---------------------------------------------------------------- detect_speech


def test_detect_speech_on_silence_and_off():
    silence = np.zeros(16000 * 2, dtype=np.float32)
    assert detect_speech(silence, MED) == []
    off = detect_speech(silence, CutSettings(preset="off"))
    assert spans(off) == [(0.0, 2.0)]
    assert detect_speech(np.zeros(0, dtype=np.float32), MED) == []
    assert detect_speech(np.zeros(8000 * 2, dtype=np.float32), MED, sr=8000) == []


def test_load_audio_missing_file(tmp_path):
    from takecut.errors import InputError

    with pytest.raises(InputError):
        load_audio_16k(tmp_path / "nope.wav")


@pytest.mark.slow
def test_detect_speech_on_fixture(fixtures_dir):
    audio = load_audio_16k(fixtures_dir / "Videos" / "01.mp4")
    assert abs(len(audio) / 16000 - 8.9) < 0.3
    segs = detect_speech(audio, MED)
    assert len(segs) == 2  # "Nobody told you this." <1.4 s pause> "High blood sugar ..."
    gap = segs[1].start - segs[0].end
    assert 1.2 < gap < 2.2
    aggr = detect_speech(audio, CutSettings(preset="aggressive"))
    cons = detect_speech(audio, CutSettings(preset="conservative"))
    assert sum(s.duration for s in aggr) < sum(s.duration for s in cons)
    resampled = detect_speech(audio[::2].copy(), MED, sr=8000)
    assert len(resampled) == 2


# ---------------------------------------------------------------- v2: R11 (no double pad on stretched words)


@pytest.mark.parametrize("preset,vad_start,keep_start", [("medium", 0.6, 0.6), ("conservative", 0.5, 0.5),
                                                         ("aggressive", 0.68, 0.68)])
def test_r11_stretched_first_word_is_not_padded_twice(preset, vad_start, keep_start):
    # review: 01.mp4 "Nobody" stretched to 0.0-1.1 by whisper; the voice starts at 0.80 s and faster-whisper's VAD
    # segment already starts one pad earlier (0.6 s with the medium preset)
    cut = CutSettings(preset=preset)
    r = refine([S(vad_start, 2.4)], [W("Nobody", 0.0, 1.1), W("told", 1.1, 1.4)], 3.0, cut)
    assert r.words[0].start == pytest.approx(0.8)  # caption starts with the voice, not 0.4 s before it
    assert r.keep[0].start == pytest.approx(keep_start)  # at most one pad of silence before the voice
    assert_invariants(r, 3.0)


def test_r11_stretched_word_after_an_internal_pause():
    # review: 01 "High" stretched back into the pause (fixed to 4.016 before; voice onset 4.36)
    speech = [S(0.6, 2.0), S(4.216, 6.0)]
    words = [W("Nobody", 0.8, 1.1), W("this", 1.5, 1.8), W("High", 2.6, 4.7), W("blood", 4.7, 5.0)]
    r = refine(speech, words, 6.5, MED)
    high = next(w for w in r.words if w.text == "High")
    assert high.start == pytest.approx(4.416)
    assert spans(r.keep)[1][0] == pytest.approx(4.216)
    assert_invariants(r, 6.5)


def test_r11_stretched_end_and_very_long_words():
    # the trailing word stretched to the end of the file ends one pad before the VAD end, keep ends at the VAD end
    r = refine([S(0.6, 2.2)], [W("hi", 0.8, 1.2), W("there", 1.2, 4.0)], 4.0, MED)
    assert r.words[1].end == pytest.approx(2.0) and spans(r.keep)[-1][1] == pytest.approx(2.2)
    # a word that is stretched on both sides keeps a positive length
    r = refine([S(1.0, 1.3)], [W("ok", 0.0, 3.0)], 3.0, MED)
    w = r.words[0]
    assert w.end > w.start and 1.0 <= w.start <= w.end <= 1.3
    assert_invariants(r, 3.0)


@pytest.mark.slow
def test_r11_fixture_caption_starts_with_the_voice(fixtures_dir):
    audio = load_audio_16k(fixtures_dir / "Videos" / "01.mp4")
    env = np.convolve(np.abs(audio), np.ones(160) / 160, mode="same")
    onset = float(np.argmax(env > 0.1 * env.max())) / 16000  # ~0.80 s ("Nobody")
    segs = detect_speech(audio, MED)
    assert segs[0].start < onset - 0.1
    stretched = [W("Nobody", 0.0, onset + 0.3), W("told", onset + 0.3, onset + 0.6)]
    r = refine(segs, stretched, len(audio) / 16000, MED)
    assert abs(r.words[0].start - onset) <= 0.1, (r.words[0].start, onset)
    assert onset - 0.25 <= r.keep[0].start <= onset  # one pad of lead-in at most (was ~0.45 s)
