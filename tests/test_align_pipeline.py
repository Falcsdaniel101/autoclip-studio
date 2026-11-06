"""Caption sync through the REAL pipeline: aligned words reach the exported captions; an aligner failure never
breaks the job (Whisper timing is kept, with a warning)."""
from __future__ import annotations

import difflib
import json
import sys
from pathlib import Path

import pytest

from takecut import align
from takecut.events import EventBus
from takecut.models import AppConfig, FolderItem, Segment, Settings
from takecut.pipeline import JobRunner, folder_work_dir
from takecut.timeline import source_to_clip

ROOT = Path(__file__).resolve().parent.parent
SYNC = ROOT / "tests" / "fixtures" / "sync"
sys.path.insert(0, str(ROOT / "tools"))
import sync_bench  # noqa: E402

pytestmark = [pytest.mark.slow, pytest.mark.skipif(not align.is_installed("en"), reason="modelo de alinhamento ausente")]


@pytest.fixture(autouse=True, scope="module")
def _release_models():
    yield
    from takecut.transcribe import local_whisper

    local_whisper.unload_models()  # other test modules assume no model is resident
    align.release()


def _run(tmp_path, style: str):
    cfg = AppConfig.from_dict({"output_dir": str(tmp_path / "out"), "whisper_model": "base"})
    runner = JobRunner(EventBus(), lambda: cfg)
    s = Settings().merged({"audio": {"language": "en"}, "captions": {"style": style},
                           "headline": {"enabled": False}, "arrow": {"enabled": False},
                           "transitions": {"order": ["cut"]}, "cut": {"preset": "medium"}})
    try:
        job = runner.submit(FolderItem(path=str(SYNC)), s)
        assert runner.wait(600), "job did not finish"
    finally:
        runner.shutdown()
    return job


def _leads(job, style: str) -> list[float]:
    final = folder_work_dir(job.folder) / "final"
    rep = json.loads((final / "report.json").read_text(encoding="utf-8"))
    tl = rep["timeline"]
    truth = []
    for i, t in enumerate(rep["takes"]):
        gt = json.loads((SYNC / t["file"].replace(".mp4", ".truth.json")).read_text(encoding="utf-8"))
        keep = [Segment(k["start"], k["end"]) for k in t["keep"]]
        for w in gt["words"]:
            c = source_to_clip(keep, w["start"], snap="next")
            if c is not None:
                truth.append(((tl["clip_starts"][i] + c) / tl["speed"], w["text"]))
    shown = sync_bench.shown_words(sync_bench.parse_ass(final / "captions.ass"), style)
    sm = difflib.SequenceMatcher(a=[sync_bench.norm(w) for _t, w in truth], b=[sync_bench.norm(w) for _t, w in shown],
                                 autojunk=False)
    leads = []
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            st = shown[blk.b + k][0]
            if st is not None:
                leads.append(st - truth[blk.a + k][0])
    return leads, rep


@pytest.mark.parametrize("style", ["word", "karaoke"])
def test_exported_captions_never_appear_before_the_word_is_spoken(tmp_path, style):
    job = _run(tmp_path, style)
    assert job.state == "done", job.error
    leads, rep = _leads(job, style)
    assert len(leads) >= 40
    early = [round(x, 3) for x in leads if x < -0.08]
    assert not early, f"legendas adiantadas: {early}"
    assert max(leads) < 0.15
    assert all(t["alignment"].get("method") == "ctc" for t in rep["takes"])
    assert rep["cache_hits"]["align"] == 0


def test_aligner_failure_keeps_whisper_timing_and_the_video(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("falha simulada do alinhador")

    monkeypatch.setattr(align, "align_words", boom)
    job = _run(tmp_path, "word")
    assert job.state == "done", job.error
    assert Path(job.output).exists()
    assert any("alinhamento preciso indisponível" in w for w in job.warnings)
    rep = json.loads((folder_work_dir(job.folder) / "final" / "report.json").read_text(encoding="utf-8"))
    assert all(t["alignment"].get("method") == "whisper" for t in rep["takes"])
