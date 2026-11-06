"""Scenes without speech that must stay in the edit ("Preservar cena (não remover)").

Two sources, both applied AFTER the silence cut (vad.refine) decided what to remove, so the speech cut itself never
changes; they only put back, into a take's keep list, the removed parts that are protected:

  * manual: the person marks a whole take or a time range of it (FolderItem.preserve). Beats every automatic rule.
  * automatic: a visual check of the take's frames finds cards (a flat background with text or a logo: a black screen
    with a sentence, a CTA) and still images held on screen. A removed pause that overlaps one is put back.

The visual check is local and deterministic: ffmpeg decodes SAMPLE_FPS small grey frames and each one is measured
with numpy (no OCR model, nothing downloaded). Camera footage of a person pausing is neither a card (its tones spread
over the whole histogram) nor a still image (it moves and has sensor noise), so pauses are still removed as before."""
from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from .errors import Cancelled, FFmpegError, InputError
from .events import null_log
from .ffmpeg_utils import CREATE_NO_WINDOW, CancelToken, ffmpeg
from .models import Segment, TakeInfo, stable_hash

VISUAL_VERSION = 2
PROTECT_VERSION = 2  # the rules of protect(): part of the cut cache key, so a change here redoes the cuts
SAMPLE_FPS = 5.0
ANALYSIS_LONG_SIDE = 480

# frame labels (calibrated on camera takes, AI-generated takes and synthetic cards: tests/test_scenes.py)
EDGE_STEP = 40  # luminance step between neighbour pixels that counts as a sharp edge
BLANK_MAX_EDGE = 0.0008  # fewer sharp edges than this: an empty screen (black, a solid colour, a smooth gradient)
CARD_MIN_BG = 0.55  # a card's background (the dominant tone) covers at least this much of the frame
CARD_MIN_FG = 0.003
CARD_MAX_FG = 0.45
CARD_MIN_PEAK = 0.22  # share of the foreground that is one tone (the text/logo colour; thin text is mostly anti-aliasing)
CARD_MIN_CONTRAST = 48
CARD_MIN_EDGE = 0.0015
# text is many thin strokes: lots of edge for little area. A person lit in the dark is one big blob with few edges
CARD_MIN_EDGE_PER_FG = 0.1
STILL_MAX_DIFF = 0.6  # mean luminance change from the previous sample
STILL_MAX_MOVED = 0.002  # share of pixels that changed by more than STILL_MOVED_STEP
STILL_MOVED_STEP = 10

MIN_TEXT_S = 0.4  # a card must be on screen this long to count as a scene
MIN_STILL_S = 1.2  # a still image must hold this long (a person who freezes for a moment is not a still image)
MIN_RESTORE_S = 0.3  # a protected part of a pause shorter than this is not put back
EDGE_SNAP_S = 0.01  # = vad.MIN_REMOVED_GAP_S
_EPS = 1e-6


# ---------------------------------------------------------------- data


@dataclass
class VisualScene:
    start: float
    end: float
    kind: str  # "text" (card with text/logo) | "still" (still image held on screen)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        return {"start": round(self.start, 3), "end": round(self.end, 3), "kind": self.kind}

    @classmethod
    def from_dict(cls, d: dict) -> "VisualScene":
        kind = d.get("kind")
        return cls(float(d["start"]), float(d["end"]), kind if kind in ("text", "still") else "text")


@dataclass
class VisualScan:
    scenes: list[VisualScene]
    samples: int
    fps: float = SAMPLE_FPS

    def to_dict(self) -> dict:
        return {"version": VISUAL_VERSION, "fps": self.fps, "samples": self.samples,
                "scenes": [s.to_dict() for s in self.scenes]}

    @classmethod
    def from_dict(cls, d: Any) -> "VisualScan | None":
        if not isinstance(d, dict) or d.get("version") != VISUAL_VERSION or not isinstance(d.get("scenes"), list):
            return None
        try:
            scenes = [VisualScene.from_dict(s) for s in d["scenes"]]
            return cls(scenes, int(d.get("samples") or 0), float(d.get("fps") or SAMPLE_FPS))
        except (KeyError, TypeError, ValueError):
            return None


@dataclass
class ProtectResult:
    keep: list[Segment]
    removed: list[Segment]
    preserved: list[dict] = field(default_factory=list)  # what was put back: start, end, source, kind, added_s

    @property
    def added_s(self) -> float:
        return round(sum(float(p.get("added_s") or 0.0) for p in self.preserved), 3)


# ---------------------------------------------------------------- frame measurement


def frame_features(g: np.ndarray, prev: np.ndarray | None = None) -> dict:
    """Measures of one grey frame (uint8, H x W) and its change from the previous sample."""
    g = np.asarray(g, dtype=np.uint8)
    n = max(1, g.size)
    hist = np.bincount((g >> 3).ravel(), minlength=32).astype(np.float64)
    b = int(hist.argmax())
    lo, hi = max(0, b - 1), min(31, b + 1)
    bg = float(hist[lo:hi + 1].sum() / n)
    fgh = hist.copy()
    fgh[lo:hi + 1] = 0.0
    fgn = float(fgh.sum())
    peak, contrast = 0.0, 0
    if fgn > 0:
        win = np.convolve(fgh, np.ones(3), mode="same")
        c = int(win.argmax())
        peak = float(win[c] / fgn)
        contrast = abs(c - b) * 8
    gi = g.astype(np.int16)
    dx = np.abs(np.diff(gi, axis=1)) > EDGE_STEP
    dy = np.abs(np.diff(gi, axis=0)) > EDGE_STEP
    edge = float((dx.sum() + dy.sum()) / (2.0 * n))
    diff = moved = None
    if prev is not None and prev.shape == g.shape:
        d = np.abs(gi - prev.astype(np.int16))
        diff = float(d.mean())
        moved = float((d > STILL_MOVED_STEP).mean())
    return {"bg": bg, "fg": fgn / n, "peak": peak, "contrast": contrast, "edge": edge, "diff": diff, "moved": moved}


def is_blank(f: dict) -> bool:
    return f["edge"] < BLANK_MAX_EDGE


def is_card(f: dict) -> bool:
    return (f["bg"] >= CARD_MIN_BG and CARD_MIN_FG <= f["fg"] <= CARD_MAX_FG and f["peak"] >= CARD_MIN_PEAK
            and f["contrast"] >= CARD_MIN_CONTRAST and f["edge"] >= CARD_MIN_EDGE
            and f["edge"] >= CARD_MIN_EDGE_PER_FG * f["fg"])


def is_still_pair(f: dict) -> bool:
    """This sample shows the same picture as the previous one (and it is not an empty screen)."""
    return (f["diff"] is not None and f["diff"] < STILL_MAX_DIFF and f["moved"] < STILL_MAX_MOVED
            and not is_blank(f))


def scenes_from_features(feats: list[dict], fps: float, duration: float) -> list[VisualScene]:
    """Runs of card frames (kind "text") and of identical non-empty frames (kind "still")."""
    n = len(feats)
    if not n or fps <= 0:
        return []
    card = [is_card(f) for f in feats]
    still = [False] * n
    for i in range(1, n):
        if is_still_pair(feats[i]) and not is_blank(feats[i - 1]):
            still[i] = still[i - 1] = True
    # one odd sample between two card samples (a flash, a frame mid-animation) does not split the card
    for i in range(1, n - 1):
        if not card[i] and card[i - 1] and card[i + 1] and not is_blank(feats[i]):
            card[i] = True
    half = 0.5 / fps
    scenes: list[VisualScene] = []
    i = 0
    while i < n:
        if not (card[i] or still[i]):
            i += 1
            continue
        j = i
        while j + 1 < n and (card[j + 1] or still[j + 1]):
            j += 1
        cards = sum(card[i:j + 1])
        kind = "text" if cards * 2 >= (j - i + 1) else "still"
        # a run that reaches the first/last sample reaches the start/end of the take (no sliver left to cut)
        start = 0.0 if i == 0 else max(0.0, i / fps - half)
        if duration > 0:
            end = duration if j == n - 1 else min(duration, j / fps + half)
        else:
            end = j / fps + half
        if end - start >= (MIN_TEXT_S if kind == "text" else MIN_STILL_S) - _EPS:
            scenes.append(VisualScene(round(start, 3), round(end, 3), kind))
        i = j + 1
    return scenes


# ---------------------------------------------------------------- decoding


def analysis_size(info: TakeInfo) -> tuple[int, int]:
    w, h = max(2, int(info.width or 0)), max(2, int(info.height or 0))
    k = ANALYSIS_LONG_SIDE / float(max(w, h))
    k = min(1.0, k)
    return max(16, int(round(w * k / 2)) * 2), max(16, int(round(h * k / 2)) * 2)


def iter_frames(path: str | Path, size: tuple[int, int], *, fps: float = SAMPLE_FPS, cancel: CancelToken | None = None,
                log: Callable[..., None] = null_log) -> Iterable[np.ndarray]:
    """Grey frames of the video at `fps`, scaled to `size` (display orientation), straight from an ffmpeg pipe."""
    w, h = size
    frame_bytes = w * h
    cmd = [ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-skip_loop_filter", "all",
           "-i", str(Path(path).resolve()), "-map", "0:v:0", "-an", "-sn",
           "-vf", f"fps={fps:g},scale={w}:{h}:flags=area,format=gray", "-f", "rawvideo", "-"]
    log("$ " + " ".join(cmd[:3]) + " … (análise visual)", "debug")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            creationflags=CREATE_NO_WINDOW)
    if cancel:
        cancel.register(proc)
    err: list[bytes] = []
    t = threading.Thread(target=lambda: err.append(proc.stderr.read() if proc.stderr else b""), daemon=True)
    t.start()
    try:
        assert proc.stdout is not None
        while True:
            buf = proc.stdout.read(frame_bytes)
            if not buf or len(buf) < frame_bytes:
                break
            yield np.frombuffer(buf, dtype=np.uint8).reshape(h, w)
        rc = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if cancel:
            cancel.unregister(proc)
        t.join(timeout=5)
    if cancel and cancel.cancelled:
        raise Cancelled()
    if rc != 0:
        tail = (err[0] if err else b"").decode("utf-8", "replace")[-1500:]
        raise FFmpegError(f"Análise visual de {Path(path).name} falhou (código {rc})", returncode=rc, stderr_tail=tail)


def scan_key(info: TakeInfo) -> str:
    """Cache key of a take's visual check (visual.json in its take cache): the file and the analysis version."""
    return stable_hash({"v": VISUAL_VERSION, "fp": info.fingerprint(), "dur": round(float(info.duration or 0.0), 3),
                        "fps": SAMPLE_FPS, "side": ANALYSIS_LONG_SIDE})


def analyze_take(path: str | Path, info: TakeInfo, *, cancel: CancelToken | None = None,
                 log: Callable[..., None] = null_log) -> VisualScan:
    p = Path(path)
    if not p.is_file():
        raise InputError(f"Vídeo não encontrado: {p.name}", code="take_missing")
    feats: list[dict] = []
    prev = None
    for g in iter_frames(p, analysis_size(info), cancel=cancel, log=log):
        if cancel:
            cancel.check()
        feats.append(frame_features(g, prev))
        prev = g
    return VisualScan(scenes_from_features(feats, SAMPLE_FPS, float(info.duration or 0.0)), len(feats))


def frame_png(path: str | Path, at_s: float, width: int = 200) -> bytes:
    """One small PNG of the take at `at_s` (the review list shows it next to each protected scene)."""
    width = max(32, min(640, int(width)))
    cmd = [ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{max(0.0, float(at_s)):.3f}",
           "-i", str(Path(path).resolve()), "-map", "0:v:0", "-frames:v", "1",
           "-vf", f"scale={width}:-2:flags=bilinear", "-f", "image2pipe", "-vcodec", "png", "-"]
    cp = subprocess.run(cmd, capture_output=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
    if cp.returncode != 0 or not cp.stdout:
        raise FFmpegError(f"Não foi possível ler um quadro de {Path(path).name}",
                          stderr_tail=cp.stderr.decode("utf-8", "replace")[-800:])
    return cp.stdout


# ---------------------------------------------------------------- manual protection


def manual_spans(entries: list[dict], take_name: str, duration: float) -> list[tuple[Segment, str]]:
    """The protected spans of one take, in its own time: (segment, "take" | "range")."""
    out = []
    dur = max(0.0, float(duration))
    for e in entries or []:
        if str(e.get("take", "")).casefold() != str(take_name).casefold():
            continue
        a = e.get("start")
        b = e.get("end")
        whole = a is None and b is None
        a = 0.0 if a is None else min(max(0.0, float(a)), dur)
        b = dur if b is None else min(max(0.0, float(b)), dur)
        if b - a > _EPS:
            out.append((Segment(a, b), "take" if whole else "range"))
    return out


# ---------------------------------------------------------------- applying the protection


def _union(spans: list[tuple[float, float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(spans):
        if b - a <= _EPS:
            continue
        if out and a <= out[-1][1] + 1e-3:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _covered(a: float, b: float, spans: list[list[float]]) -> float:
    """Length of [a, b] already inside `spans` (a union: no overlaps)."""
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


def protect(keep: list[Segment], removed: list[Segment], duration: float, *,
            manual: list[tuple[Segment, str]] = (), scenes: list[VisualScene] = ()) -> ProtectResult:
    """Put the protected parts of the removed silence back into `keep`. Manual spans come back whole; a visual scene
    only where it overlaps a removed pause, and only when that overlap is at least MIN_RESTORE_S (a pause that just
    touches a card stays cut). Speech the cut kept is never touched: keep only grows."""
    dur = max(0.0, float(duration))
    wanted: list[tuple[float, float, str, str]] = []
    for seg, kind in manual:
        a, b = max(0.0, seg.start), min(dur, seg.end)
        if b - a > _EPS:
            wanted.append((a, b, "manual", kind))
    for r in removed:
        for sc in scenes:
            a, b = max(r.start, sc.start, 0.0), min(r.end, sc.end, dur)
            if b - a >= MIN_RESTORE_S - _EPS:
                wanted.append((a, b, "auto", sc.kind))
    if not wanted:
        return ProtectResult(list(keep), list(removed), [])
    # added_s = what each protection put back that nothing before it kept (the speech cut, then the manual marks,
    # then the visual check): a scene marked by hand and also detected is counted once, as manual
    preserved = []
    cov = _union([(s.start, s.end) for s in keep])
    for source, kind in sorted({(w[2], w[3]) for w in wanted}, key=lambda k: (k[0] != "manual", k[1])):
        for a, b in _union([(w[0], w[1]) for w in wanted if (w[2], w[3]) == (source, kind)]):
            added = (b - a) - _covered(a, b, cov)
            if source == "auto" and added < MIN_RESTORE_S - _EPS:
                continue
            preserved.append({"start": round(a, 3), "end": round(b, 3), "source": source, "kind": kind,
                              "added_s": round(max(0.0, added), 3)})
            cov = _union([(x, y) for x, y in cov] + [(a, b)])
    preserved.sort(key=lambda p: (p["start"], p["end"]))
    spans = [(s.start, s.end) for s in keep] + [(p["start"], p["end"]) for p in preserved]
    merged = _union(spans)
    if merged and merged[0][0] < EDGE_SNAP_S:  # like vad.refine: no sliver left at the start or the end of a take
        merged[0][0] = 0.0
    if merged and dur - merged[-1][1] < EDGE_SNAP_S:
        merged[-1][1] = dur
    new_keep = [Segment(round(max(0.0, a), 4), round(min(dur, b), 4)) for a, b in merged]
    new_removed: list[Segment] = []
    t = 0.0
    for s in new_keep:
        if s.start - t > _EPS:
            new_removed.append(Segment(round(t, 4), s.start))
        t = max(t, s.end)
    if dur - t > _EPS:
        new_removed.append(Segment(round(t, 4), round(dur, 4)))
    return ProtectResult(new_keep, new_removed, preserved)


def clip_guards(preserved: list[dict], keep: list[Segment]) -> list[tuple[float, float]]:
    """Protected spans in the time of the cut clip (keep segments joined): the assembly never lets a transition
    cover them, so a protected scene is seen whole."""
    out = []
    for p in preserved or []:
        a, b = float(p["start"]), float(p["end"])
        acc = 0.0
        ca = cb = None
        for s in sorted(keep, key=lambda s: s.start):
            if ca is None and a <= s.end + _EPS:
                ca = acc + max(0.0, a - s.start)
            if b <= s.end + _EPS:
                cb = acc + max(0.0, min(b, s.end) - s.start)
                break
            acc += s.end - s.start
        if ca is not None and cb is not None and cb - ca > _EPS:
            out.append((round(ca, 4), round(cb, 4)))
    return out
