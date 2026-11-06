from __future__ import annotations

import os
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

from takecut.denoise import audio_filter_chain, chain_latency_samples, prepare_audio, rnnoise_model
from takecut.ffmpeg_utils import ffmpeg, ffprobe_json
from takecut.models import AudioSettings, TakeInfo
from takecut.paths import models_dir


def take_info(path: Path) -> TakeInfo:
    info = ffprobe_json(path)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    st = os.stat(path)
    return TakeInfo(str(path), float(info["format"]["duration"]), int(v["width"]), int(v["height"]), 30.0, 0,
                    a is not None, v.get("codec_name", ""), (a or {}).get("codec_name", ""), st.st_size, st.st_mtime)


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
        assert w.getsampwidth() == 2
        data = np.frombuffer(w.readframes(n), np.int16).reshape(-1, ch)
    return data, sr


def onset(samples: np.ndarray, sr: int, frac: float = 0.1) -> float:
    m = np.abs(samples.astype(np.int32))
    return float(np.argmax(m > frac * m.max())) / sr


def ff(*args: str, cwd: Path | None = None) -> None:
    subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args], check=True, cwd=cwd)


class Logs:
    def __init__(self):
        self.items: list[tuple[str, str]] = []

    def __call__(self, message: str, level: str = "info") -> None:
        self.items.append((level, message))

    def has(self, level: str, text: str = "") -> bool:
        return any(lv == level and text in m for lv, m in self.items)


# ---------------------------------------------------------------- chain selection (fast)


def test_rnnoise_model_lookup():
    assert rnnoise_model() is None
    d = models_dir() / "rnnoise"
    d.mkdir(parents=True)
    (d / "notes.txt").write_text("x")
    assert rnnoise_model() is None
    (d / "b_model.rnnn").write_text("model-b")
    (d / "a_model.rnnn").write_text("model-a")
    assert rnnoise_model() == d / "a_model.rnnn"


def test_audio_filter_chain_variants():
    assert audio_filter_chain(AudioSettings(noise_reduction=False, noise_strength="strong")) == ""
    assert audio_filter_chain(AudioSettings(noise_strength="light")) == "highpass=f=60,afftdn=nr=10:nf=-40:tn=1"
    assert audio_filter_chain(AudioSettings(noise_strength="medium")) == "highpass=f=70,afftdn=nr=16:nf=-38:tn=1"
    assert audio_filter_chain(AudioSettings(noise_strength="strong")) == "highpass=f=80,afftdn=nr=24:nf=-35:tn=1"
    d = models_dir() / "rnnoise"
    d.mkdir(parents=True)
    (d / "voice.rnnn").write_text("model")
    chain = audio_filter_chain(AudioSettings(noise_strength="strong"))
    assert chain == "highpass=f=80,arnndn=m=rnnoise/voice.rnnn"
    assert audio_filter_chain(AudioSettings(noise_strength="medium")).startswith("highpass=f=70,afftdn")


def test_chain_latency():
    assert chain_latency_samples("") == 0
    assert chain_latency_samples("highpass=f=70") == 0
    assert chain_latency_samples("highpass=f=70,afftdn=nr=16:nf=-38:tn=1") == 1200
    assert chain_latency_samples("highpass=f=80,arnndn=m=rnnoise/x.rnnn") == 480


# ---------------------------------------------------------------- real ffmpeg runs


def check_pair(out48: Path, out16: Path, duration: float):
    a48, sr48 = read_wav(out48)
    a16, sr16 = read_wav(out16)
    assert sr48 == 48000 and a48.shape[1] == 2
    assert sr16 == 16000 and a16.shape[1] == 1
    assert abs(len(a48) / sr48 - duration) <= 0.010
    assert abs(len(a16) / sr16 - duration) <= 0.010
    return a48, a16


@pytest.mark.slow
@pytest.mark.parametrize("strength", ["light", "medium", "strong"])
def test_prepare_audio_fixture(vertical_takes, tmp_path, strength):
    take = take_info(vertical_takes[0])
    log = Logs()
    res = prepare_audio(take, tmp_path / "a48.wav", tmp_path / "a16.wav", AudioSettings(noise_strength=strength),
                        log=log)
    assert res["method"] == "afftdn"
    assert res["filter"] == audio_filter_chain(AudioSettings(noise_strength=strength))
    a48, a16 = check_pair(tmp_path / "a48.wav", tmp_path / "a16.wav", take.duration)
    assert np.abs(a48).max() > 3000 and np.abs(a16).max() > 3000
    assert np.array_equal(a48[:, 0], a48[:, 1])  # mono source duplicated, not attenuated
    assert not list(tmp_path.glob("*.tmp*"))


@pytest.mark.slow
def test_prepare_audio_denoise_keeps_sync(vertical_takes, tmp_path):
    take = take_info(vertical_takes[1])
    prepare_audio(take, tmp_path / "raw48.wav", tmp_path / "raw16.wav", AudioSettings(noise_reduction=False))
    prepare_audio(take, tmp_path / "dn48.wav", tmp_path / "dn16.wav", AudioSettings(noise_strength="medium"))
    raw = read_wav(tmp_path / "raw48.wav")[0][:, 0].astype(np.float64)
    dn = read_wav(tmp_path / "dn48.wav")[0][:, 0].astype(np.float64)
    n = min(len(raw), len(dn))
    m = 2400
    lags = range(-m, m + 1, 4)
    best = max(lags, key=lambda lag: float(np.dot(raw[m:n - m], dn[m + lag:n - m + lag])))
    assert abs(best) <= 48  # ≤ 1 ms: afftdn latency is compensated


def make_offset_file(path: Path, audio_late: bool) -> None:
    if audio_late:
        ff("-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=3", "-itsoffset", "0.3", "-f", "lavfi",
           "-i", "sine=f=1000:r=48000:d=2.5", "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", str(path))
    else:
        ff("-itsoffset", "0.3", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=3", "-f", "lavfi",
           "-i", "aevalsrc=if(gte(t\\,0.5)\\,0.5*sin(2*PI*1000*t)\\,0):s=48000:d=3", "-map", "0:v", "-map", "1:a",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path))


@pytest.mark.slow
@pytest.mark.parametrize("nr", [False, True])
def test_prepare_audio_compensates_late_audio(tmp_path, nr):
    src = tmp_path / "late.mp4"
    make_offset_file(src, audio_late=True)
    streams = {s["codec_type"]: s for s in ffprobe_json(src)["streams"]}
    assert float(streams["audio"]["start_time"]) - float(streams["video"]["start_time"]) > 0.25
    take = take_info(src)
    res = prepare_audio(take, tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings(noise_reduction=nr))
    assert res["offset_s"] > 0.25
    a48, a16 = check_pair(tmp_path / "o48.wav", tmp_path / "o16.wav", take.duration)
    assert abs(onset(a48[:, 0], 48000) - 0.3) <= 0.010
    assert abs(onset(a16[:, 0], 16000) - 0.3) <= 0.010
    assert np.abs(a48[: int(0.25 * 48000)]).max() < 300  # leading silence


@pytest.mark.slow
def test_prepare_audio_trims_early_audio(tmp_path):
    src = tmp_path / "early.mp4"
    make_offset_file(src, audio_late=False)
    take = take_info(src)
    res = prepare_audio(take, tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings())
    assert res["offset_s"] == pytest.approx(-0.3, abs=0.002)
    a48, a16 = check_pair(tmp_path / "o48.wav", tmp_path / "o16.wav", take.duration)
    # tone starts 0.5 s into the audio stream, which starts 0.3 s before the first video frame
    assert abs(onset(a48[:, 0], 48000) - 0.2) <= 0.010
    assert abs(onset(a16[:, 0], 16000) - 0.2) <= 0.010


@pytest.mark.slow
def test_prepare_audio_without_audio_stream(tmp_path):
    src = tmp_path / "silent.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=2.5", "-c:v", "libx264", "-preset", "ultrafast",
       "-pix_fmt", "yuv420p", str(src))
    take = take_info(src)
    assert not take.has_audio
    log = Logs()
    res = prepare_audio(take, tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings(), log=log)
    assert res["method"] == "silence"
    assert log.has("warn", "faixa de áudio")
    a48, a16 = check_pair(tmp_path / "o48.wav", tmp_path / "o16.wav", take.duration)
    assert not a48.any() and not a16.any()


@pytest.mark.slow
def test_prepare_audio_has_audio_flag_but_no_stream(tmp_path):
    src = tmp_path / "silent.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=160x120:r=30:d=1", "-c:v", "libx264", "-preset", "ultrafast",
       "-pix_fmt", "yuv420p", str(src))
    take = take_info(src)
    take.has_audio = True
    res = prepare_audio(take, tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings())
    assert res["method"] == "silence"
    check_pair(tmp_path / "o48.wav", tmp_path / "o16.wav", take.duration)


@pytest.mark.slow
def test_deepfilter_failure_falls_back(vertical_takes, tmp_path):
    take = take_info(vertical_takes[0])
    log = Logs()
    res = prepare_audio(take, tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings(noise_strength="strong"),
                        deepfilter_path=str(tmp_path / "missing" / "deep-filter.exe"), log=log)
    assert res["method"] == "afftdn"
    assert log.has("warn", "DeepFilterNet")
    check_pair(tmp_path / "o48.wav", tmp_path / "o16.wav", take.duration)
    assert not (tmp_path / "_df_o48").exists()


@pytest.mark.slow
@pytest.mark.skipif(os.name != "nt", reason="fake CLI is a .bat wrapper")
def test_deepfilter_external_cli(vertical_takes, tmp_path):
    script = tmp_path / "fake_df.py"
    script.write_text(
        "import shutil, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = Path(args[args.index('-o') + 1])\n"
        "src = Path(args[-1])\n"
        "shutil.copyfile(src, out / src.name)\n", encoding="utf-8")
    bat = tmp_path / "deep-filter.bat"
    bat.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    take = take_info(vertical_takes[0])
    log = Logs()
    res = prepare_audio(take, tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings(noise_strength="strong"),
                        deepfilter_path=str(bat), log=log)
    assert res["method"] == "deepfilter", log.items
    a48, _ = check_pair(tmp_path / "o48.wav", tmp_path / "o16.wav", take.duration)
    assert np.abs(a48).max() > 3000
    # medium strength never uses DeepFilterNet
    res2 = prepare_audio(take, tmp_path / "m48.wav", tmp_path / "m16.wav", AudioSettings(noise_strength="medium"),
                         deepfilter_path=str(bat))
    assert res2["method"] == "afftdn"


@pytest.mark.slow
def test_prepare_audio_cancel(vertical_takes, tmp_path):
    from takecut.errors import Cancelled
    from takecut.ffmpeg_utils import CancelToken

    tok = CancelToken()
    tok.cancel()
    with pytest.raises(Cancelled):
        prepare_audio(take_info(vertical_takes[0]), tmp_path / "o48.wav", tmp_path / "o16.wav", AudioSettings(),
                      cancel=tok)
    assert not (tmp_path / "o48.wav").exists()


# ---------------------------------------------------------------- R27: cancelling DeepFilterNet


def _alive(pid: int) -> bool:
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x1000, 0, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


SLOW_CLI = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(f'{os.getppid()} {os.getpid()} {child.pid}')\n"
    "time.sleep(120)\n"
)


@pytest.mark.slow
@pytest.mark.skipif(os.name != "nt", reason="fake CLI is a .bat wrapper")
def test_cancel_kills_deepfilter_and_its_children(vertical_takes, tmp_path):
    import threading
    import time

    from takecut.errors import Cancelled
    from takecut.ffmpeg_utils import CancelToken

    script = tmp_path / "slow_df.py"
    script.write_text(SLOW_CLI, encoding="utf-8")
    pidfile = tmp_path / "pids.txt"
    bat = tmp_path / "deep-filter.bat"
    bat.write_text(f'@"{sys.executable}" "{script}" "{pidfile}" %*\r\n', encoding="utf-8")
    tok = CancelToken()
    outcome = {}

    def run():
        try:
            prepare_audio(take_info(vertical_takes[0]), tmp_path / "o48.wav", tmp_path / "o16.wav",
                          AudioSettings(noise_strength="strong"), deepfilter_path=str(bat), cancel=tok)
            outcome["result"] = "finished"
        except Cancelled:
            outcome["result"] = "cancelled"
        except Exception as exc:  # pragma: no cover - reported by the assertion below
            outcome["result"] = repr(exc)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    pids: list[int] = []
    try:
        deadline = time.time() + 60
        while time.time() < deadline and len(pids) != 3:
            if pidfile.exists():
                pids = [int(x) for x in pidfile.read_text(encoding="utf-8").split()]
            time.sleep(0.05)
        assert len(pids) == 3, "deep-filter never started"
        t0 = time.monotonic()
        tok.cancel()
        th.join(15)
        assert not th.is_alive() and outcome["result"] == "cancelled"
        assert time.monotonic() - t0 < 5
        time.sleep(0.5)
        assert [p for p in pids if _alive(p)] == [], "cmd.exe / deep-filter / its child survived the cancel"
        assert not (tmp_path / "o48.wav").exists() and not (tmp_path / "_df_o48").exists()
    finally:
        for p in pids:
            if _alive(p):
                os.kill(p, 9)


@pytest.mark.skipif(os.name != "nt", reason="uses cmd.exe")
def test_run_tree_returns_code_and_output(tmp_path):
    from takecut.denoise import run_tree

    rc, out = run_tree(["cmd", "/c", "echo ola & exit 3"], timeout=30)
    assert rc == 3 and "ola" in out


def test_run_tree_timeout_kills_the_process(tmp_path):
    import time

    from takecut.denoise import run_tree
    from takecut.errors import ProcessingError

    t0 = time.monotonic()
    with pytest.raises(ProcessingError) as ei:
        run_tree([sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)
    assert ei.value.code == "deepfilter_timeout" and time.monotonic() - t0 < 10


@pytest.mark.skipif(os.name != "nt", reason="fake CLI is a .bat wrapper")
def test_run_tree_cancel_kills_wrapper_child_and_grandchild(tmp_path):
    import threading
    import time

    from takecut.denoise import run_tree
    from takecut.errors import Cancelled
    from takecut.ffmpeg_utils import CancelToken

    script = tmp_path / "slow.py"
    script.write_text(SLOW_CLI, encoding="utf-8")
    pidfile = tmp_path / "pids.txt"
    bat = tmp_path / "tool.bat"
    bat.write_text(f'@"{sys.executable}" "{script}" "{pidfile}"\r\n', encoding="utf-8")
    tok = CancelToken()
    outcome = {}

    def run():
        try:
            outcome["rc"] = run_tree([str(bat)], timeout=120, cancel=tok)
        except Cancelled:
            outcome["rc"] = "cancelled"

    th = threading.Thread(target=run, daemon=True)
    th.start()
    pids: list[int] = []
    try:
        deadline = time.time() + 30
        while time.time() < deadline and len(pids) != 3:
            if pidfile.exists():
                pids = [int(x) for x in pidfile.read_text(encoding="utf-8").split()]
            time.sleep(0.05)
        assert len(pids) == 3
        t0 = time.monotonic()
        tok.cancel()
        th.join(10)
        assert outcome.get("rc") == "cancelled" and time.monotonic() - t0 < 3
        time.sleep(0.3)
        assert [p for p in pids if _alive(p)] == []
    finally:
        for p in pids:
            if _alive(p):
                os.kill(p, 9)


BEEPS = [0.7, 1.9, 3.1, 4.6, 6.2, 7.4, 8.8]


def beep_onsets(samples: np.ndarray, sr: int) -> list[float]:
    x = np.abs(samples.astype(np.float64))
    env = np.convolve(x, np.ones(48) / 48, mode="same") > 0.25 * x.max()
    out, last = [], -10 ** 9
    for i in np.flatnonzero(env):
        if i - last > sr // 4:
            out.append(i / sr)
        last = i
    return out


@pytest.mark.slow
@pytest.mark.parametrize("gaps", [[(4.0, 4.5)], [(1.0, 1.064), (2.5, 2.564), (4.0, 4.064), (5.5, 5.564), (7.0, 7.064)]])
def test_prepare_audio_keeps_timestamp_gaps(tmp_path, gaps):
    """F1: an audio track with a timestamp gap (dropped mic buffers) must not be joined up: the words after the
    dropout stay at their source time instead of moving earlier."""
    cond = "+".join(f"between(t,{t},{t + 0.1})" for t in BEEPS)
    base = tmp_path / "base.mp4"
    ff("-f", "lavfi", "-i", "color=c=black:s=320x240:r=30:d=10", "-f", "lavfi", "-i",
       f"aevalsrc='0.8*sin(2*PI*1000*t)*({cond})':s=48000:d=10", "-c:v", "libx264", "-preset", "ultrafast",
       "-pix_fmt", "yuv420p", "-c:a", "aac", str(base))
    gap = tmp_path / "gap.mp4"
    drop = "+".join(f"between(t,{a},{b})" for a, b in gaps)
    ff("-i", str(base), "-c:v", "copy", "-af", f"aselect='not({drop})'", "-c:a", "aac", str(gap))
    a48, a16 = tmp_path / "a48.wav", tmp_path / "a16.wav"
    prepare_audio(take_info(gap), a48, a16, AudioSettings(noise_reduction=False))
    data, sr = read_wav(a48)
    got = beep_onsets(data[:, 0], sr)
    assert len(got) == len(BEEPS), got
    assert max(abs(g - e) for g, e in zip(got, BEEPS)) < 0.02, got
    assert abs(len(data) / sr - take_info(gap).duration) < 0.01
