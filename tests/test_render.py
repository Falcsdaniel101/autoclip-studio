from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from takecut import render
from takecut.denoise import prepare_audio
from takecut.encoders import detect_encoders
from takecut.errors import Cancelled, ExportError, ProcessingError
from takecut.ffmpeg_utils import CancelToken, ffmpeg, ffprobe_json
from takecut.models import (AudioSettings, ExportSettings, FormatSettings, Segment, TakeInfo, TransitionSettings,
                            canvas_size)
from takecut.overlays import OverlaySpec
from takecut.render import (extract_frame, normalize_graph, render_final, render_intermediate, render_preview,
                            validate_output)
from takecut.timeline import build_timeline

EXAMPLES = Path(__file__).resolve().parent / "output_examples"
F = 30
FMT_720 = FormatSettings(orientation="vertical", resolution="720p")


# ---------------------------------------------------------------- helpers


def ff(*args: str, cwd: Path | None = None) -> None:
    subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args], check=True, cwd=cwd)


def take_info(path: Path) -> TakeInfo:
    info = ffprobe_json(path)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    st = os.stat(path)
    return TakeInfo(str(path), float(info["format"]["duration"]), int(v["width"]), int(v["height"]), 30.0, 0,
                    a is not None, v.get("codec_name", ""), (a or {}).get("codec_name", ""), st.st_size, st.st_mtime)


def streams(path: Path) -> tuple[dict, dict | None, float]:
    info = ffprobe_json(path)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    return v, a, float(info["format"]["duration"])


def grab(video: Path, indices) -> dict[int, np.ndarray]:
    v, _a, _d = streams(video)
    w, h = int(v["width"]), int(v["height"])
    idx = sorted(set(int(i) for i in indices))
    sel = "+".join(f"eq(n,{i})" for i in idx)
    cp = subprocess.run([ffmpeg(), "-v", "error", "-i", str(video), "-map", "0:v:0", "-vf",
                         f"select='{sel}',format=rgb24", "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
                        capture_output=True, check=True)
    arr = np.frombuffer(cp.stdout, np.uint8).reshape(-1, h, w, 3)
    assert len(arr) == len(idx), f"wanted frames {idx}, decoded {len(arr)}"
    return dict(zip(idx, arr))


def luma_track(video: Path, size=(36, 64)) -> np.ndarray:
    cp = subprocess.run([ffmpeg(), "-v", "error", "-i", str(video), "-map", "0:v:0", "-vf",
                         f"scale={size[0]}:{size[1]},format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
                        capture_output=True, check=True)
    return np.frombuffer(cp.stdout, np.uint8).reshape(-1, size[1], size[0]).mean(axis=(1, 2))


def pcm(video: Path, sr: int = 48000) -> np.ndarray:
    cp = subprocess.run([ffmpeg(), "-v", "error", "-i", str(video), "-map", "0:a:0", "-f", "s16le", "-acodec",
                         "pcm_s16le", "-ac", "2", "-ar", str(sr), "-"], capture_output=True, check=True)
    return np.frombuffer(cp.stdout, np.int16).reshape(-1, 2)


def mad(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.abs(a.astype(np.int16) - b.astype(np.int16)).mean())


def onsets(flags: np.ndarray, min_gap: int) -> list[int]:
    out: list[int] = []
    prev = False
    for i, f in enumerate(flags):
        if f and not prev and (not out or i - out[-1] >= min_gap):
            out.append(i)
        prev = bool(f)
    return out


class Logs:
    def __init__(self):
        self.items: list[tuple[str, str]] = []

    def __call__(self, message: str, level: str = "info") -> None:
        self.items.append((level, message))

    def has(self, level: str, text: str = "") -> bool:
        return any(lv == level and text in m for lv, m in self.items)


SOURCES = {
    "testsrc": "testsrc2=s={W}x{H}:r=30:d={d}",
    "red": "color=c=0xC83228:s={W}x{H}:r=30:d={d},drawgrid=w=90:h=90:t=6:c=white@0.9",
    "blue": "color=c=0x1E50C8:s={W}x{H}:r=30:d={d},drawbox=x=iw/4:y=ih/4:w=iw/2:h=ih/2:color=yellow:t=12",
    "gray": "color=c=0x202020:s={W}x{H}:r=30:d={d}",
}


def make_clip(path: Path, kind: str, dur: float = 2.0, size=(720, 1280), freq: int = 440) -> Path:
    """Synthetic intermediate in the same format render_intermediate produces (mkv, pcm 48k stereo)."""
    W, H = size
    ff("-f", "lavfi", "-i", SOURCES[kind].format(W=W, H=H, d=dur), "-f", "lavfi",
       "-i", f"sine=f={freq}:r=48000:d={dur}", "-map", "0:v", "-map", "1:a",
       "-vf", f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,{render.BT709_TAGS}",
       "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-pix_fmt", "yuv420p", "-g", "60",
       "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
       "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", "-f", "matroska", str(path))
    return path


def clip_durations(clips) -> list[float]:
    return [streams(c)[2] for c in clips]


def thumbs_strip(frames: list[np.ndarray], out: Path, width: int = 180, gap: int = 6) -> None:
    ims = [Image.fromarray(f) for f in frames]
    h = int(round(ims[0].height * width / ims[0].width))
    sheet = Image.new("RGB", (len(ims) * width + (len(ims) - 1) * gap, h), (255, 255, 255))
    for k, im in enumerate(ims):
        sheet.paste(im.resize((width, h), Image.LANCZOS), (k * (width + gap), 0))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)


def windows_font() -> Path | None:
    base = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in ("arialbd.ttf", "arial.ttf", "segoeui.ttf", "verdana.ttf"):
        if (base / name).is_file():
            return base / name
    return None


ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, \
StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,110,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,6,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def square(x: int, y: int, size: int, bgr: str) -> str:
    return (f"{{\\an7\\pos({x},{y})\\bord0\\shad0\\1c&H{bgr}&\\p1}}"
            f"m 0 0 l {size} 0 {size} {size} 0 {size}{{\\p0}}")


def write_ass(path: Path, canvas, events: list[tuple[str, str, str]]) -> None:
    W, H = canvas
    lines = [f"Dialogue: 0,{a},{b},Default,,0,0,0,,{text}" for a, b, text in events]
    path.write_text(ASS_HEADER.format(W=W, H=H) + "\n".join(lines) + "\n", encoding="utf-8")


def install_font(work: Path) -> None:
    font = windows_font()
    (work / "fonts").mkdir(parents=True, exist_ok=True)
    if font is not None:
        shutil.copy2(font, work / "fonts" / font.name)


def badge_png(path: Path, size: int = 60) -> Path:
    Image.new("RGBA", (size, size), (0, 0, 0, 255)).save(path)
    return path


def is_green(region: np.ndarray) -> bool:
    m = region.reshape(-1, 3).mean(axis=0)
    return m[1] > 200 and m[0] < 70 and m[2] < 70


def black_top(frame: np.ndarray, x0: int, x1: int, y0: int, y1: int, min_count: int) -> int | None:
    band = frame[y0:y1, x0:x1]
    black = (band.max(axis=2) < 50).sum(axis=1)
    rows = np.nonzero(black >= min_count)[0]
    return int(rows[0] + y0) if len(rows) else None


# ---------------------------------------------------------------- normalize_graph (string level)


def test_normalize_graph_structure():
    vert = FormatSettings(orientation="vertical", fit_mode="blur")
    tail = f"setsar=1,fps=30,format=yuv420p,{render.BT709_TAGS}"
    g = normalize_graph("in", "out", 1080, 1920, vert)
    assert g == f"[in]{tail}[out]"
    g = normalize_graph("[0:v:0]", "[o]", 720, 1280, vert)
    assert g.startswith("[0:v:0]scale=1080:1920") and g.endswith(f"{tail}[o]")
    blur = normalize_graph("a", "b", 1920, 1080, vert)
    assert blur.startswith("[a]split=2") and blur.endswith(f"{tail}[b]")
    assert "boxblur" in blur and "scale=426:240" in blur and "crop=136:240" in blur and "overlay=x=0:y=656" in blur
    pad = normalize_graph("a", "b", 1920, 1080, FormatSettings(fit_mode="pad", pad_color="#336699"))
    assert "pad=1080:1920:0:656:color=0x336699" in pad
    crop = normalize_graph("a", "b", 1920, 1080, FormatSettings(fit_mode="crop", fps=25))
    assert "scale=3414:1920" in crop and "crop=1080:1920:1167:0" in crop and "fps=25" in crop
    hz = normalize_graph("a", "b", 1080, 1920, FormatSettings(orientation="horizontal", resolution="720p"))
    assert "overlay=x=438:y=0" in hz  # 1280x720 canvas, 360x720 fitted copy centred
    # two blur graphs in one filtergraph never share pad labels
    assert "[b_bg]" in blur and "[c_bg]" in normalize_graph("x", "c", 1920, 1080, vert)


def test_frame_segments_track_kept_duration():
    keep = [Segment(0.5, 2.6), Segment(4.11, 6.3), Segment(6.25, 7.0)]
    fr = render._frame_segments(keep, 8.0, 30)
    assert fr[0] == (15, 78)
    assert len(fr) == 2  # overlapping segments are merged
    total = sum(b - a for a, b in fr)
    assert abs(total / 30 - (2.1 + (7.0 - 4.11))) <= 0.5 / 30
    assert render._frame_segments([Segment(3.0, 3.0)], 8.0, 30) == []


def test_input_errors_are_reported_before_running_ffmpeg(tmp_path):
    tl = build_timeline([2.0, 2.0], TransitionSettings(["dissolve"], 0.3), 1.0)
    clips = [tmp_path / "a.mkv", tmp_path / "b.mkv"]
    kw = dict(fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(), work_dir=tmp_path, encoder="libx264")
    with pytest.raises(ProcessingError) as e:
        render_final(clips, tl, tmp_path / "o.mp4", ass_name="nao_existe.ass", overlays=[], **kw)
    assert e.value.code == "captions_missing"
    with pytest.raises(ProcessingError) as e:
        render_final(clips, tl, tmp_path / "o.mp4", ass_name=None,
                     overlays=[OverlaySpec("nao_existe.png", 0, 0, 10, 10, 0.0, None)], **kw)
    assert e.value.code == "overlay_missing"
    with pytest.raises(ProcessingError) as e:
        render_final(clips[:1], tl, tmp_path / "o.mp4", ass_name=None, overlays=[], **kw)
    assert e.value.code == "timeline_mismatch"
    take = TakeInfo(str(tmp_path / "x.mp4"), 5.0, 1080, 1920, 30.0, 0, True, "h264", "aac", 1, 0.0)
    with pytest.raises(ProcessingError) as e:
        render_intermediate(take, [Segment(2.0, 2.0)], tmp_path / "a.wav", tmp_path / "c.mkv", FMT_720,
                            encoder="libx264")
    assert e.value.code == "empty_keep"
    assert not list(tmp_path.glob("*.mp4")) and not list(tmp_path.glob("*.mkv"))


def test_plan_video_frames():
    tl = build_timeline([2.0, 2.0, 2.0], TransitionSettings(["cut", "dissolve"], 0.4), 1.0)
    n, starts, overlaps = render._plan_video(tl, 30)
    assert n == [60, 60, 60]
    assert overlaps == [0, 12]
    assert starts == [0, 60, 108]


# ---------------------------------------------------------------- normalize_graph (real renders)


def pattern(w: int, h: int) -> Image.Image:
    img = Image.new("RGB", (w, h), (40, 40, 40))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, w // 2, h // 2], fill=(220, 40, 40))
    d.rectangle([w // 2, 0, w, h // 2], fill=(40, 200, 60))
    d.rectangle([0, h // 2, w // 2, h], fill=(40, 80, 220))
    d.rectangle([w // 2, h // 2, w, h], fill=(230, 210, 40))
    r = min(w, h) // 6
    d.ellipse([w // 2 - r, h // 2 - r, w // 2 + r, h // 2 + r], fill=(250, 250, 250))
    return img


def white_bbox(region: np.ndarray) -> tuple[int, int, int, int]:
    m = region.min(axis=2) > 225
    ys, xs = np.nonzero(m)
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


SRC_SIZES = {"vertical": (1080, 1920), "horizontal": (1920, 1080), "4x3": (1440, 1080)}


@pytest.mark.slow
@pytest.mark.parametrize("fit", ["blur", "pad", "crop"])
@pytest.mark.parametrize("orientation", ["vertical", "horizontal"])
@pytest.mark.parametrize("src", ["vertical", "horizontal", "4x3"])
def test_normalize_fit_modes(tmp_path, src, orientation, fit):
    sw, sh = SRC_SIZES[src]
    srcimg = pattern(sw, sh)
    srcimg.save(tmp_path / "src.png")
    fmt = FormatSettings(orientation=orientation, fit_mode=fit, pad_color="#336699")
    W, H = canvas_size(fmt)
    out = extract_frame(tmp_path / "src.png", 0.0, tmp_path / "out.png", fmt, sw, sh)
    img = np.asarray(Image.open(out).convert("RGB"))
    assert img.shape == (H, W, 3)

    same_aspect = abs(sw * H - sh * W) <= 0.01 * sh * W
    if same_aspect:
        ref, (x, y) = np.asarray(srcimg.resize((W, H), Image.BICUBIC)), (0, 0)
    elif fit == "crop":
        s = max(W / sw, H / sh)
        big = srcimg.resize((round(sw * s), round(sh * s)), Image.BICUBIC)
        cx, cy = (big.width - W) // 2, (big.height - H) // 2
        ref, (x, y) = np.asarray(big.crop((cx, cy, cx + W, cy + H))), (0, 0)
    else:
        s = min(W / sw, H / sh)
        fw, fh = min(W, round(sw * s / 2) * 2), min(H, round(sh * s / 2) * 2)
        ref, (x, y) = np.asarray(srcimg.resize((fw, fh), Image.BICUBIC)), ((W - fw) // 2, (H - fh) // 2)
    rh, rw = ref.shape[:2]
    m = 6
    content = img[y:y + rh, x:x + rw]
    assert mad(content[m:-m, m:-m], ref[m:-m, m:-m]) < 6.0

    # the circle stays a circle (no distortion) and stays centred
    x0, y0, x1, y1 = white_bbox(content)
    cw, ch = x1 - x0 + 1, y1 - y0 + 1
    assert abs(cw - ch) <= max(3, 0.03 * cw), (cw, ch)
    assert abs((x + (x0 + x1) / 2) - W / 2) <= 3 and abs((y + (y0 + y1) / 2) - H / 2) <= 3

    if not same_aspect and fit != "crop":
        # 4 px off the picture edge: 4:2:0 chroma resampling taps reach that far (BT.709 decode amplifies the bleed)
        bands = [img[:, : x - 4], img[:, x + rw + 4:]] if x > 6 else [img[: y - 4], img[y + rh + 4:]]
        for band in bands:
            assert band.size > 0
            if fit == "pad":
                assert np.abs(band.reshape(-1, 3).astype(int) - [0x33, 0x66, 0x99]).max() <= 6
            else:
                flat = band.astype(np.int16)
                assert flat.std() > 4  # not a flat bar: blurred copy of the picture
                grad = max(np.abs(np.diff(flat, axis=0)).mean(), np.abs(np.diff(flat, axis=1)).mean())
                assert grad < 2.5  # smooth (blurred)
    if src == "vertical" and orientation == "horizontal" and fit == "blur":
        Image.fromarray(img).save(EXAMPLES / "normalize_vertical_to_horizontal_blur.png")


# ---------------------------------------------------------------- shared fixture intermediates


@pytest.fixture(scope="module")
def fixture_clips(tmp_path_factory):
    """Three real fixture takes → aligned audio → cut intermediates (two keep segments each)."""
    mp = pytest.MonkeyPatch()
    home = tmp_path_factory.mktemp("render_home")
    mp.setenv("AUTOCLIP_HOME", str(home))
    mp.setenv("TAKECUT_HOME", str(home))
    work = tmp_path_factory.mktemp("render_clips")
    takes = sorted((Path(__file__).resolve().parent / "fixtures" / "Videos").glob("*.mp4"))[:3]
    fmt = FormatSettings()
    out = []
    try:
        for i, p in enumerate(takes):
            take = take_info(p)
            a48, a16 = work / f"a48_{i}.wav", work / f"a16_{i}.wav"
            prepare_audio(take, a48, a16, AudioSettings())
            keep = [Segment(0.3, 2.4), Segment(3.3, min(take.duration - 0.2, 6.0))]
            log = Logs()
            clip = work / f"clip_{i}.mkv"
            dur = render_intermediate(take, keep, a48, clip, fmt, encoder="libx264", log=log)
            out.append({"take": take, "keep": keep, "a48": a48, "clip": clip, "duration": dur, "log": log})
        yield out
    finally:
        mp.undo()


@pytest.mark.slow
def test_render_intermediate_fixture(fixture_clips):
    c = fixture_clips[0]
    keep, clip = c["keep"], c["clip"]
    target = sum(s.end - s.start for s in keep)
    assert abs(c["duration"] - target) <= 1 / F + 0.02
    v, a, fdur = streams(clip)
    assert (int(v["width"]), int(v["height"])) == (1080, 1920)
    assert a["codec_name"] == "pcm_s16le" and int(a["sample_rate"]) == 48000 and int(a["channels"]) == 2
    assert abs(fdur - target) <= 1 / F + 0.02
    nframes = len(luma_track(clip))
    assert abs(nframes / F - target) <= 1 / F + 1e-6

    audio = pcm(clip)
    assert abs(len(audio) / 48000 - target) <= 1 / F + 0.02
    f_seg0 = round(2.1 * F)
    b = f_seg0 * 48000 // F
    peak = np.abs(audio).max()
    assert peak > 3000
    assert np.abs(audio[b - 2:b + 3]).max() <= max(300, 0.02 * peak)  # 8 ms fades: no click at the cut
    src = pcm(c["a48"])
    s0 = round(3.3 * F) * 48000 // F
    seg = slice(800, 40000)
    diff = np.abs(audio[b + seg.start:b + seg.stop].astype(int) - src[s0 + seg.start:s0 + seg.stop].astype(int))
    assert diff.max() <= 2  # audio of segment 2 is the source audio at 3.3 s, sample-exact

    # picture of segment 2 is the source picture at 3.3 s (match by the burned-in timecode corner)
    out_frames = grab(clip, [10, f_seg0 + 3])
    src_frames = grab(Path(c["take"].path), range(0, 30))
    src_frames.update(grab(Path(c["take"].path), range(92, 112)))
    corner = (slice(0, 40), slice(0, 110))

    def best(frame):
        return min(src_frames, key=lambda k: mad(src_frames[k][corner], frame[corner]))

    assert best(out_frames[10]) == 9 + 10
    assert best(out_frames[f_seg0 + 3]) == 99 + 3


@pytest.mark.slow
def test_render_intermediate_horizontal_to_vertical_and_bad_encoder(horizontal_takes, tmp_path):
    take = take_info(horizontal_takes[0])
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    keep = [Segment(1.0, 2.0), Segment(2.5, 3.5), Segment(5.0, 5.9)]
    log = Logs()
    dur = render_intermediate(take, keep, tmp_path / "a48.wav", tmp_path / "c.mkv", FMT_720,
                              encoder="nao_existe_enc", log=log)
    assert abs(dur - 2.9) <= 1 / F + 0.02
    v, a, _ = streams(tmp_path / "c.mkv")
    assert (int(v["width"]), int(v["height"])) == (720, 1280) and v["codec_name"] == "h264"
    assert log.has("warn", "libx264")
    assert not list(tmp_path.glob("*.tmp*"))


@pytest.mark.slow
def test_render_intermediate_hw_failure_falls_back(tmp_path):
    avail = detect_encoders()
    bad = next((e for e in ("h264_nvenc", "h264_qsv", "h264_amf") if not avail.get(e)), None)
    if bad is None:
        pytest.skip("todos os encoders de hardware funcionam nesta máquina")
    src = tmp_path / "s.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=2", "-f", "lavfi", "-i", "sine=f=300:r=48000:d=2",
       "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src))
    take = take_info(src)
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    log = Logs()
    dur = render_intermediate(take, [Segment(0.2, 1.4)], tmp_path / "a48.wav", tmp_path / "c.mkv",
                              FormatSettings(orientation="horizontal", resolution="720p", fit_mode="pad"),
                              encoder=bad, log=log)
    assert abs(dur - 1.2) <= 1 / F + 0.02
    assert log.has("warn", bad) and log.has("warn", "libx264")


# ---------------------------------------------------------------- render_final: transitions


TRANSITION_CASES = [
    (["cut", "dissolve"], 1.0),
    (["slideleft", "zoomout"], 1.5),
    (["hblur", "flash"], 1.0),
    (["slideup", "zoomin"], 1.5),
    (["slideright", "zoomout"], 1.0),
]


@pytest.fixture(scope="module")
def synth_clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("synth")
    return [make_clip(d / "c0.mkv", "testsrc", freq=330), make_clip(d / "c1.mkv", "red", freq=550),
            make_clip(d / "c2.mkv", "blue", freq=770)]


@pytest.mark.slow
@pytest.mark.parametrize("order,speed", TRANSITION_CASES, ids=["-".join(o) + f"@{s}" for o, s in TRANSITION_CASES])
def test_render_final_transitions(synth_clips, tmp_path, order, speed):
    tl = build_timeline(clip_durations(synth_clips), TransitionSettings(order, 0.4), speed)
    work = tmp_path / "final"
    log = Logs()
    res = render_final(synth_clips, tl, tmp_path / "out.mp4", fmt=FMT_720, export=ExportSettings(speed=speed),
                       audio=AudioSettings(normalize_loudness=False), ass_name=None, overlays=[], work_dir=work,
                       encoder="libx264", log=log)
    out = tmp_path / "out.mp4"
    assert res["encoder"] == "libx264"
    assert abs(res["duration"] - tl.final_duration) <= 1 / F + 0.02
    v, a, _ = streams(out)
    assert (int(v["width"]), int(v["height"])) == (720, 1280)
    assert a["codec_name"] == "aac" and int(a["sample_rate"]) == 48000 and int(a["channels"]) == 2
    val = res["validation"]
    assert abs(val["video_duration"] - val["audio_duration"]) <= 0.05
    assert abs(len(luma_track(out)) - round(tl.final_duration * F)) <= 1
    assert not list(tmp_path.glob("*.tmp*")) and not list(work.glob("_*graph*"))

    n, starts, overlaps = render._plan_video(tl, F)
    for j in tl.joins:
        a0 = starts[j.index + 1]
        if j.kind == "cut":
            assert overlaps[j.index] == 0
            fr = grab(out, [int((a0 - 3) / speed), int((a0 + 3) / speed)])
            assert mad(*fr.values()) > 10
            continue
        ov = overlaps[j.index]
        assert ov == round(j.duration * F) or abs(ov - j.duration * F) <= 1
        idx = {
            "before": int((a0 - 4) / speed),
            "q1": int(round((a0 + ov * 0.25) / speed)),
            "mid": int(round((a0 + ov * 0.5) / speed)),
            "q3": int(round((a0 + ov * 0.75) / speed)),
            "after": int(np.ceil((a0 + ov + 4) / speed)),
        }
        fr = grab(out, idx.values())
        before, mid, after = fr[idx["before"]], fr[idx["mid"]], fr[idx["after"]]
        assert mad(mid, before) > 8, j.kind
        assert mad(mid, after) > 8, j.kind
        thumbs_strip([fr[idx[k]] for k in ("before", "q1", "mid", "q3", "after")],
                     EXAMPLES / f"transition_{j.kind}.png")


@pytest.mark.slow
def test_zoomout_transition_geometry(tmp_path):
    """The custom zoomout: the outgoing picture shrinks toward the centre and reveals the incoming clip."""
    c0 = make_clip(tmp_path / "a.mkv", "testsrc")
    c1 = make_clip(tmp_path / "b.mkv", "gray")
    tl = build_timeline(clip_durations([c0, c1]), TransitionSettings(["zoomout"], 0.5), 1.0)
    render_final([c0, c1], tl, tmp_path / "z.mp4", fmt=FMT_720, export=ExportSettings(),
                 audio=AudioSettings(normalize_loudness=False), ass_name=None, overlays=[], work_dir=tmp_path / "w",
                 encoder="libx264")
    n, starts, overlaps = render._plan_video(tl, F)
    a0, ov = starts[1], overlaps[0]
    assert ov == 15
    W, H = 720, 1280
    ks = [1, 4, 7, 10, 13]
    out = grab(tmp_path / "z.mp4", [a0 - 5] + [a0 + k for k in ks] + [a0 + ov + 5])
    src = grab(c0, [n[0] - ov + k for k in ks])
    incoming = out[a0 + ov + 5]
    widths = []
    for k in ks:
        frame = out[a0 + k]
        p = 1 - (k + 0.5) / ov
        s = p * p * (3 - 2 * p)
        ew, eh = max(2, int(W * s / 2) * 2), max(2, int(H * s / 2) * 2)
        diff = np.abs(frame.astype(int) - incoming.astype(int)).max(axis=2) > 40
        cols = np.nonzero(diff.sum(axis=0) >= max(3, eh // 10))[0]
        rows = np.nonzero(diff.sum(axis=1) >= max(3, ew // 10))[0]
        x0, x1, y0, y1 = cols.min(), cols.max(), rows.min(), rows.max()
        assert abs((x0 + x1) / 2 - W / 2) <= 3 and abs((y0 + y1) / 2 - H / 2) <= 3, k
        assert abs((x1 - x0 + 1) - ew) <= 6 and abs((y1 - y0 + 1) - eh) <= 6, (k, x1 - x0 + 1, ew)
        # everything outside the shrinking picture is the incoming clip
        outside = np.ones((H, W), bool)
        outside[(H - eh) // 2:(H + eh) // 2, (W - ew) // 2:(W + ew) // 2] = False
        assert np.abs(frame[outside].astype(int) - incoming[outside].astype(int)).mean() < 3
        if ew >= 60:  # inside: the outgoing frame, scaled down (not cropped)
            ref = np.asarray(Image.fromarray(src[n[0] - ov + k]).resize((ew, eh), Image.BICUBIC))
            box = frame[(H - eh) // 2:(H + eh) // 2, (W - ew) // 2:(W + ew) // 2]
            assert mad(box[4:-4, 4:-4], ref[4:-4, 4:-4]) < 12, k
        widths.append(x1 - x0 + 1)
    assert widths == sorted(widths, reverse=True) and widths[0] > 0.9 * W and widths[-1] < 0.1 * W
    thumbs_strip([out[a0 - 5]] + [out[a0 + k] for k in ks] + [out[a0 + ov + 5]], EXAMPLES / "zoomout_transition.png")


# ---------------------------------------------------------------- render_final: real takes, ASS, overlay, speed


@pytest.mark.slow
def test_render_final_fixture_with_captions_and_overlay(fixture_clips, tmp_path):
    clips = [c["clip"] for c in fixture_clips]
    speed = 1.25
    tl = build_timeline([c["duration"] for c in fixture_clips], TransitionSettings(["zoomout", "slideleft"], 0.35),
                        speed)
    fmt = FormatSettings()
    W, H = canvas_size(fmt)
    work = tmp_path / "final"
    work.mkdir()
    install_font(work)
    write_ass(work / "captions.ass", (W, H), [
        ("0:00:01.00", "0:00:02.20", "{\\an5\\pos(540,1000)}TESTE"),
        ("0:00:01.00", "0:00:02.20", square(440, 1400, 200, "00FF00")),
    ])
    badge_png(work / "badge.png", 60)
    ov = OverlaySpec(png="badge.png", x=60, y=900, w=120, h=120, start=0.5, end=2.5, motion="bounce", bounce_px=80,
                     bounce_hz=0.5)
    log = Logs()
    out = tmp_path / "Video Final.mp4"
    res = render_final(clips, tl, out, fmt=fmt, export=ExportSettings(speed=speed, quality="standard"),
                       audio=AudioSettings(normalize_loudness=True), ass_name="captions.ass", overlays=[ov],
                       work_dir=work, encoder="auto", log=log)
    assert res["encoder"] in {k for k, ok in detect_encoders().items() if ok}
    assert abs(res["duration"] - tl.final_duration) <= 1 / F + 0.02
    assert abs(tl.final_duration - (sum(c["duration"] for c in fixture_clips) - 0.7) / speed) < 1e-6
    val = res["validation"]
    assert (val["width"], val["height"]) == (W, H)
    assert abs(val["video_duration"] - val["audio_duration"]) <= 0.05
    assert log.has("success")

    fr = grab(out, [8, 15, 30, 45, 60, 64, 75, 80])
    sq = (slice(1420, 1580), slice(460, 620))
    assert not is_green(fr[15][sq])
    assert is_green(fr[45][sq])
    assert is_green(fr[60][sq])  # 2.0 s: inside the final-timeline window (not shifted by the speed-up)
    assert is_green(fr[64][sq])
    assert not is_green(fr[75][sq])
    txt = (slice(920, 1080), slice(240, 840))
    white = lambda f: int((f[txt].min(axis=2) > 225).sum())
    assert white(fr[45]) > 800 and white(fr[15]) < 100

    top = lambda f: black_top(f, 70, 170, 700, 1100, 60)
    assert top(fr[8]) is None  # before the enable window
    assert abs(top(fr[30]) - 900) <= 3  # |sin| = 0
    assert abs(top(fr[45]) - 820) <= 3  # |sin| = 1 → raised by bounce_px
    assert abs(top(fr[60]) - 900) <= 3
    assert top(fr[80]) is None  # after the enable window
    Image.fromarray(fr[45]).save(EXAMPLES / "final_frame_captions_overlay.png")

    audio = pcm(out).astype(np.float64) / 32768
    rms = np.sqrt((audio[:, 0] ** 2).mean())
    assert 0.03 < rms < 0.5


# ---------------------------------------------------------------- A/V sync through the whole chain


def make_sync_take(path: Path, audio_delay: float = 0.0, dur: float = 3.0) -> None:
    flash = "drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,1.49,1.59)'"
    beep_at = 1.5 - audio_delay
    a = f"aevalsrc='if(between(t,{beep_at},{beep_at + 0.1}),0.6*sin(2*PI*1000*t),0)':s=48000:d={dur - audio_delay}"
    args = ["-f", "lavfi", "-i", f"color=c=black:s=720x1280:r=30:d={dur},{flash}"]
    if audio_delay:
        args += ["-itsoffset", str(audio_delay)]
    args += ["-f", "lavfi", "-i", a, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", str(path)]
    ff(*args)


@pytest.mark.slow
def test_av_sync_whole_chain(tmp_path):
    speed = 1.5
    clips, durs = [], []
    for i, delay in enumerate((0.0, 0.2, 0.0)):
        src = tmp_path / f"t{i}.mp4"
        make_sync_take(src, delay)
        take = take_info(src)
        prepare_audio(take, tmp_path / f"a{i}.wav", tmp_path / f"b{i}.wav", AudioSettings())
        keep = [Segment(0.0, 0.8), Segment(1.2, 3.0)]
        clip = tmp_path / f"c{i}.mkv"
        durs.append(render_intermediate(take, keep, tmp_path / f"a{i}.wav", clip, FMT_720, encoder="libx264"))
        clips.append(clip)
    tl = build_timeline(durs, TransitionSettings(["dissolve"], 0.3), speed)
    out = tmp_path / "sync.mp4"
    render_final(clips, tl, out, fmt=FMT_720, export=ExportSettings(speed=speed), audio=AudioSettings(),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    expected = [(tl.clip_starts[i] + 1.1) / speed for i in range(3)]
    flashes = [i / F for i in onsets(luma_track(out) > 100, 5)]
    audio = np.abs(pcm(out)[:, 0].astype(np.float64))
    env = np.convolve(audio, np.ones(48) / 48, mode="same")
    beeps = [i / 48000 for i in onsets(env > 0.25 * env.max(), 48000 // 4)]
    assert len(flashes) == 3 and len(beeps) == 3, (flashes, beeps)
    for e, fl, bp in zip(expected, flashes, beeps):
        assert abs(fl - e) <= 1.5 / F, (fl, e)
        assert abs(bp - e) <= 1.5 / F, (bp, e)
        assert abs(fl - bp) <= 1.5 / F, (fl, bp)


# ---------------------------------------------------------------- render_final: fallback, cancel, long graphs


@pytest.mark.slow
def test_render_final_bad_encoder_falls_back(synth_clips, tmp_path):
    tl = build_timeline(clip_durations(synth_clips[:2]), TransitionSettings(["flash"], 0.3), 1.0)
    log = Logs()
    res = render_final(synth_clips[:2], tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(),
                       audio=AudioSettings(), ass_name=None, overlays=[], work_dir=tmp_path / "w",
                       encoder="encoder_inexistente", log=log)
    assert res["encoder"] == "libx264"
    assert log.has("warn", "libx264")
    assert (tmp_path / "o.mp4").exists()


@pytest.mark.slow
def test_render_final_hw_failure_falls_back(synth_clips, tmp_path):
    avail = detect_encoders()
    bad = next((e for e in ("h264_nvenc", "h264_qsv", "h264_amf") if not avail.get(e)), None)
    if bad is None:
        pytest.skip("todos os encoders de hardware funcionam nesta máquina")
    tl = build_timeline(clip_durations(synth_clips[:2]), TransitionSettings(["cut"], 0.3), 1.0)
    log = Logs()
    res = render_final(synth_clips[:2], tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(),
                       audio=AudioSettings(), ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder=bad,
                       log=log)
    assert res["encoder"] == "libx264"
    assert log.has("warn", bad)
    assert abs(res["duration"] - tl.final_duration) <= 1 / F + 0.02


@pytest.mark.slow
def test_render_final_cancelled(synth_clips, tmp_path):
    tok = CancelToken()
    tok.cancel()
    tl = build_timeline(clip_durations(synth_clips), TransitionSettings(["dissolve"], 0.3), 1.0)
    with pytest.raises(Cancelled):
        render_final(synth_clips, tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(),
                     audio=AudioSettings(), ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264",
                     cancel=tok)
    assert not (tmp_path / "o.mp4").exists() and not list(tmp_path.glob("*.tmp*"))


@pytest.mark.slow
def test_render_final_many_clips_script_graph(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "MAX_INLINE_GRAPH", 0)
    kinds = ["testsrc", "red", "blue", "gray"]
    clips = [make_clip(tmp_path / f"m{i}.mkv", kinds[i % 4], dur=0.8, freq=200 + 50 * i) for i in range(9)]
    order = ["dissolve", "cut", "flash", "slideleft", "slideright", "slideup", "zoomin", "zoomout", "hblur"]
    tl = build_timeline(clip_durations(clips), TransitionSettings(order, 0.3), 1.2)
    work = tmp_path / "w"
    res = render_final(clips, tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(speed=1.2),
                       audio=AudioSettings(), ass_name=None, overlays=[], work_dir=work, encoder="libx264")
    assert abs(res["duration"] - tl.final_duration) <= 1 / F + 0.02
    assert not list(work.glob("_final_graph_*"))


@pytest.mark.slow
def test_render_final_single_short_clip_speed2(tmp_path):
    clip = make_clip(tmp_path / "one.mkv", "testsrc", dur=1.0)
    tl = build_timeline(clip_durations([clip]), TransitionSettings(["dissolve"], 0.4), 2.0)
    assert tl.joins == []
    res = render_final([clip], tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(speed=2.0),
                       audio=AudioSettings(normalize_loudness=True), ass_name=None, overlays=[],
                       work_dir=tmp_path / "w", encoder="libx264")
    assert abs(res["duration"] - 0.5) <= 1 / F + 0.02
    assert abs(len(luma_track(tmp_path / "o.mp4")) - 15) <= 1


@pytest.mark.slow
@pytest.mark.parametrize("order", [["slideup", "zoomout"], ["flash"]], ids=["slideup-zoomout", "flash"])
def test_render_final_tiny_clips_short_transitions(tmp_path, order):
    clips = [make_clip(tmp_path / "a.mkv", "testsrc", dur=0.2), make_clip(tmp_path / "b.mkv", "red", dur=0.14),
             make_clip(tmp_path / "c.mkv", "blue", dur=0.5)]
    tl = build_timeline(clip_durations(clips), TransitionSettings(order, 0.3), 1.0)
    assert all(j.kind != "cut" and j.duration < 0.1 for j in tl.joins)
    _n, _s, overlaps = render._plan_video(tl, F)
    assert all(o >= 1 for o in overlaps)
    res = render_final(clips, tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(),
                       ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    assert abs(res["duration"] - tl.final_duration) <= 1 / F + 0.02


@pytest.mark.slow
def test_render_final_absolute_ass_and_overlay_paths(synth_clips, tmp_path):
    other = tmp_path / "elsewhere dir"
    other.mkdir()
    write_ass(other / "c.ass", (720, 1280), [("0:00:00.00", "0:00:09.00", square(100, 100, 120, "00FF00"))])
    badge_png(other / "b.png", 40)
    ov = OverlaySpec(png=str(other / "b.png"), x=400, y=600, w=40, h=40, start=0.0, end=None)
    tl = build_timeline(clip_durations(synth_clips[:2]), TransitionSettings(["cut"], 0.3), 1.0)
    work = tmp_path / "w"
    render_final(synth_clips[:2], tl, tmp_path / "o.mp4", fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(),
                 ass_name=str(other / "c.ass"), overlays=[ov], work_dir=work, encoder="libx264")
    fr = grab(tmp_path / "o.mp4", [20, 90])
    for f in fr.values():
        assert is_green(f[110:210, 110:210])
        assert f[605:635, 405:435].max() < 50


# ---------------------------------------------------------------- validate_output


@pytest.mark.slow
def test_validate_output(tmp_path):
    good = tmp_path / "good.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=720x1280:r=30:d=2", "-f", "lavfi", "-i", "sine=r=48000:d=2", "-c:v",
       "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(good))
    res = validate_output(good, 2.0, (720, 1280))
    assert abs(res["duration"] - 2.0) < 0.1 and res["vcodec"] == "h264" and res["acodec"] == "aac"
    validate_output(good, 2.2, (720, 1280))  # within max(0.25, 2/fps)
    with pytest.raises(ExportError) as e:
        validate_output(good, 3.0, (720, 1280))
    assert e.value.code == "wrong_duration" and e.value.kind == "export"
    with pytest.raises(ExportError) as e:
        validate_output(good, 1.5, (720, 1280))
    assert e.value.code == "wrong_duration"
    with pytest.raises(ExportError) as e:
        validate_output(good, 2.0, (1080, 1920))
    assert e.value.code == "wrong_size"
    mute = tmp_path / "mute.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=720x1280:r=30:d=2", "-c:v", "libx264", "-preset", "ultrafast",
       "-pix_fmt", "yuv420p", str(mute))
    with pytest.raises(ExportError) as e:
        validate_output(mute, 2.0, (720, 1280))
    assert e.value.code == "no_audio"
    with pytest.raises(ExportError) as e:
        validate_output(tmp_path / "missing.mp4", 2.0, (720, 1280))
    assert e.value.code == "missing_output"
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"not a video" * 100)
    with pytest.raises(ExportError) as e:
        validate_output(junk, 2.0, (720, 1280))
    assert e.value.code == "unreadable_output"


# ---------------------------------------------------------------- stills: extract_frame / render_preview


@pytest.mark.slow
def test_extract_frame_fixture(horizontal_takes, tmp_path):
    take = take_info(horizontal_takes[0])
    fmt = FormatSettings(orientation="vertical", fit_mode="blur")
    out = extract_frame(Path(take.path), 1.0, tmp_path / "bg.png", fmt, take.width, take.height)
    with Image.open(out) as im:
        assert im.size == (1080, 1920)
    out2 = extract_frame(Path(take.path), 999.0, tmp_path / "bg2.png", fmt, take.width, take.height)
    with Image.open(out2) as im:  # past the end: falls back to the first frame
        assert im.size == (1080, 1920)


@pytest.mark.slow
def test_render_preview_neutral_with_captions_and_overlay(tmp_path):
    work = tmp_path / "prev"
    work.mkdir()
    install_font(work)
    canvas = (1080, 1920)
    write_ass(work / "p.ass", canvas, [
        ("0:00:00.00", "0:00:01.00", "{\\an5\\pos(540,1300)}LEGENDA"),
        ("0:00:00.00", "0:00:01.00", square(440, 1400, 200, "00FF00")),
        ("0:00:00.00", "0:00:00.30", square(100, 100, 200, "0000FF")),
    ])
    badge_png(work / "badge.png", 60)
    ov = OverlaySpec(png="badge.png", x=60, y=900, w=120, h=120, start=5.0, end=6.0, motion="bounce", bounce_px=80,
                     bounce_hz=1.6)
    out = render_preview(tmp_path / "preview.png", canvas, work_dir=work, ass_name="p.ass", overlays=[ov],
                         at_s=0.4, max_width=540)
    img = np.asarray(Image.open(out).convert("RGB"))
    assert img.shape == (960, 540, 3)
    assert is_green(img[705:795, 225:315])
    assert img[455:505, 35:85].max() < 50  # overlay always shown, not animated
    corner = img[55:95, 55:95].reshape(-1, 3).mean(axis=0)
    assert not (corner[0] > 200 and corner[1] < 70)  # event that ended before at_s is not drawn
    Image.fromarray(img).save(EXAMPLES / "render_preview_neutral.png")
    assert not list(tmp_path.glob("*.tmp*")) and not list(work.glob("*.tmp*"))


@pytest.mark.slow
def test_render_preview_with_background(horizontal_takes, tmp_path):
    take = take_info(horizontal_takes[0])
    fmt = FormatSettings(orientation="horizontal")
    bg = extract_frame(Path(take.path), 1.0, tmp_path / "bg.png", fmt, take.width, take.height)
    work = tmp_path / "w"
    out = render_preview(tmp_path / "p.png", canvas_size(fmt), work_dir=work, background_png=bg, max_width=640)
    with Image.open(out) as im:
        assert im.size == (640, 360)
        small = np.asarray(im.convert("RGB"))
    ref = np.asarray(Image.open(bg).convert("RGB").resize((640, 360), Image.LANCZOS))
    assert mad(small, ref) < 4
    neutral = render_preview(tmp_path / "n.png", canvas_size(fmt), work_dir=work, max_width=4000)
    with Image.open(neutral) as im:
        assert im.size == (1920, 1080)


@pytest.mark.slow
@pytest.mark.parametrize("fit", ["crop", "pad", "blur"])
def test_normalize_anamorphic_source_not_stretched(tmp_path, fit):
    from takecut.media import probe

    src = tmp_path / "ana.mp4"
    # coded 320x240 with 2:1 pixels = 640x240 on screen; a coded 100x100 square shows as a 2:1 rectangle
    ff("-f", "lavfi", "-i", "color=black:s=320x240:r=30:d=0.4", "-vf",
       "drawbox=x=110:y=70:w=100:h=100:color=white:t=fill,setsar=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
       str(src))
    info = probe(src)
    assert (info.width, info.height) == (640, 240)
    fmt = FormatSettings(orientation="horizontal", resolution="720p", fit_mode=fit)
    png = extract_frame(src, 0.1, tmp_path / "f.png", fmt, info.width, info.height)
    a = np.asarray(Image.open(png).convert("L")) > 200
    ys, xs = np.nonzero(a)
    w, h = xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
    assert abs(w / h - 2.0) < 0.08, (fit, w, h)


# ---------------------------------------------------------------- v2: Flash centred on the cut


def flat_clip(path: Path, rgb: str, dur: float = 2.0, size=(720, 1280)) -> Path:
    W, H = size
    ff("-f", "lavfi", "-i", f"color=c={rgb}:s={W}x{H}:r=30:d={dur}", "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={dur}",
       "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8", "-pix_fmt", "yuv420p",
       "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", "-f", "matroska", str(path))
    return path


@pytest.mark.slow
@pytest.mark.parametrize("dur", [0.4, 0.5])
def test_flash_white_peak_is_centred_on_the_cut(tmp_path, dur):
    """User report: the white peak came right after the cut start. Now A -> white -> B is symmetric around the
    middle of the transition and the whole transition lasts the configured duration."""
    a = flat_clip(tmp_path / "a.mkv", "0x303030")
    b = flat_clip(tmp_path / "b.mkv", "0x585858")
    tl = build_timeline([2.0, 2.0], TransitionSettings(["flash"], dur), 1.0)
    out = tmp_path / "flash.mp4"
    render_final([a, b], tl, out, fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(normalize_loudness=False),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    y = luma_track(out)
    _n, starts, overlaps = render._plan_video(tl, F)
    a0, ov = starts[1], overlaps[0]
    assert ov == round(dur * F)
    ya, yb = y[a0 - 3], y[a0 + ov + 2]
    seg = y[a0:a0 + ov]
    peak = int(np.argmax(seg))
    assert abs(peak - (ov - 1) / 2) <= 1, (peak, ov, np.round(seg).tolist())
    assert seg.max() >= 235
    rise, fall = seg[:peak + 1], seg[peak:]
    assert np.all(np.diff(rise) >= -0.5) and np.all(np.diff(fall) <= 0.5)
    # first / last transition frames are close to their neighbours (no jump into white)
    assert abs(seg[0] - ya) <= 0.12 * (seg.max() - ya), (seg[0], ya)
    assert abs(seg[-1] - yb) <= 0.12 * (seg.max() - yb), (seg[-1], yb)
    # symmetric whiteness: frame k mirrors frame ov-1-k
    wa = (seg - ya) / (255 - ya)
    wb = (seg - yb) / (255 - yb)
    for k in range(ov // 2):
        assert abs(wa[k] - wb[ov - 1 - k]) <= 0.06, (k, wa[k], wb[ov - 1 - k])
    # outside the transition the clips are untouched
    assert abs(y[a0 - 2] - ya) < 1 and abs(y[a0 + ov + 1] - yb) < 1


# ---------------------------------------------------------------- v2: overlay visibility windows (arrow modes)


def badge_top(frame: np.ndarray, x0: int, x1: int) -> int | None:
    return black_top(frame, x0, x1, 300, 1200, 30)


@pytest.mark.slow
def test_render_final_overlay_windows_and_arrow_modes(synth_clips, tmp_path):
    from takecut.models import ArrowSettings
    from takecut.overlays import render_arrow

    tl = build_timeline(clip_durations(synth_clips[:2]), TransitionSettings(["cut"], 0.3), 1.0)  # 4.0 s
    work = tmp_path / "w"
    work.mkdir()
    badge_png(work / "badge.png", 60)
    ov = OverlaySpec(png="badge.png", x=60, y=900, w=60, h=60, start=0.5, end=1.0, motion="bounce", bounce_px=60,
                     bounce_hz=0.7, windows=[(0.5, 1.0), (2.0, 2.6)])
    hidden = OverlaySpec(png="badge.png", x=400, y=500, w=60, h=60, start=0.0, end=0.0, windows=[],
                         warning="Nenhum intervalo da seta cabe na duração do vídeo; a seta foi omitida.")
    arrow = render_arrow(ArrowSettings(enabled=True, mode="last", last_seconds=1.5, color="#FF3B5C", label=""), (720, 1280),
                         tmp_path / "arrow.png", tl.final_duration)
    assert arrow.windows == [(2.5, 4.0)]
    log = Logs()
    out = tmp_path / "o.mp4"
    render_final(synth_clips[:2], tl, out, fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(),
                 ass_name=None, overlays=[ov, hidden, arrow], work_dir=work, encoder="libx264", log=log)
    assert log.has("warn", "seta foi omitida")
    fr = grab(out, [12, 15, 22, 33, 60, 66, 81, 90, 110])
    top = lambda k: badge_top(fr[k], 65, 115)
    assert top(12) is None and top(33) is None and top(81) is None
    assert abs(top(15) - 900) <= 3  # window start: at rest
    assert abs(top(60) - 900) <= 3  # second window: bounce restarts (global phase would be 35 px up)
    assert top(22) < 880 and top(66) < 880  # bouncing inside the windows
    for k in fr:  # the overlay without windows never appears
        assert fr[k][505:555, 405:455].max() > 50
    red = lambda f: int((np.abs(f.astype(int) - [255, 59, 92]).max(axis=2) < 40).sum())
    assert red(fr[60]) < 50 and red(fr[90]) > 2000 and red(fr[110]) > 2000  # "last 1.5 s" arrow


@pytest.mark.slow
@pytest.mark.parametrize("canvas", [(1080, 1920), (1920, 1080)], ids=["9x16", "16x9"])
def test_render_preview_shows_arrow_in_every_mode(tmp_path, canvas):
    from takecut.models import ArrowSettings
    from takecut.overlays import render_arrow

    cases = [dict(mode="entire"), dict(mode="first", first_seconds=2), dict(mode="last", last_seconds=5),
             dict(mode="custom", custom_ranges=[[5, 10]]), dict(mode="custom", custom_ranges=[[70, 80]]),
             dict(mode="custom")]
    sizes = set()
    for k, kw in enumerate(cases):
        work = tmp_path / f"p{k}"
        spec = render_arrow(ArrowSettings(enabled=True, color="#FF3B5C", **kw), canvas, work / "arrow.png", 60.0)
        assert spec is not None
        out = render_preview(work / "prev.png", canvas, work_dir=work, overlays=[spec], max_width=canvas[0])
        img = np.asarray(Image.open(out).convert("RGB")).astype(int)
        body = np.abs(img - [255, 59, 92]).max(axis=2) < 25
        assert body.sum() > 5000, kw
        ys, xs = np.nonzero(body)
        sizes.add((xs.max() - xs.min(), ys.max() - ys.min()))
    assert len(sizes) == 1  # same arrow whatever the timing


# ---------------------------------------------------------------- v2: R12 audio longer than video


def make_marker_take(path: Path, video_s: float, audio_s: float, at: float = 1.0) -> Path:
    flash = f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,{at},{at + 0.1})'"
    beep = f"aevalsrc='if(between(t,{at},{at + 0.1}),0.6*sin(2*PI*1000*t),0)':s=48000:d={audio_s}"
    ff("-f", "lavfi", "-i", f"color=c=black:s=720x1280:r=30:d={video_s},{flash}", "-f", "lavfi", "-i", beep,
       "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-b:a", "128k", str(path))
    return path


def marker_times(video: Path) -> tuple[list[float], list[float]]:
    flashes = [i / F for i in onsets(luma_track(video) > 100, 5)]
    audio = np.abs(pcm(video)[:, 0].astype(np.float64))
    env = np.convolve(audio, np.ones(48) / 48, mode="same")
    beeps = [i / 48000 for i in onsets(env > 0.25 * env.max(), 48000 // 4)]
    return flashes, beeps


@pytest.mark.slow
def test_r12_audio_longer_than_video_keeps_later_takes_in_sync(tmp_path):
    srcs = [make_marker_take(tmp_path / "A.mp4", 3.0, 5.0), make_marker_take(tmp_path / "B.mp4", 3.0, 3.0)]
    clips, durs = [], []
    logs = Logs()
    for i, src in enumerate(srcs):
        take = take_info(src)
        prepare_audio(take, tmp_path / f"a{i}.wav", tmp_path / f"b{i}.wav", AudioSettings(noise_reduction=False))
        clip = tmp_path / f"c{i}.mkv"
        durs.append(render_intermediate(take, [Segment(0.0, take.duration)], tmp_path / f"a{i}.wav", clip, FMT_720,
                                        encoder="libx264", log=logs))
        clips.append(clip)
    assert durs[0] == pytest.approx(5.0, abs=0.05)
    assert logs.has("warn", "A.mp4")  # the user is told the take's picture was frozen
    tl = build_timeline(durs, TransitionSettings(["cut"], 0.3), 1.0)
    out = tmp_path / "o.mp4"
    render_final(clips, tl, out, fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(normalize_loudness=False),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    flashes, beeps = marker_times(out)
    expected = [1.0, durs[0] + 1.0]
    assert len(flashes) == 2 and len(beeps) == 2, (flashes, beeps)
    for e, fl, bp in zip(expected, flashes, beeps):
        assert abs(fl - e) <= 1.5 / F and abs(bp - e) <= 1.5 / F, (expected, flashes, beeps)


@pytest.mark.slow
def test_r12_render_final_pads_a_short_video_stream(tmp_path):
    """An intermediate whose video stream is 2 s shorter than its audio must not shift the following clips."""
    a = tmp_path / "a.mkv"
    flash = "drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,1.0,1.1)'"
    beep = "aevalsrc='if(between(t,1.0,1.1),0.6*sin(2*PI*1000*t),0)':s=48000:d=5"
    ff("-f", "lavfi", "-i", f"color=c=black:s=720x1280:r=30:d=3,{flash}", "-f", "lavfi", "-i", beep, "-map", "0:v",
       "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le",
       "-f", "matroska", str(a))
    b = tmp_path / "b.mkv"
    ff("-i", str(make_marker_take(tmp_path / "B.mp4", 3.0, 3.0)), "-c:v", "copy", "-c:a", "pcm_s16le", "-ar", "48000",
       "-ac", "2", "-f", "matroska", str(b))
    durs = clip_durations([a, b])
    assert durs[0] == pytest.approx(5.0, abs=0.05)
    tl = build_timeline(durs, TransitionSettings(["dissolve"], 0.3), 1.0)
    out = tmp_path / "o.mp4"
    render_final([a, b], tl, out, fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(normalize_loudness=False),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    flashes, beeps = marker_times(out)
    expected = [1.0, tl.clip_starts[1] + 1.0]
    assert len(flashes) == 2 and len(beeps) == 2, (flashes, beeps)
    for e, fl, bp in zip(expected, flashes, beeps):
        assert abs(fl - e) <= 1.5 / F and abs(bp - e) <= 1.5 / F, (expected, flashes, beeps)


# ---------------------------------------------------------------- v2: R13 the join never mixes two voices


def tone_clip(path: Path, freq: int, on: float, off: float, dur: float = 3.0) -> Path:
    expr = f"if(between(t,{on},{off}),0.4*sin(2*PI*{freq}*t),0)"
    ff("-f", "lavfi", "-i", f"testsrc2=s=720x1280:r=30:d={dur}", "-f", "lavfi", "-i",
       f"aevalsrc='{expr}':s=48000:d={dur}", "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
       "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-ac", "2", "-f", "matroska", str(path))
    return path


def tone_level(x: np.ndarray, freq: float, sr: int = 48000) -> float:
    n = np.arange(len(x))
    return float(2 * np.abs(np.dot(x, np.exp(-2j * np.pi * freq * n / sr))) / max(1, len(x)))


@pytest.mark.slow
def test_r13_join_does_not_mix_or_soften_the_voices(tmp_path):
    from takecut.models import Word

    a = tone_clip(tmp_path / "a.mkv", 500, 0.1, 2.75)  # "speech" until 2.75 s, then 0.25 s of silence
    b = tone_clip(tmp_path / "b.mkv", 900, 0.2, 2.9)  # 0.2 s of silence, then "speech"
    words = [[Word("a", 0.1, 2.75)], [Word("b", 0.2, 2.9)]]
    keeps = [[Segment(0.0, 3.0)], [Segment(0.0, 3.0)]]
    tl = build_timeline([3.0, 3.0], TransitionSettings(["dissolve"], 1.2), 1.0, words_per_clip=words, keeps=keeps)
    j = tl.joins[0]
    assert j.kind == "dissolve" and 0.3 < j.duration < 0.45
    out = tmp_path / "o.mp4"
    render_final([a, b], tl, out, fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(normalize_loudness=False),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    x = pcm(out)[:, 0].astype(np.float64) / 32768
    sr = 48000
    a_end, b_start = 2.75, tl.clip_starts[1] + 0.2  # where each voice ends / starts in the final video
    assert a_end < b_start
    win = int(0.02 * sr)
    steady_a = tone_level(x[int(1.0 * sr):int(1.0 * sr) + 4 * win], 500)
    steady_b = tone_level(x[int((b_start + 1.0) * sr):int((b_start + 1.0) * sr) + 4 * win], 900)
    t = 2.0
    while t < b_start + 0.5:
        seg = x[int(t * sr):int(t * sr) + win]
        la, lb = tone_level(seg, 500) / steady_a, tone_level(seg, 900) / steady_b
        assert min(la, lb) < 0.05, (t, la, lb)  # never both voices at once
        t += 0.01
    # the last syllable of take A and the first of take B keep their level (no cross-fade attenuation)
    tail = tone_level(x[int((a_end - 0.06) * sr):int((a_end - 0.01) * sr)], 500) / steady_a
    head = tone_level(x[int((b_start + 0.01) * sr):int((b_start + 0.06) * sr)], 900) / steady_b
    assert tail > 0.89 and head > 0.89, (tail, head)  # within 1 dB


@pytest.mark.slow
def test_r13_legacy_full_crossfade_still_fades_linearly(tmp_path):
    """Without word info the join keeps the requested length and a plain linear cross-fade (sum of gains = 1)."""
    a = tone_clip(tmp_path / "a.mkv", 500, 0.0, 3.0)
    b = tone_clip(tmp_path / "b.mkv", 500, 0.0, 3.0)
    tl = build_timeline([3.0, 3.0], TransitionSettings(["dissolve"], 0.6), 1.0)
    assert tl.joins[0].audio_fade == pytest.approx((0.0, 0.6))
    out = tmp_path / "o.mp4"
    render_final([a, b], tl, out, fmt=FMT_720, export=ExportSettings(), audio=AudioSettings(normalize_loudness=False),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    x = pcm(out)[:, 0].astype(np.float64) / 32768
    sr = 48000
    o = tl.clip_starts[1]
    # in-phase tones with complementary linear gains: the level stays constant through the whole overlap
    rms = lambda t: float(np.sqrt((x[int(t * sr):int((t + 0.04) * sr)] ** 2).mean()))
    steady = rms(1.0)
    for f in (0.1, 0.3, 0.5):
        assert 0.9 < rms(o + f * 0.6) / steady < 1.1, f
    assert abs(len(x) / sr - tl.final_duration) < 0.05


# ---------------------------------------------------------------- v2 media review: F2 HDR, F3 GOP lead, F4 WebM, F5


HDR_PATTERN = ("color=c=0xC83228:s=1280x720:r=30:d={d},drawbox=x=640:y=0:w=640:h=360:color=0x28C83C:t=fill,"
               "drawbox=x=0:y=360:w=640:h=360:color=0x808080:t=fill,"
               "drawbox=x=640:y=360:w=640:h=360:color=0xF0F0F0:t=fill,format=gbrp")
HDR_TRC = {"hlg": "arib-std-b67", "pq": "smpte2084"}
FMT_H720 = FormatSettings(orientation="horizontal", resolution="720p")
BT709_OUT = ("yuv420p", "bt709", "bt709", "bt709", "tv")


def hdr_take(path: Path, kind: str, d: float = 2.0) -> Path:
    """10-bit HEVC BT.2020 HLG/PQ like an iPhone/Samsung recording, reference white at 203 nits."""
    trc = HDR_TRC[kind]
    ff("-f", "lavfi", "-i", HDR_PATTERN.format(d=d), "-f", "lavfi", "-i", f"sine=f=440:d={d}:sample_rate=48000",
       "-vf", f"zscale=tin=bt709:pin=bt709:min=gbr:rin=full:t={trc}:p=bt2020:m=bt2020nc:r=tv:npl=203,"
              "format=yuv420p10le",
       "-c:v", "libx265", "-x265-params", f"log-level=error:colorprim=bt2020:transfer={trc}:colormatrix=bt2020nc",
       "-c:a", "aac", str(path))
    return path


def sdr_take(path: Path, d: float = 2.0) -> Path:
    ff("-f", "lavfi", "-i", HDR_PATTERN.format(d=d), "-f", "lavfi", "-i", f"sine=f=440:d={d}:sample_rate=48000",
       "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
       "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-c:a", "aac", str(path))
    return path


def patches(frame: np.ndarray) -> dict[str, np.ndarray]:
    h, w = frame.shape[:2]

    def at(fx: float, fy: float) -> np.ndarray:
        y, x = int(fy * h), int(fx * w)
        return frame[y - 10:y + 10, x - 10:x + 10].reshape(-1, 3).mean(axis=0)

    return {"red": at(0.25, 0.25), "green": at(0.75, 0.25), "gray": at(0.25, 0.75), "white": at(0.75, 0.75)}


def assert_sane_sdr(frame: np.ndarray) -> None:
    """Close to the SDR original (red 200,50,36 / green 40,200,60 / gray 128 / white 240), not washed out."""
    p = patches(frame)
    assert p["red"][0] > 160 and p["red"][0] > 3 * p["red"][1], p
    assert p["green"][1] > 160 and p["green"][1] > 3 * p["green"][0], p
    assert 105 < p["gray"].mean() < 150, p
    assert p["white"].mean() > 190, p


def color_tags(path: Path) -> tuple:
    v = streams(path)[0]
    return (v.get("pix_fmt"), v.get("color_space"), v.get("color_transfer"), v.get("color_primaries"),
            v.get("color_range"))


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["hlg", "pq"])
def test_f2_hdr_take_is_tone_mapped_to_bt709(tmp_path, kind):
    src = hdr_take(tmp_path / f"{kind}.mov", kind)
    take = take_info(src)
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    clip = tmp_path / "clip.mkv"
    render_intermediate(take, [Segment(0.2, 1.8)], tmp_path / "a48.wav", clip, FMT_H720, encoder="libx264")
    assert color_tags(clip) == BT709_OUT
    assert_sane_sdr(grab(clip, [10])[10])
    png = extract_frame(src, 0.5, tmp_path / "prev.png", FMT_H720, take.width, take.height)
    assert_sane_sdr(np.asarray(Image.open(png).convert("RGB")))


@pytest.mark.slow
@pytest.mark.parametrize("order", [("sdr", "hlg"), ("hlg", "sdr")])
def test_f2_mixed_sdr_hdr_export_is_bt709_whatever_the_order(tmp_path, order):
    clips, durs = [], []
    for i, kind in enumerate(order):
        src = sdr_take(tmp_path / "sdr.mp4") if kind == "sdr" else hdr_take(tmp_path / "hlg.mov", "hlg")
        take = take_info(src)
        prepare_audio(take, tmp_path / f"a{i}.wav", tmp_path / f"b{i}.wav", AudioSettings(noise_reduction=False))
        clip = tmp_path / f"c{i}.mkv"
        durs.append(render_intermediate(take, [Segment(0.0, take.duration)], tmp_path / f"a{i}.wav", clip, FMT_H720,
                                        encoder="libx264"))
        clips.append(clip)
    tl = build_timeline(durs, TransitionSettings(["cut"], 0.3), 1.0)
    out = tmp_path / "o.mp4"
    render_final(clips, tl, out, fmt=FMT_H720, export=ExportSettings(), audio=AudioSettings(normalize_loudness=False),
                 ass_name=None, overlays=[], work_dir=tmp_path / "w", encoder="libx264")
    assert color_tags(out) == BT709_OUT
    frames = grab(out, [15, 75])
    assert_sane_sdr(frames[15])
    assert_sane_sdr(frames[75])
    sdr_frame = frames[15 if order[0] == "sdr" else 75]
    assert np.abs(patches(sdr_frame)["red"] - np.array([199, 47, 36])).max() < 15  # the SDR take is untouched


def test_f2_normalize_graph_hdr_and_bt601_sources():
    from takecut.media import ColorInfo

    hlg = ColorInfo("arib-std-b67", "bt2020", "bt2020nc", "tv", "yuv420p10le")
    for fit in ("blur", "pad", "crop"):
        g = normalize_graph("a", "b", 1920, 1080, FormatSettings(fit_mode=fit), hlg)
        assert "tonemap=tonemap=mobius" in g and "tin=arib-std-b67" in g and g.endswith(f"{render.BT709_TAGS}[b]")
    pad = normalize_graph("a", "b", 1920, 1080, FormatSettings(fit_mode="pad"), hlg)
    assert pad.index("tonemap") < pad.index("pad=")  # the pad colour is painted in SDR
    sd = normalize_graph("a", "b", 720, 1280, FormatSettings(), ColorInfo("", "", "smpte170m", "tv", "yuv420p"))
    assert "in_color_matrix=bt601:in_range=tv:out_color_matrix=bt709:out_range=tv" in sd
    full = normalize_graph("a", "b", 720, 1280, FormatSettings(), ColorInfo("", "", "", "pc", "yuvj420p"))
    assert "in_color_matrix=bt709:in_range=full" in full
    plain = normalize_graph("a", "b", 720, 1280, FormatSettings(), ColorInfo("", "", "bt709", "tv", "yuv420p"))
    assert "in_color_matrix" not in plain and "tonemap" not in plain


def test_f2_hdr_notice_when_ffmpeg_cannot_tone_map(monkeypatch):
    from takecut.media import ColorInfo

    hlg = ColorInfo("arib-std-b67", "bt2020", "bt2020nc", "tv", "yuv420p10le")
    assert render.hdr_notice("a.mov", hlg) is None  # this build has zscale + tonemap
    monkeypatch.setattr(render, "tonemap_mode", lambda: "")
    assert "HDR" in render.hdr_notice("a.mov", hlg)
    assert render.hdr_notice("a.mov", ColorInfo()) is None


def midgop_take(tmp_path: Path) -> Path:
    marks = [1.5, 3.0, 4.6, 5.83, 7.2]
    cond = "+".join(f"between(t,{t},{t + 0.1})" for t in marks)
    gop = tmp_path / "gop.ts"
    ff("-f", "lavfi", "-i",
       f"color=c=black:s=320x240:r=30:d=10,drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='{cond}'",
       "-f", "lavfi", "-i", f"aevalsrc='0.8*sin(2*PI*1000*t)*({cond})':s=48000:d=10", "-c:v", "libx264",
       "-preset", "ultrafast", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-f", "mpegts", str(gop))
    mid = tmp_path / "midgop.mts"
    ff("-i", str(gop), "-ss", "1.0", "-c", "copy", "-copyinkf", "-f", "mpegts", str(mid))
    return mid


@pytest.mark.slow
def test_f3_stream_starting_mid_gop_stays_in_sync(tmp_path):
    """The first GOP of the cut .mts cannot be decoded: the picture must keep the container timeline the audio is
    aligned to (first decodable picture frozen over the lead), not start 1 s early."""
    from takecut.media import probe

    take = probe(midgop_take(tmp_path))
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    clip = tmp_path / "clip.mkv"
    warned: list[str] = []
    render_intermediate(take, [Segment(0.0, take.duration)], tmp_path / "a48.wav", clip,
                        FormatSettings(orientation="horizontal", resolution="720p", fit_mode="pad"),
                        encoder="libx264", warn=warned.append)
    flashes, beeps = marker_times(clip)
    beeps = [b for b in beeps if b > 1.0]  # the first beep's picture was in the undecodable lead
    assert len(flashes) == len(beeps) == 4, (flashes, beeps)
    for fl, bp in zip(flashes, beeps):
        assert abs(fl - bp) <= 2.0 / F, (flashes, beeps)
    assert any("não pode ser decodificado" in w for w in warned), warned


@pytest.mark.slow
def test_f3_normal_take_has_no_lead_warning(tmp_path):
    take = take_info(make_marker_take(tmp_path / "A.mp4", 3.0, 3.0))
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    warned: list[str] = []
    render_intermediate(take, [Segment(0.0, take.duration)], tmp_path / "a48.wav", tmp_path / "c.mkv", FMT_720,
                        encoder="libx264", warn=warned.append)
    assert warned == []
    flashes, beeps = marker_times(tmp_path / "c.mkv")
    assert abs(flashes[0] - 1.0) <= 1.5 / F and abs(beeps[0] - 1.0) <= 1.5 / F


@pytest.mark.slow
def test_f4_webm_without_duration_goes_through_the_chain(tmp_path):
    from takecut.media import probe

    cp = subprocess.run([ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=4", "-f", "lavfi",
                         "-i", "sine=f=440:d=4:sample_rate=48000", "-c:v", "libvpx-vp9", "-deadline", "realtime",
                         "-cpu-used", "8", "-c:a", "libopus", "-f", "webm", "-live", "1", "-"], capture_output=True,
                        check=True)
    src = tmp_path / "28 browser recording.webm"
    src.write_bytes(cp.stdout)
    take = probe(src)
    assert take.duration == pytest.approx(4.0, abs=0.1)
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    dur = render_intermediate(take, [Segment(0.5, 3.5)], tmp_path / "a48.wav", tmp_path / "c.mkv", FMT_720,
                              encoder="libx264")
    assert dur == pytest.approx(3.0, abs=0.05)
    vd, ad = render._av_durations(tmp_path / "c.mkv")
    assert vd == pytest.approx(3.0, abs=0.05) and ad == pytest.approx(3.0, abs=0.05)


def test_f5_encoder_failure_classification():
    missing = "[in#0 @ 0x1] Error opening input: No such file or directory\nError opening input file x.mp4."
    full = ("[vost#0:0/h264_amf @ 0x2] Error submitting a packet to the muxer: No space left on device\n"
            "[out#0/mp4 @ 0x3] Error writing trailer: No space left on device")
    graph = "[AVFilterGraph @ 0x4] No such filter: 'foo'\nError parsing filtergraph"
    qsv = ("[h264_qsv @ 0x5] Error creating a MFX session: -9.\n[vost#0:0/h264_qsv @ 0x6] [enc:h264_qsv @ 0x7] "
           "Error while opening encoder - maybe incorrect parameters such as bit_rate, rate, width or height.")
    amf = "[h264_amf @ 0x8] AMF failed to initialise: 1"
    assert not render._encoder_failure(missing)
    assert not render._encoder_failure(full)
    assert not render._encoder_failure(graph)
    assert render._encoder_failure(qsv)
    assert render._encoder_failure(amf)  # unknown driver message: retrying stays the default
    assert render._first_error_line(qsv).startswith("[h264_qsv")


@pytest.mark.slow
def test_f5_missing_input_is_not_retried_with_libx264(tmp_path):
    from takecut.errors import FFmpegError

    src = make_marker_take(tmp_path / "gone.mp4", 3.0, 3.0)
    take = take_info(src)
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    src.unlink()
    logs = Logs()
    with pytest.raises(FFmpegError) as e:
        render_intermediate(take, [Segment(0.0, 2.0)], tmp_path / "a48.wav", tmp_path / "c.mkv", FMT_720,
                            encoder="h264_amf", log=logs)
    assert e.value.returncode is not None and e.value.returncode < 0  # signed, not 4294967294
    assert "(código -" in e.value.message
    assert not logs.has("warn", "tentando novamente")
    assert sum(1 for lv, m in logs.items if lv == "debug" and m.startswith("$ ")) == 1  # a single ffmpeg run


@pytest.mark.slow
def test_f5_unavailable_hw_encoder_still_falls_back(tmp_path):
    avail = detect_encoders()
    bad = next((n for n in ("h264_qsv", "h264_nvenc", "h264_amf") if not avail.get(n)), None)
    if bad is None:
        pytest.skip("every hardware encoder works on this machine")
    take = take_info(make_marker_take(tmp_path / "A.mp4", 2.0, 2.0))
    prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_reduction=False))
    logs = Logs()
    dur = render_intermediate(take, [Segment(0.0, 2.0)], tmp_path / "a48.wav", tmp_path / "c.mkv", FMT_720,
                              encoder=bad, log=logs)
    assert dur == pytest.approx(2.0, abs=0.05)
    assert logs.has("warn", f"O codificador {bad} falhou")


@pytest.mark.slow
def test_render_final_arrow_badge_pulses(synth_clips, tmp_path):
    """The TikTok-Shop badge (render_arrow, motion "pulse") grows and shrinks in the final MP4 around its centre,
    only inside its window, and never leaves its PNG box."""
    from takecut.models import ArrowSettings, Box
    from takecut.overlays import ARROW_PULSE_PEAK, render_arrow

    tl = build_timeline(clip_durations(synth_clips), TransitionSettings(["cut"], 0.3), 1.0)
    W, H = canvas_size(FMT_720)
    work = tmp_path / "final"
    work.mkdir()
    a = ArrowSettings(enabled=True, mode="custom", custom_ranges=[[0.5, 4.5]], color="#E2241B",
                      position=Box(0.5, 0.75, 0.16, 1.0))
    spec = render_arrow(a, (W, H), work / "arrow.png", tl.final_duration)
    spec.png = "arrow.png"
    out = tmp_path / "out.mp4"
    res = render_final(synth_clips, tl, out, fmt=FMT_720, export=ExportSettings(),
                       audio=AudioSettings(normalize_loudness=False), ass_name=None, overlays=[spec], work_dir=work,
                       encoder="libx264", log=Logs())
    assert abs(res["duration"] - tl.final_duration) <= 1 / F + 0.02
    frames = grab(out, [5] + list(range(30, 52)) + [150])
    box = (slice(spec.y, spec.y + spec.h), slice(spec.x, spec.x + spec.w))

    def pill_width(f):
        px = f[box].astype(int)
        black = (px.max(axis=2) < 25).any(axis=0)  # the pill's black border, column by column
        xs = np.nonzero(black)[0]
        return int(xs.max() - xs.min() + 1) if len(xs) else 0

    assert pill_width(frames[5]) == 0, "hidden before its window"
    assert pill_width(frames[150]) == 0, "hidden after its window"
    widths = [pill_width(frames[i]) for i in range(30, 52)]
    assert min(widths) > 0
    assert max(widths) / min(widths) == pytest.approx(ARROW_PULSE_PEAK, abs=0.04), widths
    Image.fromarray(frames[30 + widths.index(max(widths))]).save(EXAMPLES / "final_frame_arrow_badge.png")

