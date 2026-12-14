"""Video rendering: per-take intermediates (cut + normalized) and the final assembly
(transitions, speed, captions, overlays, loudness, encode, validation)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from .encoders import encoder_args, final_audio_args, intermediate_audio_args, pick_encoder
from .errors import Cancelled, ExportError, FFmpegError, ProcessingError
from .events import null_log
from .ffmpeg_utils import CancelToken, available_filters, ffmpeg, ffprobe, ffprobe_json, run_capture, run_ffmpeg
from .media import ColorInfo, color_info, probe_color, video_stream
from .models import AudioSettings, ExportSettings, FormatSettings, Segment, TakeInfo, canvas_size
from .timeline import TRANSITION_XFADE

if TYPE_CHECKING:
    from .overlays import OverlaySpec
    from .timeline import Join, Timeline

SR = 48000
FADE_S = 0.008
FALLBACK_ENCODER = "libx264"
MAX_INLINE_GRAPH = 7000
SHORT_VIDEO_WARN_S = 0.5  # warn when a take's picture ends this much before its sound
MIN_FADE_SAMPLES = int(0.02 * SR)
FROZEN_LEAD_WARN_S = 0.25  # warn when the first decodable picture comes this much after the container start
HDR_REF_WHITE_NITS = 203  # BT.2408 reference (diffuse) white of HLG/PQ phone footage, mapped to SDR white
BT709_TAGS = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"

# failures that have nothing to do with the encoder: retrying with libx264 would only fail again, slower
_NOT_ENCODER_RE = re.compile(
    r"Error opening input|No such file or directory|No space left on device|Permission denied|I/O error|"
    r"Invalid data found when processing input|Error parsing (?:a )?filtergraph|"
    r"Error (?:initializing|binding) (?:complex )?filter|Disk quota exceeded", re.I)
_ENCODER_RE = re.compile(r"Error while opening encoder|Could not open encoder|Error encoding|"
                         r"Error (?:submitting|sending) (?:a )?(?:video )?frames? to (?:the )?encoder", re.I)


# ---------------------------------------------------------------- helpers


def _lbl(label: str) -> str:
    label = label.strip()
    return label if label.startswith("[") else f"[{label}]"


def _tag(label: str) -> str:
    return re.sub(r"\W", "_", label.strip("[] ")) or "n"


def _even(v: float) -> int:
    return max(2, int(round(v / 2.0)) * 2)


def _graph_value(v: str) -> str:
    """Escape a literal option value (file name) for use inside -filter_complex (two levels)."""
    lvl1 = re.sub(r"([\\':])", r"\\\1", v)
    return re.sub(r"([\\'\[\],;])", r"\\\1", lvl1)


def _num(v: float) -> str:
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def _hex(color: str) -> str:
    c = (color or "#000000").lstrip("#")
    return "0x" + (c if re.fullmatch(r"[0-9A-Fa-f]{6}", c) else "000000").upper()


def _probe_duration(path: Path) -> float:
    info = ffprobe_json(path)
    try:
        d = float((info.get("format") or {}).get("duration"))
        if d == d and d > 0:
            return d
    except (TypeError, ValueError):
        pass
    best = 0.0
    for s in info.get("streams", []):
        try:
            best = max(best, float(s.get("duration") or 0))
        except (TypeError, ValueError):
            pass
    return best


def _clock(v) -> float | None:
    """ffprobe duration value: seconds ("5.000") or a matroska DURATION tag ("00:00:05.000000000")."""
    if v is None:
        return None
    try:
        if isinstance(v, str) and ":" in v:
            h, m, sec = v.split(":")
            d = int(h) * 3600 + int(m) * 60 + float(sec)
        else:
            d = float(v)
    except (TypeError, ValueError):
        return None
    return d if d == d and d > 0 else None


def _stream_duration(stream: dict) -> float | None:
    tags = stream.get("tags") or {}
    for v in (stream.get("duration"), tags.get("DURATION"), tags.get("duration")):
        d = _clock(v)
        if d is not None:
            return d
    try:
        frames = int(stream.get("nb_frames") or 0)
    except (TypeError, ValueError):
        frames = 0
    return frames / _fps_of(stream) if frames > 0 else None


def _av_durations(path: Path) -> tuple[float | None, float | None]:
    """(video stream duration, audio stream duration) in seconds; None when unknown."""
    try:
        info = ffprobe_json(path)
    except FFmpegError:
        return None, None
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return (_stream_duration(v) if v else None), (_stream_duration(a) if a else None)


def _tmp_name(p: Path) -> Path:
    return p.with_name(f"{p.stem}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}{p.suffix}")


def _unlink(p: Path) -> None:
    for i in range(8):
        try:
            p.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if i == 7:
                return
            time.sleep(0.08 * (i + 1))
        except OSError:
            return


def _replace(src: Path, dst: Path, attempts: int = 50) -> None:
    """Windows-safe atomic replace with retry for transient antivirus/indexer locks (WinError 32/5)."""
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
    # Fallback seguro: se o antivírus mantiver bloqueio de exclusão em `src` mas permitir leitura, copia para `dst`
    try:
        shutil.copy2(src, dst)
        _unlink(src)
        return
    except Exception:
        if last_exc is not None:
            raise last_exc
        raise


def _graph_args(graph: str, work_dir: Path, stem: str) -> tuple[list[str], Path | None]:
    """Inline graph when short; otherwise a script file (Windows command-line length limit)."""
    if len(graph) < MAX_INLINE_GRAPH:
        return ["-filter_complex", graph], None
    script = work_dir / f"_{stem}_{uuid.uuid4().hex[:10]}.txt"
    script.write_text(graph, encoding="utf-8")
    return ["-/filter_complex", script.name], script


def _encoder_failure(stderr: str) -> bool:
    """Whether a failed run is worth retrying with libx264: an explicit encoder error, or anything that is not a
    known input/output/filtergraph problem (hardware encoder messages vary too much by driver to list them)."""
    if _ENCODER_RE.search(stderr):
        return True
    return not _NOT_ENCODER_RE.search(stderr)


def _first_error_line(stderr: str) -> str:
    for line in stderr.splitlines():
        s = line.strip()
        if s and re.search(r"error|fail|invalid|cannot|could not|unable|no such|no space|denied", s, re.I):
            return s[:200]
    return ""


def _encode_with_fallback(build: Callable[[list[str]], list[str]], encoder: str, quality: str, *, fps: int,
                          intermediate: bool, tmp_out: Path, cwd: Path, duration: float,
                          cancel: CancelToken | None, on_progress, log: Callable, what: str) -> str:
    """Run ffmpeg with the requested encoder; on failure of a non-libx264 encoder retry with libx264."""
    if encoder == "auto":
        encoder = pick_encoder("auto")
    tried: list[str] = []
    candidates = [encoder] if encoder == FALLBACK_ENCODER else [encoder, FALLBACK_ENCODER]
    last_err: Exception | None = None
    for enc in candidates:
        try:
            venc = encoder_args(enc, quality, fps=fps, intermediate=intermediate)
        except Exception as e:  # unknown encoder name
            last_err = e
            log(f"Codificador '{enc}' inválido ({e}); usando {FALLBACK_ENCODER}.", "warn")
            tried.append(enc)
            continue
        try:
            _unlink(tmp_out)
            run_ffmpeg(build(venc), cwd=cwd, duration=duration, on_progress=on_progress, cancel=cancel, log=log,
                       what=what)
            if not tmp_out.exists() or tmp_out.stat().st_size == 0:
                raise FFmpegError(f"{what}: nenhum arquivo gerado")
            return enc
        except Cancelled:
            _unlink(tmp_out)
            raise
        except FFmpegError as e:
            _unlink(tmp_out)
            last_err = e
            tried.append(enc)
            if enc != FALLBACK_ENCODER and _encoder_failure(e.stderr_tail or ""):
                cause = _first_error_line(e.stderr_tail or "")
                log(f"O codificador {enc} falhou ({cause or e.message}); tentando novamente com {FALLBACK_ENCODER}.",
                    "warn")
                if e.stderr_tail:
                    log(e.stderr_tail[-800:], "debug")
                continue
            raise
    if isinstance(last_err, FFmpegError):
        raise last_err
    raise FFmpegError(f"{what}: nenhum codificador funcionou ({', '.join(tried)})")


# ---------------------------------------------------------------- normalization


_tonemap_cache: dict[str, str] = {}


def _libplacebo_works() -> bool:
    try:
        cp = run_capture([ffmpeg(), "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                          "color=c=gray:s=64x64:r=1:d=1,format=yuv420p10le,"
                          "setparams=color_trc=arib-std-b67:color_primaries=bt2020:colorspace=bt2020nc:range=tv",
                          "-vf", _libplacebo_chain(), "-frames:v", "1", "-f", "null", "-"], timeout=60)
    except Exception:
        return False
    return cp.returncode == 0


def _libplacebo_chain() -> str:
    return ("libplacebo=tonemapping=auto:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv:"
            "format=yuv420p")


def tonemap_mode() -> str:
    """'zscale' (zscale + tonemap), 'libplacebo', or '' when this ffmpeg cannot tone-map HDR."""
    key = ffmpeg()
    if key not in _tonemap_cache:
        have = available_filters()
        if {"zscale", "tonemap"} <= have:
            mode = "zscale"
        elif "libplacebo" in have and _libplacebo_works():
            mode = "libplacebo"
        else:
            mode = ""
        _tonemap_cache[key] = mode
    return _tonemap_cache[key]


_Z_TRANSFER = {"arib-std-b67", "smpte2084"}
_Z_MATRIX = {"bt2020nc", "bt2020c", "bt709", "bt470bg", "smpte170m"}
_Z_PRIMARIES = {"bt2020", "bt709", "bt470bg", "smpte170m"}


def _tonemap_chain(color: ColorInfo, mode: str) -> str:
    """HDR (HLG/PQ, BT.2020) → SDR BT.709 limited range, yuv420p. Reference white maps to SDR white."""
    if mode == "libplacebo":
        return _libplacebo_chain() + ","
    if mode != "zscale":
        return ""
    src = [f"tin={color.transfer}"] if color.transfer in _Z_TRANSFER else []
    if color.matrix in _Z_MATRIX:
        src.append(f"min={color.matrix}")
    if color.primaries in _Z_PRIMARIES:
        src.append(f"pin={color.primaries}")
    src.append("rin=full" if color.range == "pc" else "rin=limited")
    return (f"zscale={':'.join(src)}:t=linear:npl={HDR_REF_WHITE_NITS},format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=mobius:desat=0,zscale=t=bt709:m=bt709:r=limited,format=yuv420p,")


_SWS_MATRIX = {"bt470bg": "bt601", "smpte170m": "bt601", "fcc": "fcc", "smpte240m": "smpte240m",
               "bt2020nc": "bt2020", "bt2020c": "bt2020"}


def _to_bt709(color: ColorInfo | None, tonemapped: bool) -> str:
    """Conversion of the (already scaled) source to BT.709 limited-range yuv420p, tagged as such, so every
    intermediate and every input of the final concat carries the same colour description."""
    conv = ""
    if color is not None and not tonemapped:
        if color.is_rgb:
            conv = "scale=out_color_matrix=bt709:out_range=tv,"
        else:
            # untagged YUV is treated as BT.709 (what players assume for HD), never as swscale's BT.601 default
            m = _SWS_MATRIX.get(color.matrix, "bt709")
            r = "full" if (color.range == "pc" or color.pix_fmt.startswith("yuvj")) else "tv"
            if (m, r) != ("bt709", "tv"):
                conv = f"scale=in_color_matrix={m}:in_range={r}:out_color_matrix=bt709:out_range=tv,"
    return f"{conv}format=yuv420p,{BT709_TAGS}"


def hdr_notice(name: str, color: ColorInfo | None) -> str | None:
    if color is None or not color.hdr or tonemap_mode():
        return None
    return (f"{name}: vídeo em HDR, mas este FFmpeg não tem os filtros zscale/tonemap nem libplacebo; as cores podem "
            "ficar lavadas. Instale uma versão completa do FFmpeg.")


def normalize_graph(in_label: str, out_label: str, src_w: int, src_h: int, fmt: FormatSettings,
                    color: ColorInfo | None = None) -> str:
    W, H = canvas_size(fmt)
    i, o = _lbl(in_label), _lbl(out_label)
    tm = _tonemap_chain(color, tonemap_mode()) if color is not None and color.hdr else ""
    tail = f"setsar=1,fps={int(fmt.fps)},{_to_bt709(color, bool(tm))}"
    sw, sh = max(1, int(src_w or W)), max(1, int(src_h or H))
    if abs(sw * H - sh * W) <= 0.01 * sh * W:
        scale = "" if (sw, sh) == (W, H) else f"scale={W}:{H}:flags=bicubic,"
        return f"{i}{scale}{tm}{tail}{o}"
    mode = fmt.fit_mode
    if mode == "crop":
        # explicit size from the DISPLAY dimensions (probe applies SAR), so anamorphic sources are not stretched
        c = max(W / sw, H / sh)
        cw, ch = max(W, _even(sw * c)), max(H, _even(sh * c))
        return (f"{i}scale={cw}:{ch}:flags=bicubic,"
                f"crop={W}:{H}:{(cw - W) // 2}:{(ch - H) // 2},{tm}{tail}{o}")
    s = min(W / sw, H / sh)
    fw, fh = min(W, _even(sw * s)), min(H, _even(sh * s))
    x, y = (W - fw) // 2, (H - fh) // 2
    if mode == "pad":
        # tone-map before padding so the pad colour is painted in SDR
        return (f"{i}scale={fw}:{fh}:flags=bicubic,{tm}"
                f"pad={W}:{H}:{x}:{y}:color={_hex(fmt.pad_color)},{tail}{o}")
    t = _tag(out_label)
    bw, bh = _even(W / 8), _even(H / 8)
    b = max(bw / sw, bh / sh)
    bsw, bsh = max(bw, _even(sw * b)), max(bh, _even(sh * b))
    lr = max(2, int(round(min(bw, bh) * 0.08)))
    cr = max(1, min(lr // 2 + 1, min(bw, bh) // 4 - 1))
    fg_tm = f",{tm[:-1]}" if tm else ""
    return (
        f"{i}split=2[{t}_bgi][{t}_fgi];"
        f"[{t}_bgi]scale={bsw}:{bsh}:flags=fast_bilinear,crop={bw}:{bh},{tm}"
        f"boxblur=luma_radius={lr}:luma_power=2:chroma_radius={cr}:chroma_power=2,"
        f"eq=brightness=-0.04,scale={W}:{H}:flags=bilinear[{t}_bg];"
        f"[{t}_fgi]scale={fw}:{fh}:flags=bicubic{fg_tm}[{t}_fg];"
        f"[{t}_bg][{t}_fg]overlay=x={x}:y={y}:format=auto,{tail}{o}"
    )


# ---------------------------------------------------------------- intermediates


def _frame_segments(keep: Sequence[Segment], duration: float, fps: int) -> list[tuple[int, int]]:
    """Keep segments → (first_frame, end_frame) pairs whose cumulative length tracks sum(keep)."""
    segs = sorted((Segment(max(0.0, s.start), min(duration, s.end)) for s in keep), key=lambda s: s.start)
    merged: list[Segment] = []
    for s in segs:
        if s.end - s.start <= 1e-6:
            continue
        if merged and s.start <= merged[-1].end + 1e-6:
            merged[-1] = Segment(merged[-1].start, max(merged[-1].end, s.end))
        else:
            merged.append(s)
    out: list[tuple[int, int]] = []
    cum, prev = 0.0, 0
    for s in merged:
        cum += s.end - s.start
        end_out = int(round(cum * fps))
        n = end_out - prev
        if n <= 0:
            continue
        prev = end_out
        f0 = int(round(s.start * fps))
        out.append((f0, f0 + n))
    return out


def _first_keyframe(path: Path) -> float | None:
    """pts of the first keyframe packet among the first 600 video packets (demux only, nothing is decoded)."""
    try:
        cp = run_capture([ffprobe(), "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#600",
                          "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path)], timeout=30)
    except Exception:
        return None
    for line in (cp.stdout or "").splitlines():
        cols = line.strip().split(",")
        if len(cols) >= 2 and "K" in cols[1]:
            try:
                v = float(cols[0])
            except ValueError:
                continue
            return v if v == v else None
    return None


def _start_of(d: dict | None) -> float | None:
    try:
        v = float((d or {}).get("start_time"))
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def video_start_offset(data: dict) -> float | None:
    """Video stream start relative to the container start: where the input's video sits on the timeline the
    audio is aligned to (denoise.prepare_audio). None when ffprobe does not report it."""
    v, f = _start_of(video_stream(data)), _start_of(data.get("format"))
    if v is None:
        return None
    return max(0.0, v - (f if f is not None else v))


def render_intermediate(take: TakeInfo, keep: list[Segment], audio48: Path, out_mkv: Path, fmt: FormatSettings, *,
                        encoder: str, cancel: CancelToken | None = None, on_progress=None,
                        log: Callable = null_log, warn: Callable[[str], None] | None = None) -> float:
    """`warn` receives the notices meant for the user (job warnings); without it they only go to the log."""
    F = int(fmt.fps)
    out_mkv = Path(out_mkv).resolve()
    out_mkv.parent.mkdir(parents=True, exist_ok=True)
    name = Path(take.path).name

    def notice(message: str) -> None:
        if warn is not None:
            warn(message)
        else:
            log(message, "warn")

    frames = _frame_segments(keep, float(take.duration), F)
    if not frames:
        raise ProcessingError(f"{name}: nenhum trecho para manter.", code="empty_keep")
    n = len(frames)
    total_frames = sum(b - a for a, b in frames)
    expected = total_frames / F
    audio_len = int(round(float(take.duration) * SR)) + SR
    try:
        data = ffprobe_json(take.path)
    except FFmpegError:
        data = {}
    vstream = video_stream(data)
    color = color_info(vstream) if vstream is not None else None
    hdr_msg = hdr_notice(name, color)
    if hdr_msg:
        notice(hdr_msg)
    # the take may have more audio than picture (take.duration is the longest stream): freeze the last frame for the
    # missing part so the cut segments, and every take after this one, stay in sync with the sound
    vdur = _stream_duration(vstream) if vstream is not None else None
    missing = float(take.duration) - vdur if vdur else 0.0
    if missing > SHORT_VIDEO_WARN_S:
        notice(f"{name}: o vídeo termina {missing:.1f} s antes do áudio; a última imagem fica congelada nesse trecho "
               "para manter a sincronia.")
    hold = max(1.0, missing + 1.0)
    # zero point = the container's video start, the same reference prepare_audio aligns the audio to; frames the
    # decoder drops at the head (stream cut mid-GOP) are filled with the first decodable picture by fps start_time
    v0 = video_start_offset(data)
    if v0 is None:
        vhead = "setpts=PTS-STARTPTS"
    else:
        vhead = f"setpts=PTS-{_num(v0)}/TB"
        k0, vs = _first_keyframe(Path(take.path)), _start_of(vstream)
        lead = (k0 - vs) if (k0 is not None and vs is not None) else 0.0
        if lead > FROZEN_LEAD_WARN_S:
            notice(f"{name}: o início do vídeo ({lead:.1f} s) não pode ser decodificado; a primeira imagem fica "
                   "congelada nesse trecho para manter a sincronia.")

    parts = [f"[0:v:0]{vhead},fps={F}:start_time=0,tpad=stop_mode=clone:stop_duration={_num(hold)},split={n}"
             + "".join(f"[vs{k}]" for k in range(n)),
             f"[1:a:0]aformat=sample_rates={SR}:channel_layouts=stereo,asetpts=N/SR/TB,apad=whole_len={audio_len},"
             f"asplit={n}" + "".join(f"[as{k}]" for k in range(n))]
    cat = []
    for k, (f0, f1) in enumerate(frames):
        s0, s1 = int(round(f0 * SR / F)), int(round(f1 * SR / F))
        seg_dur = (s1 - s0) / SR
        fd = min(FADE_S, seg_dur / 4)
        parts.append(f"[vs{k}]trim=start_frame={f0}:end_frame={f1},setpts=PTS-STARTPTS[v{k}]")
        parts.append(f"[as{k}]atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS,"
                     f"afade=t=in:st=0:d={_num(fd)},afade=t=out:st={_num(seg_dur - fd)}:d={_num(fd)}[a{k}]")
        cat.append(f"[v{k}][a{k}]")
    parts.append("".join(cat) + f"concat=n={n}:v=1:a=1[vcc][ac]")
    parts.append(f"[vcc]setpts=N/{F}/TB[vc]")
    parts.append(normalize_graph("vc", "vout", take.width, take.height, fmt, color))
    parts.append(f"[ac]asetpts=N/SR/TB,aformat=sample_fmts=s16:sample_rates={SR}:channel_layouts=stereo[aout]")
    graph = ";".join(parts)

    tmp = _tmp_name(out_mkv)
    inputs = ["-i", str(Path(take.path).resolve()), "-i", str(Path(audio48).resolve())]
    gargs, script = _graph_args(graph, out_mkv.parent, out_mkv.stem)

    def build(venc: list[str]) -> list[str]:
        return [*inputs, *gargs, "-map", "[vout]", "-map", "[aout]", *venc,
                *intermediate_audio_args(), "-f", "matroska", str(tmp)]

    log(f"{name}: cortando {n} trecho(s) ({expected:.2f} s)…", "debug")
    try:
        used = _encode_with_fallback(build, encoder, "max", fps=F, intermediate=True, tmp_out=tmp,
                                     cwd=out_mkv.parent, duration=expected, cancel=cancel, on_progress=on_progress,
                                     log=log, what=f"Corte de {name}")
    finally:
        if script is not None:
            _unlink(script)
    _replace(tmp, out_mkv)
    real = _probe_duration(out_mkv)
    target = sum(max(0.0, s.end - s.start) for s in keep)
    if abs(real - expected) > 1.0 / F + 0.02:
        log(f"{name}: duração do corte {real:.3f} s difere do esperado {expected:.3f} s.", "warn")
    vd, ad = _av_durations(out_mkv)
    if vd and ad and abs(vd - ad) > 1.0 / F + 0.02:
        log(f"{name}: no corte, vídeo ({vd:.3f} s) e áudio ({ad:.3f} s) têm durações diferentes.", "warn")
    log(f"{name}: corte pronto ({real:.2f} s de {target:.2f} s mantidos, {used}).", "debug")
    return real


# ---------------------------------------------------------------- final assembly


def _transition_graph(kind: str, a: str, b: str, out: str, frames: int, fps: int,
                      size: tuple[int, int] = (1080, 1920)) -> str:
    """Blend `frames` frames of [a] (end of outgoing clip) with [b] (start of incoming clip).

    Progress samples frame centres (P = 1 - (k + 0.5) / frames), so P never hits exactly 1 or 0; xfade's slide
    transitions read one row past the frame at P == 1 (crash seen with slideup)."""
    dur = frames / fps
    half = 0.5 / fps
    name = TRANSITION_XFADE.get(kind, "fade")
    if name == "custom:zoomout":
        # outgoing frame shrinks (smoothstep) toward the centre over the incoming one; scale+overlay is ~20x faster
        # than a per-pixel xfade custom expr at 1080x1920 and filters properly (no aliasing)
        p = f"(1-(t+{_num(half)})/{_num(dur)})"
        s = f"({p}*{p}*(3-2*{p}))"
        z = f"[{_tag(out)}_z]"
        return (f"{a}scale=w='max(2,trunc(iw*{s}/2)*2)':h='max(2,trunc(ih*{s}/2)*2)':eval=frame:flags=bicubic{z};"
                f"{b}{z}overlay=x='(W-w)/2':y='(H-h)/2':eval=frame:eof_action=pass,format=yuv420p{out}")
    if name == "custom:flash":
        # A -> white -> B, symmetric around the middle of the transition: frame k shows A before the middle and B
        # after it, mixed with white (Y 255, U/V 128) by smoothstep(1 - |2P - 1|), which is 1 exactly at P = 0.5.
        # Same result as an xfade custom expr, but the per-pixel expression costs ~1 s per 1080x1920 frame; a tiny
        # geq-generated white layer scaled up and overlaid is ~40x faster.
        t = _tag(out)
        h = frames // 2
        w = f"(1-abs(2*(T*{fps}+0.5)/{frames}-1))"
        e = f"({w}*{w}*(3-2*{w}))"
        return (f"{a}trim=end_frame={h},setpts=PTS-STARTPTS[{t}_a];"
                f"{b}trim=start_frame={h},setpts=PTS-STARTPTS[{t}_b];"
                f"[{t}_a][{t}_b]concat=n=2:v=1:a=0,settb=1/{fps},setpts=N[{t}_ab];"
                f"color=c=white:s=16x16:r={fps}:d={_num(dur + 1.0)},trim=end_frame={frames},format=yuva420p,"
                f"geq=lum=255:cb=128:cr=128:a='255*{e}',scale={int(size[0])}:{int(size[1])}:flags=neighbor,"
                f"settb=1/{fps},setpts=N[{t}_wl];"
                f"[{t}_ab][{t}_wl]overlay=format=yuv420:eof_action=pass,format=yuv420p{out}")
    trans = name if (not name.startswith("custom:") and re.fullmatch(r"[a-z]+", name)) else "fade"
    return (f"{a}settb=AVTB[{_tag(out)}_a];{b}settb=AVTB[{_tag(out)}_b];"
            f"[{_tag(out)}_a][{_tag(out)}_b]xfade=transition={trans}:duration={_num(dur)}:offset=-{_num(half)},"
            f"format=yuv420p{out}")


def _plan_video(tl: "Timeline", F: int) -> tuple[list[int], list[int], list[int]]:
    """Frame bookkeeping: clip lengths, start frame per clip and overlap frames per join (0 = cut)."""
    n = [max(1, int(round(d * F))) for d in tl.clip_durations]
    starts = [0] * len(n)
    overlaps = [0] * max(0, len(n) - 1)
    joins = {j.index: j for j in tl.joins}
    for k in range(len(n) - 1):
        j = joins.get(k)
        end_k = starts[k] + n[k]
        if j is None or j.kind == "cut" or j.duration <= 0:
            starts[k + 1] = end_k
            continue
        a = int(round(j.offset * F))
        head_used = overlaps[k - 1] if k > 0 else 0
        lo = max(starts[k] + head_used + 1, end_k - (n[k + 1] - 1))
        a = max(lo, min(end_k - 1, a))
        overlaps[k] = max(0, end_k - a)
        starts[k + 1] = a if overlaps[k] > 0 else end_k
    return n, starts, overlaps


def _audio_fade(j: "Join", overlap_frames: int, start_frame: int, F: int) -> tuple[int, int, int]:
    """(overlap samples, fade start, fade end) for a cross-fade join; the fade window comes from Join.audio_fade
    (seconds from the join offset) and is placed relative to the overlap that _plan_video actually used."""
    x = int(round(overlap_frames * SR / F))
    a0, a1 = j.audio_fade if getattr(j, "audio_fade", None) else (0.0, float(j.duration))
    shift = float(j.offset) - start_frame / F
    w0 = min(max(int(round((a0 + shift) * SR)), 0), x)
    w1 = min(max(int(round((a1 + shift) * SR)), 0), x)
    span = min(x, MIN_FADE_SAMPLES)
    if w1 - w0 < span:
        c = min(max((w0 + w1) // 2, span // 2), x - (span - span // 2))
        w0, w1 = c - span // 2, c + (span - span // 2)
    return x, w0, w1


def _resolve_rel(name: str, work_dir: Path, prefix: str) -> str:
    p = Path(name)
    if not p.is_absolute():
        return p.as_posix()
    try:
        return p.resolve().relative_to(work_dir.resolve()).as_posix()
    except ValueError:
        digest = hashlib.sha1(str(p).encode("utf-8")).hexdigest()[:10]
        local = work_dir / f"{prefix}_{digest}{p.suffix}"
        shutil.copyfile(p, local)
        return local.name


def _png_size(path: Path) -> tuple[int, int] | None:
    try:
        from PIL import Image

        with Image.open(path) as im:
            return im.size
    except Exception:
        return None


def _windows(ov: "OverlaySpec") -> list[tuple[float, float]] | None:
    wins = getattr(ov, "windows", None)
    if wins is None:
        return None
    return [(max(0.0, float(a)), float(b)) for a, b in wins if float(b) > max(0.0, float(a))]


def _pulse_frames(png: Path, size: tuple[int, int], fps: int, hz: float, lo: float, work_dir: Path,
                  name: str) -> str:
    """One pulse cycle as a PNG sequence of the overlay's size (the PNG is the peak, centred): lo -> 1 -> lo.
    Returns the image2 pattern relative to work_dir."""
    import math

    from PIL import Image

    n = max(2, int(round(fps / max(0.1, hz))))
    out = work_dir / name
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True, exist_ok=True)
    W, H = size
    with Image.open(png) as im:
        base = im.convert("RGBA")
    if base.size != size:
        base = base.resize(size, Image.LANCZOS)
    for i in range(n):
        s = lo + (1.0 - lo) * (0.5 - 0.5 * math.cos(2 * math.pi * i / n))
        fw, fh = max(1, int(round(W * s))), max(1, int(round(H * s)))
        frame = Image.new("RGBA", size, (0, 0, 0, 0))
        frame.alpha_composite(base if (fw, fh) == size else base.resize((fw, fh), Image.LANCZOS),
                              ((W - fw) // 2, (H - fh) // 2))
        frame.save(out / f"{i:03d}.png")
    return f"{name}/%03d.png"


def _overlay_chain(prev: str, overlays: Iterable["OverlaySpec"], first_input: int, work_dir: Path, *,
                   animated: bool, prefix: str, log: Callable = null_log, fps: int = 0,
                   duration: float = 0.0) -> tuple[list[str], list[str], str]:
    """Return (input args, graph parts, last label) for the PNG overlays. Stills (animated=False) show every overlay
    whatever its timing; the final render shows each one only inside its windows (or start/end)."""
    inputs: list[str] = []
    parts: list[str] = []
    idx = first_input
    for k, ov in enumerate(overlays):
        wins = _windows(ov) if animated else None
        if wins == []:
            log(getattr(ov, "warning", None) or f"Sobreposição {Path(ov.png).name} sem intervalo visível; omitida.",
                "warn")
            continue
        png = work_dir / ov.png
        if not png.exists():
            raise ProcessingError(f"Imagem de sobreposição não encontrada: {Path(ov.png).name}", code="overlay_missing")
        w, h = max(2, int(ov.w)), max(2, int(ov.h))
        lo = float(getattr(ov, "pulse_min", 1.0) or 1.0)
        hz = float(getattr(ov, "pulse_hz", 0.0) or 0.0)
        if animated and ov.motion == "pulse" and fps > 0 and hz > 0 and lo < 1.0:
            # a looping PNG sequence (one pulse cycle), as long as the video
            pattern = _pulse_frames(png, (w, h), int(fps), hz, lo, work_dir, f"{prefix}pulse{k}")
            inputs += ["-framerate", str(int(fps)), "-loop", "1", "-t", _num(max(1.0, float(duration)) + 1.0),
                       "-i", pattern]
            scale = ""
        else:
            inputs += ["-i", _resolve_rel(ov.png, work_dir, "overlay")]
            scale = "" if _png_size(png) == (w, h) else f",scale={w}:{h}:flags=bicubic"
        parts.append(f"[{idx}:v]format=rgba{scale}[{prefix}ovi{k}]")
        x, y = int(round(ov.x)), int(round(ov.y))
        opts = [f"x={x}"]
        bounce = animated and ov.motion == "bounce" and ov.bounce_px and ov.bounce_hz
        if bounce:
            # the bounce restarts at the start of every window (the overlay appears at rest)
            local = "+".join(f"(t-{_num(a)})*between(t,{_num(a)},{_num(b)})" for a, b in wins) if wins else "t"
            opts.append(f"y='{y}-{_num(float(ov.bounce_px))}*abs(sin(2*PI*{_num(float(ov.bounce_hz))}*({local})))'")
            opts.append("eval=frame")
        else:
            opts.append(f"y={y}")
        if wins:
            opts.append("enable='" + "+".join(f"between(t,{_num(a)},{_num(b)})" for a, b in wins) + "'")
        elif animated:
            start = max(0.0, float(ov.start or 0.0))
            if ov.end is not None:
                opts.append(f"enable='between(t,{_num(start)},{_num(float(ov.end))})'")
            elif start > 0:
                opts.append(f"enable='gte(t,{_num(start)})'")
        opts.append("eof_action=repeat")
        out = f"[{prefix}ov{k}]"
        parts.append(f"{prev}[{prefix}ovi{k}]overlay={':'.join(opts)}{out}")
        prev = out
        idx += 1
    return inputs, parts, prev


def _ass_filter(ass_name: str, work_dir: Path) -> str:
    if not (work_dir / ass_name).is_file():
        raise ProcessingError(f"Arquivo de legendas não encontrado: {Path(ass_name).name}", code="captions_missing")
    rel = _resolve_rel(ass_name, work_dir, "captions")
    f = f"ass=filename={_graph_value(rel)}"
    if (work_dir / "fonts").is_dir():
        f += ":fontsdir=fonts"
    return f


def render_final(clips: list[Path], tl: "Timeline", out_path: Path, *, fmt: FormatSettings, export: ExportSettings,
                 audio: AudioSettings, ass_name: str | None, overlays: list["OverlaySpec"], work_dir: Path,
                 encoder: str, cancel: CancelToken | None = None, on_progress=None,
                 log: Callable = null_log) -> dict:
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    clips = [Path(c).resolve() for c in clips]
    if not clips:
        raise ProcessingError("Nenhum take para montar o vídeo final.", code="no_clips")
    if len(clips) != len(tl.clip_durations):
        raise ProcessingError("Linha do tempo inconsistente com os takes cortados.", code="timeline_mismatch")
    F = int(fmt.fps)
    W, H = canvas_size(fmt)
    speed = float(tl.speed or 1.0)
    final_duration = float(tl.final_duration)
    nf = max(1, int(round(final_duration * F)))
    ns = max(1, int(round(final_duration * SR)))

    n, starts, overlaps = _plan_video(tl, F)
    joins = {j.index: j for j in tl.joins}
    N = len(clips)
    vdurs = [_av_durations(c)[0] for c in clips]
    parts: list[str] = []
    segments: list[str] = []
    for i in range(N):
        head = overlaps[i - 1] if i > 0 else 0
        tail = overlaps[i] if i < N - 1 else 0
        body0, body1 = head, max(head, n[i] - tail)
        pieces = []
        if head:
            pieces.append(("h", 0, head))
        if body1 > body0:
            pieces.append(("b", body0, body1))
        if tail:
            pieces.append(("t", n[i] - tail, n[i]))
        # pad with the last frame up to exactly n[i] frames even when the clip's video stream is shorter than its
        # audio, so a short picture can never shift the clips after it
        hold = max(0.5, n[i] / F - (vdurs[i] or n[i] / F) + 0.5)
        # intermediates are BT.709 by construction: label them so, so the encoder's bt709 tags never trigger an
        # implicit matrix conversion of an untagged clip
        pre = (f"[{i}:v:0]setpts=PTS-STARTPTS,fps={F},format=yuv420p,{BT709_TAGS},"
               f"tpad=stop_mode=clone:stop_duration={_num(hold)}")
        if len(pieces) == 1:
            kind, a, b = pieces[0]
            parts.append(f"{pre},trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS[c{i}{kind}]")
        else:
            parts.append(f"{pre},split={len(pieces)}" + "".join(f"[c{i}{p[0]}s]" for p in pieces))
            for kind, a, b in pieces:
                parts.append(f"[c{i}{kind}s]trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS[c{i}{kind}]")
    for i in range(N):
        head = overlaps[i - 1] if i > 0 else 0
        tail = overlaps[i] if i < N - 1 else 0
        if max(head, n[i] - tail) > head:
            segments.append(f"[c{i}b]")
        if tail:
            parts.append(_transition_graph(joins[i].kind, f"[c{i}t]", f"[c{i + 1}h]", f"[x{i}]", tail, F, (W, H)))
            segments.append(f"[x{i}]")
    vchain = f"setpts=N/({F}*{_num(speed)})/TB,fps={F}" if abs(speed - 1.0) > 1e-6 else f"setpts=N/{F}/TB"
    if len(segments) == 1:
        parts.append(f"{segments[0]}{vchain}[vcat]")
    else:
        parts.append("".join(segments) + f"concat=n={len(segments)}:v=1:a=0,{vchain}[vcat]")
    prev = "[vcat]"
    if ass_name:
        parts.append(f"{prev}{_ass_filter(ass_name, work_dir)}[vass]")
        prev = "[vass]"
    ov_inputs, ov_parts, prev = _overlay_chain(prev, overlays or [], N, work_dir, animated=True, prefix="", log=log,
                                               fps=F, duration=final_duration)
    parts += ov_parts
    parts.append(f"{prev}tpad=stop_mode=clone:stop_duration=1,trim=end_frame={nf},format=yuv420p[vout]")

    # every clip's audio is exactly as long as its video (n[i] frames) and each join overlaps the same whole frames
    # as the picture, so A/V stay in sync after every join
    alen = [int(round(n[i] * SR / F)) for i in range(N)]
    fades: dict[int, tuple[int, int, int]] = {}
    for k in range(N - 1):
        j = joins.get(k)
        if j is not None and j.kind != "cut" and j.duration > 0 and overlaps[k] > 0:
            fades[k] = _audio_fade(j, overlaps[k], starts[k + 1], F)
    for i in range(N):
        chain = [f"aformat=sample_fmts=fltp:sample_rates={SR}:channel_layouts=stereo", "asetpts=PTS-STARTPTS",
                 f"apad=whole_len={alen[i]}", f"atrim=end_sample={alen[i]}", "asetpts=N/SR/TB"]
        if i - 1 in fades:
            _x, w0, w1 = fades[i - 1]
            chain.append(f"afade=t=in:start_sample={w0}:nb_samples={w1 - w0}")
        if i in fades:
            x, w0, w1 = fades[i]
            chain.append(f"afade=t=out:start_sample={alen[i] - x + w0}:nb_samples={w1 - w0}")
        parts.append(f"[{i}:a:0]{','.join(chain)}[d{i}]")
    acc = "[d0]"
    for k in range(N - 1):
        out = f"[y{k}]"
        if k in fades:
            # the fades were applied per clip inside the silent window of the join: the overlap is just summed
            parts.append(f"{acc}[d{k + 1}]acrossfade=ns={fades[k][0]}:c1=nofade:c2=nofade{out}")
        else:
            parts.append(f"{acc}[d{k + 1}]concat=n=2:v=0:a=1{out}")
        acc = out
    achain = []
    if abs(speed - 1.0) > 1e-6:
        achain.append(f"atempo={_num(speed)}")
    if audio.normalize_loudness:
        achain.append("loudnorm=I=-14:TP=-1.5:LRA=11")
    achain += [f"aresample={SR}", f"apad=whole_len={ns}", f"atrim=end_sample={ns}",
               f"aformat=sample_rates={SR}:channel_layouts=stereo", "asetpts=N/SR/TB"]
    parts.append(f"{acc}{','.join(achain)}[aout]")
    graph = ";\n".join(parts)

    gargs, script = _graph_args(graph, work_dir, "final_graph")
    tmp = out_path.with_name(out_path.stem + ".tmp" + out_path.suffix)
    clip_inputs: list[str] = []
    for c in clips:
        clip_inputs += ["-i", str(c)]

    def build(venc: list[str]) -> list[str]:
        return [*clip_inputs, *ov_inputs, *gargs, "-map", "[vout]", "-map", "[aout]",
                *venc, *final_audio_args(), "-movflags", "+faststart", "-f", "mp4", str(tmp)]

    log(f"Montando o vídeo final: {N} take(s), {final_duration:.2f} s, velocidade {speed:g}×.", "info")
    try:
        used = _encode_with_fallback(build, encoder, export.quality, fps=F, intermediate=False, tmp_out=tmp,
                                     cwd=work_dir, duration=final_duration, cancel=cancel, on_progress=on_progress,
                                     log=log, what="Exportação")
    finally:
        if script is not None:
            _unlink(script)
    try:
        validation = validate_output(tmp, final_duration, (W, H))
    except ExportError:
        _unlink(tmp)
        raise
    _replace(tmp, out_path)
    log(f"Vídeo exportado com {used} ({validation['duration']:.2f} s).", "success")
    return {"encoder": used, "duration": validation["duration"], "validation": validation}


# ---------------------------------------------------------------- validation / stills


def _fps_of(stream: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = str(stream.get(key) or "")
        try:
            if "/" in raw:
                a, b = raw.split("/", 1)
                if float(b) > 0 and float(a) > 0:
                    return float(a) / float(b)
            elif raw and float(raw) > 0:
                return float(raw)
        except ValueError:
            continue
    return 30.0


def validate_output(path: Path, expected_duration: float, canvas: tuple[int, int]) -> dict:
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        raise ExportError("O arquivo final não foi gerado.", code="missing_output", detail=str(path))
    try:
        info = ffprobe_json(path)
    except FFmpegError as e:
        raise ExportError("O arquivo final está corrompido ou ilegível.", code="unreadable_output",
                          detail=e.detail) from e
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise ExportError("O arquivo final não tem faixa de vídeo.", code="no_video")
    if audio is None:
        raise ExportError("O arquivo final não tem faixa de áudio.", code="no_audio")
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    if (w, h) != (int(canvas[0]), int(canvas[1])):
        raise ExportError(f"Resolução final incorreta: {w}x{h} (esperado {canvas[0]}x{canvas[1]}).",
                          code="wrong_size")
    fps = _fps_of(video)
    try:
        duration = float((info.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = float("nan")
    tol = max(0.25, 2.0 / fps)
    if not (duration == duration) or abs(duration - expected_duration) > tol:
        raise ExportError(
            f"Duração final incorreta: {duration:.2f} s (esperado {expected_duration:.2f} s).",
            code="wrong_duration", detail=f"tolerância {tol:.3f} s")

    def _sd(s: dict) -> float | None:
        try:
            return float(s.get("duration"))
        except (TypeError, ValueError):
            return None

    return {
        "duration": duration,
        "expected": expected_duration,
        "width": w,
        "height": h,
        "fps": round(fps, 3),
        "vcodec": video.get("codec_name"),
        "acodec": audio.get("codec_name"),
        "video_duration": _sd(video),
        "audio_duration": _sd(audio),
        "size": path.stat().st_size,
    }


def extract_frame(take_path: Path, at_s: float, out_png: Path, fmt: FormatSettings, src_w: int, src_h: int,
                  color: ColorInfo | None = None) -> Path:
    out_png = Path(out_png).resolve()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    if color is None:
        try:
            color = probe_color(take_path)
        except Exception:  # best effort: an unreadable file fails just below with a clear error
            color = None
    graph = normalize_graph("0:v:0", "out", src_w, src_h, fmt, color)
    tmp = out_png.with_name(out_png.stem + ".tmp.png")
    for t in (max(0.0, float(at_s)), 0.0):
        _unlink(tmp)
        args = ["-ss", _num(t), "-i", str(Path(take_path).resolve()), "-filter_complex", graph, "-map", "[out]",
                "-frames:v", "1", "-update", "1", "-f", "image2", str(tmp)]
        try:
            run_ffmpeg(args, cwd=out_png.parent, what="Quadro de pré-visualização")
        except FFmpegError:
            if t == 0.0:
                raise
            continue
        if tmp.exists() and tmp.stat().st_size > 0:
            _replace(tmp, out_png)
            return out_png
    raise ProcessingError("Não foi possível extrair um quadro do vídeo.", code="no_frame")


def _neutral_background(work_dir: Path, W: int, H: int) -> Path:
    p = work_dir / f"_preview_bg_{W}x{H}.png"
    if p.exists() and p.stat().st_size > 0:
        return p
    import numpy as np
    from PIL import Image

    yy = np.linspace(0.0, 1.0, H, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, W, dtype=np.float32)[None, :]
    top, bottom = np.array([58, 64, 78], np.float32), np.array([20, 22, 28], np.float32)
    base = top[None, None, :] * (1 - yy[..., None]) + bottom[None, None, :] * yy[..., None]
    glow = np.clip(1.0 - np.sqrt(xx ** 2 + ((yy - 0.35) * 1.6) ** 2), 0, 1)[..., None] * 18.0
    img = np.clip(base + glow, 0, 255).astype(np.uint8)
    tmp = p.with_name(p.stem + ".tmp.png")
    Image.fromarray(img, "RGB").save(tmp)
    _replace(tmp, p)
    return p


def render_preview(out_png: Path, canvas, *, work_dir: Path, background_png: Path | None = None,
                   ass_name: str | None = None, overlays: Sequence["OverlaySpec"] = (), at_s: float = 0.4,
                   max_width: int = 540) -> Path:
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    out_png = Path(out_png).resolve()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    W, H = int(canvas[0]), int(canvas[1])
    bg = Path(background_png) if background_png else None
    if bg is not None and not bg.is_absolute():
        bg = work_dir / bg
    if bg is None or not bg.exists():
        bg = _neutral_background(work_dir, W, H)
    ow = _even(min(int(max_width), W))
    oh = _even(H * ow / W)
    parts = [f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase:flags=bicubic,crop={W}:{H},setsar=1,"
             f"format=rgb24,setpts={_num(max(0.0, float(at_s)))}/TB[bg]"]
    prev = "[bg]"
    if ass_name:
        parts.append(f"{prev}{_ass_filter(ass_name, work_dir)}[cap]")
        prev = "[cap]"
    ov_inputs, ov_parts, prev = _overlay_chain(prev, overlays or (), 1, work_dir, animated=False, prefix="p")
    parts += ov_parts
    parts.append(f"{prev}scale={ow}:{oh}:flags=lanczos,format=rgb24[out]")
    tmp = out_png.with_name(out_png.stem + f".tmp{os.getpid()}.png")
    args = ["-i", str(bg.resolve()), *ov_inputs, "-filter_complex", ";".join(parts), "-map", "[out]",
            "-frames:v", "1", "-update", "1", "-f", "image2", str(tmp)]
    try:
        run_ffmpeg(args, cwd=work_dir, what="Pré-visualização")
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise ProcessingError("A pré-visualização não foi gerada.", code="preview_failed")
        _replace(tmp, out_png)
    finally:
        _unlink(tmp)
    return out_png
