import os
import subprocess

import pytest
from PIL import Image

from takecut.errors import InputError
from takecut.ffmpeg_utils import ffmpeg, run_ffmpeg
from takecut.media import (VIDEO_EXTS, _rotation, _sar_width, discover_takes, folder_summary, natural_key,
                           probe)

VERTICAL_DURATIONS = {"01.mp4": 8.9, "02.mp4": 8.633333, "03.mp4": 8.233333, "04.mp4": 7.666667,
                      "05.mp4": 7.9, "06.mp4": 6.333333}
HORIZONTAL_DURATIONS = {"take1.mp4": 9.666667, "take2.mp4": 10.533333}


def test_video_exts():
    for e in (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".wmv", ".3gp"):
        assert e in VIDEO_EXTS


def test_natural_key_orders_numbers():
    assert sorted(["take10.mp4", "take2.mp4", "take1.mp4"], key=natural_key) == ["take1.mp4", "take2.mp4", "take10.mp4"]
    assert sorted(["10.mp4", "02.mp4", "01.mp4"], key=natural_key) == ["01.mp4", "02.mp4", "10.mp4"]
    assert natural_key("take2") < natural_key("take10")
    assert natural_key("01") < natural_key("02") < natural_key("10")
    assert sorted(["b.mp4", "A.mp4", "c.mp4"], key=natural_key) == ["A.mp4", "b.mp4", "c.mp4"]
    assert sorted(["Take 3", "take 20", "TAKE 1"], key=natural_key) == ["TAKE 1", "Take 3", "take 20"]
    assert sorted(["2", "intro", "1a", "1"], key=natural_key) == ["1", "1a", "2", "intro"]
    assert sorted(["take10.mp4", "Take2.mp4"], key=natural_key) == ["Take2.mp4", "take10.mp4"]


def test_natural_key_mixed_shapes_never_type_error():
    names = ["a1b2", "a1", "1a", "a", "10", "a01b", "", "a1b10", "a1b2c"]
    out = sorted(names, key=natural_key)
    assert out.index("a1b2") < out.index("a1b10")


def _touch(p, data=b"x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def test_discover_takes_filters_and_sorts(tmp_path):
    for n in ["take10.mp4", "take2.MP4", "take1.mov", ".hidden.mp4", "._take3.mp4", "~take4.mp4", "take5_dn.mp4",
              "TAKE6_DN.mov", "final.partial.mp4", "notes.txt", "clip.wav", "sub/take0.mp4"]:
        _touch(tmp_path / n)
    (tmp_path / "folder.mp4").mkdir()
    got = discover_takes(tmp_path)
    assert [p.name for p in got] == ["take1.mov", "take2.MP4", "take10.mp4"]
    assert all(p.parent == tmp_path for p in got)


def test_discover_takes_skips_unfinished_exports(tmp_path):
    # R24: the encoder writes "<name>.partial.tmp.mp4" next to "<name>.partial.mp4" while exporting
    for n in ["01.mp4", "Aula.partial.mp4", "Aula.partial.tmp.mp4", "Aula (2).PARTIAL.TMP.mp4", "partial.mp4"]:
        _touch(tmp_path / n)
    assert [p.name for p in discover_takes(tmp_path)] == ["01.mp4", "partial.mp4"]
    assert folder_summary(tmp_path)["takes"] == 2


@pytest.mark.skipif(os.name != "nt", reason="atributo oculto do Windows")
def test_discover_takes_skips_windows_hidden(tmp_path):
    import ctypes

    _touch(tmp_path / "a.mp4")
    _touch(tmp_path / "b.mp4")
    assert ctypes.windll.kernel32.SetFileAttributesW(str(tmp_path / "b.mp4"), 0x2)
    assert [p.name for p in discover_takes(tmp_path)] == ["a.mp4"]


def test_discover_takes_errors(tmp_path):
    with pytest.raises(InputError) as e:
        discover_takes(tmp_path / "nope")
    assert e.value.code == "folder_missing"
    _touch(tmp_path / "file.mp4")
    with pytest.raises(InputError):
        discover_takes(tmp_path / "file.mp4")


def test_discover_fixture_folders(fixtures_dir):
    assert [p.name for p in discover_takes(fixtures_dir / "Videos")] == ["01.mp4", "02.mp4", "03.mp4", "04.mp4",
                                                                         "05.mp4", "06.mp4"]
    assert [p.name for p in discover_takes(fixtures_dir / "Horizontal")] == ["take1.mp4", "take2.mp4"]


def test_folder_summary(fixtures_dir, tmp_path):
    s = folder_summary(fixtures_dir / "Videos")
    assert s == {"path": os.fspath(fixtures_dir / "Videos"), "name": "Videos", "takes": 6, "error": None}
    s = folder_summary(str(tmp_path))
    assert s["takes"] == 0 and s["error"] and s["path"] == str(tmp_path)
    s = folder_summary(tmp_path / "missing")
    assert s["takes"] == 0 and "não encontrada" in s["error"]


def test_folder_summary_does_not_probe(tmp_path):
    _touch(tmp_path / "1.mp4", b"not a video")
    _touch(tmp_path / "2.mp4", b"not a video")
    assert folder_summary(tmp_path)["takes"] == 2


def test_probe_vertical_fixtures(vertical_takes):
    assert len(vertical_takes) == 6
    for p in vertical_takes:
        info = probe(p)
        assert (info.width, info.height) == (1080, 1920)
        assert info.rotation == 0
        assert info.fps == pytest.approx(30.0)
        assert info.duration == pytest.approx(VERTICAL_DURATIONS[p.name], abs=0.01)
        assert info.has_audio and info.acodec == "aac" and info.vcodec == "h264"
        st = os.stat(p)
        assert info.size == st.st_size and info.mtime == pytest.approx(st.st_mtime)
        assert os.path.isabs(info.path)
        assert len(info.fingerprint()) == 16


def test_probe_horizontal_fixtures(horizontal_takes):
    assert len(horizontal_takes) == 2
    for p in horizontal_takes:
        info = probe(p)
        assert (info.width, info.height) == (1920, 1080)
        assert info.duration == pytest.approx(HORIZONTAL_DURATIONS[p.name], abs=0.01)
        assert info.has_audio


def _make_src(tmp_path, name="src.mp4", audio=True, size="320x240"):
    args = ["-f", "lavfi", "-i", f"testsrc=duration=1:size={size}:rate=25"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", "-shortest"]
    run_ffmpeg([*args, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", name], cwd=tmp_path)
    return tmp_path / name


def _decoded_size(path, tmp_path):
    out = tmp_path / (path.stem + "_frame.png")
    run_ffmpeg(["-i", str(path), "-frames:v", "1", str(out)], cwd=tmp_path)
    with Image.open(out) as im:
        return im.size


@pytest.mark.parametrize("rot,expect_rot,swapped", [(90, 90, True), (-90, 270, True), (270, 270, True),
                                                    (180, 180, False)])
def test_probe_rotation_swaps_display_size(tmp_path, rot, expect_rot, swapped):
    src = _make_src(tmp_path)
    out = tmp_path / f"rot{expect_rot}.mp4"
    run_ffmpeg(["-display_rotation", str(rot), "-i", src.name, "-c", "copy", out.name], cwd=tmp_path)
    info = probe(out)
    assert info.rotation == expect_rot
    assert (info.width, info.height) == ((240, 320) if swapped else (320, 240))
    assert _decoded_size(out, tmp_path) == (info.width, info.height)


def test_rotation_from_tags_and_sar():
    assert _rotation({"tags": {"rotate": "90"}}) == 90
    assert _rotation({"tags": {"rotate": "-90"}}) == 270
    assert _rotation({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]}) == 270
    assert _rotation({}) == 0
    assert _sar_width({"sample_aspect_ratio": "1:1"}, 1920) == 1920
    assert _sar_width({"sample_aspect_ratio": "0:1"}, 1920) == 1920
    assert _sar_width({"sample_aspect_ratio": "4:3"}, 1440) == 1920


def test_probe_sar_display_width(tmp_path):
    src = _make_src(tmp_path, audio=False)
    out = tmp_path / "anamorphic.mp4"
    run_ffmpeg(["-i", src.name, "-vf", "setsar=4/3", "-c:v", "libx264", "-preset", "ultrafast", out.name], cwd=tmp_path)
    info = probe(out)
    assert (info.width, info.height) == (428, 240)


def test_probe_no_audio(tmp_path):
    info = probe(_make_src(tmp_path, "silent.mp4", audio=False))
    assert info.has_audio is False and info.acodec == ""
    assert info.duration == pytest.approx(1.0, abs=0.05)
    assert info.fps == pytest.approx(25.0)


def test_probe_mkv_duration(tmp_path):
    src = _make_src(tmp_path)
    out = tmp_path / "inter.mkv"
    run_ffmpeg(["-i", src.name, "-c:v", "copy", "-c:a", "pcm_s16le", out.name], cwd=tmp_path)
    info = probe(out)
    assert info.duration == pytest.approx(1.0, abs=0.06)
    assert info.acodec == "pcm_s16le"


def test_probe_unreadable(tmp_path):
    bad = tmp_path / "broken.mp4"
    bad.write_bytes(b"\x00garbage" * 100)
    with pytest.raises(InputError) as e:
        probe(bad)
    assert e.value.code == "unreadable"
    assert "broken.mp4" in e.value.message and "Não foi possível" in e.value.message
    with pytest.raises(InputError) as e:
        probe(tmp_path / "missing.mp4")
    assert e.value.code == "unreadable"


def test_probe_audio_only_is_input_error(tmp_path):
    out = tmp_path / "audio.mp4"
    run_ffmpeg(["-f", "lavfi", "-i", "sine=duration=0.5", "-c:a", "aac", out.name], cwd=tmp_path)
    with pytest.raises(InputError) as e:
        probe(out)
    assert "vídeo" in e.value.message


def test_ffmpeg_available():
    cp = subprocess.run([ffmpeg(), "-hide_banner", "-version"], capture_output=True, text=True)
    assert cp.returncode == 0


def live_webm(path):
    """Browser MediaRecorder-like WebM: muxed live, no duration anywhere in the container."""
    cp = subprocess.run([ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=4", "-f", "lavfi",
                         "-i", "sine=f=440:d=4:sample_rate=48000", "-c:v", "libvpx-vp9", "-deadline", "realtime",
                         "-cpu-used", "8", "-c:a", "libopus", "-f", "webm", "-live", "1", "-"], capture_output=True,
                        check=True)
    path.write_bytes(cp.stdout)
    return path


def test_probe_webm_without_duration_metadata(tmp_path):
    from takecut.ffmpeg_utils import ffprobe_json

    src = live_webm(tmp_path / "28 browser recording.webm")
    data = ffprobe_json(src)
    assert "duration" not in data["format"] and all("duration" not in s for s in data["streams"])
    info = probe(src)
    assert info.duration == pytest.approx(4.0, abs=0.1)
    assert info.vcodec == "vp9" and info.has_audio


def test_color_info_from_stream():
    from takecut.media import color_info

    hlg = color_info({"color_transfer": "arib-std-b67", "color_primaries": "bt2020", "color_space": "bt2020nc",
                      "color_range": "tv", "pix_fmt": "yuv420p10le"})
    assert hlg.hdr and not hlg.is_rgb and hlg.matrix == "bt2020nc"
    assert color_info({"color_transfer": "smpte2084"}).hdr
    sdr = color_info({"color_transfer": "unknown", "pix_fmt": "yuvj420p", "color_range": "pc"})
    assert not sdr.hdr and sdr.transfer == "" and sdr.range == "pc"
    assert color_info({"pix_fmt": "rgba"}).is_rgb and color_info(None) == color_info({})
