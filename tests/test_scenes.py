"""Preserving scenes without speech ("Preservar cena (não remover)", takecut/scenes.py).

The five guarantees asked for, each proven here with the real code paths:
  1. a black scene with text and no audio is kept (frame check, protect(), the job, the final MP4);
  2. a silent scene with nothing relevant on screen can still be removed;
  3. a scene protected by hand is never removed by the silence logic;
  4. captions and their sync are unchanged;
  5. protected scenes keep their order and their full duration (no transition covers them).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from takecut import ffmpeg_utils, media, pipeline, scenes, timeline, vad
from takecut.events import EventBus
from takecut.models import (AppConfig, CutSettings, FolderItem, Segment, Settings, TransitionSettings, Word,
                            clean_preserve_entries)
from takecut.pipeline import JobRunner

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
FONT = Path(r"C:\Windows\Fonts\arialbd.ttf")


# ================================================================ helpers


def ffmpeg_bin() -> str:
    return ffmpeg_utils.ffmpeg()


def card_png(path: Path, text: str, *, bg=(0, 0, 0), fg=(255, 255, 255), size=(1080, 1920), fs=96) -> Path:
    im = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(im)
    font = ImageFont.truetype(str(FONT), fs) if FONT.exists() else ImageFont.load_default()
    y = size[1] // 2 - fs
    for line in text.split("\n"):
        w = d.textlength(line, font=font)
        d.text(((size[0] - w) / 2, y), line, fill=fg, font=font)
        y += int(fs * 1.25)
    im.save(path)
    return path


def still_video(png: Path, out: Path, seconds: float, *, audio: bool = True) -> Path:
    """A still picture as a video, with a silent audio track (like a CTA card exported from an editor)."""
    args = [ffmpeg_bin(), "-y", "-v", "error", "-loop", "1", "-framerate", "30", "-t", f"{seconds}", "-i", str(png)]
    if audio:
        args += ["-f", "lavfi", "-t", f"{seconds}", "-i", "anullsrc=r=48000:cl=stereo", "-c:a", "aac", "-shortest"]
    args += ["-vf", "scale=1080:1920,format=yuv420p", "-c:v", "libx264", "-crf", "22", str(out)]
    subprocess.run(args, check=True, timeout=120)
    return out


def lavfi_video(graph: str, out: Path, seconds: float) -> Path:
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-f", "lavfi", "-i", graph, "-f", "lavfi", "-i",
                    "anullsrc=r=48000:cl=stereo", "-t", f"{seconds}", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(out)], check=True, timeout=120)
    return out


def text_frame(text="ESPERA ATÉ O FIM", bg=0, fg=255, size=(270, 480), fs=24) -> np.ndarray:
    im = Image.new("L", size, bg)
    d = ImageDraw.Draw(im)
    font = ImageFont.truetype(str(FONT), fs) if FONT.exists() else ImageFont.load_default()
    d.text((20, size[1] // 2), text, fill=fg, font=font)
    return np.asarray(im, dtype=np.uint8)


def camera_like_frame(seed=0, size=(480, 270)) -> np.ndarray:
    """A filmed room: shading, objects of every tone with real edges, sensor noise. Tones spread over the whole
    histogram (no dominant flat background) and every frame differs from the previous one."""
    rng = np.random.default_rng(seed)
    h, w = size
    y, x = np.mgrid[0:h, 0:w]
    g = 70 + 80 * (x / w) + 40 * np.sin(y / 37.0) ** 2
    shapes = np.random.default_rng(1234)  # same objects in every frame (the scene), only the noise changes
    for _ in range(40):
        cy, cx = shapes.uniform(0, h), shapes.uniform(0, w)
        ry, rx = shapes.uniform(8, 70), shapes.uniform(8, 50)
        g = np.where(((y - cy) / ry) ** 2 + ((x - cx) / rx) ** 2 < 1, shapes.uniform(20, 235) + 0.2 * (y - cy), g)
    return np.clip(g + rng.normal(0, 6, size), 0, 255).astype(np.uint8)


# ================================================================ frame measurement (pure)


def test_black_frame_with_text_is_a_card():
    f = scenes.frame_features(text_frame())
    assert scenes.is_card(f) and not scenes.is_blank(f)


def test_white_card_with_dark_text_is_a_card():
    assert scenes.is_card(scenes.frame_features(text_frame(bg=250, fg=10)))


def test_empty_black_and_flat_screens_are_blank_not_cards():
    for value in (0, 16, 128, 250):
        f = scenes.frame_features(np.full((480, 270), value, np.uint8))
        assert scenes.is_blank(f) and not scenes.is_card(f), value
    grad = np.tile(np.linspace(10, 90, 270, dtype=np.float32), (480, 1)).astype(np.uint8)  # smooth gradient
    assert scenes.is_blank(scenes.frame_features(grad))


def test_camera_like_frame_is_not_a_card_nor_still():
    a, b = camera_like_frame(1), camera_like_frame(2)
    fb = scenes.frame_features(b, a)
    assert not scenes.is_card(scenes.frame_features(a)) and not scenes.is_card(fb)
    assert not scenes.is_still_pair(fb)


def test_bright_blob_in_the_dark_is_not_a_card():
    """A person lit in a dark room: one large blob (few edges for its area), not thin strokes of text."""
    g = np.zeros((480, 270), np.uint8)
    yy, xx = np.mgrid[0:480, 0:270]
    g[((yy - 240) / 150.0) ** 2 + ((xx - 135) / 90.0) ** 2 < 1] = 200
    assert not scenes.is_card(scenes.frame_features(g))


def test_identical_frames_are_a_still_image_but_an_empty_screen_is_not():
    pic = camera_like_frame(3)
    assert scenes.is_still_pair(scenes.frame_features(pic, pic.copy()))
    black = np.zeros((480, 270), np.uint8)
    assert not scenes.is_still_pair(scenes.frame_features(black, black.copy()))


def _feats(kinds: list[str]) -> list[dict]:
    """Features from a compact description: T = card, S = same picture as before, B = blank, C = camera."""
    out, prev = [], None
    pic = camera_like_frame(7)
    for i, k in enumerate(kinds):
        g = {"T": text_frame(), "B": np.zeros((480, 270), np.uint8), "S": pic, "C": camera_like_frame(100 + i)}[k]
        out.append(scenes.frame_features(g, prev))
        prev = g
    return out


def test_scenes_from_features_runs_and_minimum_lengths():
    fps = scenes.SAMPLE_FPS
    # blank, 4 card samples, camera...: one text scene of 0.8 s
    sc = scenes.scenes_from_features(_feats(list("BTTTTCCCCC")), fps, 2.0)
    assert [(s.kind, s.start, s.end) for s in sc] == [("text", 0.1, 0.9)]
    # a single card sample (0.2 s) is not a scene
    assert scenes.scenes_from_features(_feats(list("CCTCCC")), fps, 1.2) == []
    # a still picture must hold MIN_STILL_S
    short = scenes.scenes_from_features(_feats(list("CSSSCC")), fps, 1.2)
    assert short == []
    long_ = scenes.scenes_from_features(_feats(list("C" + "S" * 8 + "C")), fps, 2.0)
    assert [s.kind for s in long_] == ["still"] and long_[0].duration >= scenes.MIN_STILL_S
    # one odd sample inside a card does not split it; a run reaching the last sample reaches the end of the take
    sc = scenes.scenes_from_features(_feats(list("TTTCTTT")), fps, 1.4)
    assert [(s.start, s.end) for s in sc] == [(0.0, 1.4)]


# ================================================================ protect(): the rules


def test_auto_scene_comes_back_only_where_the_cut_removed_a_pause():
    keep = [Segment(0.5, 2.0), Segment(4.0, 6.0)]
    removed = [Segment(0.0, 0.5), Segment(2.0, 4.0), Segment(6.0, 8.0)]
    card = scenes.VisualScene(2.4, 3.6, "text")
    r = scenes.protect(keep, removed, 8.0, scenes=[card])
    assert [(s.start, s.end) for s in r.keep] == [(0.5, 2.0), (2.4, 3.6), (4.0, 6.0)]
    assert [(s.start, s.end) for s in r.removed] == [(0.0, 0.5), (2.0, 2.4), (3.6, 4.0), (6.0, 8.0)]
    assert r.preserved == [{"start": 2.4, "end": 3.6, "source": "auto", "kind": "text", "added_s": 1.2}]


def test_speech_cut_is_never_undone_and_keep_only_grows():
    keep = [Segment(0.5, 2.0)]
    removed = [Segment(0.0, 0.5), Segment(2.0, 3.0)]
    r = scenes.protect(keep, removed, 3.0, scenes=[scenes.VisualScene(1.0, 2.1, "text")])
    # the card overlaps the pause by only 0.1 s (< MIN_RESTORE_S): that pause stays cut
    assert [(s.start, s.end) for s in r.keep] == [(0.5, 2.0)] and r.preserved == []
    for s in keep:
        assert any(k.start <= s.start and k.end >= s.end for k in r.keep)


def test_manual_spans_come_back_whole_and_win_over_everything():
    keep = [Segment(1.0, 2.0)]
    removed = [Segment(0.0, 1.0), Segment(2.0, 5.0)]
    manual = scenes.manual_spans([{"take": "a.mp4", "start": 3.0, "end": 4.5}], "A.MP4", 5.0)
    r = scenes.protect(keep, removed, 5.0, manual=manual)
    assert [(s.start, s.end) for s in r.keep] == [(1.0, 2.0), (3.0, 4.5)]
    assert r.preserved[0]["source"] == "manual" and r.preserved[0]["added_s"] == 1.5
    whole = scenes.manual_spans([{"take": "a.mp4", "start": None, "end": None}], "a.mp4", 5.0)
    r = scenes.protect([], [Segment(0.0, 5.0)], 5.0, manual=whole)
    assert [(s.start, s.end) for s in r.keep] == [(0.0, 5.0)] and r.removed == []


def test_a_scene_marked_and_detected_is_counted_once():
    r = scenes.protect([Segment(0.0, 1.0)], [Segment(1.0, 3.0)], 3.0,
                       manual=[(Segment(0.0, 3.0), "take")], scenes=[scenes.VisualScene(0.0, 3.0, "text")])
    assert r.preserved == [{"start": 0.0, "end": 3.0, "source": "manual", "kind": "take", "added_s": 2.0}]
    assert r.added_s == 2.0


def test_protected_part_reaching_the_end_leaves_no_sliver():
    r = scenes.protect([Segment(0.5, 2.0)], [Segment(0.0, 0.5), Segment(2.0, 11.1333)], 11.1333,
                       scenes=[scenes.VisualScene(8.5, 11.133, "text")])
    assert r.keep[-1].end == pytest.approx(11.1333) and r.removed[-1].end == pytest.approx(8.5)


def test_clean_preserve_entries():
    got = clean_preserve_entries([
        {"take": "01.mp4"}, {"take": "01.mp4", "start": 1, "end": 3}, {"take": "../x.mp4"}, {"take": "a\\b.mp4"},
        {"take": "x.mp4", "start": 2, "end": 2.01}, {"take": "01.MP4"}, {"take": "y.mp4", "start": 0, "end": "4,5"},
        {"take": "z.mp4", "start": -1}, "lixo", {"take": "w.mp4", "start": True}, {"take": "v.mp4", "start": "2.5"},
    ])
    assert got == [{"take": "01.mp4", "start": None, "end": None}, {"take": "01.mp4", "start": 1.0, "end": 3.0},
                   {"take": "y.mp4", "start": None, "end": None}, {"take": "z.mp4", "start": None, "end": None},
                   {"take": "w.mp4", "start": None, "end": None}, {"take": "v.mp4", "start": 2.5, "end": None}]
    assert FolderItem.from_dict({"path": "C:/x", "preserve": [{"take": "a.mp4", "end": 2}]}).preserve == \
        [{"take": "a.mp4", "start": None, "end": 2.0}]
    assert FolderItem.from_dict({"path": "C:/x"}).preserve == []
    assert CutSettings.from_dict({}).preserve_visual is True
    assert CutSettings.from_dict({"preserve_visual": False}).preserve_visual is False
    assert CutSettings.from_dict({"preserve_visual": "no"}).preserve_visual is True


# ================================================================ 4 + 5: captions, order and duration in the assembly


WORDS_A = [Word("um", 0.6, 0.9), Word("dois", 1.0, 1.4)]
WORDS_C = [Word("tres", 0.3, 0.7), Word("quatro", 0.8, 1.6)]


def _timeline_with_card(protected: bool, order=("dissolve",)):
    """take A (speech) | take B (a 2 s card, no words) | take C (speech): clip time = keep segments joined."""
    keeps = [[Segment(0.5, 1.5)], [Segment(0.0, 2.0)] if protected else [], [Segment(0.2, 1.8)]]
    words = [WORDS_A, [], WORDS_C]
    pres = [[], [{"start": 0.0, "end": 2.0, "source": "manual", "kind": "take", "added_s": 2.0}] if protected else [], []]
    used = [i for i in range(3) if keeps[i]]
    keeps_u, words_u = [keeps[i] for i in used], [words[i] for i in used]
    durs = [sum(s.duration for s in k) for k in keeps_u]
    guards = [scenes.clip_guards(pres[i], keeps[i]) for i in used]
    tl = timeline.build_timeline(durs, TransitionSettings(order=list(order), duration=0.35), 1.0,
                                 words_per_clip=words_u, keeps=keeps_u, guards_per_clip=guards)
    return tl, timeline.map_words(words_u, keeps_u, tl)


def test_protected_scene_keeps_its_position_and_full_duration_with_no_transition_over_it():
    tl, _ = _timeline_with_card(protected=True)
    assert tl.clip_durations == pytest.approx([1.0, 2.0, 1.6])
    # dissolve was asked for, but both joins touch the card: they become cuts so the card is on screen 2.0 s whole
    assert [j.kind for j in tl.joins] == ["cut", "cut"]
    card_start, card_end = tl.clip_starts[1], tl.clip_starts[2]
    assert card_end - card_start == pytest.approx(2.0)
    assert tl.clip_starts == sorted(tl.clip_starts)  # order of the takes is the order of the folder


def test_transitions_away_from_protected_scenes_are_unchanged():
    durs = [3.0, 3.0, 3.0]
    keeps = [[Segment(0, 3)]] * 3
    words = [[Word("a", 0.5, 1.0)], [Word("b", 1.0, 1.5)], [Word("c", 1.0, 2.0)]]
    tr = TransitionSettings(order=["dissolve"], duration=0.35)
    plain = timeline.build_timeline(durs, tr, 1.0, words_per_clip=words, keeps=keeps)
    guarded = timeline.build_timeline(durs, tr, 1.0, words_per_clip=words, keeps=keeps,
                                      guards_per_clip=[[], [], [(0.0, 0.8)]])
    assert plain.joins[0].to_dict() == guarded.joins[0].to_dict()  # join 0 does not touch the guard
    assert plain.joins[1].kind == "dissolve" and guarded.joins[1].kind == "cut"
    assert "guards" not in plain.to_dict() and guarded.to_dict()["guards"][2] == [(0.0, 0.8)]


def test_captions_and_their_sync_are_unchanged_by_a_protected_scene():
    # with cuts at every join the only difference is the card itself (a dissolve that became a cut also shifts the
    # next take by the overlap it no longer has: that is the card being shown whole, checked above)
    _, base = _timeline_with_card(protected=False, order=("cut",))
    tl, mapped = _timeline_with_card(protected=True, order=("cut",))
    assert [w.text for w in mapped] == [w.text for w in base] == ["um", "dois", "tres", "quatro"]
    # take A words: identical times; take C words: shifted by exactly the card's length (it sits between them)
    assert [(w.start, w.end) for w in mapped[:2]] == [(w.start, w.end) for w in base[:2]]
    for a, b in zip(mapped[2:], base[2:]):
        assert a.start - b.start == pytest.approx(2.0) and a.end - b.end == pytest.approx(2.0)
    card = (tl.clip_starts[1], tl.clip_starts[2])
    assert not any(w.start < card[1] and w.end > card[0] for w in mapped)  # no caption over the card


def test_vad_refine_words_are_the_same_with_or_without_protection():
    speech = [Segment(0.5, 2.0)]
    words = [Word("ola", 0.6, 1.0, 0.9), Word("mundo", 1.1, 1.8, 0.9), Word("eco", 3.5, 3.7, 0.2)]
    rr = vad.refine(speech, words, 5.0, CutSettings())
    r = scenes.protect(rr.keep, rr.removed, 5.0, manual=[(Segment(3.0, 4.5), "range")])
    assert [w.text for w in rr.words] == ["ola", "mundo"]  # the hallucination on silence stays out of the captions
    assert len(r.keep) == 2 and r.keep[1].start == 3.0


# ================================================================ the visual check on real videos (ffmpeg)


@pytest.fixture(scope="module")
def media_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("scenes_media")
    still_video(card_png(d / "black_text.png", "ESPERA ATÉ O FIM\nVOCÊ NÃO VAI ACREDITAR"), d / "black_text.mp4", 3.0)
    still_video(card_png(d / "cta.png", "COMENTA SIM", bg=(200, 20, 20), fs=130), d / "cta.mp4", 2.0)
    lavfi_video("color=c=black:s=1080x1920:r=30", d / "black_empty.mp4", 2.0)
    shutil.copy2(FIXTURES / "Videos" / "01.mp4", d / "camera.mp4")
    return d


def _scan(path: Path) -> scenes.VisualScan:
    return scenes.analyze_take(path, media.probe(path))


def test_1_black_scene_with_text_and_no_audio_is_detected_whole(media_dir):
    scan = _scan(media_dir / "black_text.mp4")
    assert [(s.kind, s.start, s.end) for s in scan.scenes] == [("text", 0.0, pytest.approx(3.0, abs=0.05))]
    cta = _scan(media_dir / "cta.mp4")
    assert [s.kind for s in cta.scenes] == ["text"] and cta.scenes[0].duration == pytest.approx(2.0, abs=0.05)


def test_2_empty_black_screen_and_camera_footage_find_nothing(media_dir):
    assert _scan(media_dir / "black_empty.mp4").scenes == []
    assert _scan(media_dir / "camera.mp4").scenes == []


def test_camera_fixtures_never_produce_a_scene():
    """No false positives on the real takes the suite has (talking heads, vertical and horizontal)."""
    for p in sorted((FIXTURES / "Videos").glob("*.mp4"))[:3] + sorted((FIXTURES / "Horizontal").glob("*.mp4"))[:1]:
        assert _scan(p).scenes == [], p.name


def test_frame_png_is_a_png(media_dir):
    data = scenes.frame_png(media_dir / "black_text.mp4", 1.0, 120)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


# ================================================================ the job (fake media stack from test_pipeline)


from tests.test_pipeline import fake, make_folder, make_runner, run_one  # noqa: E402,F401  (fixture re-export)


def _report(job) -> dict:
    return json.loads(Path(job.report).read_text(encoding="utf-8"))


def test_job_keeps_a_silent_card_take_that_used_to_be_skipped(tmp_path, fake):
    folder = make_folder(tmp_path, "Cartela", n=3)
    orig = fake.provider.transcribe
    card_fp = pipeline.take_fingerprint(folder / "02.mp4")

    def transcribe(audio, language, *, cancel=None, log=None):
        return [] if Path(audio).parent.name == card_fp else orig(audio, language, cancel=cancel)

    fake.provider.transcribe = transcribe
    fake.speech = [Segment(0.5, 0.9)]
    fake.visual = {"02.mp4": [scenes.VisualScene(0.0, 5.0, "text")]}
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "done", job.error
        assert job.stats["takes_used"] == 3 and job.stats["takes_skipped"] == 0
        assert job.stats["preserved_scenes"] == 1 and job.stats["preserved_manual"] == 0
        rep = _report(job)
        card = rep["takes"][1]
        assert card["skipped"] is False and card["keep"] == [{"start": 0.0, "end": 5.0}] and card["removed"] == []
        assert card["preserved"][0]["source"] == "auto" and card["visual_scenes"] == [{"start": 0.0, "end": 5.0, "kind": "text"}]
        assert [j["kind"] for j in rep["joins"]] == ["cut", "cut"]  # no dissolve over the card
        assert fake.count("visual") == 3
    finally:
        runner.shutdown()


def test_job_still_skips_a_silent_take_with_nothing_on_screen(tmp_path, fake):
    folder = make_folder(tmp_path, "Vazio", n=3)
    orig = fake.provider.transcribe
    empty_fp = pipeline.take_fingerprint(folder / "02.mp4")
    fake.provider.transcribe = lambda audio, language, *, cancel=None, log=None: (
        [] if Path(audio).parent.name == empty_fp else orig(audio, language, cancel=cancel))
    fake.speech = [Segment(0.5, 0.9)]
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "done", job.error
        assert job.stats["takes_skipped"] == 1 and job.stats["preserved_scenes"] == 0
        assert _report(job)["takes"][1]["skipped"] is True
    finally:
        runner.shutdown()


def test_job_manual_protection_wins_with_automatic_detection_off(tmp_path, fake):
    folder = make_folder(tmp_path, "Manual", n=2)
    runner, _, _ = make_runner(tmp_path)
    s = Settings().merged({"cut": {"preset": "aggressive", "preserve_visual": False}})
    item = FolderItem(path=str(folder), preserve=[{"take": "01.mp4", "start": 2.0, "end": 3.0},
                                                  {"take": "02.mp4", "start": None, "end": None}])
    try:
        job = runner.submit(item, s)
        assert runner.wait(60)
        assert job.state == "done", job.error
        rep = _report(job)
        t1, t2 = rep["takes"]
        # 01: speech 0.5-2.0 / 3.0-4.5 (FakeStack) + the marked pause 2.0-3.0 -> one continuous piece, pauses at
        # the start and the end still cut
        assert any(k["start"] <= 2.0 and k["end"] >= 3.0 for k in t1["keep"])
        assert t1["removed"] and t1["removed"][0]["start"] == 0.0
        assert t2["keep"] == [{"start": 0.0, "end": 5.0}] and t2["removed"] == []
        assert fake.count("visual") == 0  # detection off: frames never read
        assert job.stats["preserved_manual"] == 2
        assert rep["job"]["preserve"] == item.preserve
    finally:
        runner.shutdown()


def test_job_words_are_identical_with_and_without_protection(tmp_path, fake):
    folder = make_folder(tmp_path, "Legendas", n=2)
    runner, _, _ = make_runner(tmp_path)
    try:
        a = run_one(runner, folder)
        job = runner.submit(FolderItem(path=str(folder), preserve=[{"take": "01.mp4", "start": 2.0, "end": 3.0}]),
                            Settings(), force=True)
        assert runner.wait(60) and job.state == "done", job.error
        ra, rb = _report(a), _report(job)
        assert [t["words"] for t in ra["takes"]] == [t["words"] for t in rb["takes"]]
        assert ra["captions"]["events"] == rb["captions"]["events"] and ra["captions"]["words"] == rb["captions"]["words"]
    finally:
        runner.shutdown()


def test_job_visual_failure_never_fails_the_video(tmp_path, fake):
    folder = make_folder(tmp_path, "Falha", n=2)
    fake.visual = {"01.mp4": RuntimeError("decoder exploded")}
    runner, _, _ = make_runner(tmp_path)
    try:
        job = run_one(runner, folder)
        assert job.state == "done", job.error
        assert any("análise visual falhou" in w for w in job.warnings)
    finally:
        runner.shutdown()


def test_changing_the_marks_redoes_only_the_cut_of_that_take(tmp_path, fake):
    folder = make_folder(tmp_path, "Cache", n=2)
    runner, _, _ = make_runner(tmp_path)
    try:
        run_one(runner, folder)
        cuts = fake.count("cut")
        job = runner.submit(FolderItem(path=str(folder), preserve=[{"take": "02.mp4", "start": 2.0, "end": 3.0}]),
                            Settings(), force=True)
        assert runner.wait(60) and job.state == "done", job.error
        assert fake.count("cut") == cuts + 1  # only 02.mp4 is cut again
        assert job.stats["cache_hits"]["visual"] == 2 and job.stats["cache_hits"]["clips"] == 1
    finally:
        runner.shutdown()


# ================================================================ API (review screen)


def _ok(res):
    assert isinstance(res, dict) and res.get("ok") is True, res
    return res["data"]


def _err(res):
    assert isinstance(res, dict) and res.get("ok") is False, res
    return res["error"]


def test_api_preserve_option_review_and_frame(tmp_path, media_dir):
    from takecut.api import Api

    folder = tmp_path / "Revisao"
    folder.mkdir()
    shutil.copy2(media_dir / "camera.mp4", folder / "01.mp4")
    shutil.copy2(media_dir / "black_text.mp4", folder / "02.mp4")
    api = Api(mode="browser")
    try:
        _ok(api.add_folders([str(folder)]))
        view = _ok(api.folder_scenes(str(folder)))
        assert [t["name"] for t in view["takes"]] == ["01.mp4", "02.mp4"]
        assert all(t["scenes"] is None for t in view["takes"]) and view["preserve_visual"] is True
        view = _ok(api.folder_scenes(str(folder), True))
        assert view["takes"][0]["scenes"] == [] and view["takes"][1]["scenes"][0]["kind"] == "text"
        # the job reuses the scan made for the review (same take cache)
        info = media.probe(folder / "02.mp4")
        assert pipeline.visual_scan(str(folder), info) is not None

        folders = _ok(api.set_folder_options(str(folder), {"preserve": [
            {"take": "01.mp4", "start": 1, "end": 2.5}, {"take": "02.mp4"}, {"take": "../fora.mp4"}]}))
        assert folders[0]["preserve"] == [{"take": "01.mp4", "start": 1.0, "end": 2.5},
                                          {"take": "02.mp4", "start": None, "end": None}]
        assert _err(api.set_folder_options(str(folder), {"preserve": "x"}))["code"] == "bad_arguments"
        view = _ok(api.folder_scenes(str(folder)))
        assert view["takes"][1]["protected"] == [{"take": "02.mp4", "start": None, "end": None}]

        frame = _ok(api.take_frame(str(folder), "02.mp4", 1.0, 100))
        assert frame["image"].startswith("data:image/png;base64,")
        assert _err(api.take_frame(str(folder), "../02.mp4", 1.0))["code"] == "take_not_found"
        assert _err(api.folder_scenes(str(tmp_path / "nao-listada")))["code"] == "folder_not_listed"
    finally:
        api.shutdown(timeout=5)
    again = Api(mode="browser")  # stored in the session: survives a restart
    try:
        st = _ok(again.get_state())
        assert st["folders"][0]["preserve"][1] == {"take": "02.mp4", "start": None, "end": None}
    finally:
        again.shutdown(timeout=5)


# ================================================================ end to end: real ffmpeg + Whisper


@pytest.mark.slow
def test_e2e_cards_are_in_the_final_video_and_captions_unchanged(tmp_path):
    """Real takes: a talking head, a silent black card with text, an empty black screen and a talking head that ends
    on a white card. The cards are in the final MP4, whole, where expected; the empty screen is cut; the captions
    are the same words with and without the detection."""
    folder = tmp_path / "Real"
    folder.mkdir()
    shutil.copy2(FIXTURES / "Videos" / "01.mp4", folder / "01.mp4")
    still_video(card_png(tmp_path / "c.png", "ESPERA ATÉ O FIM"), folder / "02.mp4", 2.5)
    lavfi_video("color=c=black:s=1080x1920:r=30", folder / "03.mp4", 2.0)
    white = card_png(tmp_path / "w.png", "COMENTA SIM", bg=(255, 255, 255), fg=(0, 0, 0))
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-i", str(FIXTURES / "Videos" / "02.mp4"), "-loop", "1",
                    "-framerate", "30", "-t", "2", "-i", str(white), "-f", "lavfi", "-t", "2", "-i",
                    "anullsrc=r=44100:cl=stereo", "-filter_complex",
                    "[0:v]fps=30,scale=1080:1920,setsar=1,format=yuv420p[v0];[1:v]scale=1080:1920,setsar=1,"
                    "format=yuv420p[v1];[0:a]aresample=44100,aformat=channel_layouts=stereo[a0];"
                    "[v0][a0][v1][2:a]concat=n=2:v=1:a=1[v][a]", "-map", "[v]", "-map", "[a]", "-c:v", "libx264",
                    "-crf", "22", "-c:a", "aac", str(folder / "04.mp4")], check=True, timeout=180)
    cfg = AppConfig.from_dict({"engine": "whisper", "whisper_model": "base", "output_dir": str(tmp_path / "out")})
    runner = JobRunner(EventBus(), lambda: cfg)
    base = {"audio": {"language": "en"}, "captions": {"enabled": True}, "transitions": {"order": ["dissolve"]},
            "cut": {"preset": "medium"}, "export": {"speed": 1.0}}
    try:
        on = runner.submit(FolderItem(str(folder)), Settings().merged(base))
        assert runner.wait(900), "timed out"
        assert on.state == "done", on.error
        r_on = _report(on)  # the folder's report.json is rewritten by the next job
        off = runner.submit(FolderItem(str(folder)), Settings().merged({**base, "cut": {"preset": "medium",
                                                                                         "preserve_visual": False}}))
        assert runner.wait(900), "timed out"
        assert off.state == "done", off.error
        r_off = _report(off)
    finally:
        runner.shutdown()
    t_on = {t["file"]: t for t in r_on["takes"]}
    t_off = {t["file"]: t for t in r_off["takes"]}
    # 1. the silent black card is a whole take of the video (it was dropped without the detection)
    assert t_on["02.mp4"]["skipped"] is False and t_off["02.mp4"]["skipped"] is True
    assert t_on["02.mp4"]["keep"] == [{"start": 0.0, "end": pytest.approx(2.5, abs=0.05)}]
    # 2. the empty black screen is still removed
    assert t_on["03.mp4"]["skipped"] is True and t_on["03.mp4"]["visual_scenes"] == []
    # the white card at the end of 04 stays; its speech part is cut as before
    end_card = [p for p in t_on["04.mp4"]["preserved"] if p["source"] == "auto"]
    assert end_card and end_card[0]["end"] == pytest.approx(t_on["04.mp4"]["duration"], abs=0.05)
    # 4. captions: same words, same times inside each take
    for name in ("01.mp4", "04.mp4"):
        assert t_on[name]["words"] == t_off[name]["words"]
    assert all(not t["words"] for n, t in t_on.items() if n in ("02.mp4", "03.mp4"))
    # 5. in the final MP4 the cards are on screen for their whole length, in folder order
    final = Path(on.output)
    dur = float(ffmpeg_utils.ffprobe_json(final)["format"]["duration"])
    used = [t for t in r_on["takes"] if not t["skipped"]]
    assert dur == pytest.approx(sum(t["clip_duration"] for t in used), abs=0.1)  # all joins are cuts here
    starts = [t_on[n]["timeline_start"] for n in ("01.mp4", "02.mp4", "04.mp4")]
    assert starts == sorted(starts)
    for name in ("02.mp4", "04.mp4"):
        t = t_on[name]
        for a, b in scenes.clip_guards(t["preserved"], [Segment(**k) for k in t["keep"]]):
            # the scene edges are found to within half a sample (0.1 s): look from 0.15 s inside them
            for at in (a + 0.15, (a + b) / 2, b - 0.15):
                at += t["timeline_start"]
                raw = subprocess.run([ffmpeg_bin(), "-v", "error", "-ss", f"{at:.3f}", "-i", str(final), "-frames:v",
                                      "1", "-vf", "scale=270:480:flags=area,format=gray", "-f", "rawvideo", "-"],
                                     capture_output=True, timeout=60).stdout
                f = scenes.frame_features(np.frombuffer(raw, np.uint8).reshape(480, 270))
                assert scenes.is_card(f), (name, at, f)
    assert [j["kind"] for j in r_on["joins"]] == ["cut", "cut"]
