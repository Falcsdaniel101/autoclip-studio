"""Audio preparation: one aligned, optionally denoised WAV pair per take (48 kHz stereo for the
render, 16 kHz mono for VAD/ASR). The video stream is never touched here."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Callable

from .errors import Cancelled, ProcessingError, TakeCutError
from .events import null_log
from .ffmpeg_utils import CREATE_NO_WINDOW, CancelToken, ffprobe_json, run_ffmpeg
from .models import AudioSettings, TakeInfo
from .paths import models_dir

SR_RENDER = 48000
SR_ASR = 16000

# Algorithmic latency (samples at 48 kHz) removed after the chain so speech stays in sync with the video.
_LATENCY_48K = {"afftdn": 1200, "arnndn": 480}

_CHAINS = {
    "light": "highpass=f=60,afftdn=nr=10:nf=-40:tn=1",
    "medium": "highpass=f=70,afftdn=nr=16:nf=-38:tn=1",
    "strong": "highpass=f=80,afftdn=nr=24:nf=-35:tn=1",
}


def _graph_value(v: str) -> str:
    lvl1 = re.sub(r"([\\':])", r"\\\1", v)
    return re.sub(r"([\\'\[\],;])", r"\\\1", lvl1)


def rnnoise_model() -> Path | None:
    d = models_dir() / "rnnoise"
    if not d.is_dir():
        return None
    for p in sorted(d.iterdir(), key=lambda x: x.name.lower()):
        if p.is_file() and p.suffix.lower() == ".rnnn" and p.stat().st_size > 0:
            return p
    return None


def audio_filter_chain(audio: AudioSettings) -> str:
    """Denoise chain for a -filter_complex. arnndn's model path is relative to models_dir()."""
    if not audio.noise_reduction:
        return ""
    strength = audio.noise_strength if audio.noise_strength in _CHAINS else "medium"
    if strength == "strong":
        model = rnnoise_model()
        if model is not None:
            return f"highpass=f=80,arnndn=m={_graph_value('rnnoise/' + model.name)}"
    return _CHAINS[strength]


def _method_of(chain: str) -> str:
    if not chain:
        return "none"
    return "arnndn" if "arnndn" in chain else "afftdn"


def _streams(path: str) -> tuple[dict | None, dict | None]:
    info = ffprobe_json(path)
    video = audio = None
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and video is None and not (s.get("disposition") or {}).get("attached_pic"):
            video = s
        elif s.get("codec_type") == "audio" and audio is None:
            audio = s
    return video, audio


def _start(stream: dict | None) -> float:
    try:
        v = float((stream or {}).get("start_time"))
    except (TypeError, ValueError):
        return 0.0
    return v if v == v else 0.0


def _outputs_graph(src: str, n48: int, n16: int) -> str:
    return (
        f"{src}apad=whole_len={n48},atrim=end_sample={n48},asplit=2[hi][lo];"
        f"[hi]aformat=sample_fmts=s16:sample_rates={SR_RENDER}:channel_layouts=stereo[o48];"
        f"[lo]pan=mono|c0=0.5*c0+0.5*c1,aresample={SR_ASR},apad=whole_len={n16},atrim=end_sample={n16},"
        f"aformat=sample_fmts=s16:sample_rates={SR_ASR}:channel_layouts=mono[o16]"
    )


def _out_args(tmp48: Path, tmp16: Path) -> list[str]:
    return [
        "-map", "[o48]", "-c:a", "pcm_s16le", "-ar", str(SR_RENDER), "-ac", "2", "-f", "wav", str(tmp48),
        "-map", "[o16]", "-c:a", "pcm_s16le", "-ar", str(SR_ASR), "-ac", "1", "-f", "wav", str(tmp16),
    ]


def _tmp(p: Path) -> Path:
    return p.with_name(f"{p.stem}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}{p.suffix}")


def _replace(src: Path, dst: Path, attempts: int = 50) -> None:
    last_exc: BaseException | None = None
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.06 if i < 10 else (0.14 if i < 30 else 0.25))
        except OSError as exc:
            if getattr(exc, "winerror", None) in (5, 32, 33):
                last_exc = exc
                time.sleep(0.06 if i < 10 else (0.14 if i < 30 else 0.25))
            else:
                raise
    try:
        shutil.copy2(src, dst)
        _cleanup(src)
        return
    except Exception:
        if last_exc is not None:
            raise last_exc
        raise


def _cleanup(*paths: Path) -> None:
    for p in paths:
        for i in range(6):
            try:
                p.unlink()
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if i == 5:
                    break
                time.sleep(0.08 * (i + 1))
            except OSError:
                break


def chain_latency_samples(chain: str) -> int:
    return sum(n for name, n in _LATENCY_48K.items() if re.search(rf"(^|,){name}=", chain or ""))


def _aligned_source(chain: str, offset: float, channels: int) -> str:
    # async + first_pts: timestamp gaps (dropped buffers of wireless mics, encoder underruns) become silence instead of
    # being joined up, so every word after a dropout stays on the lips
    parts = ["asetpts=PTS-STARTPTS", f"aresample={SR_RENDER}:async=1:min_hard_comp=0.01:first_pts=0"]
    if channels == 1:
        parts.append("pan=stereo|c0=c0|c1=c0")
    else:
        parts.append("aformat=channel_layouts=stereo")
    if chain:
        parts.append(chain)
        latency = chain_latency_samples(chain)
        if latency:
            parts.append(f"atrim=start_sample={latency}")
    if offset > 0.0005:
        parts.append(f"adelay=delays={int(round(offset * SR_RENDER))}S:all=1")
    elif offset < -0.0005:
        parts.append(f"atrim=start_sample={int(round(-offset * SR_RENDER))}")
    parts.append("asetpts=N/SR/TB")
    return "[0:a:0]" + ",".join(parts) + ","


def _run_two_outputs(inputs: list[str], graph: str, out48: Path, out16: Path, *, duration: float,
                     cancel: CancelToken | None, log: Callable, what: str) -> None:
    tmp48, tmp16 = _tmp(out48), _tmp(out16)
    args = [*inputs, "-filter_complex", graph, *_out_args(tmp48, tmp16)]
    try:
        run_ffmpeg(args, cwd=models_dir(), duration=duration, cancel=cancel, log=log, what=what)
        for t in (tmp48, tmp16):
            if not t.exists() or t.stat().st_size <= 44:
                raise ProcessingError(f"{what}: arquivo de áudio vazio", code="audio_empty")
        _replace(tmp48, out48)
        _replace(tmp16, out16)
    except BaseException:
        _cleanup(tmp48, tmp16)
        raise


def _win_kill_job(pid_handle: int) -> int | None:
    """Windows job object that holds the process and every child it starts; closing it kills them all."""
    import ctypes
    from ctypes import wintypes

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", ctypes.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = EXTENDED()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and k32.AssignProcessToJobObject(job, pid_handle)):
        k32.CloseHandle(job)
        return None
    return job


class _ProcessTree:
    """A child process plus everything it spawns (deep-filter is often a .bat/.cmd wrapper). Registered with the
    CancelToken, so a cancel kills the whole tree at once instead of only the wrapper."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._job = None
        if os.name == "nt":
            try:
                self._job = _win_kill_job(int(proc._handle))  # type: ignore[attr-defined]
            except (OSError, AttributeError, ValueError):
                self._job = None

    def kill(self) -> None:
        try:
            if self._job is not None:
                import ctypes

                ctypes.WinDLL("kernel32").TerminateJobObject(ctypes.c_void_p(self._job), 1)
            elif os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)], capture_output=True,
                               creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL, timeout=10)
            else:
                os.killpg(self.proc.pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            self.proc.kill()
        except OSError:
            pass

    def close(self) -> None:
        if self._job is not None:
            import ctypes

            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self._job))  # kills leftovers
            self._job = None


def run_tree(cmd: list[str], *, timeout: float, cancel: CancelToken | None = None) -> tuple[int, str]:
    """Run an external tool; cancel or timeout kill it and its children right away. Returns (code, output tail)."""
    kw: dict = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "text": True,
                "encoding": "utf-8", "errors": "replace"}
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    if cancel:
        cancel.check()
    proc = subprocess.Popen([str(c) for c in cmd], **kw)
    tree = _ProcessTree(proc)
    tail: deque[str] = deque(maxlen=40)

    def drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            tail.append(line.rstrip())

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    if cancel:
        cancel.register(tree)  # type: ignore[arg-type]
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                rc = proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            if cancel and cancel.cancelled:
                tree.kill()
                raise Cancelled()
            if time.monotonic() > deadline:
                tree.kill()
                raise ProcessingError(f"DeepFilterNet excedeu o tempo limite ({timeout:.0f} s)", code="deepfilter_timeout")
    finally:
        if cancel:
            cancel.unregister(tree)  # type: ignore[arg-type]
        tree.close()
    reader.join(timeout=2)
    if cancel:
        cancel.check()
    return rc, "\n".join(tail)


def _deepfilter(raw_wav: Path, exe: str, out_dir: Path, timeout: float, cancel: CancelToken | None) -> Path:
    if cancel:
        cancel.check()
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    rc, output = run_tree([exe, "-o", str(out_dir), str(raw_wav)], timeout=timeout, cancel=cancel)
    if rc != 0:
        raise ProcessingError(f"DeepFilterNet terminou com código {rc}", code="deepfilter", detail=output.strip()[-300:])
    wavs = [p for p in out_dir.glob("*.wav") if p.stat().st_size > 44 and p.stat().st_mtime >= t0 - 2]
    if not wavs:
        raise ProcessingError("DeepFilterNet não gerou o arquivo de saída", code="deepfilter")
    wavs.sort(key=lambda p: (p.stem != raw_wav.stem, -p.stat().st_mtime))
    return wavs[0]


def prepare_audio(take: TakeInfo, out48: Path, out16: Path, audio: AudioSettings, *, deepfilter_path: str = "",
                  cancel: CancelToken | None = None, log: Callable = null_log) -> dict:
    out48 = Path(out48).resolve()
    out16 = Path(out16).resolve()
    out48.parent.mkdir(parents=True, exist_ok=True)
    out16.parent.mkdir(parents=True, exist_ok=True)
    name = Path(take.path).name
    duration = max(0.04, float(take.duration))
    n48 = max(1, int(round(duration * SR_RENDER)))
    n16 = max(1, int(round(duration * SR_ASR)))
    if cancel:
        cancel.check()

    vstream, astream = (None, None)
    if take.has_audio:
        vstream, astream = _streams(take.path)
    if astream is None:
        log(f"{name}: o vídeo não tem faixa de áudio — usando silêncio.", "warn")
        graph = _outputs_graph(f"anullsrc=r={SR_RENDER}:cl=stereo,", n48, n16)
        _run_two_outputs([], graph, out48, out16, duration=duration, cancel=cancel, log=log,
                         what=f"Áudio de {name}")
        return {"filter": "", "method": "silence", "offset_s": 0.0}

    offset = _start(astream) - _start(vstream) if vstream is not None else 0.0
    if abs(offset) > 0.0005:
        log(f"{name}: compensando defasagem de áudio/vídeo de {offset * 1000:+.0f} ms.", "debug")
    try:
        channels = int(astream.get("channels") or 2)
    except (TypeError, ValueError):
        channels = 2
    chain = audio_filter_chain(audio)
    src_in = ["-i", str(Path(take.path).resolve())]

    if deepfilter_path and audio.noise_reduction and audio.noise_strength == "strong":
        work = out48.parent / f"_df_{out48.stem}"
        try:
            work.mkdir(parents=True, exist_ok=True)
            raw = work / f"{out48.stem}_raw.wav"
            raw_graph = _aligned_source("", offset, channels) + (
                f"apad=whole_len={n48},atrim=end_sample={n48},aformat=sample_fmts=s16:sample_rates={SR_RENDER}:"
                f"channel_layouts=stereo[o48]")
            run_ffmpeg([*src_in, "-filter_complex", raw_graph, "-map", "[o48]", "-c:a", "pcm_s16le", "-f", "wav",
                        str(raw)], cwd=models_dir(), duration=duration, cancel=cancel, log=log,
                       what=f"Áudio de {name}")
            log(f"{name}: aplicando DeepFilterNet…", "info")
            cleaned = _deepfilter(raw, deepfilter_path, work / "out", max(120.0, duration * 20), cancel)
            graph = _outputs_graph("[0:a:0]asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,"
                                   "highpass=f=80,", n48, n16)
            _run_two_outputs(["-i", str(cleaned)], graph, out48, out16, duration=duration, cancel=cancel, log=log,
                             what=f"Áudio de {name}")
            return {"filter": "deepfilter,highpass=f=80", "method": "deepfilter", "offset_s": round(offset, 4)}
        except Cancelled:
            raise
        except (TakeCutError, OSError, ValueError) as e:
            msg = getattr(e, "message", None) or str(e)
            log(f"{name}: DeepFilterNet falhou ({msg}); usando a redução de ruído do FFmpeg.", "warn")
        except Exception as e:  # subprocess errors (missing executable, timeout)
            log(f"{name}: DeepFilterNet indisponível ({type(e).__name__}: {e}); usando a redução de ruído do FFmpeg.",
                "warn")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    graph = _outputs_graph(_aligned_source(chain, offset, channels), n48, n16)
    _run_two_outputs(src_in, graph, out48, out16, duration=duration, cancel=cancel, log=log, what=f"Áudio de {name}")
    return {"filter": chain, "method": _method_of(chain), "offset_s": round(offset, 4)}
