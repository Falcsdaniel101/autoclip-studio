"""CapCut feasibility test: rebuild a finished AutoClip job as an EDITABLE CapCut project through the real CapCut MCP.

    .venv\\Scripts\\python.exe tools\\capcut_poc.py --job-dir <work dir of the job> --project "<CapCut project>" \
        --takes-dir <folder with COPIES of the takes>

The CapCut project must already exist and be empty (created by cloning a blank template with FALCS store.py).
Clips: one per kept segment of each take (source in/out = AutoClip's cuts). Captions: one editable text segment per
caption chunk at the same times. Transitions are joined as cuts (CapCut transitions are catalog-only). Nothing in the
takes is modified."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
CAPCUT_MCP = r"C:\FALCS-CONTENT-OS\video-editor\tools\capcut-mcp\.venv\Scripts\capcut-mcp.exe"


def plan(job_dir: Path, takes_dir: Path) -> dict:
    from takecut import captions, timeline
    from takecut.models import Settings, Segment, TransitionSettings, Word

    rep = json.loads((job_dir / "final" / "report.json").read_text(encoding="utf-8"))
    s = Settings.from_dict(rep["settings"])
    keeps, words = [], []
    for t in rep["takes"]:
        keeps.append([Segment(k["start"], k["end"]) for k in t["keep"]])
        words.append([Word.from_dict(w) for w in t["words"]])
    durs = [sum(seg.duration for seg in k) for k in keeps]
    tl = timeline.build_timeline(durs, TransitionSettings(order=["cut"]), s.export.speed)
    final_words = timeline.map_words(words, keeps, tl)
    style = captions.get_style(s.captions.style) if hasattr(captions, "get_style") else captions.CAPTION_STYLES[s.captions.style]
    max_words = s.captions.max_words or style.max_words
    chunks = captions.group_words(final_words, max_words=max_words, max_chars=32)
    clips, t0 = [], 0.0
    for i, (t, k) in enumerate(zip(rep["takes"], keeps)):
        for seg in k:
            clips.append({"path": str(takes_dir / t["file"]), "start": round(t0, 3), "source_start": round(seg.start, 3),
                          "duration": round(seg.duration, 3), "speed": s.export.speed})
            t0 += seg.duration / s.export.speed
    texts = []
    for n, ch in enumerate(chunks):
        start = ch[0].start
        end = chunks[n + 1][0].start if n + 1 < len(chunks) and chunks[n + 1][0].start - ch[-1].end < 0.35 else ch[-1].end + 0.15
        texts.append({"text": captions.apply_case(" ".join(w.text for w in ch), s.captions.case).strip(),
                      "start": round(start, 3), "duration": round(max(0.1, end - start), 3)})
    pos = s.captions.position
    hexc = s.captions.text_color.lstrip("#")
    color = [int(hexc[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    return {"clips": clips, "texts": texts, "total": round(t0, 3), "auto_total": rep["timeline"]["final_duration"],
            "text_style": {"color": color, "position": [round(pos.x * 2 - 1, 3), round(1 - pos.y * 2, 3)],
                           "stroke_width": 0.08 if s.captions.stroke else 0.0, "font_size": 12},
            "joins_in_auto_edit": [j["kind"] for j in rep["joins"]]}


async def build(project: str, p: dict, out: Path) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    log = []
    params = StdioServerParameters(command=CAPCUT_MCP, args=[])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def call(name, args):
                res = await s.call_tool(name, args)
                body = res.content[0].text if res.content else ""
                if res.is_error:
                    raise RuntimeError(f"{name} falhou: {body[:400]}")
                return json.loads(body) if body.startswith("{") else body

            probe = await call("capcut_probe", {})
            if probe.get("running_pids"):
                raise RuntimeError("Feche o CapCut antes de criar o projeto.")
            for c in p["clips"]:
                log.append(await call("capcut_add_clip", {"project": project, **c}))
            for t in p["texts"]:
                await call("capcut_add_text", {"project": project, **t, **p["text_style"]})
            tl = await call("capcut_timeline", {"project": project})
            (out / "timeline_before_save.json").write_text(json.dumps(tl, ensure_ascii=False, indent=1), encoding="utf-8")
            saved = await call("capcut_save", {"project": project})
            frames = []
            for at in (0.5, p["clips"][1]["start"] + 0.5, p["texts"][len(p["texts"]) // 2]["start"] + 0.05, p["total"] - 1.0):
                fr = await call("capcut_frame", {"project": project, "at": round(at, 3), "height": 960})
                frames.append({"at": round(at, 3), "path": fr if isinstance(fr, str) else fr.get("path")})
    return {"saved": saved, "frames": frames, "added_clips": len(p["clips"]), "added_texts": len(p["texts"])}


def mirror(project: str) -> dict:
    sys.path.insert(0, r"C:\FALCS-CONTENT-OS\video-editor\vedit")
    from capcut import store

    root = store.draft_root()
    folder = store.project_folder(root, project)
    content = store.load_content(folder)
    res = store.write_content(folder, content)  # MCP wrote only draft_content.json; CapCut 9.5+ keeps 4 copies
    store.touch_meta(root, folder, int(content.get("duration") or 0))
    return {"mirrored": res["written"], "identical": store.copies_identical(folder)["identical"],
            "duration_s": int(content.get("duration") or 0) / 1e6}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--job-dir", required=True)
    ap.add_argument("--project", required=True)
    ap.add_argument("--takes-dir", required=True)
    ap.add_argument("--out", default=str(ROOT / "tests" / "output_capcut"))
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    p = plan(Path(a.job_dir), Path(a.takes_dir))
    (out / "plan.json").write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"plan: {len(p['clips'])} clips, {len(p['texts'])} textos, {p['total']}s (auto: {p['auto_total']}s)")
    r = asyncio.run(build(a.project, p, out))
    r["mirror"] = mirror(a.project)
    (out / "result.json").write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps(r, ensure_ascii=False, indent=1, default=str)[:3000])
