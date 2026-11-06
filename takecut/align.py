"""Precise word timing: CTC forced alignment of the transcript + acoustic onset refinement.

Whisper's word timestamps are systematically early (median ~150 ms, up to >1 s after pauses on `base`). We keep
Whisper's WORDS (never change the text) and only re-time them:

1. wav2vec2 (English, Apache-2.0, ONNX via onnxruntime) gives per-20 ms character log-probabilities; a Viterbi CTC
   alignment of the transcript's letters finds where each word's letters are spoken.
2. The start of each word is then moved back to the acoustic onset (the level rise right before its first letter),
   never before the end of the previous word.

Languages without an alignment model, a missing model or a failed alignment keep Whisper's timing (unchanged
behaviour). Unalignable tokens (digits, symbols) are placed between their aligned neighbours."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .errors import Cancelled, TranscriptionError
from .events import null_log
from .models import Word
from .paths import models_dir

ALIGN_VERSION = 1
SR = 16000
STRIDE = 320  # wav2vec2 frame = 20 ms
CHUNK_S = 20.0  # emissions computed in windows to bound memory (attention is quadratic in length)
OVERLAP_S = 1.0

REVISION = "a19f851b3d42865797e410752b4c570c871e4825"
MODELS = {
    "en": {
        "id": "wav2vec2-base-960h-q4",
        "repo": "Xenova/wav2vec2-base-960h",
        "license": "Apache-2.0 (facebook/wav2vec2-base-960h)",
        "size_mb": 90,
        "files": {
            "model.onnx": ("onnx/model_q4.onnx", "337db946188e4b3d0b4a2641dc30727a4792f70aeb1750f65a20fae471f9f217"),
            "vocab.json": ("vocab.json", "4178db26b3c7570f6a47f14ac6a1c7b32950b8c2800fb097287e53776934f1c5"),
        },
    },
}

_lock = threading.Lock()
_sessions: dict[str, tuple] = {}


def lang_key(language: str) -> str:
    return (language or "").split("-")[0].lower()


def supported(language: str) -> bool:
    return lang_key(language) in MODELS


def model_dir(language: str) -> Path:
    shared = os.environ.get("AUTOCLIP_ALIGNER_DIR", "").strip()  # read-only shared install (tests, portable setups)
    base = Path(shared) if shared else models_dir() / "aligner"
    return base / MODELS[lang_key(language)]["id"]


def can_download() -> bool:
    return not os.environ.get("AUTOCLIP_ALIGNER_DIR", "").strip()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_installed(language: str) -> bool:
    if not supported(language):
        return False
    d = model_dir(language)
    marker = d / "verified.json"
    return marker.exists() and all((d / name).exists() for name in MODELS[lang_key(language)]["files"])


def status() -> dict:
    return {k: {"id": m["id"], "size_mb": m["size_mb"], "license": m["license"], "installed": is_installed(k)}
            for k, m in MODELS.items()}


def download(language: str, *, log: Callable = null_log, cancel=None) -> Path:
    """Download + verify (SHA-256) the alignment model for `language` into models_dir()/aligner."""
    import httpx

    spec = MODELS[lang_key(language)]
    d = model_dir(language)
    d.mkdir(parents=True, exist_ok=True)
    log(f"Baixando o modelo de alinhamento de palavras ({spec['size_mb']} MB, {spec['license']})…")
    for name, (remote, sha) in spec["files"].items():
        target = d / name
        if target.exists() and _sha256(target) == sha:
            continue
        url = f"https://huggingface.co/{spec['repo']}/resolve/{REVISION}/{remote}"
        tmp = target.with_suffix(target.suffix + ".part")
        try:
            with httpx.stream("GET", url, follow_redirects=True, timeout=httpx.Timeout(60.0, read=120.0)) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        if cancel is not None:
                            cancel.check()
                        f.write(chunk)
        except Cancelled:
            tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            raise TranscriptionError(f"Não foi possível baixar o modelo de alinhamento: {exc}", code="align_download",
                                     retryable=True) from exc
        if _sha256(tmp) != sha:
            tmp.unlink(missing_ok=True)
            raise TranscriptionError("O modelo de alinhamento baixado está corrompido (hash diferente).",
                                     code="align_download", retryable=True)
        tmp.replace(target)
    (d / "verified.json").write_text(json.dumps({"id": spec["id"], "revision": REVISION, "verified": time.time()}),
                                     encoding="utf-8")
    log("Modelo de alinhamento pronto.", "success")
    return d


def _session(language: str):
    key = lang_key(language)
    with _lock:
        if key in _sessions:
            return _sessions[key]
        import onnxruntime as ort

        d = model_dir(language)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 0
        sess = ort.InferenceSession(str(d / "model.onnx"), sess_options=opts, providers=["CPUExecutionProvider"])
        vocab = json.loads((d / "vocab.json").read_text(encoding="utf-8"))
        _sessions[key] = (sess, vocab)
        return _sessions[key]


def release() -> None:
    with _lock:
        _sessions.clear()


def _emissions(sess, audio: np.ndarray, cancel=None) -> np.ndarray:
    """Log-probabilities [frames, vocab] for the whole take, computed in overlapping windows."""
    name = sess.get_inputs()[0].name
    n = len(audio)
    total = n // STRIDE + 1
    win, hop = int(CHUNK_S * SR), int((CHUNK_S - OVERLAP_S) * SR)
    out = None
    start = 0
    while True:
        if cancel is not None:
            cancel.check()
        seg = audio[start:start + win]
        if len(seg) < 400:
            break
        x = (seg - seg.mean()) / np.sqrt(seg.var() + 1e-7)
        logits = sess.run(None, {name: x[None, :].astype(np.float32)})[0][0]
        m = logits.max(-1, keepdims=True)
        lp = logits - m - np.log(np.exp(logits - m).sum(-1, keepdims=True))
        if out is None:
            out = np.full((total, lp.shape[1]), -1e4, np.float32)
        f0 = start // STRIDE
        keep_from = 0 if start == 0 else int(OVERLAP_S / 2 * SR) // STRIDE
        last = start + win >= n
        keep_to = len(lp) if last else len(lp) - int(OVERLAP_S / 2 * SR) // STRIDE
        rows = slice(f0 + keep_from, min(total, f0 + keep_to))
        out[rows] = lp[keep_from:keep_from + (rows.stop - rows.start)]
        if last:
            break
        start += hop
    return out if out is not None else np.zeros((0, 32), np.float32)


@dataclass
class AlignResult:
    words: list[Word]
    aligned: int
    total: int
    method: str  # "ctc" | "whisper" (fallback)
    reason: str = ""


def _letters(word: str, vocab: dict) -> list[int]:
    return [vocab[c] for c in word.upper() if c in vocab and c != "|"]


def _viterbi(lp: np.ndarray, tokens: list[int], owners: list[int], blank: int) -> dict[int, tuple[int, int, float]]:
    ext, eown = [blank], [-1]
    for t, o in zip(tokens, owners):
        ext += [t, blank]
        eown += [o, -1]
    S, T = len(ext), lp.shape[0]
    if T < (S - 1) // 2 + 1:
        return {}
    ext_a = np.array(ext)
    neg = -1e30
    dp = np.full(S, neg)
    dp[0], dp[1] = lp[0, ext_a[0]], lp[0, ext_a[1]]
    back = np.zeros((T, S), np.uint8)
    skip_ok = np.zeros(S, bool)
    skip_ok[2:] = (ext_a[2:] != blank) & (ext_a[2:] != ext_a[:-2])
    for t in range(1, T):
        adv1 = np.concatenate([[neg], dp[:-1]])
        adv2 = np.where(skip_ok, np.concatenate([[neg, neg], dp[:-2]]), neg)
        best = np.maximum(np.maximum(dp, adv1), adv2)
        back[t] = np.where(best == dp, 0, np.where(best == adv1, 1, 2))
        dp = best + lp[t, ext_a]
    s = S - 1 if dp[S - 1] >= dp[S - 2] else S - 2
    spans: dict[int, list] = {}
    for t in range(T - 1, -1, -1):
        o = eown[s]
        if o >= 0:
            sp = spans.setdefault(o, [t, t, 0.0, 0])
            sp[0] = t
            sp[2] += float(lp[t, ext_a[s]])
            sp[3] += 1
        s -= int(back[t, s])
    return {o: (a, b, score / max(1, n)) for o, (a, b, score, n) in spans.items()}


def _level_db(audio: np.ndarray, hop: int = 160) -> np.ndarray:
    n = len(audio) // hop
    if n <= 0:
        return np.zeros(0)
    return 20 * np.log10(np.sqrt((audio[: n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-6)


def _onset(db: np.ndarray, lo: float, hi: float) -> float | None:
    """First 10 ms frame after the quietest point of [lo, hi] whose level rises 6 dB above it."""
    k0, k1 = max(0, int(lo * 100)), min(len(db), int(hi * 100) + 2)
    if k1 - k0 < 3:
        return None
    seg = db[k0:k1]
    floor = float(seg.min())
    kmin = k0 + int(np.argmin(seg))
    for k in range(kmin, k1):
        if db[k] > floor + 6:
            return k / 100
    return None


MIN_WORD_S = 0.06
LOW_SCORE = -6.0  # mean log-prob per frame below this = the letters were not really found there


def align_words(audio: np.ndarray, words: list[Word], language: str, *, cancel=None, log: Callable = null_log) -> AlignResult:
    """Re-time `words` (same text, same order) against `audio` (16 kHz mono float32)."""
    words = [Word(w.text, float(w.start), float(w.end), w.prob) for w in words]
    if not words:
        return AlignResult(words, 0, 0, "whisper", "sem palavras")
    if not supported(language):
        return AlignResult(words, 0, len(words), "whisper", f"sem modelo de alinhamento para '{language}'")
    if not is_installed(language):
        return AlignResult(words, 0, len(words), "whisper", "modelo de alinhamento não instalado")
    sess, vocab = _session(language)
    lp = _emissions(sess, audio, cancel)
    blank = vocab.get("<pad>", 0)
    tokens, owners = [], []
    for i, w in enumerate(words):
        letters = _letters(w.text, vocab)
        if not letters:
            continue
        if tokens:
            tokens.append(vocab["|"])
            owners.append(-1)
        tokens += letters
        owners += [i] * len(letters)
    if cancel is not None:
        cancel.check()
    spans = _viterbi(lp, tokens, owners, blank) if tokens else {}
    if not spans:
        return AlignResult(words, 0, len(words), "whisper", "alinhamento sem resultado")
    good = {i: sp for i, sp in spans.items() if sp[2] > LOW_SCORE}
    if len(good) < 0.6 * len([1 for w in words if _letters(w.text, vocab)]):
        return AlignResult(words, 0, len(words), "whisper", "transcrição não confere com o áudio")
    db = _level_db(audio)
    dur = len(audio) / SR
    out: list[Word] = []
    prev_end = 0.0
    for i, w in enumerate(words):
        if i in good:
            a, b, _score = good[i]
            start, end = a * STRIDE / SR, (b + 1) * STRIDE / SR
            on = _onset(db, max(prev_end, start - 0.12), start)
            if on is not None and on < start:
                start = on
        else:
            start, end = w.start, w.end
        out.append(Word(w.text, start, end, w.prob))
        if i in good:
            prev_end = end
    # unaligned words (digits, symbols, low score): keep their order between aligned neighbours
    for i, w in enumerate(out):
        if i in good:
            continue
        lo = max((out[j].end for j in range(i) if j in good), default=0.0)
        hi = min((out[j].start for j in range(i + 1, len(out)) if j in good), default=dur)
        if hi - lo < MIN_WORD_S:
            w.start, w.end = lo, min(dur, lo + MIN_WORD_S)
        else:
            w.start = min(max(w.start, lo), hi - MIN_WORD_S)
            w.end = min(max(w.end, w.start + MIN_WORD_S), hi)
    for i, w in enumerate(out):
        w.start = max(0.0, min(w.start, dur))
        if i + 1 < len(out):
            w.end = min(w.end, max(w.start + 0.02, out[i + 1].start))
        w.end = max(w.end, w.start + 0.02)
        w.end = min(w.end, dur)
    return AlignResult(out, len(good), len(words), "ctc")
