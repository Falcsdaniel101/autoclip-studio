import random

import pytest

from takecut.models import Segment, TransitionSettings, Word
from takecut.timeline import (
    MIN_AUDIO_FADE_S,
    MIN_WORD_S,
    SPEECH_GUARD_S,
    TRANSITION_XFADE,
    Join,
    Timeline,
    build_timeline,
    clip_speech_span,
    map_words,
    plan_transitions,
    source_to_clip,
)


def TS(order, duration=0.35):
    return TransitionSettings(order=list(order), duration=duration)


def test_transition_table_covers_all_non_cut_transitions():
    from takecut.models import TRANSITIONS

    assert set(TRANSITION_XFADE) == set(TRANSITIONS) - {"cut"}
    assert TRANSITION_XFADE["dissolve"] == "fade" and TRANSITION_XFADE["zoomout"] == "custom:zoomout"


def test_plan_transitions_rotation():
    assert plan_transitions(1, ["dissolve"]) == []
    assert plan_transitions(0, ["dissolve"]) == []
    assert plan_transitions(4, ["dissolve", "flash"]) == ["dissolve", "flash", "dissolve"]
    assert plan_transitions(3, []) == ["cut", "cut"]
    assert plan_transitions(3, ["bogus"]) == ["cut", "cut"]
    assert plan_transitions(5, ["cut", "bogus", "zoomin"]) == ["cut", "zoomin", "cut", "zoomin"]


def test_build_timeline_cuts_only():
    tl = build_timeline([2.0, 3.0, 1.5], TS(["cut"]), 1.0)
    assert tl.clip_starts == [0.0, 2.0, 5.0]
    assert tl.total == pytest.approx(6.5) and tl.final_duration == pytest.approx(6.5)
    assert [(j.index, j.kind, j.duration) for j in tl.joins] == [(0, "cut", 0.0), (1, "cut", 0.0)]
    assert [j.offset for j in tl.joins] == [2.0, 5.0]


def test_build_timeline_mixed_cut_and_xfade():
    tl = build_timeline([3.0, 4.0, 5.0, 2.0], TS(["cut", "dissolve", "slideleft"], 0.5), 1.0)
    assert [j.kind for j in tl.joins] == ["cut", "dissolve", "slideleft"]
    assert [j.duration for j in tl.joins] == pytest.approx([0.0, 0.5, 0.5])
    assert tl.clip_starts == pytest.approx([0.0, 3.0, 6.5, 11.0])
    assert [j.offset for j in tl.joins] == pytest.approx(tl.clip_starts[1:])
    assert tl.total == pytest.approx(13.0)
    assert tl.total == pytest.approx(sum(tl.clip_durations) - sum(j.duration for j in tl.joins))


def test_transition_duration_clamped_for_short_clips():
    tl = build_timeline([1.0, 0.5, 3.0], TS(["dissolve"], 0.5), 1.0)
    assert [j.duration for j in tl.joins] == pytest.approx([0.2, 0.2])
    assert tl.clip_starts == pytest.approx([0.0, 0.8, 1.1])
    assert tl.total == pytest.approx(4.1)
    for j in tl.joins:
        assert j.duration <= 0.4 * min(tl.clip_durations[j.index], tl.clip_durations[j.index + 1]) + 1e-12


def test_too_short_transition_becomes_cut():
    tl = build_timeline([2.0, 0.1, 2.0], TS(["zoomout"], 1.0), 1.0)
    assert [(j.kind, j.duration) for j in tl.joins] == [("cut", 0.0), ("cut", 0.0)]
    assert tl.total == pytest.approx(4.1)
    tl2 = build_timeline([2.0, 0.125, 2.0], TS(["zoomout"], 1.0), 1.0)
    assert [j.kind for j in tl2.joins] == ["zoomout", "zoomout"]
    assert tl2.joins[0].duration == pytest.approx(0.05)


def test_speed_scaling():
    tl = build_timeline([4.0, 4.0], TS(["dissolve"], 0.5), 1.25)
    assert tl.total == pytest.approx(7.5)
    assert tl.speed == 1.25
    assert tl.final_duration == pytest.approx(6.0)
    assert build_timeline([2.0], TS(["dissolve"]), 0).final_duration == pytest.approx(2.0)
    empty = build_timeline([], TS(["dissolve"]), 1.5)
    assert empty.total == 0.0 and empty.joins == [] and empty.clip_starts == []
    single = build_timeline([3.0], TS(["dissolve"]), 2.0)
    assert single.joins == [] and single.final_duration == pytest.approx(1.5)


def test_timeline_to_dict():
    d = build_timeline([2.0, 2.0], TS(["flash"], 0.3), 1.0).to_dict()
    assert d["joins"] == [{"index": 0, "kind": "flash", "duration": 0.3, "offset": 1.7, "audio_fade": [0.0, 0.3]}]
    assert build_timeline([2.0, 2.0], TS(["cut"]), 1.0).to_dict()["joins"] == [
        {"index": 0, "kind": "cut", "duration": 0.0, "offset": 2.0}]
    assert isinstance(Join(0, "cut", 0, 1).to_dict(), dict) and isinstance(d["total"], float)


KEEP = [Segment(1.0, 2.0), Segment(3.0, 5.0)]


def test_source_to_clip_inside_and_boundaries():
    assert source_to_clip(KEEP, 1.5) == pytest.approx(0.5)
    assert source_to_clip(KEEP, 3.5) == pytest.approx(1.5)
    assert source_to_clip(KEEP, 1.0) == pytest.approx(0.0)
    assert source_to_clip(KEEP, 2.0) == pytest.approx(1.0)
    assert source_to_clip(KEEP, 3.0) == pytest.approx(1.0)
    assert source_to_clip(KEEP, 5.0) == pytest.approx(3.0)


def test_source_to_clip_gaps_and_snapping():
    assert source_to_clip(KEEP, 2.5) is None
    assert source_to_clip(KEEP, 2.5, "next") == pytest.approx(1.0)
    assert source_to_clip(KEEP, 2.5, "prev") == pytest.approx(1.0)
    assert source_to_clip(KEEP, 0.5) is None
    assert source_to_clip(KEEP, 0.5, "next") == pytest.approx(0.0)
    assert source_to_clip(KEEP, 0.5, "prev") is None
    assert source_to_clip(KEEP, 6.0) is None
    assert source_to_clip(KEEP, 6.0, "next") is None
    assert source_to_clip(KEEP, 6.0, "prev") == pytest.approx(3.0)
    assert source_to_clip([], 1.0, "next") is None
    unsorted = [Segment(3.0, 5.0), Segment(1.0, 2.0)]
    assert source_to_clip(unsorted, 3.5) == pytest.approx(1.5)


def test_map_words_cut_xfade_speed():
    keeps = [[Segment(1.0, 2.0), Segment(3.0, 5.0)], [Segment(0.5, 2.5)]]
    tl = build_timeline([3.0, 2.0], TS(["dissolve"], 0.5), 1.25)
    assert tl.clip_starts == pytest.approx([0.0, 2.5]) and tl.final_duration == pytest.approx(3.6)
    words = [
        [Word("a", 1.2, 1.6), Word("gap", 2.2, 2.8), Word("span", 1.8, 3.4)],
        [Word("b", 0.6, 0.9), Word("c", 2.4, 2.6)],
    ]
    out = map_words(words, keeps, tl)
    got = {w.text: (round(w.start, 4), round(w.end, 4)) for w in out}
    assert "gap" not in got  # entirely inside a removed pause
    assert got["a"] == (0.16, 0.48)
    assert got["span"] == (0.64, 1.12)  # start/end snapped across the removed gap
    assert got["b"] == (round((2.5 + 0.1) / 1.25, 4), round((2.5 + 0.4) / 1.25, 4))
    assert got["c"] == (round((2.5 + 1.9) / 1.25, 4), 3.6)


def test_map_words_monotonic_non_overlapping_and_clamped():
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    tl = build_timeline([3.0, 2.9], TS(["slideleft"], 1.0), 1.0)  # clip 2 rendered slightly shorter than keep
    tl.fitted_to_speech = True  # keep the 1 s overlap: exercises the guard for words that still meet at a join
    words = [
        [Word("x", 0.2, 0.6), Word("tail", 2.0, 2.6)],
        [Word("head", 0.1, 0.9), Word("late", 2.7, 3.0), Word("ghost", 3.5, 4.0)],
    ]
    out = map_words(words, keeps, tl)
    assert [w.text for w in out] == ["x", "tail", "head", "late"]
    for a, b in zip(out, out[1:]):
        assert b.start >= a.end - 1e-12
        assert b.start >= a.start
    assert all(0.0 <= w.start < w.end <= tl.final_duration + 1e-9 for w in out)
    # "tail" (2.0-2.6) and "head" (2.1-2.9) overlap inside the cross-fade: they meet halfway instead of interleaving
    assert (out[1].start, out[1].end) == pytest.approx((2.0, 2.35))
    assert (out[2].start, out[2].end) == pytest.approx((2.35, 2.9))
    assert (out[3].start, out[3].end) == pytest.approx((4.7, 4.9))  # clip time clamped to the real clip length
    assert out[-1].end == pytest.approx(tl.final_duration)


def test_map_words_overlap_inside_crossfade_keeps_both_words():
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    tl = build_timeline([3.0, 3.0], TS(["dissolve"], 1.0), 1.0)
    tl.fitted_to_speech = True  # keep the 1 s overlap
    words = [[Word("tail", 2.0, 2.9)], [Word("head", 0.1, 0.5)]]  # head (2.1-2.5) lies inside tail (2.0-2.9)
    out = map_words(words, keeps, tl)
    assert [w.text for w in out] == ["tail", "head"]
    assert out[0].start == pytest.approx(2.0)
    assert out[0].end == pytest.approx(out[1].start)
    assert out[0].end == pytest.approx(2.5)  # halfway between head's start and tail's end
    assert out[1].end - out[1].start >= MIN_WORD_S - 1e-9


def test_map_words_random_properties():
    rng = random.Random(7)
    for _ in range(100):
        n = rng.randint(1, 4)
        keeps, words = [], []
        for _c in range(n):
            t, ks = rng.uniform(0, 0.5), []
            for _k in range(rng.randint(1, 4)):
                d = rng.uniform(0.1, 2.0)
                ks.append(Segment(t, t + d))
                t += d + rng.uniform(0.05, 1.0)
            keeps.append(ks)
            ws, t = [], 0.0
            while t < ks[-1].end + 0.5:
                d = rng.uniform(0.0, 0.7)
                ws.append(Word("w", t, t + d))
                t += d + rng.uniform(0.0, 0.4)
            words.append(ws)
        durs = [sum(s.duration for s in ks) for ks in keeps]
        tl = build_timeline(durs, TS(rng.sample(["cut", "dissolve", "zoomin", "flash"], 2), rng.uniform(0.1, 1.5)),
                            rng.choice([1.0, 1.1, 1.5, 2.0]))
        for c, ws in enumerate(words):
            for w in ws:
                w.text = f"c{c}"
        out = map_words(words, keeps, tl)
        for a, b in zip(out, out[1:]):
            assert b.start >= a.end - 1e-9
            assert int(b.text[1:]) >= int(a.text[1:])  # takes never interleave
        assert all(0.0 <= w.start < w.end <= tl.final_duration + 1e-9 for w in out)
        tl2 = build_timeline(durs, TS(["dissolve"], rng.uniform(0.1, 1.5)), 1.0, words_per_clip=words, keeps=keeps)
        for j in tl2.joins:
            if j.kind == "cut":
                continue
            a0, a1 = j.audio_fade
            assert 0.0 <= a0 < a1 <= j.duration + 1e-9
            span_out = clip_speech_span(words[j.index], keeps[j.index], durs[j.index])
            span_in = clip_speech_span(words[j.index + 1], keeps[j.index + 1], durs[j.index + 1])
            # the fades sit in the silence between the voices; only when a take's speech touches its very edge
            # (less silence than the guard) may the minimum fade overlap that edge
            if span_out:
                tail_raw = durs[j.index] - span_out[1]
                slack = 0.0 if tail_raw >= SPEECH_GUARD_S else MIN_AUDIO_FADE_S
                assert j.offset + a0 >= tl2.clip_starts[j.index] + span_out[1] - slack - 1e-9
            if span_in:
                slack = 0.0 if span_in[0] >= SPEECH_GUARD_S else MIN_AUDIO_FADE_S
                assert a1 <= span_in[0] + slack + 1e-9


def test_map_words_handles_mismatched_lengths():
    tl = Timeline([0.0], [2.0], [], 2.0, 1.0, 2.0)
    out = map_words([[Word("a", 0.1, 0.4)], [Word("b", 0.1, 0.4)]], [[Segment(0.0, 2.0)]], tl)
    assert [w.text for w in out] == ["a"]


# ---------------------------------------------------------------- v2: R13 (voices never mixed at a join), R14


def _ws(prefix, starts, dur=0.3):
    return [Word(f"{prefix}{k}", s, s + dur) for k, s in enumerate(starts)]


def test_r13_transition_capped_by_silent_margins():
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    words = [[Word("fim", 2.3, 2.8)], [Word("oi", 0.15, 0.5)]]
    tl = build_timeline([3.0, 3.0], TS(["dissolve"], 1.2), 1.0, words_per_clip=words, keeps=keeps)
    j = tl.joins[0]
    assert j.kind == "dissolve"
    # silence available at the join: 0.2 s after "fim" + 0.15 s before "oi", minus a guard on each side
    assert j.duration == pytest.approx(0.2 + 0.15 - 2 * SPEECH_GUARD_S)
    a0, a1 = j.audio_fade
    assert 0.0 <= a0 < a1 <= j.duration and a1 - a0 >= MIN_AUDIO_FADE_S - 1e-9
    assert j.duration - 0.2 <= a0 + 1e-9  # the outgoing voice has ended before its fade starts
    assert a1 <= 0.15 + 1e-9  # the incoming voice starts after its fade ends
    assert tl.total == pytest.approx(6.0 - j.duration)


def test_r13_without_word_info_keeps_the_requested_length():
    tl = build_timeline([3.0, 3.0], TS(["dissolve"], 1.2), 1.0)
    assert tl.joins[0].duration == pytest.approx(1.2)
    assert tl.joins[0].audio_fade == pytest.approx((0.0, 1.2))
    # a clip without words gives no constraint on its side
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    tl2 = build_timeline([3.0, 3.0], TS(["dissolve"], 1.2), 1.0, words_per_clip=[[], []], keeps=keeps)
    assert tl2.joins[0].duration == pytest.approx(1.2)
    tl3 = build_timeline([3.0, 3.0], TS(["dissolve"], 1.2), 1.0, words_per_clip=[[Word("a", 0.1, 2.0)], []],
                         keeps=keeps)
    # only the outgoing side has speech: the full length is kept, the audio fade starts after the voice ends
    assert tl3.joins[0].duration == pytest.approx(1.2)
    assert tl3.joins[0].audio_fade == pytest.approx((1.2 - (1.0 - SPEECH_GUARD_S), 1.2))


def test_r13_margins_too_small_fall_back_to_cut():
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    words = [[Word("fim", 2.0, 2.97)], [Word("oi", 0.02, 0.5)]]
    tl = build_timeline([3.0, 3.0], TS(["flash"], 0.35), 1.0, words_per_clip=words, keeps=keeps)
    assert [(j.kind, j.duration, j.audio_fade) for j in tl.joins] == [("cut", 0.0, None)]
    assert tl.total == pytest.approx(6.0)


def test_r13_margins_use_clip_time_through_the_keep_segments():
    # the take's last word ends at 5.4 s of the source; the keep ends at 5.6 s → 0.2 s of silence at the clip end
    keeps = [[Segment(1.0, 2.0), Segment(4.0, 5.6)], [Segment(0.5, 2.5)]]
    words = [[Word("a", 1.2, 1.8), Word("b", 4.1, 5.4)], [Word("c", 0.8, 1.5)]]
    tl = build_timeline([2.6, 2.0], TS(["zoomin"], 1.0), 1.0, words_per_clip=words, keeps=keeps)
    assert tl.joins[0].duration == pytest.approx(0.2 + 0.3 - 2 * SPEECH_GUARD_S)


def _review_scenario(d):
    # t2_map.py from the review: 3 s clips full of words; every word of take A must come before every word of B
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    words = [_ws("a", [0.05 + 0.33 * k for k in range(9)]), _ws("b", [0.05 + 0.33 * k for k in range(9)])]
    return keeps, words


@pytest.mark.parametrize("d", [0.8, 1.2])
def test_r13_captions_of_two_takes_never_interleave(d):
    keeps, words = _review_scenario(d)
    # the pipeline's call: timeline without word info, then map_words. The join has no silence at its edges, so it
    # becomes a cut and every word survives in order (before: a7, b0, a8, b1 ... at 0.8 s)
    tl = build_timeline([3.0, 3.0], TS(["dissolve"], d), 1.0)
    out = map_words(words, keeps, tl)
    assert tl.joins[0].kind == "cut" and tl.total == pytest.approx(6.0)
    assert [w.text for w in out] == [w.text for w in words[0] + words[1]]
    for a, b in zip(out, out[1:]):
        assert b.start >= a.end - 1e-9
    # a timeline that keeps the overlap anyway: each take's words still stay on their own side of the join
    tl2 = build_timeline([3.0, 3.0], TS(["dissolve"], d), 1.0)
    tl2.fitted_to_speech = True
    out2 = map_words(words, keeps, tl2)
    texts = [w.text for w in out2]
    assert texts == [w.text for w in words[0] + words[1]][: len(texts)]
    assert texts.index("b0") > max(i for i, t in enumerate(texts) if t.startswith("a"))
    for a, b in zip(out2, out2[1:]):
        assert b.start >= a.end - 1e-9


def test_r13_map_words_fits_a_timeline_built_without_words():
    """pipeline.py builds the timeline without the words and calls map_words before rendering: the timeline it then
    renders must be the speech-fitted one, exactly as if the words had been passed to build_timeline."""
    keeps = [[Segment(0.0, 3.0)], [Segment(0.5, 3.5)], [Segment(0.0, 2.0)]]
    words = [[Word("fim", 2.3, 2.8)], [Word("oi", 0.65, 1.0), Word("tchau", 2.0, 3.45)], [Word("x", 0.05, 1.0)]]
    ts = TS(["dissolve", "flash"], 1.2)
    expected = build_timeline([3.0, 3.0, 2.0], ts, 1.25, words_per_clip=words, keeps=keeps)
    tl = build_timeline([3.0, 3.0, 2.0], ts, 1.25)
    assert not tl.fitted_to_speech and tl.joins[0].duration == pytest.approx(1.2)
    out = map_words(words, keeps, tl)
    assert tl.fitted_to_speech and tl.to_dict() == expected.to_dict()
    room = 0.2 + 0.15 - 2 * SPEECH_GUARD_S  # silence after "fim" + before "oi"
    assert [(j.kind, round(j.duration, 6)) for j in tl.joins] == [("dissolve", round(room, 6)), ("cut", 0.0)]
    assert out == map_words(words, keeps, expected)
    snapshot = tl.to_dict()
    assert map_words(words, keeps, tl) == out and tl.to_dict() == snapshot  # idempotent


def test_r14_zero_duration_words_are_kept():
    keeps = [[Segment(0.3, 1.3)]]
    words = [[Word("I", 0.50, 0.70), Word("can't", 0.70, 0.70), Word("stop", 0.72, 1.10)]]
    tl = build_timeline([1.0], TS(["cut"]), 1.0)
    out = map_words(words, keeps, tl)
    assert [w.text for w in out] == ["I", "can't", "stop"]
    for a, b in zip(out, out[1:]):
        assert b.start >= a.end - 1e-9
    assert all(w.end - w.start >= MIN_WORD_S - 1e-9 for w in out)
    assert out[1].start == pytest.approx(0.4)
    # a zero-length word at the very end of the clip still gets a span inside the clip
    out = map_words([[Word("fim", 1.3, 1.3)]], keeps, tl)
    assert len(out) == 1 and out[0].end == pytest.approx(1.0) and out[0].end - out[0].start >= MIN_WORD_S - 1e-9
    # a zero-length word inside a removed pause is still dropped
    assert map_words([[Word("x", 0.1, 0.1)]], keeps, tl) == []


def test_r14_zero_duration_word_reaches_the_captions():
    from takecut.captions import build_ass
    from takecut.models import CaptionSettings

    keeps = [[Segment(0.3, 1.3)]]
    words = [[Word("I", 0.50, 0.70), Word("can't", 0.70, 0.70), Word("stop", 0.72, 1.10)]]
    tl = build_timeline([1.0], TS(["cut"]), 1.0)
    mapped = map_words(words, keeps, tl)
    for style in ("word", "karaoke", "tiktok"):
        doc = build_ass(mapped, CaptionSettings(style=style), (1080, 1920), duration=tl.final_duration)
        events = [ln for ln in doc.text.splitlines() if ln.startswith("Dialogue:")]
        assert any("CAN'T" in ln for ln in events), style
