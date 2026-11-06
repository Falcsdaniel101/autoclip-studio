import json
import os
import re
import subprocess
import threading

import pytest

from takecut import encoders as enc
from takecut.ffmpeg_utils import ffmpeg, ffmpeg_version, ffprobe_json, run_ffmpeg
from takecut.paths import config_dir

QUALITIES = ("standard", "high", "max")


@pytest.fixture(autouse=True)
def _fresh_cache():
    enc.reset_cache()
    yield
    enc.reset_cache()


def _value(args, flag):
    return args[args.index(flag) + 1]


@pytest.mark.parametrize("name", enc.CANDIDATES)
@pytest.mark.parametrize("fps", [24, 30, 60])
def test_encoder_args_common_shape(name, fps):
    for q in QUALITIES:
        for inter in (False, True):
            a = enc.encoder_args(name, q, fps=fps, intermediate=inter)
            assert a[:2] == ["-c:v", name]
            assert a[-4:] == ["-pix_fmt", "yuv420p", "-g", str(2 * fps)]
            assert all(isinstance(x, str) for x in a)


def test_encoder_args_quality_values():
    assert [_value(enc.encoder_args("libx264", q), "-crf") for q in QUALITIES] == ["23", "20", "17"]
    assert _value(enc.encoder_args("libx264", "standard", intermediate=True), "-crf") == "16"
    assert _value(enc.encoder_args("libx264", "high"), "-preset") == "veryfast"
    amf = [enc.encoder_args("h264_amf", q) for q in QUALITIES]
    assert [(_value(a, "-qp_i"), _value(a, "-qp_p")) for a in amf] == [("24", "24"), ("21", "21"), ("18", "18")]
    assert _value(amf[0], "-quality") == "quality" and _value(amf[0], "-rc") == "cqp"
    assert _value(enc.encoder_args("h264_amf", "max", intermediate=True), "-qp_i") == "16"
    nv = [enc.encoder_args("h264_nvenc", q) for q in QUALITIES]
    assert [_value(a, "-cq") for a in nv] == ["25", "21", "18"]
    assert _value(nv[0], "-preset") == "p5" and _value(nv[0], "-rc") == "vbr" and _value(nv[0], "-b:v") == "0"
    assert [_value(enc.encoder_args("h264_qsv", q), "-global_quality") for q in QUALITIES] == ["25", "21", "18"]
    assert [_value(enc.encoder_args("h264_mf", q), "-b:v") for q in QUALITIES] == ["6M", "10M", "16M"]
    assert _value(enc.encoder_args("h264_mf", "high", fps=25), "-g") == "50"
    with pytest.raises(ValueError):
        enc.encoder_args("prores", "high")


def test_encoder_args_tag_bt709_limited_range():
    for name in enc.CANDIDATES:
        for inter in (False, True):
            a = enc.encoder_args(name, "high", intermediate=inter)
            assert [_value(a, f) for f in ("-color_primaries", "-color_trc", "-colorspace", "-color_range")] == \
                ["bt709", "bt709", "bt709", "tv"]


def test_audio_args():
    assert enc.final_audio_args() == ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    assert enc.intermediate_audio_args() == ["-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"]


def test_pick_encoder_fallbacks():
    none = {n: False for n in enc.CANDIDATES}
    sw = dict(none, libx264=True)
    assert enc.pick_encoder("auto", sw) == "libx264"
    assert enc.pick_encoder("auto", none) == "libx264"
    assert enc.pick_encoder("auto", dict(sw, h264_amf=True)) == "h264_amf"
    assert enc.pick_encoder("auto", dict(sw, h264_amf=True, h264_nvenc=True)) == "h264_nvenc"
    assert enc.pick_encoder("auto", dict(sw, h264_qsv=True)) == "h264_qsv"
    assert enc.pick_encoder("auto", dict(sw, h264_amf=True, h264_qsv=True)) == "h264_amf"
    assert enc.pick_encoder("auto", dict(sw, h264_mf=True)) == "libx264"
    assert enc.pick_encoder("h264_mf", dict(sw, h264_mf=True)) == "h264_mf"
    assert enc.pick_encoder("h264_amf", dict(sw, h264_amf=True, h264_nvenc=True)) == "h264_amf"
    assert enc.pick_encoder("h264_nvenc", dict(sw, h264_amf=True)) == "libx264"
    assert enc.pick_encoder("h264_qsv", sw) == "libx264"
    assert enc.pick_encoder("libx264", dict(sw, h264_amf=True)) == "libx264"
    assert enc.pick_encoder("bogus", dict(sw, h264_amf=True)) == "libx264"
    assert enc.pick_encoder("", dict(sw, h264_amf=True)) == "h264_amf"


def test_pick_encoder_uses_detection(monkeypatch):
    monkeypatch.setattr(enc, "detect_encoders", lambda force=False, **k: {"libx264": True, "h264_amf": False,
                                                                          "h264_nvenc": False, "h264_qsv": True,
                                                                          "h264_mf": True})
    assert enc.pick_encoder("auto") == "h264_qsv"
    assert enc.pick_encoder("h264_amf") == "libx264"


def _gpu_names() -> str:
    if os.name != "nt":
        return ""
    import winreg

    names = []
    key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
            for i in range(64):
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(k, sub) as s:
                        names.append(str(winreg.QueryValueEx(s, "DriverDesc")[0]))
                except OSError:
                    pass
    except OSError:
        pass
    return " | ".join(names)


def test_detect_encoders_real_machine():
    res = enc.detect_encoders(force=True)
    assert set(res) == set(enc.CANDIDATES)
    assert res["libx264"] is True
    gpus = _gpu_names().lower()
    if os.name == "nt":
        assert res["h264_mf"] is True
        if "nvidia" not in gpus:
            assert res["h264_nvenc"] is False
        if "intel" not in gpus:
            assert res["h264_qsv"] is False
        if "radeon" in gpus or "amd" in gpus:
            assert res["h264_amf"] is True
            assert enc.pick_encoder("auto") == ("h264_nvenc" if res["h264_nvenc"] else "h264_amf")
    errs = enc.encoder_errors()
    for n, ok in res.items():
        assert (n in errs) == (not ok)


def test_detect_encoders_cache_keyed_by_version(monkeypatch):
    first = enc.detect_encoders(force=True)
    path = config_dir() / "encoders.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["key"].startswith(ffmpeg_version())
    assert data["encoders"] == first

    calls = []
    real = enc._test_encoder
    monkeypatch.setattr(enc, "_test_encoder", lambda exe, n: (calls.append(n), real(exe, n))[1])

    fake = dict(first, h264_nvenc=True)
    data["encoders"] = fake
    path.write_text(json.dumps(data), encoding="utf-8")
    enc.reset_cache()
    assert enc.detect_encoders() == fake
    assert calls == []

    data["key"] = "ffmpeg version 0.0-other|x"
    path.write_text(json.dumps(data), encoding="utf-8")
    enc.reset_cache()
    assert enc.detect_encoders() == first
    assert sorted(calls) == sorted(enc.CANDIDATES)

    calls.clear()
    path.write_text("{corrupt", encoding="utf-8")
    enc.reset_cache()
    assert enc.detect_encoders() == first
    assert len(calls) == len(enc.CANDIDATES)
    calls.clear()
    assert enc.detect_encoders() == first and calls == []


def test_detect_encoders_timeout_not_persisted(monkeypatch):
    def fake(exe, n):
        if n == "h264_amf":
            return False, enc.TIMEOUT_MSG
        return n == "libx264", "" if n == "libx264" else "falhou"

    monkeypatch.setattr(enc, "_test_encoder", fake)
    res = enc.detect_encoders(force=True)
    assert res["h264_amf"] is False and res["libx264"] is True
    assert not (config_dir() / "encoders.json").exists()
    assert enc.detect_encoders() == res
    assert enc.encoder_errors()["h264_amf"] == enc.TIMEOUT_MSG


def test_detect_encoders_thread_safe(monkeypatch):
    calls = []
    lock = threading.Lock()
    real = enc._test_encoder

    def counting(exe, n):
        with lock:
            calls.append(n)
        return real(exe, n)

    monkeypatch.setattr(enc, "_test_encoder", counting)
    results = []
    threads = [threading.Thread(target=lambda: results.append(enc.detect_encoders())) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 6 and all(r == results[0] for r in results)
    assert sorted(calls) == sorted(enc.CANDIDATES)


def _encoder_help(name: str) -> str:
    return subprocess.run([ffmpeg(), "-hide_banner", "-h", f"encoder={name}"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout


def test_encoder_options_exist_in_this_build():
    generic = subprocess.run([ffmpeg(), "-hide_banner", "-h", "full"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace").stdout
    for name in enc.CANDIDATES:
        help_txt = _encoder_help(name)
        assert f"Encoder {name} " in help_txt
        for q in QUALITIES:
            for inter in (False, True):
                a = enc.encoder_args(name, q, intermediate=inter)
                for i in range(2, len(a), 2):
                    flag, val = a[i], a[i + 1]
                    if flag in ("-pix_fmt", "-g", "-b:v"):
                        continue
                    opt = flag.lstrip("-")
                    private = re.search(rf"^\s+-{re.escape(opt)}\s", help_txt, re.M)
                    assert private or re.search(rf"^\s+-{re.escape(opt)}\s", generic, re.M), (name, flag)
                    if not re.fullmatch(r"[0-9.]+[kKM]?", val):
                        # private option values are listed in the encoder help, generic ones (colour tags) in -h full
                        where = help_txt if private else generic
                        assert re.search(rf"^\s+{re.escape(val)}\s", where, re.M) or name == "libx264", (name, val)


def _variants():
    out = [(q, False) for q in QUALITIES] + [("max", True)]
    return out


@pytest.mark.slow
def test_every_variant_of_working_encoders_really_encodes(tmp_path):
    avail = enc.detect_encoders()
    working = [n for n in enc.CANDIDATES if avail[n]]
    assert "libx264" in working
    for name in working:
        sizes = {}
        for fps in (30, 25):
            for q, inter in _variants():
                ext = "mkv" if inter else "mp4"
                out = tmp_path / f"{name}_{q}_{int(inter)}_{fps}.{ext}"
                args = ["-loglevel", "warning", "-f", "lavfi", "-i", f"testsrc2=duration=1.5:size=640x360:rate={fps}",
                        "-f", "lavfi", "-i", "sine=frequency=330:duration=1.5:sample_rate=44100",
                        *enc.encoder_args(name, q, fps=fps, intermediate=inter)]
                args += enc.intermediate_audio_args() if inter else [*enc.final_audio_args(), "-movflags", "+faststart"]
                res = run_ffmpeg([*args, "-shortest", out.name], cwd=tmp_path, what=f"{name}/{q}/{inter}")
                low = res.stderr_tail.lower()
                for bad in ("not used", "unrecognized", "invalid", "error"):
                    assert bad not in low, (name, q, inter, res.stderr_tail)
                info = ffprobe_json(out)
                v = next(s for s in info["streams"] if s["codec_type"] == "video")
                a = next(s for s in info["streams"] if s["codec_type"] == "audio")
                assert v["codec_name"] == "h264" and v["pix_fmt"] == "yuv420p"
                assert (v["width"], v["height"]) == (640, 360)
                assert a["codec_name"] == ("pcm_s16le" if inter else "aac")
                assert int(a["sample_rate"]) == 48000 and int(a["channels"]) == 2
                assert float(info["format"]["duration"]) == pytest.approx(1.5, abs=0.1)
                sizes[(q, inter, fps)] = out.stat().st_size
        if name in ("libx264", "h264_amf"):
            for fps in (30, 25):
                assert sizes[("standard", False, fps)] < sizes[("high", False, fps)] < sizes[("max", False, fps)] \
                    < sizes[("max", True, fps)], (name, sizes)


@pytest.mark.slow
def test_keyframe_interval_is_two_seconds(tmp_path):
    out = tmp_path / "gop.mp4"
    run_ffmpeg(["-f", "lavfi", "-i", "testsrc2=duration=5:size=320x240:rate=30",
                *enc.encoder_args(enc.pick_encoder("auto"), "high", fps=30), out.name], cwd=tmp_path)
    data = ffprobe_json(out, ["-select_streams", "v:0", "-show_entries", "frame=key_frame,pts_time", "-show_frames"])
    keys = [float(f["pts_time"]) for f in data["frames"] if int(f["key_frame"]) == 1]
    assert keys[0] == pytest.approx(0.0, abs=0.05)
    assert len(keys) >= 3
    assert all(b - a <= 2.0 + 1e-6 for a, b in zip(keys, keys[1:]))
