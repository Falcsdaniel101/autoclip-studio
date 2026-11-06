"""Caption-sync fixtures with EXACT word onsets.

Each word is synthesized on its own (Windows TTS), its silence trimmed by energy, and the take is assembled by
placing every word at a known sample offset. The truth file therefore states where each word's audio really starts.
Takes cover fast speech (no gaps), short words, contractions, repetitions and long pauses.

    .venv\\Scripts\\python.exe tools\\make_sync_fixtures.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "fixtures" / "sync"
SR = 22050

# (word, gap_before_seconds). A gap of 0.0 = words touch (fast speech).
TAKES = {
    "01": (0, [("I", 0.9), ("know", 0.05), ("it.", 0.05), ("You", 1.3), ("don't", 0.04), ("need", 0.04), ("a", 0.03),
               ("gym", 0.03), ("to", 0.04), ("get", 0.03), ("strong.", 0.04)]),
    "02": (3, [("Go", 0.7), ("go", 0.0), ("go,", 0.0), ("it's", 0.15), ("a", 0.0), ("fast", 0.0), ("one,", 0.0),
               ("we're", 0.12), ("doing", 0.0), ("it", 0.0), ("right", 0.0), ("now", 0.0)]),
    "03": (0, [("Wait.", 1.1), ("Just", 0.9), ("wait.", 0.05), ("Now", 1.5), ("do", 0.05), ("it", 0.03), ("again,", 0.03),
               ("again,", 0.12), ("and", 0.1), ("again.", 0.04)]),
    "04": (1, [("If", 0.6), ("your", 0.03), ("socks", 0.03), ("leave", 0.04), ("marks", 0.03), ("like", 0.03),
               ("this,", 0.03), ("your", 0.7), ("body", 0.03), ("is", 0.03), ("holding", 0.03), ("water.", 0.03)]),
}


def synth(words: list[str], rate: int, tmp: Path) -> list[np.ndarray]:
    lines = ["Add-Type -AssemblyName System.Speech"]
    for i, w in enumerate(words):
        p = tmp / f"w{i}.wav"
        txt = w.replace("'", "''")
        lines += ["$s = New-Object System.Speech.Synthesis.SpeechSynthesizer", "$s.SelectVoice('Microsoft Zira Desktop')",
                  f"$s.Rate = {rate}",
                  f"$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo({SR}, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)",
                  f"$s.SetOutputToWaveFile('{p}', $f)", f"$s.Speak('{txt}')", "$s.Dispose()"]
    script = tmp / "synth.ps1"
    script.write_text("\n".join(lines), encoding="utf-8-sig")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], check=True)
    out = []
    for i in range(len(words)):
        with wave.open(str(tmp / f"w{i}.wav")) as wf:
            a = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        hop = SR // 200  # 5 ms
        env = np.array([np.sqrt(np.mean(a[j:j + hop] ** 2)) for j in range(0, len(a) - hop, hop)])
        thr = max(env.max() * 0.03, 1e-4)
        idx = np.nonzero(env > thr)[0]
        s, e = idx[0] * hop, min(len(a), (idx[-1] + 1) * hop)
        seg = a[s:e].copy()
        fade = min(len(seg) // 4, int(0.004 * SR))
        if fade:
            seg[:fade] *= np.linspace(0, 1, fade)
            seg[-fade:] *= np.linspace(1, 0, fade)
        out.append(seg)
    return out


def build(name: str, rate: int, spec: list[tuple[str, float]], tmp: Path) -> None:
    clips = synth([w for w, _g in spec], rate, tmp)
    pieces, truth, t = [], [], 0
    for (word, gap), clip in zip(spec, clips):
        pieces.append(np.zeros(int(round(gap * SR)), np.float32))
        t += int(round(gap * SR))
        truth.append({"text": word.strip(".,"), "start": round(t / SR, 3), "end": round((t + len(clip)) / SR, 3)})
        pieces.append(clip)
        t += len(clip)
    pieces.append(np.zeros(int(0.9 * SR), np.float32))
    audio = np.concatenate(pieces)
    wav = tmp / f"{name}.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
    dur = len(audio) / SR
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=1080x1920:rate=30", "-i", str(wav), "-t", f"{dur:.3f}", "-c:v", "libx264",
                    "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                    str(OUT / f"{name}.mp4")], check=True)
    (OUT / f"{name}.truth.json").write_text(json.dumps({"take": f"{name}.mp4", "rate": rate, "words": truth}, indent=1),
                                            encoding="utf-8")
    print(f"{name}: {len(truth)} words, {dur:.2f}s")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*"):
        old.unlink()
    with tempfile.TemporaryDirectory() as d:
        for name, (rate, spec) in TAKES.items():
            sub = Path(d) / name
            sub.mkdir()
            build(name, rate, spec, sub)
    sys.exit(0)
