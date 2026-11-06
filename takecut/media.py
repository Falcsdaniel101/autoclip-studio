"""Discovering takes in a folder and probing them with ffprobe."""
from __future__ import annotations

import json
import os
import re
import stat as stat_mod
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import FFmpegError, InputError
from .ffmpeg_utils import ffprobe, ffprobe_json, run_capture
from .models import TakeInfo

VIDEO_EXTS: set[str] = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".wmv", ".3gp"}

_NUM = re.compile(r"([0-9]+)")


def natural_key(name: str) -> list:
    key: list = []
    for i, tok in enumerate(_NUM.split(str(name))):
        if not tok:
            continue
        if i % 2:
            key.append((0, int(tok), len(tok)))
        else:
            key.append((1, tok.casefold(), tok))
    return key


def _is_hidden(entry: os.DirEntry) -> bool:
    name = entry.name
    if name.startswith(".") or name.startswith("~"):
        return True
    if os.name == "nt":
        try:
            attrs = entry.stat().st_file_attributes
        except (OSError, AttributeError):
            return False
        return bool(attrs & (stat_mod.FILE_ATTRIBUTE_HIDDEN | stat_mod.FILE_ATTRIBUTE_SYSTEM))
    return False


def _is_take(entry: os.DirEntry) -> bool:
    p = Path(entry.name)
    if p.suffix.lower() not in VIDEO_EXTS or _is_hidden(entry):
        return False
    stem = p.stem.lower()
    # "<name>.partial.mp4" and the encoder's "<name>.partial.tmp.mp4" are unfinished exports of this app
    if stem.endswith("_dn") or stem.endswith(".partial") or ".partial." in stem:
        return False
    try:
        return entry.is_file()
    except OSError:
        return False


def _scan(folder) -> list[Path]:
    path = Path(folder)
    if not path.exists():
        raise InputError(f"Pasta não encontrada: {path}", code="folder_missing")
    if not path.is_dir():
        raise InputError(f"O caminho não é uma pasta: {path}", code="not_a_folder")
    try:
        with os.scandir(path) as it:
            entries = [e for e in it if _is_take(e)]
    except PermissionError as e:
        raise InputError(f"Sem permissão para ler a pasta: {path}", code="folder_unreadable", detail=str(e)) from e
    except OSError as e:
        raise InputError(f"Não foi possível ler a pasta: {path}", code="folder_unreadable", detail=str(e)) from e
    entries.sort(key=lambda e: natural_key(e.name))
    return [path / e.name for e in entries]


def discover_takes(folder) -> list[Path]:
    return _scan(folder)


def folder_summary(folder) -> dict:
    path = Path(folder)
    name = path.name or str(path)
    out = {"path": os.fspath(folder), "name": name, "takes": 0, "error": None}
    try:
        n = len(_scan(folder))
    except InputError as e:
        out["error"] = e.message
        return out
    out["takes"] = n
    if n == 0:
        out["error"] = "Nenhum vídeo encontrado nesta pasta."
    return out


def _ratio(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip()
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            a_f, b_f = float(a), float(b)
            if b_f == 0:
                return None
            x = a_f / b_f
        else:
            x = float(s)
    except ValueError:
        return None
    if x != x or x <= 0:
        return None
    return x


def _float(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x > 0 else None


def _tag_duration(tags: dict | None) -> float | None:
    for k, v in (tags or {}).items():
        if k.lower() == "duration" and isinstance(v, str):
            m = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)", v.strip())
            if m:
                return _float(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)))
    return None


def _rotation(stream: dict) -> int:
    rot = None
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            rot = sd.get("rotation")
            break
    if rot is None:
        rot = (stream.get("tags") or {}).get("rotate")
    try:
        r = int(round(float(rot)))
    except (TypeError, ValueError):
        return 0
    return r % 360


def _sar_width(stream: dict, width: int) -> int:
    sar = str(stream.get("sample_aspect_ratio") or "")
    m = re.fullmatch(r"(\d+):(\d+)", sar)
    if not m:
        return width
    n, d = int(m.group(1)), int(m.group(2))
    if n <= 0 or d <= 0 or n == d:
        return width
    w = int(round(width * n / d))
    return w + (w % 2)


HDR_TRANSFERS = {"arib-std-b67", "smpte2084"}
_RGB_FMT = re.compile(r"^(?:rgb|bgr|argb|abgr|gbr|0rgb|0bgr|rgba|bgra|pal8|gray|ya|monob|monow)")


@dataclass(frozen=True)
class ColorInfo:
    """Colour description of a video stream as ffprobe reports it ("" when unknown)."""
    transfer: str = ""
    primaries: str = ""
    matrix: str = ""
    range: str = ""
    pix_fmt: str = ""

    @property
    def hdr(self) -> bool:
        return self.transfer in HDR_TRANSFERS

    @property
    def is_rgb(self) -> bool:
        return bool(_RGB_FMT.match(self.pix_fmt))


def _clean(v) -> str:
    s = str(v or "").strip().lower()
    return "" if s in ("unknown", "unspecified", "reserved", "n/a") else s


def color_info(stream: dict | None) -> ColorInfo:
    s = stream or {}
    return ColorInfo(transfer=_clean(s.get("color_transfer")), primaries=_clean(s.get("color_primaries")),
                     matrix=_clean(s.get("color_space")), range=_clean(s.get("color_range")),
                     pix_fmt=_clean(s.get("pix_fmt")))


def video_stream(data: dict) -> dict | None:
    for s in data.get("streams") or []:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            return s
    return None


def probe_color(path) -> ColorInfo:
    return color_info(video_stream(ffprobe_json(path)))


def _start_time(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def demux_duration(p: Path, fmt: dict | None = None, size: int = 0) -> float | None:
    """Duration from the packets themselves, for files whose container has no duration (browser MediaRecorder
    .webm, unfinalized .mkv): end of the last packet minus the container start."""
    timeout = 60 + size / (20 * 1024 * 1024)
    try:
        cp = run_capture([ffprobe(), "-v", "error", "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0",
                          str(p)], timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    end, first = None, None
    for line in (cp.stdout or "").splitlines():
        cols = line.strip().split(",")
        pts = _start_time(cols[0]) if cols else None
        if pts is None:
            continue
        dur = _float(cols[1]) if len(cols) > 1 else None
        e = pts + (dur or 0.0)
        end = e if end is None else max(end, e)
        first = pts if first is None else min(first, pts)
    if end is None:
        return None
    start = _start_time((fmt or {}).get("start_time"))
    d = end - (start if start is not None else first or 0.0)
    return d if d > 0 else None


def probe(path) -> TakeInfo:
    p = Path(path)
    name = p.name
    try:
        st = os.stat(p)
    except OSError as e:
        raise InputError(f"Não foi possível abrir o arquivo {name}.", code="unreadable", detail=str(e)) from e
    try:
        data = ffprobe_json(p)
    except FFmpegError as e:
        raise InputError(f"Não foi possível ler o vídeo {name} (arquivo corrompido ou formato não suportado).",
                         code="unreadable", detail=e.detail) from e
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        raise InputError(f"Não foi possível ler o vídeo {name}.", code="unreadable", detail=str(e)) from e

    streams = data.get("streams") or []
    video = None
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            video = s
            break
    if video is None:
        raise InputError(f"O arquivo {name} não contém uma faixa de vídeo.", code="unreadable")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    if w <= 0 or h <= 0:
        raise InputError(f"Não foi possível ler as dimensões do vídeo {name}.", code="unreadable")
    w = _sar_width(video, w)
    rotation = _rotation(video)
    if rotation in (90, 270):
        w, h = h, w

    fps = _ratio(video.get("avg_frame_rate"))
    if not fps or fps > 1000:
        fps = _ratio(video.get("r_frame_rate"))
    if not fps or fps > 1000:
        fps = 30.0

    fmt = data.get("format") or {}
    duration = (_float(fmt.get("duration")) or _float(video.get("duration")) or _tag_duration(video.get("tags"))
                or (_float(audio.get("duration")) if audio else None))
    if not duration:
        duration = demux_duration(p, fmt, int(st.st_size))
    if not duration:
        raise InputError(f"Não foi possível determinar a duração do vídeo {name}.", code="unreadable")

    return TakeInfo(
        path=os.path.abspath(p),
        duration=round(duration, 6),
        width=w,
        height=h,
        fps=round(fps, 6),
        rotation=rotation,
        has_audio=audio is not None,
        vcodec=str(video.get("codec_name") or ""),
        acodec=str(audio.get("codec_name") or "") if audio else "",
        size=int(st.st_size),
        mtime=float(st.st_mtime),
    )
