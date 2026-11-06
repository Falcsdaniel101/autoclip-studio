"""Speech detection (Silero VAD via faster-whisper) and the cut-list refinement that
combines VAD speech with transcribed words."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .errors import InputError
from .models import CutSettings, Segment, Word

PRESET_PARAMS = {
    "aggressive": dict(threshold=0.5, min_silence_ms=300, speech_pad_ms=120, min_segment_ms=120),
    "medium": dict(threshold=0.5, min_silence_ms=500, speech_pad_ms=200, min_segment_ms=150),
    "conservative": dict(threshold=0.45, min_silence_ms=900, speech_pad_ms=300, min_segment_ms=200),
}

WORD_PAD_S = 0.05
FIX_MIN_WORD_S = 0.6
FIX_KEEP_S = 0.1  # a stretched word moved inside its VAD speech keeps at least this length
SPOKEN_MIN_OVERLAP_S = 0.06
SPOKEN_MIN_FRACTION = 0.30
QUIET_WORD_MIN_PROB = 0.6
UNMATCHED_MAX_S = 0.8
ALWAYS_MERGE_GAP_S = 0.08
MIN_REMOVED_GAP_S = 0.01
_EPS = 1e-9

_vad_lock = threading.Lock()


def resolve_cut_params(cut: CutSettings) -> dict | None:
    if cut.preset == "off":
        return None
    if cut.preset == "custom":
        return dict(
            threshold=float(cut.vad_threshold),
            min_silence_ms=int(cut.min_silence_ms),
            speech_pad_ms=int(cut.speech_pad_ms),
            min_segment_ms=int(cut.min_segment_ms),
        )
    return dict(PRESET_PARAMS.get(cut.preset, PRESET_PARAMS["medium"]))


def load_audio_16k(path) -> np.ndarray:
    from faster_whisper import decode_audio

    p = Path(path)
    if not p.exists():
        raise InputError(f"Arquivo de áudio não encontrado: {p.name}", code="audio_missing")
    try:
        audio = decode_audio(str(p), sampling_rate=16000)
    except Exception as exc:  # PyAV raises many different error types
        raise InputError(f"Não foi possível ler o áudio de {p.name}", code="unreadable", detail=str(exc)) from exc
    return np.asarray(audio, dtype=np.float32)


def _resample_to_16k(audio: np.ndarray, sr: int) -> np.ndarray:
    if sr == 16000 or audio.size == 0:
        return audio
    n_out = int(round(audio.size * 16000 / sr))
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    x_old = np.arange(audio.size, dtype=np.float64) / sr
    x_new = np.arange(n_out, dtype=np.float64) / 16000
    return np.interp(x_new, x_old, audio).astype(np.float32)


def detect_speech(audio: np.ndarray, cut: CutSettings, sr: int = 16000) -> list[Segment]:
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    duration = audio.size / float(sr) if sr > 0 else 0.0
    if audio.size == 0:
        return []
    params = resolve_cut_params(cut)
    if params is None:
        return [Segment(0.0, duration)]
    audio16 = _resample_to_16k(audio, sr)
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    opts = VadOptions(
        threshold=params["threshold"],
        min_silence_duration_ms=params["min_silence_ms"],
        speech_pad_ms=params["speech_pad_ms"],
    )
    with _vad_lock:
        stamps = get_speech_timestamps(audio16, opts, sampling_rate=16000)
    out: list[Segment] = []
    for s in stamps:
        a = max(0.0, s["start"] / 16000.0)
        b = min(duration, s["end"] / 16000.0)
        if b > a:
            out.append(Segment(round(a, 4), round(b, 4)))
    return out


@dataclass
class RefineResult:
    keep: list[Segment]
    removed: list[Segment]
    words: list[Word]
    stats: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "keep": [s.to_dict() for s in self.keep],
            "removed": [s.to_dict() for s in self.removed],
            "words": [w.to_dict() for w in self.words],
            "stats": dict(self.stats),
        }


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _union(intervals: list[tuple[float, float]], gap: float = 0.0) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(intervals):
        if b <= a:
            continue
        if out and a - out[-1][1] <= gap + _EPS:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _complement(keep: list[Segment], duration: float) -> list[Segment]:
    removed: list[Segment] = []
    t = 0.0
    for s in keep:
        if s.start - t > _EPS:
            removed.append(Segment(t, s.start))
        t = max(t, s.end)
    if duration - t > _EPS:
        removed.append(Segment(t, duration))
    return removed


def _stats(speech, keep, removed, words_in, words_out) -> dict:
    return {
        "speech_segments": len(speech),
        "kept_segments": len(keep),
        "kept_s": round(float(sum(s.duration for s in keep)), 3),
        "removed_s": round(float(sum(s.duration for s in removed)), 3),
        "words_in": words_in,
        "words_kept": len(words_out),
        "words_dropped": words_in - len(words_out),
    }


def refine(speech: list[Segment], words: list[Word], duration: float, cut: CutSettings) -> RefineResult:
    duration = max(0.0, float(duration))
    words_in = len(words)
    params = resolve_cut_params(cut)
    if params is None:
        keep = [Segment(0.0, duration)] if duration > 0 else []
        out_words = [Word(w.text, w.start, w.end, w.prob) for w in words]
        return RefineResult(keep, [], out_words, _stats(speech, keep, [], words_in, out_words))
    if duration <= 0:
        return RefineResult([], [], [], _stats(speech, [], [], words_in, []))

    pad = params["speech_pad_ms"] / 1000.0
    min_gap = max(params["min_silence_ms"] / 1000.0, ALWAYS_MERGE_GAP_S)
    min_seg = params["min_segment_ms"] / 1000.0

    vad = sorted(
        (Segment(max(0.0, s.start), min(duration, s.end)) for s in speech if min(duration, s.end) > max(0.0, s.start)),
        key=lambda s: s.start,
    )

    # 2. whisper boundary artifacts (e.g. first word stretched back to 0.0). faster-whisper's VAD segments already
    #    include the pad, so the voice starts ~one pad after seg.start and ends ~one pad before seg.end: a stretched
    #    word is moved there (caption in sync with the voice) and the keep still starts at the padded seg.start.
    fixed: list[Word] = []
    for w in sorted(words, key=lambda w: (w.start, w.end)):
        start = min(max(0.0, w.start), duration)
        end = min(max(start, w.end), duration)
        length = end - start
        hits = [s for s in vad if _overlap(start, end, s.start, s.end) > 0]
        if hits and length > FIX_MIN_WORD_S:
            lo = min(s.start for s in hits)
            hi = max(s.end for s in hits)
            min_len = min(FIX_KEEP_S, hi - lo)
            if start < lo - _EPS:
                start = max(lo, min(lo + pad, end - min_len))
            if end > hi + _EPS:
                end = min(hi, max(hi - pad, start + min_len))
            if end - start < min_len:  # stretched on both sides of a speech segment shorter than the pad
                start = max(lo, min(start, hi - min_len))
                end = min(hi, start + min_len)
        fixed.append(Word(w.text, start, end, w.prob))

    # 3. spoken / quiet / hallucinated
    kept_words: list[Word] = []
    for w in fixed:
        length = w.end - w.start
        if length <= _EPS:
            spoken = any(s.start - _EPS <= w.start <= s.end + _EPS for s in vad)
        else:
            ov = sum(_overlap(w.start, w.end, s.start, s.end) for s in vad)
            spoken = ov + _EPS >= SPOKEN_MIN_OVERLAP_S or ov + _EPS >= SPOKEN_MIN_FRACTION * length
        if spoken or w.prob >= QUIET_WORD_MIN_PROB:
            kept_words.append(w)

    def has_word(a: float, b: float) -> bool:
        for w in kept_words:
            if w.end - w.start <= _EPS:
                if a - _EPS <= w.start <= b + _EPS:
                    return True
            elif _overlap(a, b, w.start, w.end) > 0:
                return True
        return False

    # 4. union of VAD speech and padded words (words are never split)
    spans = [(s.start, s.end) for s in vad]
    spans += [(max(0.0, w.start - WORD_PAD_S), min(duration, w.end + WORD_PAD_S)) for w in kept_words]
    intervals = _union(spans)

    # 5. VAD-only blips without words
    if not cut.keep_unmatched_speech:
        intervals = [iv for iv in intervals if has_word(iv[0], iv[1]) or iv[1] - iv[0] >= UNMATCHED_MAX_S - _EPS]

    # 6. merge small gaps, drop tiny wordless pieces
    intervals = _union([(a, b) for a, b in intervals], gap=min_gap - 2 * _EPS)
    intervals = [iv for iv in intervals if iv[1] - iv[0] >= min_seg - _EPS or has_word(iv[0], iv[1])]

    # 7. clamp and complement
    keep: list[Segment] = []
    for a, b in intervals:
        a, b = max(0.0, a), min(duration, b)
        if b > a:
            keep.append(Segment(round(a, 4), round(b, 4)))
    if keep:
        if keep[0].start < MIN_REMOVED_GAP_S:
            keep[0] = Segment(0.0, keep[0].end)
        if duration - keep[-1].end < MIN_REMOVED_GAP_S:
            keep[-1] = Segment(keep[-1].start, duration)
    removed = _complement(keep, duration)
    kept_words.sort(key=lambda w: (w.start, w.end))
    return RefineResult(keep, removed, kept_words, _stats(speech, keep, removed, words_in, kept_words))
