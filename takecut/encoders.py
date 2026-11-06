"""H.264 encoder detection (real test encodes) and per-encoder argument sets."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .events import null_log
from .ffmpeg_utils import ffmpeg, ffmpeg_version, run_capture
from .paths import config_dir

HW_ORDER = ["h264_nvenc", "h264_amf", "h264_qsv"]
CANDIDATES = ["libx264", "h264_amf", "h264_nvenc", "h264_qsv", "h264_mf"]
TEST_TIMEOUT_S = 20
TIMEOUT_MSG = "tempo limite excedido"
_QUALITIES = ("standard", "high", "max")

_lock = threading.Lock()
_mem: dict[str, dict] = {}


def _q(quality: str) -> int:
    return _QUALITIES.index(quality) if quality in _QUALITIES else 1


def encoder_args(name: str, quality: str, *, fps: int = 30, intermediate: bool = False) -> list[str]:
    if name == "auto":
        name = pick_encoder("auto")
    i = _q(quality)
    gop = str(2 * max(1, int(round(fps or 30))))
    if name == "libx264":
        crf = 16 if intermediate else (23, 20, 17)[i]
        args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf)]
    elif name == "h264_amf":
        qp = str(16 if intermediate else (24, 21, 18)[i])
        args = ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", qp, "-qp_p", qp, "-qp_b", qp]
    elif name == "h264_nvenc":
        cq = 16 if intermediate else (25, 21, 18)[i]
        args = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", str(cq), "-b:v", "0"]
    elif name == "h264_qsv":
        gq = 16 if intermediate else (25, 21, 18)[i]
        args = ["-c:v", "h264_qsv", "-global_quality", str(gq)]
    elif name == "h264_mf":
        br = "24M" if intermediate else ("6M", "10M", "16M")[i]
        args = ["-c:v", "h264_mf", "-b:v", br]
    else:
        raise ValueError(f"encoder desconhecido: {name}")
    # explicit BT.709 limited-range tags: the output never inherits the HDR/BT.2020 labels of whichever clip came first
    tags = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]
    return args + tags + ["-pix_fmt", "yuv420p", "-g", gop]


def final_audio_args() -> list[str]:
    return ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]


def intermediate_audio_args() -> list[str]:
    return ["-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"]


def _test_encoder(exe: str, name: str) -> tuple[bool, str]:
    cmd = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi",
           "-i", "testsrc=duration=0.5:size=320x240:rate=30",
           *encoder_args(name, "standard", fps=30), "-f", "null", "-"]
    try:
        cp = run_capture(cmd, timeout=TEST_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, TIMEOUT_MSG
    except OSError as e:
        return False, str(e)
    if cp.returncode == 0:
        return True, ""
    lines = [ln for ln in (cp.stderr or "").splitlines() if ln.strip()]
    return False, (lines[0] if lines else f"código {cp.returncode}")[:300]


def _cache_path():
    return config_dir() / "encoders.json"


def _read_cache(key: str) -> dict | None:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    res = data.get("encoders") if isinstance(data, dict) and data.get("key") == key else None
    if not isinstance(res, dict) or any(not isinstance(res.get(n), bool) for n in CANDIDATES):
        return None
    return data


def detect_encoders(force: bool = False, *, log=null_log) -> dict[str, bool]:
    with _lock:
        exe = ffmpeg()
        if not force and exe in _mem:
            return dict(_mem[exe]["encoders"])
        key = f"{ffmpeg_version()}|{os.path.normcase(exe)}"
        data = None if force else _read_cache(key)
        if data is None:
            with ThreadPoolExecutor(max_workers=len(CANDIDATES)) as pool:
                results = dict(zip(CANDIDATES, pool.map(lambda n: _test_encoder(exe, n), CANDIDATES)))
            data = {
                "key": key,
                "tested": time.time(),
                "encoders": {n: ok for n, (ok, _err) in results.items()},
                "errors": {n: err for n, (ok, err) in results.items() if not ok},
            }
            ok_list = ", ".join(n for n in CANDIDATES if data["encoders"][n]) or "nenhum"
            log(f"Encoders de vídeo disponíveis: {ok_list}", "info")
            # A timeout may be transient (machine under load): keep that result in memory only.
            if not any(err == TIMEOUT_MSG for _ok, err in results.values()):
                try:
                    path = _cache_path()
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                    os.replace(tmp, path)
                except OSError:
                    pass
        _mem[exe] = data
        return dict(data["encoders"])


def encoder_errors() -> dict[str, str]:
    detect_encoders()
    with _lock:
        data = _mem.get(ffmpeg()) or {}
        return dict(data.get("errors") or {})


def reset_cache() -> None:
    with _lock:
        _mem.clear()


def pick_encoder(preference: str, available: dict[str, bool] | None = None) -> str:
    pref = preference or "auto"
    avail = available if available is not None else detect_encoders()
    if pref == "auto":
        for name in HW_ORDER:
            if avail.get(name):
                return name
        return "libx264"
    if pref in CANDIDATES and avail.get(pref):
        return pref
    return "libx264"
