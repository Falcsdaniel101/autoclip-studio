"""Assembled-timeline math: transition planning, clip offsets for xfade chains, and mapping
original-take word times onto the final (cut, joined, sped-up) video."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .models import Segment, TransitionSettings, Word

TRANSITION_XFADE = {
    "dissolve": "fade",
    "flash": "custom:flash",
    "slideleft": "slideleft",
    "slideright": "slideright",
    "slideup": "slideup",
    "zoomin": "zoomin",
    "zoomout": "custom:zoomout",
    "hblur": "hblur",
}

MIN_TRANSITION_S = 0.05
MAX_TRANSITION_FRACTION = 0.4
MIN_WORD_S = 0.04
ZERO_WORD_S = 0.08  # span given to zero-length words (whisper DTW artifacts) so captions keep them
SPEECH_GUARD_S = 0.03  # word timestamps are approximate: keep this much extra silence around speech at a join
MIN_AUDIO_FADE_S = 0.02
_EPS = 1e-9


@dataclass
class Join:
    index: int
    kind: str
    duration: float
    offset: float
    # audio cross-fade window (start, end) in seconds from `offset`, inside [0, duration]: the outgoing take fades
    # out and the incoming one fades in only there, where neither voice is speaking. None for cuts.
    audio_fade: tuple[float, float] | None = None

    def to_dict(self) -> dict:
        d = {"index": self.index, "kind": self.kind, "duration": round(self.duration, 4), "offset": round(self.offset, 4)}
        if self.audio_fade is not None:
            d["audio_fade"] = [round(self.audio_fade[0], 4), round(self.audio_fade[1], 4)]
        return d


@dataclass
class Timeline:
    clip_starts: list[float]
    clip_durations: list[float]
    joins: list[Join] = field(default_factory=list)
    total: float = 0.0
    speed: float = 1.0
    final_duration: float = 0.0
    # transitions already limited to the silence at each join (needs the takes' words); map_words does it otherwise
    fitted_to_speech: bool = False
    # per clip, the spans (clip time) of protected scenes ("Preservar cena"): no transition ever covers them
    guards: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["joins"] = [j.to_dict() for j in self.joins]
        if not any(self.guards):
            d.pop("guards", None)
        return d


def plan_transitions(n_clips: int, order: list[str]) -> list[str]:
    n_joins = max(0, int(n_clips) - 1)
    valid = [t for t in (order or []) if t == "cut" or t in TRANSITION_XFADE]
    if not valid:
        return ["cut"] * n_joins
    return [valid[k % len(valid)] for k in range(n_joins)]


def clip_speech_span(words: list[Word], keep: list[Segment], clip_len: float) -> tuple[float, float] | None:
    """(first word start, last word end) in clip time, as the captions place them; None when no word is kept."""
    ws = _clip_words(words or [], keep, clip_len)
    if not ws:
        return None
    return min(w.start for w in ws), max(w.end for w in ws)


def _speech_spans(words_per_clip, keeps, durs: list[float]) -> list[tuple[float, float] | None]:
    n = min(len(durs), len(words_per_clip), len(keeps))
    return [clip_speech_span(words_per_clip[i], keeps[i], durs[i]) if i < n else None for i in range(len(durs))]


def _audio_window(d: float, tail: float | None, lead: float | None) -> tuple[float, float]:
    a0 = 0.0 if tail is None else max(0.0, d - tail)
    a1 = d if lead is None else min(d, lead)
    if a1 - a0 < MIN_AUDIO_FADE_S:
        # only possible inside the guard band: widen symmetrically, staying within the overlap
        c = min(max((a0 + a1) / 2.0, MIN_AUDIO_FADE_S / 2.0), d - MIN_AUDIO_FADE_S / 2.0)
        a0, a1 = c - MIN_AUDIO_FADE_S / 2.0, c + MIN_AUDIO_FADE_S / 2.0
    return max(0.0, a0), min(d, a1)


def _clean_guards(guards: list | None, n: int) -> list[list[tuple[float, float]]]:
    out: list[list[tuple[float, float]]] = []
    for i in range(n):
        g = guards[i] if guards is not None and i < len(guards) and guards[i] else []
        out.append([(float(a), float(b)) for a, b in g if float(b) > float(a)])
    return out


def _assemble(durs: list[float], kinds: list[str], wanted: list[float], spans: list | None,
              speed: float, guards: list | None = None) -> Timeline:
    fitted = spans is not None
    spans = spans if spans is not None else [None] * len(durs)
    guards = _clean_guards(guards, len(durs))
    starts = [0.0]
    joins: list[Join] = []
    for i, kind in enumerate(kinds):
        d = 0.0
        fade = None
        if kind != "cut":
            d = wanted[i]
            tail = max(0.0, durs[i] - spans[i][1] - SPEECH_GUARD_S) if spans[i] else None
            lead = max(0.0, spans[i + 1][0] - SPEECH_GUARD_S) if spans[i + 1] else None
            if tail is not None or lead is not None:
                room = (tail if tail is not None else durs[i]) + (lead if lead is not None else durs[i + 1])
                d = min(d, room)
            # a protected scene is seen whole: the overlap stays out of it on both sides of the join
            if guards[i]:
                d = min(d, max(0.0, durs[i] - max(b for _, b in guards[i])))
            if guards[i + 1]:
                d = min(d, max(0.0, min(a for a, _ in guards[i + 1])))
            if d < MIN_TRANSITION_S:
                kind, d = "cut", 0.0
            else:
                fade = _audio_window(d, tail, lead)
        nxt = starts[i] + durs[i] - d
        starts.append(nxt)
        joins.append(Join(i, kind, d, nxt, fade))
    total = starts[-1] + durs[-1]
    return Timeline(starts, durs, joins, total, speed, total / speed, fitted, guards)


def build_timeline(clip_durations: list[float], transitions: TransitionSettings, speed: float, *,
                   words_per_clip: list[list[Word]] | None = None,
                   keeps: list[list[Segment]] | None = None,
                   guards_per_clip: list[list[tuple[float, float]]] | None = None) -> Timeline:
    """With words_per_clip + keeps (the kept words / keep segments of each take), every transition is limited to the
    silence around the join so the two takes' voices never overlap; when there is not enough silence it becomes a cut.
    Without them, map_words applies the same limit to the timeline it receives. guards_per_clip (clip time) are
    protected scenes: a transition never overlaps them, so they keep their full length on screen."""
    durs = [max(0.0, float(d)) for d in clip_durations]
    speed = float(speed) if speed and speed > 0 else 1.0
    if not durs:
        return Timeline([], [], [], 0.0, speed, 0.0)
    kinds = plan_transitions(len(durs), list(transitions.order))
    req = float(transitions.duration)
    wanted = [0.0 if k == "cut" else min(req, MAX_TRANSITION_FRACTION * min(durs[i], durs[i + 1]))
              for i, k in enumerate(kinds)]
    spans = _speech_spans(words_per_clip, keeps, durs) if words_per_clip is not None and keeps is not None else None
    return _assemble(durs, kinds, wanted, spans, speed, guards_per_clip)


def fit_to_speech(tl: Timeline, words_per_clip: list[list[Word]], keeps: list[list[Segment]]) -> Timeline:
    """Limit (in place, once) the transitions of a timeline built without word info to the silence at each join."""
    n = len(tl.clip_durations)
    if tl.fitted_to_speech or n < 2 or sorted(j.index for j in tl.joins) != list(range(n - 1)):
        return tl
    joins = sorted(tl.joins, key=lambda j: j.index)
    durs = [float(d) for d in tl.clip_durations]
    new = _assemble(durs, [j.kind for j in joins], [float(j.duration) for j in joins],
                    _speech_spans(words_per_clip, keeps, durs), tl.speed if tl.speed and tl.speed > 0 else 1.0,
                    tl.guards)
    tl.clip_starts, tl.joins, tl.total, tl.final_duration = new.clip_starts, new.joins, new.total, new.final_duration
    tl.fitted_to_speech = True
    return tl


def source_to_clip(keep: list[Segment], t: float, snap: str = "none") -> float | None:
    acc = 0.0
    seen_any = False
    for seg in sorted(keep, key=lambda s: s.start):
        if seg.end <= seg.start:
            continue
        if t < seg.start - _EPS:
            if snap == "next":
                return acc
            if snap == "prev" and seen_any:
                return acc
            return None
        if t <= seg.end + _EPS:
            return acc + min(max(t - seg.start, 0.0), seg.end - seg.start)
        acc += seg.end - seg.start
        seen_any = True
    if snap == "prev" and seen_any:
        return acc
    return None


def _clip_words(words: list[Word], keep: list[Segment], clip_len: float) -> list[Word]:
    out: list[Word] = []
    for w in words:
        a = source_to_clip(keep, w.start, "next")
        b = source_to_clip(keep, w.end, "prev")
        if a is None or b is None:
            continue
        a = min(max(a, 0.0), clip_len)
        b = min(max(b, 0.0), clip_len)
        if b - a < MIN_WORD_S and w.end - w.start < MIN_WORD_S and source_to_clip(keep, w.start) is not None:
            # zero-length word inside the kept speech: give it a short span instead of losing it
            b = min(a + ZERO_WORD_S, clip_len)
            a = max(0.0, min(a, b - MIN_WORD_S))
        if b <= a:
            continue
        out.append(Word(w.text, a, b, w.prob))
    out.sort(key=lambda w: (w.start, w.end))
    return out


def map_words(words_per_clip: list[list[Word]], keeps: list[list[Segment]], tl: Timeline) -> list[Word]:
    """Final-video word times. A timeline built without word info is first fitted to the speech (fit_to_speech, in
    place): render it after this call so no transition mixes two takes' voices."""
    fit_to_speech(tl, words_per_clip, keeps)
    speed = tl.speed if tl.speed and tl.speed > 0 else 1.0
    n = min(len(words_per_clip), len(tl.clip_starts), len(keeps))
    per_clip = [[Word(w.text, tl.clip_starts[i] + w.start, tl.clip_starts[i] + w.end, w.prob)
                 for w in _clip_words(words_per_clip[i], keeps[i], tl.clip_durations[i])] for i in range(n)]
    # each take's words stay on its own side of the join: inside a cross-fade the outgoing take's words end and the
    # incoming take's words start at one boundary, so two sentences are never interleaved
    for k in range(n - 1):
        out_w, in_w = per_clip[k], per_clip[k + 1]
        if not out_w or not in_w:
            continue
        e_out = max(w.end for w in out_w)
        s_in = min(w.start for w in in_w)
        if e_out <= s_in:
            continue
        cut = (e_out + s_in) / 2.0
        per_clip[k] = _squeeze(out_w, None, cut)
        per_clip[k + 1] = _squeeze(in_w, cut, None)
    mapped = [Word(w.text, w.start / speed, w.end / speed, w.prob) for ws in per_clip for w in ws]
    out: list[Word] = []
    final = tl.final_duration
    for w in mapped:
        start = min(max(w.start, 0.0), final)
        end = min(max(w.end, 0.0), final)
        if end - start <= _EPS:
            continue
        if out and start < out[-1].end:
            prev = out[-1]
            if end - prev.end >= MIN_WORD_S:
                start = prev.end
            else:
                # words squeezed together at a boundary: share the span instead of losing one
                mid = (prev.start + end) / 2.0
                if mid - prev.start < MIN_WORD_S / 2 or end - mid < MIN_WORD_S / 2:
                    continue
                out[-1] = Word(prev.text, prev.start, mid, prev.prob)
                start = mid
        out.append(Word(w.text, start, end, w.prob))
    return out


def _squeeze(words: list[Word], lo: float | None, hi: float | None) -> list[Word]:
    out = []
    for w in words:
        a, b = w.start, w.end
        if lo is not None:
            a, b = max(a, lo), max(b, lo + MIN_WORD_S)
        if hi is not None:
            a, b = min(a, hi - MIN_WORD_S), min(b, hi)
        out.append(Word(w.text, a, b, w.prob))
    out.sort(key=lambda w: (w.start, w.end))
    return out
