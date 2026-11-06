"""Caption-sync benchmark against ground truth (tests/fixtures/sync/*.truth.json from tools/make_sync_fixtures.ps1).

    .venv\\Scripts\\python.exe tools\\sync_bench.py [--style word] [--cut medium] [--speed 1.0] [--keep-home]

Runs the real pipeline (CLI, disposable home), maps every true word onset through the job's real cuts/timeline,
and compares it with the moment the word appears (style "word": its own event; other styles: the highlight or the
chunk start). lead = shown - spoken (negative = the caption appeared BEFORE the word was spoken)."""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FIX = ROOT / "tests" / "fixtures" / "sync"


def norm(w: str) -> str:
    return re.sub(r"[^a-z0-9]", "", w.lower().replace("’", "'"))


def ass_time(s: str) -> float:
    h, m, rest = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(rest)


def parse_ass(path: Path) -> list[tuple[float, float, str]]:
    out = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line.split(",", 9)
        text = parts[9]
        out.append((ass_time(parts[1]), ass_time(parts[2]), text))
    return out


def _is_drawing(t: str) -> bool:
    return re.search(r"\\p[1-9]", t) is not None


def _reveal_offsets(t: str) -> list[float | None]:
    """Per displayed word: ms after the event start at which it starts to fade in (alpha FF -> 00 with \\t), or None."""
    out, pending = [], None
    for piece in re.split(r"(\{[^}]*\})", t):
        if piece.startswith("{"):
            if re.search(r"\\(?:1a|alpha)&HFF&", piece):
                m = re.search(r"\\t\((\d+),", piece)
                pending = float(m.group(1)) if m else None
            continue
        for _w in piece.replace(chr(92) + "N", " ").split():
            out.append(pending)
            pending = None
    return out


def shown_words(events, style: str) -> list[tuple[float | None, str]]:
    """Every displayed word in order, with the time at which IT becomes visible/active (None = not measurable:
    a later word of a whole-chunk caption, which is shown together with the chunk's first word by design).
    v3 styles: a word that fades in counts from the start of its fade; a word box ("{box:K}" drawing events) marks
    word K of the text event it lies under."""
    boxes = [(s, e, t) for s, e, t in events if _is_drawing(t)]
    events = [(s, e, t) for s, e, t in events if not _is_drawing(t)]

    def plain(t):
        return re.sub(r"\{[^}]*\}", "", t).replace(chr(92) + "N", " ").split()

    def colored_words(t):
        color, out = None, []
        for piece in re.split(r"(\{[^}]*\})", t):
            if piece.startswith("{"):
                m = re.search(r"1c&H([0-9A-Fa-f]{6})&", piece)
                if m:
                    color = m.group(1).upper()
                continue
            out += [(w, color) for w in piece.replace(chr(92) + "N", " ").split()]
        return out

    def highlighted_index(t):
        seq = [m.group(1).upper() for m in re.finditer(r"1c&H([0-9A-Fa-f]{6})&", t)]
        hl_colors = {c for i, c in enumerate(seq) if any(d != c for d in seq[i + 1:])}  # set, then reset later
        hl = [k for k, (_w, c) in enumerate(colored_words(t)) if c in hl_colors]
        return hl[0] if len(hl) == 1 else None

    if style == "word":
        return [(s, " ".join(plain(t))) for s, _e, t in events if plain(t)]
    out, i = [], 0
    while i < len(events):
        words = plain(events[i][2])
        j = i
        # same words back to back = one chunk whose highlight moves (karaoke); an IDENTICAL event is a new chunk that
        # repeats the words ("Go. Go. Go." in the v3 styles) and must not be merged
        while (j + 1 < len(events) and plain(events[j + 1][2]) == words and abs(events[j + 1][0] - events[j][1]) < 0.02
               and events[j + 1][2] != events[j][2]):
            j += 1
        group = events[i:j + 1]
        times = [None] * len(words)
        times[0] = group[0][0]
        if len(group) > 1:  # active-word highlight: one event per word, the highlighted one moves
            for s_, _e, t in group:
                k = highlighted_index(t)
                if k is not None and k < len(times) and (times[k] is None or k == 0):
                    times[k] = s_ if k else times[0]
        offs = _reveal_offsets(group[0][2])  # per-word fade-in (bold_reveal, editorial)
        if len(offs) == len(words):
            for k, off in enumerate(offs):
                if off is not None:
                    times[k] = group[0][0] + off / 1000.0
        g0, g1 = group[0][0], group[-1][1]
        for bs, _be, bt in boxes:  # word box jumps (blue_box)
            m = re.match(r"\{box:(\d+)\}", bt)
            if m and g0 - 1e-6 <= bs < g1:
                k = int(m.group(1))
                if k < len(times) and (k == 0 or times[k] is None or bs < times[k]):
                    times[k] = bs if k else times[0]
        out += list(zip(times, words))
        i = j + 1
    return out


def run(args) -> dict:
    from takecut.timeline import source_to_clip
    from takecut.models import Segment

    home = Path(tempfile.mkdtemp(prefix="syncbench_"))
    out = home / "out"
    real_models = Path(os.environ.get("LOCALAPPDATA", "")) / "AutoClip Studio" / "models" / "aligner"
    if real_models.is_dir():
        shutil.copytree(real_models, home / "models" / "aligner")
    env = {**os.environ, "AUTOCLIP_HOME": str(home), "TAKECUT_HOME": str(home), "HF_HUB_OFFLINE": "1",
           "AUTOCLIP_CAPCUT_DISABLE": "1"}
    cmd = [sys.executable, "-m", "takecut.cli", str(FIX), "--out", str(out), "--language", "en", "--model", args.model,
           "--set", f"captions.style={args.style}", "--set", f"cut.preset={args.cut}", "--set", f"export.speed={args.speed}",
           "--set", "headline.enabled=false", "--set", "arrow.enabled=false"]
    if args.no_align:
        cmd += ["--set", "app.word_alignment=false"]
    for t in args.trans:
        cmd += ["--set", f"transitions.order=[\"{t}\"]"]
    cp = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if cp.returncode != 0:
        raise SystemExit(f"pipeline failed:\n{cp.stdout[-3000:]}\n{cp.stderr[-3000:]}")
    rep = json.loads(next(home.glob("cache/jobs/*/final/report.json")).read_text(encoding="utf-8"))
    tl = rep["timeline"]
    truth = []
    for i, t in enumerate(rep["takes"]):
        gt = json.loads((FIX / t["file"].replace(".mp4", ".truth.json")).read_text(encoding="utf-8-sig"))
        keep = [Segment(k["start"], k["end"]) for k in t["keep"]]
        for w in gt["words"]:
            c = source_to_clip(keep, w["start"], snap="next")
            if c is None:
                continue
            truth.append(((tl["clip_starts"][i] + c) / tl["speed"], w["text"], t["file"]))
    events = parse_ass(next(home.glob("cache/jobs/*/final/captions.ass")))
    shown = shown_words(events, args.style)
    a = [norm(w) for _t, w, _f in truth]
    b = [norm(w) for _t, w in shown]
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    pairs = []
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            ti, si = blk.a + k, blk.b + k
            if shown[si][0] is None:
                continue
            pairs.append({"word": truth[ti][1], "take": truth[ti][2], "spoken": round(truth[ti][0], 3),
                          "shown": round(shown[si][0], 3), "lead": round(shown[si][0] - truth[ti][0], 3)})
    leads = [p["lead"] for p in pairs]
    res = {"align": not args.no_align, "style": args.style, "cut": args.cut, "speed": args.speed, "matched": len(pairs), "truth_words": len(truth),
           "shown_words": len(shown), "median_lead": round(statistics.median(leads), 3) if leads else None,
           "early_gt_80ms": sum(1 for x in leads if x < -0.08), "early_gt_150ms": sum(1 for x in leads if x < -0.15),
           "late_gt_150ms": sum(1 for x in leads if x > 0.15), "worst_early": min(leads) if leads else None,
           "worst_late": max(leads) if leads else None, "pairs": pairs, "home": str(home)}
    if not args.keep_home:
        shutil.rmtree(home, ignore_errors=True)
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--style", default="word")
    ap.add_argument("--cut", default="medium")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--model", default="base")
    ap.add_argument("--trans", nargs="*", default=["cut"])
    ap.add_argument("--keep-home", action="store_true")
    ap.add_argument("--no-align", action="store_true", help="desliga o alinhamento (comportamento anterior)")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    r = run(a)
    if a.json:
        Path(a.json).write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in r.items() if k != "pairs"}, ensure_ascii=False))
    for p in r["pairs"]:
        flag = "  <-- EARLY" if p["lead"] < -0.08 else ("  <-- late" if p["lead"] > 0.15 else "")
        print(f'{p["take"]} {p["word"]:<10} spoken {p["spoken"]:7.3f}  shown {p["shown"]:7.3f}  lead {p["lead"]:+.3f}{flag}')
