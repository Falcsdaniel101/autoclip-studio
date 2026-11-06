import glob
import json
import shutil
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from takecut import align

import os
import re
import sys

from takecut import captions, cli, denoise, encoders, ffmpeg_utils, fonts, media, overlays, pipeline, render, scenes, vad
from takecut import transcribe as transcription
from takecut.errors import FFmpegError, InputError, NetworkError, TranscriptionError
from takecut.events import EventBus, null_log
from takecut.models import AppConfig, FolderItem, Segment, Settings, TakeInfo, Word, deep_merge
from takecut.pipeline import STAGE_WEIGHTS, ArtifactCache, Job, JobRunner, folder_work_dir, unique_output_path

REAL_PREPARE_AUDIO = denoise.prepare_audio


# ================================================================ pure helpers


def test_stage_weights_sum_to_one():
    assert abs(sum(STAGE_WEIGHTS.values()) - 1.0) < 1e-9
    assert set(STAGE_WEIGHTS) == {"prepare", "audio", "transcribe", "refine", "cut", "export"}


def test_artifact_cache_roundtrip(tmp_path):
    c = ArtifactCache(tmp_path / "a")
    assert c.path("x.json") == tmp_path / "a" / "x.json"
    assert not c.valid("x.json", "k1")
    c.path("x.json").write_text("[]", encoding="utf-8")
    assert not c.valid("x.json", "k1")
    c.commit("x.json", "k1", {"n": 1})
    assert (tmp_path / "a" / "x.json.meta.json").exists()
    meta = json.loads((tmp_path / "a" / "x.json.meta.json").read_text(encoding="utf-8"))
    assert meta["key"] == "k1" and meta["info"] == {"n": 1} and meta["created"] > 0
    assert c.valid("x.json", "k1")
    assert not c.valid("x.json", "k2")
    assert c.info("x.json") == {"n": 1}
    c.path("x.json").write_bytes(b"")
    assert not c.valid("x.json", "k1")
    c.path("x.json").unlink()
    assert not c.valid("x.json", "k1")
    c.path("x.json").write_text("[1]", encoding="utf-8")
    assert c.valid("x.json", "k1")
    c.invalidate("x.json")
    assert not c.valid("x.json", "k1")


def test_job_to_dict_is_json_and_excludes_settings():
    job = Job(id="abc", folder="C:/x/Videos", name="Videos", settings=Settings(), headline_text="Oi")
    job.stats["cache_hits"] = {"audio": 1}
    d = job.to_dict()
    json.dumps(d)
    for key in ("id", "folder", "name", "state", "stage", "progress", "message", "error", "output", "report",
                "warnings", "created", "started", "finished", "stats", "headline_text"):
        assert key in d
    assert "settings" not in d
    assert d["state"] == "queued" and d["stage"] == "queued"
    d["stats"]["cache_hits"]["audio"] = 99
    assert job.stats["cache_hits"]["audio"] == 1


def test_unique_output_path(tmp_path):
    assert unique_output_path(tmp_path, "Videos") == tmp_path / "Videos.mp4"
    (tmp_path / "Videos.mp4").write_bytes(b"x")
    assert unique_output_path(tmp_path, "Videos") == tmp_path / "Videos (2).mp4"
    import os

    reserved = {os.path.normcase(str(tmp_path / "Videos (2).mp4"))}
    assert unique_output_path(tmp_path, "Videos", reserved) == tmp_path / "Videos (3).mp4"
    assert pipeline.partial_path_for(tmp_path / "Videos (2).mp4") == tmp_path / "Videos (2).partial.mp4"
    assert pipeline.safe_stem('a:b*c ') == "a_b_c"


def test_work_dir_is_stable_and_per_folder(tmp_path):
    a = folder_work_dir(tmp_path / "A")
    assert a == folder_work_dir(str(tmp_path / "A"))
    assert a != folder_work_dir(tmp_path / "B")
    assert len(a.name) == 12


def test_resolve_concurrency():
    assert pipeline.resolve_parallel_jobs(AppConfig(max_parallel_jobs=3)) == 3
    assert pipeline.resolve_parallel_jobs(AppConfig()) in (1, 2)
    assert pipeline.resolve_ffmpeg_workers(AppConfig(max_ffmpeg_workers=5)) == 5
    assert 1 <= pipeline.resolve_ffmpeg_workers(AppConfig()) <= 3


# ================================================================ orchestration with a fake media stack

WORDS = [Word("hello", 0.6, 1.0, 0.9), Word("world", 1.1, 1.9, 0.9), Word("again", 3.1, 4.4, 0.9)]


class FakeProvider:
    def __init__(self, stack, id_, error=None):
        self.stack = stack
        self.id = id_
        self.error = error

    def transcribe(self, audio, language, *, cancel=None, log=null_log):
        self.stack.calls[f"asr:{self.id}"] += 1
        self.stack.languages.append(language)
        assert Path(audio).exists()
        if cancel:
            cancel.check()
        if self.error is not None:
            raise self.error
        return [Word(w.text, w.start, w.end, w.prob) for w in self.stack.words]


class FakeStack:
    def __init__(self, monkeypatch):
        self.calls = Counter()
        self.speech = [Segment(0.5, 2.0), Segment(3.0, 4.5)]
        self.words = list(WORDS)
        self.duration = 5.0
        self.cut_delay = 0.0
        self.export_delay = 0.0
        self.fail_cut = None
        self.fail_export = None
        self.boom = None
        self.headline_texts = []
        self.languages = []
        self.audio_method = "ffmpeg"
        self.fail_audio = None
        self.cut_notice = None
        self.arrow_warning = None
        self.final_seen_before_validation = False
        self.provider = FakeProvider(self, "whisper-fake")
        self.local = FakeProvider(self, "whisper-local")
        self._lock = threading.Lock()
        mp = monkeypatch
        mp.setattr(media, "probe", self.probe)
        mp.setattr(encoders, "pick_encoder", lambda pref, available=None: "libx264")
        mp.setattr(ffmpeg_utils, "missing_filters", lambda: [])
        mp.setattr(ffmpeg_utils, "ffmpeg", lambda: "ffmpeg")
        mp.setattr(denoise, "audio_filter_chain", lambda audio: "highpass=f=70" if audio.noise_reduction else "")
        mp.setattr(denoise, "prepare_audio", self.prepare_audio)
        mp.setattr(vad, "load_audio_16k", lambda path: np.zeros(16000, dtype=np.float32))
        mp.setattr(vad, "detect_speech", self.detect_speech)
        mp.setattr(transcription, "get_provider", lambda cfg, log=null_log: self.provider)
        mp.setattr(transcription, "local_provider", lambda cfg: self.local)
        mp.setattr(render, "render_intermediate", self.render_intermediate)
        mp.setattr(render, "render_final", self.render_final)
        mp.setattr(render, "validate_output", self.validate_output)
        mp.setattr(captions, "build_ass", self.build_ass)
        mp.setattr(fonts, "get_font_index", lambda: None)
        mp.setattr(overlays, "render_headline", self.render_headline)
        mp.setattr(overlays, "render_arrow", self.render_arrow)
        self.visual = {}  # take file name -> [VisualScene] the fake visual check finds (none by default)
        mp.setattr(scenes, "analyze_take", self.analyze_take)

    def analyze_take(self, path, info, *, cancel=None, log=null_log):
        self.bump("visual")
        found = self.visual.get(Path(path).name, [])
        if isinstance(found, Exception):
            raise found
        return scenes.VisualScan(list(found), 0)

    def count(self, key):
        with self._lock:
            return self.calls[key]

    def bump(self, key):
        with self._lock:
            self.calls[key] += 1

    def probe(self, path):
        p = Path(path)
        if p.read_bytes().startswith(b"CORRUPT"):
            raise InputError(f"Não foi possível ler o vídeo {p.name}.", code="unreadable")
        st = p.stat()
        return TakeInfo(str(p.resolve()), self.duration, 1080, 1920, 30.0, 0, True, "h264", "aac", st.st_size, st.st_mtime)

    def prepare_audio(self, take, out48, out16, audio, *, deepfilter_path="", cancel=None, log=null_log):
        self.bump("audio")
        if self.fail_audio and Path(take.path).name == self.fail_audio:
            raise FFmpegError("Áudio de 01.mp4 falhou (código 1)", returncode=1, stderr_tail="bad audio")
        Path(out48).write_bytes(b"RIFF48")
        Path(out16).write_bytes(b"RIFF16")
        return {"filter": "x", "method": self.audio_method}

    def detect_speech(self, audio, cut, sr=16000):
        self.bump("vad")
        return list(self.speech)

    def render_intermediate(self, take, keep, audio48, out_mkv, fmt, *, encoder, cancel=None, on_progress=None,
                            log=null_log, warn=None):
        self.bump("cut")
        if self.cut_notice and warn is not None:
            warn(f"{Path(take.path).name}: {self.cut_notice}")
        if self.fail_cut and Path(take.path).name == self.fail_cut:
            time.sleep(0.4)
            raise FFmpegError("Corte falhou (código 1)", returncode=1, stderr_tail="boom")
        steps = 5
        for i in range(steps):
            if cancel:
                cancel.check()
            time.sleep(self.cut_delay / steps)
            if on_progress:
                on_progress((i + 1) / steps)
        Path(out_mkv).write_bytes(b"MKV")
        return round(sum(s.duration for s in keep), 3)

    def render_final(self, clips, tl, out_path, *, fmt, export, audio, ass_name, overlays, work_dir, encoder,
                     cancel=None, on_progress=None, log=null_log):
        self.bump("final")
        assert all(Path(c).exists() for c in clips)
        assert len(clips) == len(tl.clip_durations)
        if ass_name:
            assert (Path(work_dir) / ass_name).exists()
        for ov in overlays:
            assert not Path(ov.png).is_absolute() and (Path(work_dir) / ov.png).exists()
        if self.boom is not None:
            raise self.boom
        tmp = Path(out_path).with_name(Path(out_path).stem + ".tmp.mp4")
        tmp.write_bytes(b"partial")
        steps = 10
        for i in range(steps):
            if cancel:
                cancel.check()
            time.sleep(self.export_delay / steps)
            if on_progress:
                on_progress((i + 1) / steps)
        if self.fail_export:
            tmp.unlink()
            raise FFmpegError("Exportação falhou (código 1)", returncode=1, stderr_tail="encoder exploded")
        tmp.replace(out_path)
        return {"encoder": encoder, "duration": tl.final_duration, "validation": {"duration": tl.final_duration}}

    def validate_output(self, path, expected_duration, canvas):
        self.bump("validate")
        final = Path(path).with_name(Path(path).name.replace(".partial", ""))
        if final.exists() and final.read_bytes() == b"partial":
            self.final_seen_before_validation = True
        assert Path(path).exists()
        return {"duration": expected_duration, "width": canvas[0], "height": canvas[1]}

    def build_ass(self, words, cap, canvas, *, duration, fonts=None):
        self.bump("ass")
        return SimpleNamespace(text="[Script Info]\nPlayResX: 1080\n", font_files=[], events=len(words))

    def render_arrow(self, a, canvas, out_png, final_duration):
        if self.arrow_warning is None:
            return None
        Path(out_png).write_bytes(b"PNG")
        return SimpleNamespace(png=str(out_png), x=10, y=20, w=100, h=50, start=0.0, end=None, motion="none",
                               bounce_px=0, bounce_hz=0.0, windows=[], warning=self.arrow_warning)

    def render_headline(self, h, canvas, out_png, *, fonts=None, text_override=None, final_duration=None):
        text = text_override if text_override is not None else h.text
        if not h.enabled or not text.strip():
            return None
        self.headline_texts.append(text)
        Path(out_png).write_bytes(b"PNG")
        end = final_duration
        return SimpleNamespace(png=str(out_png), x=10, y=20, w=100, h=50, start=0.0, end=end, motion="none",
                               bounce_px=0, bounce_hz=0.0)


@pytest.fixture
def fake(monkeypatch):
    return FakeStack(monkeypatch)


def make_folder(root: Path, name: str, n: int = 3, prefix: bytes = b"VID") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (d / f"{i + 1:02d}.mp4").write_bytes(prefix + bytes([i]) * 64)
    return d


def make_runner(tmp_path, **cfg_kw):
    cfg_kw.setdefault("output_dir", str(tmp_path / "out"))
    cfg_kw.setdefault("max_ffmpeg_workers", 2)
    cfg = AppConfig.from_dict(cfg_kw)
    bus = EventBus()
    holder = {"cfg": cfg}
    runner = JobRunner(bus, lambda: holder["cfg"])
    return runner, bus, holder


def run_one(runner, folder, settings=None, timeout=60, headline=None):
    job = runner.submit(FolderItem(path=str(folder), headline_text=headline), settings or Settings())
    assert runner.wait(timeout), "job did not finish"
    return job


def test_runner_success_report_events_and_cache(tmp_path, fake):
    folder = make_folder(tmp_path, "Meu Video")
    runner, bus, _ = make_runner(tmp_path)
    s = Settings().merged({"headline": {"enabled": True, "text": "Título 🚀"}, "transitions": {"order": ["dissolve"]}})
    try:
        job = run_one(runner, folder, s)
        assert job.state == "done", job.error
        out = Path(job.output)
        assert out == tmp_path / "out" / "Meu Video.mp4" and out.read_bytes() == b"partial"
        assert not list((tmp_path / "out").glob("*.partial*"))
        assert not fake.final_seen_before_validation
        assert job.progress == 1.0 and job.stage == "done"
        assert job.stats["cache_hits"] == {"audio": 0, "vad": 0, "words": 0, "align": 0, "visual": 0, "segments": 0, "clips": 0}
        assert fake.count("audio") == 3 and fake.count("asr:whisper-fake") == 3 and fake.count("cut") == 3
        assert fake.headline_texts == ["Título 🚀"]

        report = json.loads(Path(job.report).read_text(encoding="utf-8"))
        assert Path(job.report).parent == folder_work_dir(folder) / "final"
        assert (Path(job.report).parent / "job.log").exists()
        assert report["output"] == str(out)
        assert report["settings"]["headline"]["text"] == "Título 🚀"
        assert len(report["takes"]) == 3
        for t in report["takes"]:
            assert t["keep"] and t["removed"] and t["words"] and t["transcription"] == "whisper-fake"
            assert t["removed_s"] > 0
        assert [j["kind"] for j in report["joins"]] == ["dissolve", "dissolve"]
        assert report["encoder"]["used"] == "libx264"
        assert set(report["timings"]) >= {"prepare", "audio", "transcribe", "cut", "assemble", "export", "total"}
        assert report["captions"]["file"] == "captions.ass" and report["captions"]["events"] == 9
        assert report["timeline"]["final_duration"] == pytest.approx(job.stats["final_duration"], abs=1e-3)
        assert report["warnings"] == []

        events = bus.poll(0)["events"]
        queue = [e["busy"] for e in events if e["type"] == "queue"]
        assert queue == [True, False]
        job_events = [e["job"] for e in events if e["type"] == "job"]
        stages = [e["stage"] for e in job_events]
        for st in ("prepare", "audio", "assemble", "export", "done"):
            assert st in stages
        progresses = [e["progress"] for e in job_events if e["state"] == "running"]
        assert progresses == sorted(progresses)
        assert job_events[-1]["state"] == "done"
        logs = [e for e in events if e["type"] == "log"]
        assert all(e.get("job_id") == job.id for e in logs)
        assert any("trechos" in e["message"] and "pausa removidos" in e["message"] for e in logs)

        job2 = run_one(runner, folder, s)
        assert job2.id != job.id and job2.state == "done"
        assert Path(job2.output).name == "Meu Video (2).mp4"
        assert job2.stats["cache_hits"] == {"audio": 3, "vad": 3, "words": 3, "align": 0, "visual": 3, "segments": 3, "clips": 3}
        assert fake.count("audio") == 3 and fake.count("asr:whisper-fake") == 3 and fake.count("cut") == 3
        assert fake.count("final") == 2
        assert "em cache" in (Path(job2.report).parent / "job.log").read_text(encoding="utf-8")
    finally:
        runner.shutdown()


def test_changed_settings_only_redo_dependent_artifacts(tmp_path, fake):
    folder = make_folder(tmp_path, "V")
    runner, _, _ = make_runner(tmp_path)
    try:
        assert run_one(runner, folder).state == "done"
        job = run_one(runner, folder, Settings().merged({"cut": {"preset": "aggressive"}}))
        assert job.state == "done"
        hits = job.stats["cache_hits"]
        assert hits["audio"] == 3 and hits["words"] == 3
        assert hits["vad"] == 0 and hits["segments"] == 0
        job = run_one(runner, folder, Settings().merged({"cut": {"preset": "aggressive"},
                                                          "audio": {"noise_strength": "strong"}}))
        assert job.stats["cache_hits"]["audio"] == 0 and job.stats["cache_hits"]["words"] == 0
        assert fake.count("audio") == 6
        job = run_one(runner, folder, Settings().merged({"cut": {"preset": "aggressive"},
                                                          "audio": {"noise_strength": "strong"},
                                                          "format": {"fit_mode": "pad"}}))
        assert job.stats["cache_hits"]["segments"] == 3 and job.stats["cache_hits"]["clips"] == 0
    finally:
        runner.shutdown()


def test_failures_are_isolated_per_job(tmp_path, fake):
    empty = tmp_path / "Vazia"
    empty.mkdir()
    bad = make_folder(tmp_path, "Corrompida", n=2, prefix=b"CORRUPT")
    good = make_folder(tmp_path, "Boa", n=2)
    missing = tmp_path / "Nao existe"
    runner, bus, _ = make_runner(tmp_path, max_parallel_jobs=2)
    try:
        j_empty = runner.submit(FolderItem(str(empty)), Settings())
        j_bad = runner.submit(FolderItem(str(bad)), Settings())
        j_missing = runner.submit(FolderItem(str(missing)), Settings())
        j_good = runner.submit(FolderItem(str(good)), Settings())
        assert runner.wait(60)
        assert j_good.state == "done" and Path(j_good.output).exists()
        assert j_empty.state == "failed" and j_empty.error["kind"] == "input" and j_empty.error["code"] == "no_takes"
        assert "Vazia" in j_empty.error["message"]
        assert j_bad.state == "failed" and j_bad.error["kind"] == "input" and j_bad.error["code"] == "unreadable"
        assert j_missing.state == "failed" and j_missing.error["kind"] == "input"
        assert j_bad.error["stage"] == "prepare"
        assert not runner.busy()
    finally:
        runner.shutdown()


def test_cancel_during_export_removes_partial(tmp_path, fake):
    folder = make_folder(tmp_path, "Cancelar", n=2)
    fake.export_delay = 20.0
    runner, _, _ = make_runner(tmp_path)
    out_dir = tmp_path / "out"
    try:
        job = runner.submit(FolderItem(str(folder)), Settings())
        deadline = time.time() + 30
        while time.time() < deadline and not list(out_dir.glob("*.partial*")):
            time.sleep(0.02)
        assert list(out_dir.glob("*.partial*")), "export never started"
        assert job.stage == "export"
        assert runner.cancel(job.id) is job
        assert runner.wait(20)
        assert job.state == "cancelled" and job.error["kind"] == "cancelled"
        assert not list(out_dir.glob("*.partial*"))
        assert not (out_dir / "Cancelar.mp4").exists()
        assert job.output is None
        fake.export_delay = 0.0
        job2 = runner.retry(job.id)
        assert job2.id != job.id
        assert runner.wait(20)
        assert job2.state == "done"
        assert job2.stats["cache_hits"]["clips"] == 2
    finally:
        runner.shutdown()


def test_cancel_queued_job_never_runs(tmp_path, fake):
    a = make_folder(tmp_path, "A", n=1)
    b = make_folder(tmp_path, "B", n=1)
    fake.cut_delay = 1.0
    runner, _, _ = make_runner(tmp_path, max_parallel_jobs=1)
    try:
        ja = runner.submit(FolderItem(str(a)), Settings())
        jb = runner.submit(FolderItem(str(b)), Settings())
        assert jb.state == "queued"
        runner.cancel(jb.id)
        assert jb.state == "cancelled" and jb.started is None
        assert runner.wait(30)
        assert ja.state == "done"
        assert jb.state == "cancelled" and jb.started is None
        assert fake.count("cut") == 1
    finally:
        runner.shutdown()


def test_cancel_all_and_resubmit_same_folder(tmp_path, fake):
    a = make_folder(tmp_path, "A", n=2)
    fake.cut_delay = 2.0
    runner, _, _ = make_runner(tmp_path)
    try:
        ja = runner.submit(FolderItem(str(a)), Settings())
        assert runner.submit(FolderItem(str(a)), Settings()) is ja
        deadline = time.time() + 10
        while ja.state != "running" and time.time() < deadline:
            time.sleep(0.01)
        assert runner.cancel_all() == 1
        assert runner.wait(20)
        assert ja.state == "cancelled"
        assert len(runner.jobs()) == 1 and runner.get(ja.id) is ja
    finally:
        runner.shutdown()


def test_cut_failure_is_processing_error_and_retry_resumes(tmp_path, fake):
    folder = make_folder(tmp_path, "Falha", n=3)
    fake.fail_cut = "02.mp4"
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed"
        assert job.error["kind"] == "processing" and job.error["code"] == "ffmpeg"
        assert "02.mp4" in job.error["message"] and job.error["detail"] == "boom"
        assert not list((tmp_path / "out").glob("*.mp4"))
        fake.fail_cut = None
        job2 = runner.retry(job.id)
        assert runner.wait(30)
        assert job2.state == "done"
        assert job2.stats["cache_hits"]["audio"] == 3 and job2.stats["cache_hits"]["words"] == 3
    finally:
        runner.shutdown()


def test_export_ffmpeg_error_is_export_error(tmp_path, fake):
    folder = make_folder(tmp_path, "Exp", n=2)
    fake.fail_export = True
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed" and job.error["kind"] == "export" and job.error["stage"] == "export"
        assert job.error["detail"] == "encoder exploded"
        assert not list((tmp_path / "out").iterdir())
    finally:
        runner.shutdown()


def test_unknown_exception_is_processing_error_with_traceback(tmp_path, fake):
    folder = make_folder(tmp_path, "Bug", n=1)
    fake.boom = ZeroDivisionError("division by zero")
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed" and job.error["kind"] == "processing" and job.error["code"] == "internal"
        assert "ZeroDivisionError" in job.error["detail"] and "Traceback" in job.error["detail"]
    finally:
        runner.shutdown()


def test_cloud_network_error_falls_back_to_local(tmp_path, fake):
    folder = make_folder(tmp_path, "Nuvem", n=3)
    fake.provider = FakeProvider(fake, "assemblyai", NetworkError("Sem conexão com a AssemblyAI (falha de DNS)."))
    runner, _, holder = make_runner(tmp_path, engine="assemblyai", fallback_to_local=False)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed" and job.error["kind"] == "transcription" and job.error["code"] == "network"
        holder["cfg"] = holder["cfg"].merged({"fallback_to_local": True})
        job = run_one(runner, folder)
        assert job.state == "done", job.error
        assert any("Whisper local" in w for w in job.warnings)
        assert fake.count("asr:whisper-local") == 3
        assert fake.count("asr:assemblyai") >= 2
        report = json.loads(Path(job.report).read_text(encoding="utf-8"))
        assert {t["transcription"] for t in report["takes"]} == {"whisper-local"}
    finally:
        runner.shutdown()


def test_cloud_auth_error_does_not_fall_back(tmp_path, fake):
    folder = make_folder(tmp_path, "Auth", n=1)
    fake.provider = FakeProvider(fake, "assemblyai", TranscriptionError("Chave recusada", code="auth"))
    runner, _, _ = make_runner(tmp_path, engine="assemblyai", fallback_to_local=True)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed" and job.error["kind"] == "transcription" and job.error["code"] == "auth"
        assert fake.count("asr:whisper-local") == 0
    finally:
        runner.shutdown()


def test_all_takes_without_speech_is_processing_error(tmp_path, fake):
    folder = make_folder(tmp_path, "Mudo", n=2)
    fake.speech = []
    fake.words = []
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed" and job.error["kind"] == "processing" and job.error["code"] == "nothing_kept"
        assert len(job.warnings) == 2
    finally:
        runner.shutdown()


def test_silent_take_is_skipped(tmp_path, fake):
    folder = make_folder(tmp_path, "Parcial", n=3)
    orig = fake.provider.transcribe
    silent_fp = pipeline.take_fingerprint(folder / "02.mp4")

    def transcribe(audio, language, *, cancel=None, log=null_log):
        return [] if Path(audio).parent.name == silent_fp else orig(audio, language, cancel=cancel, log=log)

    fake.provider.transcribe = transcribe
    fake.speech = [Segment(0.5, 0.9)]
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "done", job.error
        assert job.stats["takes_used"] == 2 and job.stats["takes_skipped"] == 1
        assert any("02.mp4" in w for w in job.warnings)
        report = json.loads(Path(job.report).read_text(encoding="utf-8"))
        assert [t["skipped"] for t in report["takes"]] == [False, True, False]
        assert len(report["joins"]) == 1
    finally:
        runner.shutdown()


def test_no_transcription_when_captions_and_cut_off(tmp_path, fake):
    folder = make_folder(tmp_path, "Bruto", n=2)
    runner, _, _ = make_runner(tmp_path)
    s = Settings().merged({"captions": {"enabled": False}, "cut": {"preset": "off"}, "transitions": {"order": ["cut"]}})
    try:
        job = run_one(runner, folder, s)
        assert job.state == "done", job.error
        assert fake.count("asr:whisper-fake") == 0 and fake.count("vad") == 0 and fake.count("ass") == 0
        report = json.loads(Path(job.report).read_text(encoding="utf-8"))
        assert report["takes"][0]["keep"] == [{"start": 0.0, "end": 5.0}]
        assert report["takes"][0]["removed"] == []
        assert report["captions"]["file"] is None
        assert job.stats["final_duration"] == pytest.approx(10.0)
    finally:
        runner.shutdown()


def test_headline_override_and_disabled_warning(tmp_path, fake):
    folder = make_folder(tmp_path, "Titulo", n=1)
    runner, _, _ = make_runner(tmp_path)
    try:
        s = Settings().merged({"headline": {"enabled": True, "text": "Global"}})
        job = run_one(runner, folder, s, headline="Por vídeo\nlinha 2")
        assert job.state == "done"
        assert fake.headline_texts == ["Por vídeo\nlinha 2"]
        job = run_one(runner, folder, Settings(), headline="Ignorado")
        assert job.state == "done"
        assert any("título" in w.lower() for w in job.warnings)
        assert fake.headline_texts == ["Por vídeo\nlinha 2"]
    finally:
        runner.shutdown()


def test_keep_cache_false_drops_take_artifacts(tmp_path, fake):
    folder = make_folder(tmp_path, "SemCache", n=2)
    runner, _, _ = make_runner(tmp_path, keep_cache=False)
    try:
        job = run_one(runner, folder)
        assert job.state == "done"
        work = folder_work_dir(folder)
        assert not (work / "takes").exists()
        assert Path(job.report).exists() and Path(job.output).exists()
    finally:
        runner.shutdown()


def test_retry_unknown_job_raises(tmp_path, fake):
    runner, _, _ = make_runner(tmp_path)
    try:
        with pytest.raises(InputError):
            runner.retry("nope")
        assert runner.cancel("nope") is None
        assert runner.get("nope") is None
    finally:
        runner.shutdown()


def test_cached_words_helper(tmp_path, fake):
    folder = make_folder(tmp_path, "Palavras", n=1)
    assert pipeline.cached_words(folder) is None
    runner, _, _ = make_runner(tmp_path)
    try:
        assert run_one(runner, folder).state == "done"
    finally:
        runner.shutdown()
    words = pipeline.cached_words(folder)
    assert [w.text for w in words] == ["hello", "world", "again"]


# ================================================================ v2: effective settings per folder


def run_item(runner, item, settings, timeout=60):
    job = runner.submit(item, settings)
    assert runner.wait(timeout), "job did not finish"
    return job


def read_report(job):
    return json.loads(Path(job.report).read_text(encoding="utf-8"))


def test_folder_language_beats_profile_and_global(tmp_path, fake):
    folder = make_folder(tmp_path, "Ingles", n=2)
    runner, _, _ = make_runner(tmp_path)
    global_pt = Settings().merged({"audio": {"language": "pt"}})
    profile_es = Settings().merged({"audio": {"language": "es"}})
    try:
        job = run_item(runner, FolderItem(path=str(folder), language="en"), global_pt)
        assert job.state == "done", job.error
        assert fake.languages == ["en", "en"]
        assert job.to_dict()["language"] == "en"
        report = read_report(job)
        assert report["transcription"]["language"] == "en" and report["settings"]["audio"]["language"] == "en"
        assert report["job"]["language_override"] == "en"
        assert global_pt.audio.language == "pt"

        fake.languages.clear()
        job = run_item(runner, FolderItem(path=str(folder)), global_pt)  # "" = inherit Global
        assert job.to_dict()["language"] == "pt" and fake.languages == ["pt", "pt"]
        assert job.stats["cache_hits"]["audio"] == 2 and job.stats["cache_hits"]["words"] == 0

        fake.languages.clear()
        job = run_item(runner, FolderItem(path=str(folder), profile="Avatar ES"), profile_es)
        assert fake.languages == ["es", "es"] and job.to_dict()["profile"] == "Avatar ES"

        fake.languages.clear()
        job = run_item(runner, FolderItem(path=str(folder), profile="Avatar ES", language="en"), profile_es)
        assert job.to_dict()["language"] == "en" and fake.languages == ["en", "en"]
    finally:
        runner.shutdown()


def test_folder_overrides_and_headline_apply_on_top_of_base(tmp_path, fake):
    folder = make_folder(tmp_path, "Sobrescreve", n=1)
    runner, _, _ = make_runner(tmp_path)
    base = Settings().merged({"headline": {"enabled": True, "text": "Global"}, "captions": {"style": "karaoke"}})
    overrides = {"export": {"speed": 1.5}, "captions": {"enabled": False}}
    try:
        job = run_item(runner, FolderItem(path=str(folder), headline_text="Só deste vídeo", overrides=overrides), base)
        assert job.state == "done", job.error
        s = job.settings
        assert s.export.speed == 1.5 and s.captions.enabled is False and s.captions.style == "karaoke"
        assert s.headline.text == "Só deste vídeo" and fake.headline_texts == ["Só deste vídeo"]
        assert fake.count("ass") == 0
        assert base.export.speed == 1.0 and base.headline.text == "Global" and base.captions.enabled is True
        report = read_report(job)
        assert report["settings"]["export"]["speed"] == 1.5 and report["job"]["overrides"] == overrides
        assert job.stats["final_duration"] == pytest.approx(report["timeline"]["total"] / 1.5, abs=1e-3)

        job = run_item(runner, FolderItem(path=str(folder), headline_text="   "), base)  # blank = no override
        assert job.settings.headline.text == "Global" and fake.headline_texts[-1] == "Global"
        assert job.headline_text is None
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R22: lock order


def test_runner_never_calls_config_while_holding_its_lock(tmp_path, fake):
    """The owner (Api) asks the runner for jobs()/busy() while holding its own lock, and the runner's config
    callback takes that same lock. The runner must not hold its lock while it calls the callback."""
    owner_lock = threading.RLock()
    cfg = AppConfig.from_dict({"output_dir": str(tmp_path / "out"), "max_ffmpeg_workers": 2})
    armed, entered = threading.Event(), threading.Event()

    def get_config():
        if armed.is_set():
            entered.set()
        with owner_lock:
            return AppConfig.from_dict(cfg.to_dict())

    runner = JobRunner(EventBus(), get_config)
    folder = make_folder(tmp_path, "Trava", n=1)
    seen = {}

    def owner_reads_state():
        with owner_lock:
            armed.set()
            if entered.wait(10):  # the runner is inside its config callback, waiting for owner_lock
                seen["jobs"] = len(runner.jobs())
                seen["busy"] = runner.busy()

    def submit():
        seen["job"] = runner.submit(FolderItem(str(folder)), Settings())

    owner = threading.Thread(target=owner_reads_state, daemon=True)
    owner.start()
    assert armed.wait(5)
    submitter = threading.Thread(target=submit, daemon=True)
    submitter.start()
    owner.join(10)
    submitter.join(10)
    assert not owner.is_alive() and not submitter.is_alive(), "deadlock between the owner lock and the runner lock"
    assert seen["jobs"] == 1 and seen["busy"] is True
    try:
        assert runner.wait(30) and seen["job"].state == "done", seen["job"].error
    finally:
        runner.shutdown()


def test_runner_lock_order_stress(tmp_path, fake):
    owner_lock = threading.RLock()
    cfg = AppConfig.from_dict({"output_dir": str(tmp_path / "out"), "max_parallel_jobs": 2, "max_ffmpeg_workers": 2})

    def get_config():
        with owner_lock:
            time.sleep(0.001)
            return cfg

    runner = JobRunner(EventBus(), get_config)
    folders = [make_folder(tmp_path, f"F{i:02d}", n=1) for i in range(10)]
    stop = threading.Event()
    jobs, errors = [], []

    def guarded(fn):
        def run():
            try:
                fn()
            except BaseException as exc:
                errors.append(exc)
        return run

    def owner_reader():  # like Api.get_state / get_diagnostic
        while not stop.is_set():
            with owner_lock:
                [j.to_dict() for j in runner.jobs()]
                runner.busy()
            time.sleep(0.002)

    def submitter():
        for round_ in range(3):
            for f in folders:
                jobs.append(runner.submit(FolderItem(str(f)), Settings()))
            if round_ == 1:
                runner.cancel_all()
            runner.wait(30)

    readers = [threading.Thread(target=guarded(owner_reader), daemon=True) for _ in range(2)]
    sub = threading.Thread(target=guarded(submitter), daemon=True)
    for t in readers + [sub]:
        t.start()
    sub.join(90)
    stop.set()
    for t in readers:
        t.join(10)
    assert not sub.is_alive() and not any(t.is_alive() for t in readers), "runner deadlocked"
    assert errors == []
    try:
        assert runner.wait(30)
        assert all(j.state in ("done", "cancelled") for j in jobs)
        assert sum(j.state == "done" for j in jobs) >= 20
    finally:
        runner.shutdown()


def test_cancel_kills_processes_outside_the_runner_lock(tmp_path, fake, monkeypatch):
    """Killing a job's processes can block (taskkill fallback, a hung child); readers like Api.get_state must not
    wait for it behind the runner lock."""

    class SlowKill:
        def kill(self):
            time.sleep(2.0)

    started = threading.Event()
    real_cut = fake.render_intermediate

    def render_intermediate(take, keep, audio48, out_mkv, fmt, *, encoder, cancel=None, on_progress=None, log=null_log,
                            warn=None):
        cancel.register(SlowKill())
        started.set()
        return real_cut(take, keep, audio48, out_mkv, fmt, encoder=encoder, cancel=cancel, on_progress=on_progress,
                        log=log, warn=warn)

    monkeypatch.setattr(render, "render_intermediate", render_intermediate)
    fake.cut_delay = 5.0
    runner, _, _ = make_runner(tmp_path)
    try:
        job = runner.submit(FolderItem(str(make_folder(tmp_path, "Lento", n=1))), Settings())
        assert started.wait(20)
        canceller = threading.Thread(target=runner.cancel, args=(job.id,), daemon=True)
        canceller.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        runner.jobs()
        runner.busy()
        runner.active_job_for(job.folder)
        assert time.monotonic() - t0 < 0.5, "readers waited for the process kill behind the runner lock"
        canceller.join(10)
        assert runner.wait(30) and job.state == "cancelled"
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R23: retry with the current options


def test_retry_uses_current_settings_and_folder_options(tmp_path, fake):
    folder = make_folder(tmp_path, "Retry", n=2)
    fake.fail_export = True
    runner, _, _ = make_runner(tmp_path)
    old = Settings().merged({"headline": {"enabled": True, "text": "Titlo com erro"}, "export": {"encoder": "h264_amf"}})
    new = Settings().merged({"headline": {"enabled": True, "text": "Título corrigido"}, "export": {"encoder": "libx264"}})
    try:
        job = run_item(runner, FolderItem(path=str(folder), headline_text="Override errado"), old)
        assert job.state == "failed"
        fake.fail_export = False

        job2 = runner.retry(job.id, item=FolderItem(path=str(folder), headline_text="Override corrigido"), settings=new)
        assert runner.wait(30) and job2.state == "done", job2.error
        assert fake.headline_texts[-1] == "Override corrigido"
        assert job2.settings.export.encoder == "libx264" and job2.stats["cache_hits"]["clips"] == 2

        job3 = runner.retry(job2.id, settings=Settings().merged({"headline": {"enabled": True, "text": "Outro"},
                                                                 "audio": {"language": "es"}}))
        assert runner.wait(30) and job3.state == "done"
        assert fake.headline_texts[-1] == "Override corrigido" and job3.settings.audio.language == "es"

        job4 = runner.retry(job3.id)
        assert runner.wait(30) and job4.state == "done" and job4.settings.audio.language == "es"

        job5 = runner.retry("history000000", item=FolderItem(path=str(folder)), settings=new)
        assert runner.wait(30) and job5.state == "done" and fake.headline_texts[-1] == "Título corrigido"
        with pytest.raises(InputError):
            runner.retry("history000000")
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R24: outputs are never takes


def test_output_folder_equal_to_takes_folder(tmp_path, fake):
    folder = make_folder(tmp_path, "Aula", n=3)
    runner, _, _ = make_runner(tmp_path, output_dir=str(folder))
    try:
        j1 = run_one(runner, folder)
        assert j1.state == "done" and Path(j1.output) == folder / "Aula.mp4"
        (folder / "Aula.partial.tmp.mp4").write_bytes(b"export interrompido")
        j2 = run_one(runner, folder)
        assert j2.state == "done", j2.error
        assert j2.stats["takes"] == 3 and Path(j2.output).name == "Aula (2).mp4"
        j3 = run_one(runner, folder)
        assert [t["file"] for t in read_report(j3)["takes"]] == ["01.mp4", "02.mp4", "03.mp4"]
        assert any(j1.output == d["path"] and d["job_id"] == j1.id for d in pipeline.recorded_outputs())
    finally:
        runner.shutdown()


def test_output_written_into_another_takes_folder_is_not_a_take(tmp_path, fake):
    a = make_folder(tmp_path, "A", n=2)
    b = make_folder(tmp_path, "B", n=2)
    runner, _, _ = make_runner(tmp_path, output_dir=str(b))
    try:
        ja = run_one(runner, a)
        assert Path(ja.output) == b / "A.mp4"
        jb = run_one(runner, b)
        assert jb.state == "done" and jb.stats["takes"] == 2
        (b / "A.mp4").write_bytes(b"VIDEO DO USUARIO" * 8)  # replaced by a real take: no longer our output
        jb2 = run_one(runner, b)
        assert jb2.stats["takes"] == 3
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R25: take cache keyed by file


def test_take_cache_is_keyed_by_file_not_position(tmp_path, fake):
    folder = make_folder(tmp_path, "Posicao", n=4)
    runner, _, _ = make_runner(tmp_path)
    all_hits = {"audio": 3, "vad": 3, "words": 3, "align": 0, "visual": 3, "segments": 3, "clips": 3}
    try:
        assert run_one(runner, folder).state == "done"
        first = folder / "01.mp4"
        data, st = first.read_bytes(), first.stat()
        first.unlink()
        job = run_one(runner, folder)
        assert job.state == "done" and job.stats["cache_hits"] == all_hits
        assert fake.count("audio") == 4 and fake.count("asr:whisper-fake") == 4 and fake.count("cut") == 4

        (folder / "00.mp4").write_bytes(b"VID-novo" * 8)
        job = run_one(runner, folder)
        assert job.stats["cache_hits"]["audio"] == 3 and fake.count("audio") == 5 and fake.count("cut") == 5

        first.write_bytes(data)  # the deleted take comes back (same file identity)
        os.utime(first, ns=(st.st_atime_ns, st.st_mtime_ns))
        job = run_one(runner, folder)
        assert job.stats["cache_hits"]["audio"] == 5 and fake.count("audio") == 5
        assert pipeline.cached_words(folder, 1) is not None
    finally:
        runner.shutdown()


def test_legacy_positional_cache_dirs_are_adopted(tmp_path, fake):
    folder = make_folder(tmp_path, "Legado", n=2)
    runner, _, _ = make_runner(tmp_path)
    try:
        assert run_one(runner, folder).state == "done"
        takes = folder_work_dir(folder) / "takes"
        fps = [pipeline.take_fingerprint(p) for p in sorted(folder.glob("*.mp4"))]
        for i, fp in enumerate(fps):
            (takes / fp).rename(takes / f"{i + 1:02d}_{fp}")
        job = run_one(runner, folder)
        assert job.stats["cache_hits"] == {"audio": 2, "vad": 2, "words": 2, "align": 0, "visual": 2, "segments": 2, "clips": 2}
        assert sorted(d.name for d in takes.iterdir()) == sorted(fps)
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R26: DeepFilterNet fallback


def test_deepfilter_fallback_is_not_cached_as_deepfilter(tmp_path, fake):
    folder = make_folder(tmp_path, "DF", n=2)
    runner, _, _ = make_runner(tmp_path, deepfilter_path=str(tmp_path / "deep-filter.exe"))
    s = Settings().merged({"audio": {"noise_reduction": True, "noise_strength": "strong"}})
    try:
        fake.audio_method = "afftdn"  # deep-filter failed and prepare_audio fell back to FFmpeg
        job = run_one(runner, folder, s)
        assert job.state == "done"
        assert sum("DeepFilterNet" in w for w in job.warnings) == 2
        assert sum("DeepFilterNet" in w for w in read_report(job)["warnings"]) == 2

        job = run_one(runner, folder, s)  # still failing: DeepFilterNet is tried again, the rest is reused
        assert fake.count("audio") == 4 and job.stats["cache_hits"]["audio"] == 0
        assert job.stats["cache_hits"]["words"] == 2 and fake.count("asr:whisper-fake") == 2

        fake.audio_method = "deepfilter"
        job = run_one(runner, folder, s)
        assert fake.count("audio") == 6 and job.stats["cache_hits"]["words"] == 0
        assert fake.count("asr:whisper-fake") == 4 and job.warnings == []
        job = run_one(runner, folder, s)
        assert job.stats["cache_hits"] == {"audio": 2, "vad": 2, "words": 2, "align": 0, "visual": 2, "segments": 2, "clips": 2}
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R29: stage of a failure


def test_failure_reports_the_stage_that_failed(tmp_path, fake):
    runner, _, _ = make_runner(tmp_path)
    try:
        fake.fail_cut = "02.mp4"
        job = run_one(runner, make_folder(tmp_path, "Corte", n=3))
        assert job.state == "failed" and job.error["stage"] == "cut" and job.stage == "cut"
        assert "(corte)" in job.error["message"]
        assert "Falhou (corte)" in Path(job.to_dict()["log"]).read_text(encoding="utf-8")
        fake.fail_cut = None

        fake.provider = FakeProvider(fake, "whisper-fake", TranscriptionError("Falha na transcrição local.",
                                                                             code="whisper_failed"))
        job = run_one(runner, make_folder(tmp_path, "Transcricao", n=2))
        assert job.error["stage"] == "transcribe" and job.stage == "transcribe" and job.error["kind"] == "transcription"
        assert "Falhou (transcrição)" in Path(job.to_dict()["log"]).read_text(encoding="utf-8")
        fake.provider = FakeProvider(fake, "whisper-fake")

        fake.fail_audio = "01.mp4"
        job = run_one(runner, make_folder(tmp_path, "Audio", n=2))
        assert job.error["stage"] == "audio" and "(áudio)" in job.error["message"]
        fake.fail_audio = None

        fake.speech, fake.words = [], []
        job = run_one(runner, make_folder(tmp_path, "Mudo", n=1))
        assert job.error["code"] == "nothing_kept" and job.error["stage"] == "cut"
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- R30: inert settings keep the cache


def test_settings_without_effect_keep_the_cache(tmp_path, fake):
    folder = make_folder(tmp_path, "Inerte", n=2)
    runner, _, _ = make_runner(tmp_path)
    hits = {"audio": 2, "vad": 2, "words": 2, "align": 0, "visual": 2, "segments": 2, "clips": 2}
    base = {"audio": {"noise_reduction": False, "noise_strength": "medium"},
            "format": {"fit_mode": "blur", "pad_color": "#000000"}}
    try:
        assert run_one(runner, folder, Settings().merged(base)).state == "done"
        job = run_one(runner, folder, Settings().merged(deep_merge(base, {"audio": {"noise_strength": "strong"}})))
        assert job.stats["cache_hits"] == hits
        job = run_one(runner, folder, Settings().merged(deep_merge(base, {"format": {"pad_color": "#FF0000"}})))
        assert job.stats["cache_hits"] == hits
        job = run_one(runner, folder, Settings().merged(deep_merge(base, {"cut": {"vad_threshold": 0.8,
                                                                                  "min_silence_ms": 900}})))
        assert job.stats["cache_hits"] == hits
        pad = deep_merge(base, {"format": {"fit_mode": "pad"}})
        assert run_one(runner, folder, Settings().merged(pad)).stats["cache_hits"]["clips"] == 0
        job = run_one(runner, folder, Settings().merged(deep_merge(pad, {"format": {"pad_color": "#FF0000"}})))
        assert job.stats["cache_hits"]["clips"] == 0 and job.stats["cache_hits"]["segments"] == 2
        job = run_one(runner, folder, Settings().merged(deep_merge(base, {"cut": {"preset": "custom",
                                                                                  "vad_threshold": 0.8}})))
        assert job.stats["cache_hits"]["vad"] == 0
    finally:
        runner.shutdown()


# ---------------------------------------------------------------- runner API used by the backend


def test_active_job_for_and_forced_duplicate(tmp_path, fake):
    folder = make_folder(tmp_path, "Ativa", n=1)
    fake.cut_delay = 1.0
    runner, _, _ = make_runner(tmp_path)
    try:
        assert runner.active_job_for(folder) is None
        job = runner.submit(FolderItem(str(folder)), Settings())
        assert runner.active_job_for(str(folder)) is job
        assert runner.active_job_for(str(folder) + os.sep) is job
        assert runner.submit(FolderItem(str(folder)), Settings()) is job
        forced = runner.submit(FolderItem(str(folder)), Settings(), force=True)
        assert forced is not job and forced.state == "queued"
        assert runner.active_job_for(folder) is job
        assert runner.wait(30)
        assert job.state == "done" and forced.state == "done" and runner.active_job_for(folder) is None
        assert Path(forced.output).name == "Ativa (2).mp4"
    finally:
        runner.shutdown()


def test_job_dict_is_complete_json_and_restorable(tmp_path, fake):
    folder = make_folder(tmp_path, "Historico", n=1)
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_item(runner, FolderItem(path=str(folder), profile="Avatar", language="es"), Settings())
        d = job.to_dict()
        text = json.dumps(d)
        for key in ("id", "folder", "name", "state", "stage", "progress", "message", "error", "output", "report", "log",
                    "warnings", "created", "started", "finished", "stats", "profile", "language", "headline_text"):
            assert key in d, key
        assert d["profile"] == "Avatar" and d["language"] == "es" and d["state"] == "done"
        log = Path(d["log"])
        assert log.is_file() and "Iniciando" in log.read_text(encoding="utf-8")
        assert (Path(d["report"]).parent / "job.log").read_text(encoding="utf-8") == log.read_text(encoding="utf-8")
        job2 = run_one(runner, folder)
        assert Path(job2.to_dict()["log"]) != log and log.is_file()

        back = Job.from_dict(json.loads(text))
        bd = back.to_dict()
        for key in ("id", "folder", "name", "state", "stage", "output", "report", "log", "profile", "language",
                    "warnings", "stats", "created", "started", "finished"):
            assert bd[key] == d[key], key
        lost = Job.from_dict({**d, "state": "running", "finished": None})
        assert lost.state == "failed" and lost.message == "Interrompido" and lost.error["code"] == "interrupted"
        assert lost.finished is not None
        with pytest.raises(ValueError):
            Job.from_dict({"state": "done"})
    finally:
        runner.shutdown()


# ================================================================ CLI


def test_cli_language_flag_and_profile(tmp_path, fake, capsys):
    from takecut.paths import config_dir, profiles_dir

    (config_dir() / "settings.json").write_text("﻿" + json.dumps({"audio": {"language": "pt"}}), encoding="utf-8")
    (profiles_dir() / "Avatar ES.json").write_text(json.dumps({"audio": {"language": "es"}}), encoding="utf-8")
    folder = make_folder(tmp_path, "Idioma", n=1)
    out = tmp_path / "saida"
    assert cli.main([str(folder), "--out", str(out)]) == 0 and fake.languages == ["pt"]
    fake.languages.clear()
    assert cli.main([str(folder), "--out", str(out), "--profile", "Avatar ES"]) == 0 and fake.languages == ["es"]
    fake.languages.clear()
    assert cli.main([str(folder), "--out", str(out), "--profile", "Avatar ES", "--language", "en"]) == 0
    assert fake.languages == ["en"]
    assert cli.main([str(folder), "--language", "inglês"]) == 2
    assert "Idioma inválido" in capsys.readouterr().err


def test_cli_parse_and_apply_sets():
    assert cli.parse_value("1.25") == 1.25
    assert cli.parse_value("true") is True
    assert cli.parse_value('["dissolve","slideleft"]') == ["dissolve", "slideleft"]
    assert cli.parse_value("#FF0000") == "#FF0000"
    s, c = cli.apply_sets(Settings(), AppConfig(), [
        "export.speed=1.25", "captions.style=karaoke", 'transitions.order=["dissolve","slideleft"]',
        "headline.text=Olá mundo", "app.fallback_to_local=false", "captions.position.y=0.6"])
    assert s.export.speed == 1.25 and s.captions.style == "karaoke"
    assert s.transitions.order == ["dissolve", "slideleft"] and s.headline.text == "Olá mundo"
    assert s.captions.position.y == 0.6
    assert c.fallback_to_local is False
    for bad in ("nope.x=1", "export.velocidade=2", "semigual", "app.nada=1", "app=1"):
        with pytest.raises(cli.CliError):
            cli.apply_sets(Settings(), AppConfig(), [bad])


def test_cli_set_lenient_lists_and_warnings():
    assert cli.parse_value("[dissolve,slideleft]") == ["dissolve", "slideleft"]
    assert cli.parse_value("dissolve, slideleft", ["cut"]) == ["dissolve", "slideleft"]
    assert cli.parse_value("123", "texto") == "123"
    warnings = []
    s, c = cli.apply_sets(Settings(), AppConfig(), [
        "transitions.order=dissolve,slideleft", "headline.text=2024", "export.speed=3", "captions.style=???",
        "captions.text_color=#ff0000", "app.network_timeout_s=30"], warn=warnings.append)
    assert s.transitions.order == ["dissolve", "slideleft"]
    assert s.headline.text == "2024"
    assert s.export.speed == 2.0
    assert s.captions.text_color == "#FF0000" and c.network_timeout_s == 30
    assert len(warnings) == 2
    assert any("export.speed" in w and "2.0" in w for w in warnings)
    assert any("captions.style" in w for w in warnings)
    warnings.clear()
    s, _ = cli.apply_sets(Settings(), AppConfig(), ["export.speed=9", "export.speed=1.25"], warn=warnings.append)
    assert s.export.speed == 1.25 and warnings == []


def test_cli_profiles_and_settings_files():
    from takecut.paths import config_dir, profiles_dir

    (profiles_dir() / "Avatar 1.json").write_text(json.dumps({"captions": {"style": "box"}}), encoding="utf-8")
    (profiles_dir() / "Embrulhado.json").write_text(json.dumps({"name": "x", "settings": {"export": {"speed": 1.5}}}),
                                                     encoding="utf-8")
    assert cli.load_settings("Avatar 1").captions.style == "box"
    assert cli.load_settings("Embrulhado").export.speed == 1.5
    with pytest.raises(cli.CliError):
        cli.load_settings("Inexistente")
    with pytest.raises(cli.CliError):
        cli.load_settings("../x")
    assert cli.load_settings(None).to_dict() == Settings().to_dict()
    (config_dir() / "settings.json").write_text(json.dumps({"cut": {"preset": "aggressive"}}), encoding="utf-8")
    assert cli.load_settings(None).cut.preset == "aggressive"
    (config_dir() / "app_config.json").write_text(json.dumps({"engine": "assemblyai"}), encoding="utf-8")
    assert cli.load_app_config().engine == "assemblyai"


def test_cli_main_with_fake_stack(tmp_path, fake, capsys):
    good = make_folder(tmp_path, "Boa", n=2)
    empty = tmp_path / "Vazia"
    empty.mkdir()
    out = tmp_path / "saida"
    rc = cli.main([str(good), "--out", str(out), "--set", "export.speed=1.5", "--orientation", "horizontal",
                   "--model", "tiny"])
    text = capsys.readouterr().out
    assert rc == 0, text
    assert (out / "Boa.mp4").exists()
    assert "[OK]" in text and "Boa.mp4" in text
    rc = cli.main([str(good), str(empty), "--out", str(out)])
    text = capsys.readouterr().out
    assert rc == 1
    assert "[FALHOU]" in text and "Vazia" in text
    assert cli.main([str(good), "--set", "foo.bar=1"]) == 2
    assert cli.main([str(good), "--profile", "nao-existe"]) == 2


# ================================================================ end to end (real ffmpeg + whisper)

E2E_HEADLINE = "3 sinais de açúcar alto 🚨🔥"


def e2e_settings(**patch):
    base = {
        "audio": {"language": "en", "noise_reduction": True, "noise_strength": "medium"},
        "captions": {"enabled": True, "style": "tiktok"},
        "headline": {"enabled": True, "text": E2E_HEADLINE, "duration_mode": "entire"},
        "transitions": {"order": ["dissolve", "slideleft"], "duration": 0.35},
        "export": {"speed": 1.25, "encoder": "auto", "quality": "standard"},
        "cut": {"preset": "medium"},
    }
    from takecut.models import deep_merge

    return Settings().merged(deep_merge(base, patch))


def ffprobe_duration(path):
    info = ffmpeg_utils.ffprobe_json(path)
    return float(info["format"]["duration"])


@pytest.fixture(scope="module")
def e2e(tmp_path_factory, fixtures_dir_module):
    home = tmp_path_factory.mktemp("e2e_home")
    out_dir = tmp_path_factory.mktemp("e2e_out")
    folder = fixtures_dir_module / "Videos"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AUTOCLIP_HOME", str(home))
        mp.setenv("TAKECUT_HOME", str(home))
        validated = threading.Event()
        violations = []
        real_validate = render.validate_output

        def validate_spy(path, expected_duration, canvas):
            res = real_validate(path, expected_duration, canvas)
            validated.set()
            return res

        mp.setattr(render, "validate_output", validate_spy)
        cfg = AppConfig.from_dict({"engine": "whisper", "whisper_model": "base", "output_dir": str(out_dir)})
        bus = EventBus()
        runner = JobRunner(bus, lambda: cfg)
        final = out_dir / "Videos.mp4"
        stop = threading.Event()

        def sampler():
            while not stop.is_set():
                if final.exists() and not validated.is_set():
                    violations.append(time.time())
                time.sleep(0.02)

        th = threading.Thread(target=sampler, daemon=True)
        th.start()
        t0 = time.monotonic()
        job1 = runner.submit(FolderItem(str(folder)), e2e_settings())
        assert runner.wait(900), "first e2e run timed out"
        first_wall = time.monotonic() - t0
        stop.set()
        th.join(2)
        t0 = time.monotonic()
        job2 = runner.submit(FolderItem(str(folder)), e2e_settings())
        assert runner.wait(900), "second e2e run timed out"
        second_wall = time.monotonic() - t0
        runner.shutdown()
    return SimpleNamespace(home=home, out_dir=out_dir, folder=folder, job1=job1, job2=job2, bus=bus,
                           first_wall=first_wall, second_wall=second_wall, violations=violations, final=final)


@pytest.fixture(scope="module")
def fixtures_dir_module():
    return Path(__file__).resolve().parent / "fixtures"


@pytest.mark.slow
def test_e2e_output_only_after_validation(e2e):
    job = e2e.job1
    assert job.state == "done", job.error
    assert Path(job.output) == e2e.final and e2e.final.exists()
    assert e2e.violations == []
    assert not list(e2e.out_dir.glob("*.partial*"))


@pytest.mark.slow
def test_e2e_duration_and_report(e2e):
    job = e2e.job1
    assert job.state == "done", job.error
    raw = sum(media.probe(p).duration for p in media.discover_takes(e2e.folder))
    out_dur = ffprobe_duration(job.output)
    report = json.loads(Path(job.report).read_text(encoding="utf-8"))
    tl = report["timeline"]
    assert out_dur < raw
    assert tl["total"] < raw - 3.0, "pauses were not removed"
    assert abs(out_dur - tl["final_duration"]) <= 0.25
    assert abs(tl["final_duration"] - tl["total"] / 1.25) < 1e-3
    assert job.stats["final_duration"] == pytest.approx(tl["final_duration"], abs=1e-3)

    assert report["settings"]["headline"]["text"] == E2E_HEADLINE
    assert report["settings"]["export"]["speed"] == 1.25
    assert report["encoder"]["used"] in ("libx264", "h264_amf", "h264_nvenc", "h264_qsv", "h264_mf")
    assert len(report["takes"]) == 6
    for t in report["takes"]:
        assert not t["skipped"]
        assert t["keep"] and t["removed"] and t["removed_s"] >= 0.5
        assert t["words"], t["file"]
        assert t["transcription"].startswith("whisper-base")
    assert [j["kind"] for j in report["joins"]] == ["dissolve", "slideleft"] * 2 + ["dissolve"]
    assert report["captions"]["file"] == "captions.ass" and report["captions"]["events"] > 0
    assert any(Path(o["png"]).name == "headline.png" for o in report["overlays"])
    assert set(report["timings"]) >= {"prepare", "audio", "transcribe", "cut", "assemble", "export", "total"}
    assert isinstance(report["warnings"], list)
    assert report["validation"]["width"] == 1080 and report["validation"]["height"] == 1920
    final_dir = Path(job.report).parent
    assert (final_dir / "captions.ass").exists() and (final_dir / "headline.png").exists()
    assert list((final_dir / "fonts").iterdir())
    assert (final_dir / "job.log").exists()


@pytest.mark.slow
def test_e2e_rerun_hits_cache_and_is_faster(e2e):
    j1, j2 = e2e.job1, e2e.job2
    assert j2.state == "done", j2.error
    assert Path(j2.output).name == "Videos (2).mp4" and Path(j2.output).exists()
    assert j2.stats["cache_hits"] == {"audio": 6, "vad": 6, "words": 6, "align": 6 if align.is_installed("en") else 0, "visual": 6, "segments": 6, "clips": 6}
    assert j1.stats["cache_hits"] == {"audio": 0, "vad": 0, "words": 0, "align": 0, "visual": 0, "segments": 0, "clips": 0}
    t1, t2 = j1.stats["timings"], j2.stats["timings"]
    assert t2["cut"] < 0.25 * t1["cut"]
    assert e2e.second_wall < 0.8 * e2e.first_wall
    log = (Path(j2.report).parent / "job.log").read_text(encoding="utf-8")
    assert "transcrição em cache" in log and "trecho cortado em cache" in log
    assert abs(ffprobe_duration(j2.output) - ffprobe_duration(j1.output)) < 0.1


def copy_takes(src: Path, dst: Path, names: list[str]) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for n in names:
        shutil.copy2(src / n, dst / n)
    return dst


@pytest.mark.slow
def test_e2e_cancel_mid_job_removes_partial(tmp_path, fixtures_dir):
    folder = copy_takes(fixtures_dir / "Videos", tmp_path / "Cancelar", ["01.mp4", "02.mp4", "03.mp4", "04.mp4"])
    out_dir = tmp_path / "out"
    cfg = AppConfig.from_dict({"output_dir": str(out_dir)})
    runner = JobRunner(EventBus(), lambda: cfg)
    s = e2e_settings(captions={"enabled": False}, cut={"preset": "off"}, headline={"enabled": False},
                     export={"speed": 1.0, "encoder": "libx264", "quality": "max"})
    try:
        job = runner.submit(FolderItem(str(folder)), s)
        deadline = time.time() + 600
        while time.time() < deadline and job.active:
            if job.stage == "export" and list(out_dir.glob("*.partial*")):
                break
            time.sleep(0.05)
        assert job.state == "running" and job.stage == "export", job.to_dict()
        runner.cancel(job.id)
        assert runner.wait(120)
        assert job.state == "cancelled"
        assert job.error["kind"] == "cancelled"
        assert not list(out_dir.glob("*.partial*"))
        assert not (out_dir / "Cancelar.mp4").exists()
        assert len(list((folder_work_dir(folder) / "takes").glob("*/clip.mkv"))) == 4
    finally:
        runner.shutdown()


@pytest.mark.slow
def test_e2e_failing_jobs_do_not_block_others(tmp_path, fixtures_dir):
    empty = tmp_path / "Vazia"
    empty.mkdir()
    corrupt = tmp_path / "Corrompida"
    corrupt.mkdir()
    (corrupt / "01.mp4").write_bytes(np.random.default_rng(1).integers(0, 255, 50000, dtype=np.uint8).tobytes())
    good = copy_takes(fixtures_dir / "Videos", tmp_path / "Boa", ["06.mp4"])
    out_dir = tmp_path / "out"
    cfg = AppConfig.from_dict({"output_dir": str(out_dir), "max_parallel_jobs": 2, "whisper_model": "tiny"})
    runner = JobRunner(EventBus(), lambda: cfg)
    s = e2e_settings(audio={"language": "en"}, headline={"enabled": False}, export={"speed": 1.0})
    try:
        j_empty = runner.submit(FolderItem(str(empty)), s)
        j_corrupt = runner.submit(FolderItem(str(corrupt)), s)
        j_good = runner.submit(FolderItem(str(good)), s)
        assert runner.wait(600)
        assert j_empty.state == "failed" and j_empty.error["kind"] == "input" and j_empty.error["code"] == "no_takes"
        assert j_corrupt.state == "failed" and j_corrupt.error["kind"] == "input"
        assert j_corrupt.error["code"] == "unreadable"
        assert j_good.state == "done", j_good.error
        assert Path(j_good.output).exists()
        raw = media.probe(good / "06.mp4").duration
        assert ffprobe_duration(j_good.output) < raw
    finally:
        runner.shutdown()


@pytest.mark.slow
def test_e2e_assemblyai_network_error_fallback(tmp_path, fixtures_dir, monkeypatch):
    import httpx

    from takecut import secret_store
    from takecut.transcribe import ASSEMBLYAI_SECRET
    from takecut.transcribe.assemblyai import AssemblyAIProvider

    requests = []

    def handler(request):
        requests.append(str(request.url))
        raise httpx.ConnectError("[Errno 11001] getaddrinfo failed", request=request)

    monkeypatch.setattr(AssemblyAIProvider, "_make_client",
                        lambda self: httpx.Client(transport=httpx.MockTransport(handler)))
    secret_store.set_secret(ASSEMBLYAI_SECRET, "aai-test-key-0123456789")
    folder = copy_takes(fixtures_dir / "Videos", tmp_path / "Nuvem", ["06.mp4"])
    out_dir = tmp_path / "out"
    holder = {"cfg": AppConfig.from_dict({"output_dir": str(out_dir), "engine": "assemblyai", "whisper_model": "tiny",
                                          "network_max_retries": 0, "fallback_to_local": False})}
    runner = JobRunner(EventBus(), lambda: holder["cfg"])
    s = e2e_settings(headline={"enabled": False}, export={"speed": 1.0})
    try:
        job = runner.submit(FolderItem(str(folder)), s)
        assert runner.wait(600)
        assert job.state == "failed"
        assert job.error["kind"] == "transcription" and job.error["code"] == "network"
        assert "DNS" in job.error["message"]
        assert requests and all("assemblyai.com" in u for u in requests)
        assert not out_dir.exists() or not list(out_dir.glob("*.mp4"))

        holder["cfg"] = holder["cfg"].merged({"fallback_to_local": True})
        job = runner.submit(FolderItem(str(folder)), s)
        assert runner.wait(600)
        assert job.state == "done", job.error
        assert any("Whisper local" in w for w in job.warnings)
        report = json.loads(Path(job.report).read_text(encoding="utf-8"))
        assert report["transcription"]["provider"] == "assemblyai"
        assert report["takes"][0]["transcription"].startswith("whisper-tiny")
        assert report["takes"][0]["words"]
        assert job.stats["cache_hits"]["audio"] == 1
    finally:
        runner.shutdown()


@pytest.mark.slow
def test_e2e_cli_real_run(tmp_path, fixtures_dir, capsys):
    folder = copy_takes(fixtures_dir / "Videos", tmp_path / "Cli", ["05.mp4"])
    out = tmp_path / "out"
    rc = cli.main([str(folder), "--out", str(out), "--set", "captions.enabled=false", "--set", "cut.preset=off",
                   "--set", "export.speed=1.5", "--orientation", "horizontal"])
    text = capsys.readouterr().out
    assert rc == 0, text
    produced = out / "Cli.mp4"
    assert produced.exists()
    info = ffmpeg_utils.ffprobe_json(produced)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (int(v["width"]), int(v["height"])) == (1920, 1080)
    raw = media.probe(folder / "05.mp4").duration
    assert abs(float(info["format"]["duration"]) - raw / 1.5) < 0.25


def _norm_word(text):
    return re.sub(r"[^\w]", "", text.lower())


@pytest.mark.slow
def test_e2e_folder_language_en_transcribes_english_while_global_is_pt(tmp_path, fixtures_dir):
    folder = copy_takes(fixtures_dir / "Videos", tmp_path / "Ingles", ["01.mp4"])
    cfg = AppConfig.from_dict({"output_dir": str(tmp_path / "out"), "whisper_model": "base"})
    runner = JobRunner(EventBus(), lambda: cfg)
    global_pt = e2e_settings(audio={"language": "pt"}, headline={"enabled": False}, transitions={"order": ["cut"]},
                             export={"speed": 1.0, "encoder": "libx264", "quality": "standard"})
    try:
        job = runner.submit(FolderItem(path=str(folder), language="en"), global_pt)
        assert runner.wait(600) and job.state == "done", job.error
        report = read_report(job)
        assert job.to_dict()["language"] == "en" and report["transcription"]["language"] == "en"
        words = [_norm_word(w["text"]) for w in report["takes"][0]["words"]]
        assert "blood" in words and "diagnosis" in words, words
        assert "idioma en" in Path(job.to_dict()["log"]).read_text(encoding="utf-8")

        job_pt = runner.submit(FolderItem(path=str(folder)), global_pt)  # "" = inherit the Global language
        assert runner.wait(600) and job_pt.state == "done", job_pt.error
        assert read_report(job_pt)["transcription"]["language"] == "pt"
        assert job_pt.stats["cache_hits"]["audio"] == 1 and job_pt.stats["cache_hits"]["words"] == 0
        assert "idioma pt" in Path(job_pt.to_dict()["log"]).read_text(encoding="utf-8")
    finally:
        runner.shutdown()


@pytest.mark.slow
def test_e2e_outputs_next_to_takes_and_take_removal_reuse_the_cache(tmp_path, fixtures_dir):
    """Real ffmpeg: R24 (previous outputs in the takes folder are never takes), R25 (removing a take keeps the
    other takes' cache) and R30 (inert settings keep the cache)."""
    folder = copy_takes(fixtures_dir / "Videos", tmp_path / "Aula", ["04.mp4", "05.mp4", "06.mp4"])
    cfg = AppConfig.from_dict({"output_dir": str(folder)})
    runner = JobRunner(EventBus(), lambda: cfg)
    s = e2e_settings(captions={"enabled": False}, cut={"preset": "off"}, headline={"enabled": False},
                     transitions={"order": ["cut"]}, audio={"noise_reduction": False, "noise_strength": "medium"},
                     export={"speed": 1.0, "encoder": "libx264", "quality": "standard"})
    raw = sum(media.probe(folder / n).duration for n in ("04.mp4", "05.mp4", "06.mp4"))
    try:
        j1 = runner.submit(FolderItem(str(folder)), s)
        assert runner.wait(600) and j1.state == "done", j1.error
        assert Path(j1.output) == folder / "Aula.mp4"
        assert abs(ffprobe_duration(j1.output) - raw) < 0.3

        inert = s.merged({"audio": {"noise_strength": "strong"}, "format": {"pad_color": "#FF0000"}})
        j2 = runner.submit(FolderItem(str(folder)), inert)
        assert runner.wait(600) and j2.state == "done", j2.error
        assert Path(j2.output).name == "Aula (2).mp4" and j2.stats["takes"] == 3
        assert j2.stats["cache_hits"]["audio"] == 3 and j2.stats["cache_hits"]["clips"] == 3
        assert abs(ffprobe_duration(j2.output) - raw) < 0.3, "the previous output was appended as a take"

        removed = media.probe(folder / "04.mp4").duration
        (folder / "04.mp4").unlink()
        j3 = runner.submit(FolderItem(str(folder)), s)
        assert runner.wait(600) and j3.state == "done", j3.error
        assert j3.stats["takes"] == 2 and j3.stats["cache_hits"]["audio"] == 2 and j3.stats["cache_hits"]["clips"] == 2
        assert abs(ffprobe_duration(j3.output) - (raw - removed)) < 0.3
        assert [t["file"] for t in read_report(j3)["takes"]] == ["05.mp4", "06.mp4"]
    finally:
        runner.shutdown()


SLOW_DEEPFILTER = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(f'{os.getppid()} {os.getpid()} {child.pid}')\n"
    "time.sleep(120)\n"
)


def slow_deepfilter_cli(tmp_path):
    """A .bat wrapper (like real deep-filter installs) that starts python, which starts a grandchild."""
    script = tmp_path / "slow_df.py"
    script.write_text(SLOW_DEEPFILTER, encoding="utf-8")
    pidfile = tmp_path / "df_pids.txt"
    bat = tmp_path / "deep-filter.bat"
    bat.write_text(f'@"{sys.executable}" "{script}" "{pidfile}" %*\r\n', encoding="utf-8")
    return bat, pidfile


def process_alive(pid):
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
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
    finally:
        k32.CloseHandle(h)


def wait_pids(pidfile, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pidfile.exists():
            parts = pidfile.read_text(encoding="utf-8").split()
            if len(parts) == 3:
                return [int(x) for x in parts]
        time.sleep(0.05)
    raise AssertionError("deep-filter never started")


def kill_leftovers(pids):
    for pid in pids:
        if process_alive(pid):
            os.kill(pid, 9)


@pytest.mark.slow
@pytest.mark.skipif(os.name != "nt", reason="fake CLI is a .bat wrapper")
def test_e2e_cancel_during_deepfilter_is_prompt(tmp_path, fixtures_dir, fake, monkeypatch):
    monkeypatch.setattr(denoise, "prepare_audio", REAL_PREPARE_AUDIO)
    folder = copy_takes(fixtures_dir / "Videos", tmp_path / "DF", ["06.mp4"])
    bat, pidfile = slow_deepfilter_cli(tmp_path)
    runner, _, _ = make_runner(tmp_path, deepfilter_path=str(bat))
    s = Settings().merged({"audio": {"noise_reduction": True, "noise_strength": "strong"}})
    pids = []
    try:
        job = runner.submit(FolderItem(str(folder)), s)
        pids = wait_pids(pidfile)
        assert job.state == "running" and job.stage == "audio"
        t0 = time.monotonic()
        runner.cancel(job.id)
        assert runner.wait(30)
        assert job.state == "cancelled" and time.monotonic() - t0 < 10
        time.sleep(0.5)
        assert [p for p in pids if process_alive(p)] == [], "deep-filter (or its children) still running"
    finally:
        kill_leftovers(pids)
        runner.shutdown()


# ---------------------------------------------------------------- v2 media review: warnings, error classes, models


def test_render_notices_and_omitted_arrow_reach_job_warnings_and_report(tmp_path, fake):
    folder = make_folder(tmp_path, "Avisos", n=2)
    fake.cut_notice = "o vídeo termina 1.5 s antes do áudio; a última imagem fica congelada nesse trecho."
    fake.arrow_warning = "Nenhum intervalo da seta cabe na duração do vídeo (5.0 s); a seta foi omitida."
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "done", job.error
        expected = {f"01.mp4: {fake.cut_notice}", f"02.mp4: {fake.cut_notice}", fake.arrow_warning}
        assert set(job.warnings) == expected and len(job.warnings) == 3
        assert set(json.loads(Path(job.report).read_text(encoding="utf-8"))["warnings"]) == expected
        job2 = run_one(runner, folder)  # the cut comes from the cache: its notices are reported again
        assert job2.stats["cache_hits"]["clips"] == 2 and fake.count("cut") == 2
        assert set(job2.warnings) == expected and len(job2.warnings) == 3
    finally:
        runner.shutdown()


@pytest.mark.parametrize("stderr,kind,code", [
    ("[out#0/mp4 @ 0x1] Error writing trailer: No space left on device", "export", "disk_full"),
    ("[in#0 @ 0x2] Error opening input: No such file or directory", "input", "input_missing"),
])
def test_ffmpeg_errors_are_classified_by_cause(tmp_path, fake, stderr, kind, code):
    folder = make_folder(tmp_path, "Erro", n=1)
    fake.boom = FFmpegError("Exportação falhou (código -28)", returncode=-28, stderr_tail=stderr)
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "failed" and job.error["kind"] == kind and job.error["code"] == code
        assert job.error["detail"] == stderr
    finally:
        runner.shutdown()


def test_changing_the_whisper_model_releases_the_old_one(tmp_path):
    from takecut.transcribe import local_whisper

    saved = dict(local_whisper._models)
    local_whisper._models.clear()
    try:
        local_whisper._models[("small", "cpu", "int8")] = object()
        local_whisper._models[("base", "cpu", "int8")] = object()
        assert transcription.release_unused_models(AppConfig.from_dict({"whisper_model": "base"})) == 1
        assert local_whisper.loaded_models() == ["base"]

        runner, _, holder = make_runner(tmp_path, whisper_model="base")
        try:
            runner._config()
            assert local_whisper.loaded_models() == ["base"]
            holder["cfg"] = AppConfig.from_dict({"whisper_model": "small", "output_dir": str(tmp_path / "out")})
            runner._config()
            assert local_whisper.loaded_models() == []
            local_whisper._models[("small", "cpu", "int8")] = object()
            holder["cfg"] = AppConfig.from_dict({"whisper_model": "small", "engine": "assemblyai",
                                                 "fallback_to_local": False, "output_dir": str(tmp_path / "out")})
            runner._config()
            assert local_whisper.loaded_models() == []
        finally:
            runner.shutdown()
    finally:
        local_whisper._models.clear()
        local_whisper._models.update(saved)
