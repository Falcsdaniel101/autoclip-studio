"""Locating and running ffmpeg/ffprobe with progress reporting and cancellation."""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from .errors import Cancelled, ConfigError, FFmpegError
from .events import null_log

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_lock = threading.Lock()
_bins: dict[str, tuple[str, str]] = {}


class CancelToken:
    """Cooperative cancellation shared by a job. Killing registered processes makes
    blocking ffmpeg calls return immediately."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._procs: set[subprocess.Popen] = set()
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            procs = list(self._procs)
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass

    def check(self) -> None:
        if self._event.is_set():
            raise Cancelled()

    def register(self, p: subprocess.Popen) -> None:
        with self._lock:
            self._procs.add(p)
        if self._event.is_set():
            try:
                p.kill()
            except OSError:
                pass

    def unregister(self, p: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(p)


def _candidates() -> list[Path]:
    out: list[Path] = []
    from .paths import app_root

    out.append(app_root() / "bin" / "ffmpeg.exe")
    which = shutil.which("ffmpeg")
    if which:
        out.append(Path(which))
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        for p in glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin", "ffmpeg.exe")):
            out.append(Path(p))
        out.append(Path(local) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), r"C:\ffmpeg"):
        out.append(Path(base) / "ffmpeg" / "bin" / "ffmpeg.exe")
        out.append(Path(base) / "bin" / "ffmpeg.exe")
    scoop = Path.home() / "scoop" / "shims" / "ffmpeg.exe"
    out.append(scoop)
    return out


def _tools_at(cand: Path) -> tuple[str, str] | None:
    """(ffmpeg, ffprobe) when `cand` is an existing ffmpeg(.exe) with ffprobe beside it."""
    if cand.name.lower() not in ("ffmpeg", "ffmpeg.exe") or not cand.is_file():
        return None
    probe = cand.with_name("ffprobe" + cand.suffix)
    return (str(cand), str(probe)) if probe.is_file() else None


def find_ffmpeg(custom: str | None = None) -> tuple[str, str]:
    """Return (ffmpeg, ffprobe) absolute paths. A configured path is used as given or refused, never silently
    replaced by another ffmpeg (R19). Raises ConfigError when missing."""
    key = custom or ""
    with _lock:
        hit = _bins.get(key)
    if hit and os.path.isfile(hit[0]) and os.path.isfile(hit[1]):
        return hit
    if custom:
        c = Path(custom)
        res = _tools_at(c / "ffmpeg.exe" if c.is_dir() else c)
        if res is None and c.is_dir():
            res = _tools_at(c / "ffmpeg")
        if res is None:
            raise ConfigError(
                f"O FFmpeg configurado ({custom}) não pode ser usado: informe o ffmpeg.exe com o ffprobe.exe na "
                "mesma pasta em Configurações › Desempenho, ou deixe o campo vazio para detectar automaticamente.",
                code="ffmpeg_path_invalid",
            )
    else:
        res = next((r for r in map(_tools_at, _candidates()) if r), None)
    if res is None:
        raise ConfigError(
            "FFmpeg não foi encontrado. Instale o FFmpeg (ex.: winget install Gyan.FFmpeg) ou informe o caminho nas Configurações.",
            code="ffmpeg_missing",
        )
    with _lock:
        _bins[key] = res
    return res


def reset_cache() -> None:
    with _lock:
        _bins.clear()


_configured_custom: str | None = None


def configure(custom_path: str | None) -> None:
    """Set the user-configured ffmpeg location used by ffmpeg()/ffprobe()."""
    global _configured_custom
    _configured_custom = custom_path or None


def ffmpeg() -> str:
    return find_ffmpeg(_configured_custom)[0]


def ffprobe() -> str:
    return find_ffmpeg(_configured_custom)[1]


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr_tail: str


_TIME_RE = re.compile(r"out_time_(?:us|ms)=(\d+)")


def run_ffmpeg(
    args: Sequence[str],
    *,
    cwd: str | os.PathLike | None = None,
    duration: float | None = None,
    on_progress: Optional[Callable[[float], None]] = None,
    cancel: CancelToken | None = None,
    log: Callable[..., None] = null_log,
    what: str = "ffmpeg",
    timeout: float | None = None,
) -> RunResult:
    """Run `ffmpeg <args>`. `args` must NOT include the binary. Progress is reported as a
    fraction 0..1 of `duration` (seconds of output). Raises FFmpegError / Cancelled."""
    if cancel:
        cancel.check()
    cmd = [ffmpeg(), "-hide_banner", "-nostdin", "-y", "-progress", "pipe:1", "-nostats", *map(str, args)]
    log(f"$ {_short_cmd(cmd)}", "debug")
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if cancel:
        cancel.register(proc)
    tail: deque[str] = deque(maxlen=60)

    def _drain_err() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line.rstrip())

    t = threading.Thread(target=_drain_err, daemon=True)
    t.start()
    out_lines: list[str] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if len(out_lines) < 2000:
                out_lines.append(line)
            if on_progress and duration and duration > 0:
                m = _TIME_RE.search(line)
                if m:
                    secs = int(m.group(1)) / 1_000_000
                    on_progress(max(0.0, min(1.0, secs / duration)))
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise FFmpegError(f"{what}: tempo limite excedido", stderr_tail="\n".join(tail))
    finally:
        if cancel:
            cancel.unregister(proc)
    t.join(timeout=5)
    if cancel and cancel.cancelled:
        raise Cancelled()
    if rc != 0:
        tail_txt = "\n".join(tail)
        # Windows reports ffmpeg's negative AVERROR exit codes as unsigned 32-bit values (4294967294 = -2 ENOENT)
        rc = rc - 2 ** 32 if rc >= 2 ** 31 else rc
        raise FFmpegError(f"{what} falhou (código {rc})", returncode=rc, stderr_tail=tail_txt)
    if on_progress:
        on_progress(1.0)
    return RunResult(rc, "".join(out_lines), "\n".join(tail))


def run_capture(cmd: Sequence[str], timeout: float = 60) -> subprocess.CompletedProcess:
    """Run a short command (ffprobe, encoder tests) and capture output."""
    return subprocess.run(
        list(map(str, cmd)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
    )


def ffprobe_json(path: str | os.PathLike, extra: Sequence[str] = ()) -> dict:
    cp = run_capture([ffprobe(), "-v", "error", "-print_format", "json", "-show_format", "-show_streams", *extra, str(path)])
    if cp.returncode != 0:
        raise FFmpegError(f"ffprobe não conseguiu ler {Path(path).name}", stderr_tail=cp.stderr[-2000:])
    return json.loads(cp.stdout or "{}")


def ffmpeg_version() -> str:
    cp = run_capture([ffmpeg(), "-hide_banner", "-version"])
    first = (cp.stdout or "").splitlines()[:1]
    return first[0] if first else "?"


_filters_cache: set[str] | None = None


def available_filters() -> set[str]:
    global _filters_cache
    if _filters_cache is None:
        cp = run_capture([ffmpeg(), "-hide_banner", "-filters"])
        names = set()
        for line in (cp.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 3 and re.fullmatch(r"[TSC.|]{2,3}", parts[0]):
                names.add(parts[1])
        _filters_cache = names
    return _filters_cache


REQUIRED_FILTERS = ("xfade", "acrossfade", "ass", "overlay", "atempo", "afftdn", "boxblur", "concat", "trim", "atrim")


def missing_filters() -> list[str]:
    have = available_filters()
    return [f for f in REQUIRED_FILTERS if f not in have]


def _short_cmd(cmd: Sequence[str], limit: int = 600) -> str:
    s = " ".join(f'"{c}"' if " " in str(c) else str(c) for c in cmd)
    return s if len(s) <= limit else s[:limit] + " …"


def filter_escape(value: str) -> str:
    """Escape a value placed inside a filtergraph option (e.g. a file path)."""
    return value.replace("\\", "/").replace(":", r"\:").replace("'", r"\'").replace(",", r"\,").replace("[", r"\[").replace("]", r"\]")
