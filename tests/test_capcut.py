"""Optional "Editar no CapCut" integration.

Unit tests: the plan (counts, non-overlapping captions, word style = 1 word per segment, style chunking, canvas) and
the store port (clone / registry backups / mirrored copies / rollback) on a SANDBOX copy of a real blank draft.
Slow tests: the REAL capcut-mcp.exe with CAPCUT_MCP_DRAFT_ROOT pointing to the sandbox, driven by the real Api on a
real finished job (tests/fixtures/sync); failure isolation; duplicate requests. The user's real CapCut store is never
written: conftest disables the integration and these tests only re-enable it with a sandbox root."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from takecut import capcut, capcut_store as store
from takecut.models import Settings, Word

ROOT = Path(__file__).resolve().parent.parent
SYNC = ROOT / "tests" / "fixtures" / "sync"
REAL_ROOT = Path(os.environ.get("LOCALAPPDATA", "")) / "CapCut" / "User Data" / "Projects" / store.DRAFT_DIR_NAME
TEMPLATE = "1016"
MCP = Path(capcut.DEFAULT_MCP_PATH)

needs_template = pytest.mark.skipif(not (REAL_ROOT / TEMPLATE / store.CONTENT).is_file(),
                                    reason="rascunho em branco 1016 do CapCut ausente")
needs_mcp = pytest.mark.skipif(not MCP.is_file(), reason="capcut-mcp.exe ausente")


# ------------------------------------------------------------------ helpers

def make_sandbox(dst: Path) -> Path:
    """A store CapCut never opened: a COPY of the real blank draft "1016" + a minimal root_meta_info.json."""
    root = dst / store.DRAFT_DIR_NAME
    root.mkdir(parents=True)
    shutil.copytree(store._lp(REAL_ROOT / TEMPLATE), store._lp(root / TEMPLATE),
                    ignore=shutil.ignore_patterns(store.BACKUP_DIR))
    real = json.loads((REAL_ROOT / store.META_FILE).read_text(encoding="utf-8"))
    entry = dict(next(e for e in real["all_draft_store"] if e.get("draft_name") == TEMPLATE))
    folder = store.posix(root / TEMPLATE)
    entry.update(draft_fold_path=folder, draft_root_path=str(root), draft_cover=folder + "\\draft_cover.jpg",
                 draft_json_file=folder + "\\" + store.CONTENT)
    meta = root / TEMPLATE / "draft_meta_info.json"
    m = store.read_json(meta)
    m.update(draft_fold_path=folder, draft_root_path=str(root))
    store.write_json(meta, m)
    (root / store.META_FILE).write_text(json.dumps({"all_draft_store": [entry], "draft_ids": 1,
                                                    "root_path": store.posix(root)}), encoding="utf-8")
    return root


def real_store_snapshot() -> dict:
    if not (REAL_ROOT / store.META_FILE).is_file():
        return {}
    return {"meta": hashlib.sha256((REAL_ROOT / store.META_FILE).read_bytes()).hexdigest(),
            "dirs": sorted(p.name for p in REAL_ROOT.iterdir())}


def W(text, s, e):
    return {"text": text, "start": s, "end": e, "prob": 1.0}


def fake_report(style="tiktok", orientation="vertical", **extra) -> dict:
    s = Settings().merged({"captions": {"style": style}, "format": {"orientation": orientation},
                           "headline": {"enabled": True, "text": "Meu título", "duration_mode": "first",
                                        "first_seconds": 2.0},
                           "arrow": {"enabled": True, "mode": "custom", "custom_ranges": [[0.5, 1.5], [3, 4]]},
                           **extra})
    words1 = [W("Hello", 0.2, 0.5), W("there", 0.55, 0.9), W("my", 0.95, 1.1), W("friend.", 1.15, 1.6),
              W("This", 2.0, 2.2), W("is", 2.25, 2.4), W("a", 2.45, 2.5), W("very", 2.55, 2.8), W("long", 2.85, 3.1),
              W("sentence,", 3.15, 3.6), W("right?", 3.7, 4.1)]
    words2 = [W("Second", 0.1, 0.5), W("take", 0.55, 0.9), W("here", 0.95, 1.4), W("now", 1.42, 1.43)]
    return {
        "job": {"id": "abc123def456", "headline_text": None},
        "settings": s.to_dict(),
        "takes": [
            {"file": "a.mp4", "path": str(SYNC / "01.mp4"), "width": 1080, "height": 1920, "rotation": 0,
             "keep": [{"start": 0.1, "end": 1.7}, {"start": 1.9, "end": 4.3}], "words": words1, "skipped": False},
            {"file": "b.mp4", "path": str(SYNC / "02.mp4"), "width": 1920, "height": 1080, "rotation": 0,
             "keep": [{"start": 0.0, "end": 1.6}], "words": words2, "skipped": False},
            {"file": "c.mp4", "path": "x", "keep": [], "words": [], "skipped": True},
        ],
        "joins": [{"kind": "dissolve"}],
        "timeline": {"final_duration": 5.3},
    }


def assert_no_overlap(texts):
    for a, b in zip(texts, texts[1:]):
        assert a["end_us"] <= b["start_us"], (a, b)
    for t in texts:
        assert t["end_us"] > t["start_us"]


# ------------------------------------------------------------------ plan

def test_plan_counts_clips_and_canvas(tmp_path):
    p = capcut.build_plan(fake_report(), tmp_path)
    assert p["canvas"] == {"width": 1080, "height": 1920, "ratio": "original"}
    assert p["counts"]["clips"] == 3  # 2 + 1 kept segments, skipped take ignored
    starts = [c["start_us"] for c in p["clips"]]
    ends = [c["start_us"] + c["duration_us"] for c in p["clips"]]
    assert starts[0] == 0 and starts[1:] == ends[:-1]  # cut joins, no gap, no overlap
    assert p["total_us"] == ends[-1] == 5_600_000
    assert p["clips"][2]["fit"] == {"mode": "blur"}  # horizontal take in a vertical canvas
    assert p["clips"][0]["fit"] is None
    assert [t["role"] for t in p["tracks"]] == ["main", "arrow", "captions", "headline"]
    assert p["counts"]["arrows"] == 2 and (tmp_path / "arrow.png").is_file()
    assert p["headline"]["start_us"] == 0 and p["headline"]["end_us"] == 2_000_000
    assert any("transição" in d for d in p["differences"])
    assert_no_overlap(p["texts"])
    h = capcut.build_plan(fake_report(orientation="horizontal"), tmp_path / "h")
    assert h["canvas"] == {"width": 1920, "height": 1080, "ratio": "original"}
    assert h["clips"][0]["fit"] == {"mode": "blur"} and h["clips"][2]["fit"] is None


def test_word_style_is_one_word_per_segment():
    p = capcut.build_plan(fake_report(style="word"))
    words = sum(len(t["words"]) for t in fake_report()["takes"])
    assert p["counts"]["captions"] == len(p["texts"]) >= words - 1  # (a word squeezed at a join may be merged)
    assert all(len(t["text"].split()) == 1 for t in p["texts"][:-1])
    assert_no_overlap(p["texts"])


@pytest.mark.parametrize("style", ["tiktok", "karaoke", "classic", "bold_reveal", "editorial", "serif_clean"])
def test_style_chunking_and_no_overlap(style):
    from takecut import captions

    p = capcut.build_plan(fake_report(style=style))
    preset = captions.get_style(style)
    assert p["texts"]
    assert all(len(t["text"].split()) <= preset.max_words for t in p["texts"])
    assert_no_overlap(p["texts"])
    joined = " ".join(t["text"] for t in p["texts"]).lower()
    assert "hello" in joined and "second" in joined
    if style == "tiktok":  # uppercase, punctuation stripped, sentence end starts a new chunk
        assert p["texts"][0]["text"] == "HELLO THERE MY"
        assert p["texts"][1]["text"] == "FRIEND"


def test_caption_segments_never_overlap_on_bad_timing():
    ws = [Word("a", 1.0, 1.0), Word("b", 1.0, 1.01), Word("c", 1.005, 1.2), Word("d", 5.0, 9.0)]
    chunks = [[("A", ws[0])], [("B", ws[1])], [("C", ws[2])], [("D", ws[3])]]
    segs = capcut.caption_segments(chunks, total_us=6_000_000)
    assert_no_overlap(segs)
    assert segs[-1]["end_us"] == 6_000_000
    assert "A" in segs[0]["text"] and "C" in " ".join(s["text"] for s in segs)


def test_plan_words_match_the_jobs_final_words_with_cut_joins():
    from takecut import timeline
    from takecut.models import Segment, TransitionSettings

    rep = fake_report(transitions={"order": ["cut"]})
    p = capcut.build_plan(rep)
    takes = [t for t in rep["takes"] if not t["skipped"]]
    keeps = [[Segment(k["start"], k["end"]) for k in t["keep"]] for t in takes]
    tl = timeline.build_timeline([sum(s.duration for s in k) for k in keeps], TransitionSettings(order=["cut"]), 1.0)
    final = timeline.map_words([[Word.from_dict(w) for w in t["words"]] for t in takes], keeps, tl)
    assert p["texts"][0]["start_us"] == int(round(final[0].start * 1e6))


def test_project_name_is_safe_and_short():
    assert capcut.project_name('Vídeo: "um"/dois?', "0123456789ab") == "AutoClip - Vídeo um dois - 012345"


# ------------------------------------------------------------------ store port (sandbox)

def test_candidate_roots_never_fall_back_from_an_explicit_root(tmp_path, monkeypatch):
    monkeypatch.setenv(store.ENV_ROOT, str(tmp_path / "nope"))
    assert store.candidate_roots() == [tmp_path / "nope"]
    with pytest.raises(store.StoreError):
        store.draft_root()


@needs_template
def test_store_clone_registry_mirror_backups_in_sandbox(tmp_path):
    before = real_store_snapshot()
    root = make_sandbox(tmp_path)
    assert store.blank_templates(root)[0]["name"] == TEMPLATE
    plan = capcut.build_plan(fake_report())
    res = store.clone_template(root, TEMPLATE, "AutoClip - T - 1", sandbox=True,
                               customize=capcut.customize_content(plan))
    folder = Path(res["folder"])
    content = store.load_content(folder)
    assert content["canvas_config"]["width"] == 1080 and content["canvas_config"]["height"] == 1920
    assert [t["type"] for t in content["tracks"]] == ["video", "video", "text", "text"]
    assert content["id"] == res["main_timeline_id"] != store.main_timeline_id(root / TEMPLATE)
    assert len(store.content_copies(folder)) == 4 and store.copies_identical(folder)["identical"]
    reg = store.read_registry(root)
    assert [e["draft_name"] for e in reg["all_draft_store"]] == [TEMPLATE, "AutoClip - T - 1"]
    assert list(root.glob(store.META_FILE + ".falcs-bak-*")), "registry backup missing"
    # the template itself is untouched
    assert json.loads((root / TEMPLATE / store.CONTENT).read_text(encoding="utf-8"))["id"] == store.main_timeline_id(root / TEMPLATE)
    with pytest.raises(store.StoreError):
        store.clone_template(root, TEMPLATE, "AutoClip - T - 1", sandbox=True)
    # a save written to draft_content.json only (what the MCP does) is mirrored to the 3 other copies
    content["duration"] = 123
    (folder / store.CONTENT).write_text(json.dumps(content), encoding="utf-8")
    assert not store.copies_identical(folder)["identical"]
    store.mirror_copies(folder, sandbox=True)
    assert store.copies_identical(folder)["identical"]
    store.write_content(folder, content, sandbox=True)
    assert store.backups(folder)
    store.touch_meta(root, folder, 5_000_000, sandbox=True)
    assert store.registry_entry(root, "AutoClip - T - 1")["tm_duration"] == 5_000_000
    # rollback only removes OUR project (matching draft id)
    with pytest.raises(store.StoreError):
        store.remove_project(root, "AutoClip - T - 1", draft_id="not-mine", sandbox=True)
    store.remove_project(root, "AutoClip - T - 1", draft_id=res["draft_id"], sandbox=True)
    assert not folder.exists() and store.registry_entry(root, "AutoClip - T - 1") is None
    assert real_store_snapshot() == before


@needs_template
def test_clone_and_mirror_past_max_path(tmp_path):
    """Drafts nest deep (Timelines/<guid>/common_attachment/...): a long store path + project name passes 260 chars."""
    root = make_sandbox(tmp_path / ("d" * 60))
    name = capcut.project_name("f" * 80, "0123456789ab")
    plan = capcut.build_plan(fake_report())
    res = store.clone_template(root, TEMPLATE, name, sandbox=True, customize=capcut.customize_content(plan))
    folder = Path(res["folder"])
    assert max(len(str(p)) for p in store.content_copies(folder)) > 200
    store.mirror_copies(folder, sandbox=True)
    assert store.copies_identical(folder)["identical"]
    store.remove_project(root, name, draft_id=res["draft_id"], sandbox=True)
    assert not os.path.exists(store._lp(folder))


def test_long_path_prefix():
    assert store._lp("C:/a/b") == "\\\\?\\C:\\a\\b"
    assert store._lp("\\\\srv\\share\\x") == "\\\\?\\UNC\\srv\\share\\x"
    assert store._lp("\\\\?\\C:\\x") == "\\\\?\\C:\\x"


def test_writes_refused_while_capcut_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "capcut_pids", lambda: [4242])
    with pytest.raises(store.CapCutRunning):
        store.write_content(tmp_path, {}, sandbox=False)
    with pytest.raises(store.CapCutRunning):
        store.clone_template(tmp_path, "x", "y")


# ------------------------------------------------------------------ real MCP + real Api (slow)

def _wait(fn, timeout=600.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.5)
    raise AssertionError("timeout")


@pytest.fixture
def capcut_env(tmp_path, monkeypatch):
    before = real_store_snapshot()
    root = make_sandbox(tmp_path / "store")
    monkeypatch.delenv("AUTOCLIP_CAPCUT_DISABLE", raising=False)
    monkeypatch.setenv(store.ENV_ROOT, str(root))
    monkeypatch.setenv("AUTOCLIP_NO_SHELL_OPEN", "1")
    monkeypatch.setattr(store, "capcut_pids", lambda: [])  # the sandbox is never open in CapCut
    # the MCP caches its effect catalog in %TEMP%: a sandbox build refreshes it, so it must not touch the user's cache
    mcp_tmp = tmp_path / "mcp_tmp"
    mcp_tmp.mkdir()
    monkeypatch.setenv("TMP", str(mcp_tmp))
    monkeypatch.setenv("TEMP", str(mcp_tmp))
    yield root
    assert real_store_snapshot() == before, "o store real do CapCut foi alterado!"


def _api(tmp_path, **cfg):
    from takecut.api import Api

    api = Api(mode="headless")
    assert api.update_app_config({"output_dir": str(tmp_path / "out"), "whisper_model": "base", **cfg})["ok"]
    assert api.update_settings({"audio": {"language": "en"}, "headline": {"enabled": True, "text": "Título teste"},
                                "arrow": {"enabled": True, "mode": "last", "last_seconds": 4}})["ok"]
    return api


def _process(api) -> dict:
    jobs = api.start_processing([str(SYNC)])
    assert jobs["ok"], jobs
    assert api._runner.wait(900)
    job = api.get_job(jobs["data"][0]["id"])["data"]
    assert job["state"] == "done", job.get("error")
    return job


def _autoclip_projects(root: Path) -> list[str]:
    return [e["draft_name"] for e in store.read_registry(root)["all_draft_store"]
            if e["draft_name"].startswith("AutoClip - ")]




@pytest.mark.slow
@needs_template
@needs_mcp
def test_real_mcp_builds_project_from_real_job_and_repeat_is_idempotent(tmp_path, capcut_env):
    root = capcut_env
    api = _api(tmp_path)
    try:
        job = _process(api)
        out_hash = hashlib.sha256(Path(job["output"]).read_bytes()).hexdigest()
        cc = _wait(lambda: (api.get_job(job["id"])["data"].get("capcut") or {}).get("state") in ("ready", "failed")
                   and api.get_job(job["id"])["data"]["capcut"])
        assert cc["state"] == "ready", cc
        assert cc["project"] == capcut.project_name("sync", job["id"])
        folder = Path(cc["folder"])
        assert folder.parent == root and store.copies_identical(folder)["identical"]
        assert len(store.content_copies(folder)) == 4
        plan = json.loads((Path(os.environ["AUTOCLIP_HOME"]) / "capcut" / job["id"] / "plan.json").read_text("utf-8"))
        assert {k: cc["counts"][k] for k in ("clips", "captions", "headline", "arrows")} == \
            {k: plan["counts"][k] for k in ("clips", "captions", "headline", "arrows")}
        assert cc["counts"]["clips"] >= 4 and cc["counts"]["captions"] >= 10 and cc["counts"]["arrows"] == 1
        # independent re-read of the saved file through a fresh MCP process
        with capcut.McpClient(str(MCP), env={store.ENV_ROOT: str(root)}) as m:
            m.initialize()
            doc = m.call("capcut_timeline", {"project": str(folder)})
        counts = capcut._count_tracks(doc, plan)
        assert counts["clips"] == plan["counts"]["clips"] and counts["captions"] == plan["counts"]["captions"]
        assert counts["caption_overlaps"] == 0 and (doc["width"], doc["height"]) == (1080, 1920)
        rep = json.loads(Path(job["report"]).read_text(encoding="utf-8"))
        assert rep["capcut"]["state"] == "ready"
        # repeated clicks: same project, nothing rebuilt
        fp = store.fingerprint(folder)
        for _ in range(3):
            again = api.prepare_capcut(job["id"])["data"]
            assert again["state"] == "ready" and again["project"] == cc["project"]
        assert store.fingerprint(folder) == fp and _autoclip_projects(root) == [cc["project"]]
        opened = api.open_in_capcut(job["id"])["data"]
        assert opened["message"] == f"Abra o projeto {cc['project']} na lista de projetos do CapCut"
        assert opened["opened"] is False  # no desktop session in tests: CapCut is never launched
        assert hashlib.sha256(Path(job["output"]).read_bytes()).hexdigest() == out_hash
        # survives a restart (job history)
        api.shutdown(timeout=10)
        from takecut.api import Api

        api = Api(mode="headless")
        assert api.get_job(job["id"])["data"]["capcut"]["state"] == "ready"
        assert api.prepare_capcut(job["id"])["data"]["project"] == cc["project"]
        assert _autoclip_projects(root) == [cc["project"]]
    finally:
        api.shutdown(timeout=10)


@pytest.mark.slow
@needs_template
def test_broken_mcp_never_affects_the_job(tmp_path, capcut_env):
    root = capcut_env
    broken = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "where.exe"  # exits at once: not an MCP
    api = _api(tmp_path, capcut_mcp_path=str(broken))
    try:
        job = _process(api)
        out = Path(job["output"])
        size = out.stat().st_size
        cc = _wait(lambda: (api.get_job(job["id"])["data"].get("capcut") or {}).get("state") in ("ready", "failed")
                   and api.get_job(job["id"])["data"]["capcut"])
        assert cc["state"] == "failed" and cc.get("error")
        j = api.get_job(job["id"])["data"]
        assert j["state"] == "done" and j["error"] is None and out.is_file() and out.stat().st_size == size
        assert _autoclip_projects(root) == [] and sorted(p.name for p in root.iterdir() if p.is_dir()) == [TEMPLATE]
        # retry with the same broken path: still failed, still one job, still no project
        assert api.prepare_capcut(job["id"])["data"]["state"] == "preparing"
        _wait(lambda: api.get_job(job["id"])["data"]["capcut"]["state"] == "failed")
        assert _autoclip_projects(root) == []
    finally:
        api.shutdown(timeout=10)


@pytest.mark.slow
@needs_template
@needs_mcp
def test_capcut_open_waits_and_retries(tmp_path, capcut_env, monkeypatch):
    root = capcut_env
    running = {"v": True}
    monkeypatch.setattr(store, "capcut_pids", lambda: [999] if running["v"] else [])
    monkeypatch.setattr(capcut.CapCutManager, "RETRY_INTERVAL_S", 1.0)
    api = _api(tmp_path)
    try:
        job = _process(api)
        cc = _wait(lambda: (api.get_job(job["id"])["data"].get("capcut") or {}).get("state") == "waiting_capcut_closed"
                   and api.get_job(job["id"])["data"]["capcut"])
        assert "Feche o CapCut" in cc["reason"] and _autoclip_projects(root) == []
        running["v"] = False  # "the user closes CapCut": the automatic retry builds it
        cc = _wait(lambda: (api.get_job(job["id"])["data"].get("capcut") or {}).get("state") == "ready"
                   and api.get_job(job["id"])["data"]["capcut"], timeout=300)
        assert _autoclip_projects(root) == [cc["project"]]
    finally:
        api.shutdown(timeout=10)


def test_unavailable_when_disabled(tmp_path):
    from takecut.api import Api

    api = Api(mode="headless")
    try:
        st = api.get_state()["data"]
        assert st["capcut"]["available"] is False
        assert api.prepare_capcut("nope")["error"]["code"] == "job_not_found"
    finally:
        api.shutdown(timeout=5)


def test_mcp_job_view_exposes_capcut_state():
    from takecut.mcp_server import job_view

    cc = {"state": "ready", "project": "AutoClip - x - 123456", "differences": ["a"], "counts": {"clips": 2},
          "folder": "C:/p", "updated": 1.0}
    j = {"id": "1", "state": "done", "capcut": cc}
    assert job_view(j)["capcut"] == {"state": "ready", "project": "AutoClip - x - 123456"}
    d = job_view(j, detail=True)["capcut"]
    assert d["differences"] == ["a"] and d["counts"] == {"clips": 2}
    assert job_view({"id": "2", "state": "done"})["capcut"] is None


@needs_template
def test_autoclip_projects_are_never_used_as_templates(tmp_path):
    root = make_sandbox(tmp_path)
    store.clone_template(root, TEMPLATE, "AutoClip - building - 1", sandbox=True)  # empty, like one mid-build
    store.clone_template(root, TEMPLATE, "Outro vazio", sandbox=True)
    names = [p["name"] for p in store.blank_templates(root)]
    assert "AutoClip - building - 1" not in names and set(names) == {TEMPLATE, "Outro vazio"}
    assert capcut.pick_template(root) in (TEMPLATE, "Outro vazio")


# ------------------------------------------------------------------ transitions mapped to the CapCut catalog

USER_CATALOG = [  # the user's real catalog (capcut_catalog_search kind=transition) at the time of writing
    {"resource_id": "7460753045761036801", "name": "Film Blur", "seen_in": ["a", "b", "c"]},
    {"resource_id": "7621441171591613716", "name": "Hot Flash", "seen_in": ["a", "b"]},
    {"resource_id": "7290397683808735746", "name": "Zoom Shake", "seen_in": ["a"]},
    {"resource_id": "7661956939139665173", "name": "Fire Impact", "seen_in": ["a"]},
    {"resource_id": "7303835940022129153", "name": "Film Erase", "seen_in": ["a"]},
    {"resource_id": "7561791783043222837", "name": "Gasoline Fire", "seen_in": ["a"]},
]


def test_transition_mapping_from_the_real_catalog_names():
    kinds = ["dissolve", "flash", "slideleft", "slideright", "slideup", "zoomin", "zoomout", "hblur"]
    mapping, notes = capcut.map_transitions(kinds, USER_CATALOG)
    got = {k: (v or {}).get("name") for k, v in mapping.items()}
    assert got == {"dissolve": None, "flash": "Hot Flash", "slideleft": None, "slideright": None, "slideup": None,
                   "zoomin": "Zoom Shake", "zoomout": None, "hblur": "Film Blur"}
    hint = [n for n in notes if "(dissolve)" in n][0]
    assert "virou corte seco" in hint and ("Aplique a transição Mix uma vez à mão em qualquer projeto do CapCut e ela "
                                           "passará a ser usada") in hint
    assert any("Hot Flash" in n and "(flash)" in n for n in notes)  # a look-alike is reported too


def test_transition_mapping_exact_before_partial_case_insensitive_and_override():
    cat = USER_CATALOG + [{"resource_id": "1", "name": "flash", "seen_in": []},
                          {"resource_id": "2", "name": "Mix", "seen_in": []},
                          {"resource_id": "3", "name": "Pull In", "seen_in": []}]
    assert capcut.choose_transition("flash", cat) == (cat[-3], "exact")  # "flash" beats the more used "Hot Flash"
    assert capcut.choose_transition("dissolve", cat)[0]["name"] == "Mix"
    assert capcut.choose_transition("zoomin", cat)[0]["name"] == "Pull In"  # exact candidate before "Zoom" partial
    assert capcut.choose_transition("slideup", [{"resource_id": "9", "name": "Cup Spin", "seen_in": []}]) == (None, "")
    # user map: exact name or resource id; an unknown name falls back to the candidates and is reported
    mapping, notes = capcut.map_transitions(["dissolve", "flash"], cat, {"dissolve": "film erase",
                                                                          "flash": "Não Existe"})
    assert mapping["dissolve"]["name"] == "Film Erase" and mapping["flash"]["name"] == "flash"
    assert any("Não Existe" in n for n in notes)
    assert capcut.choose_transition("hblur", cat, "7661956939139665173")[0]["name"] == "Fire Impact"


def test_capcut_transition_map_config_is_validated():
    from takecut.models import AppConfig

    c = AppConfig.from_dict({"capcut_transition_map": {"dissolve": "  Film   Erase ", "cut": "x", "nope": "y",
                                                       "flash": "", "zoomin": 3}})
    assert c.capcut_transition_map == {"dissolve": "Film Erase"}
    assert AppConfig().capcut_transition_map == {} and "capcut_transition_map" in AppConfig().to_dict()


def test_plan_transitions_follow_the_jobs_joins_on_the_take_boundaries():
    rep = fake_report()
    rep["joins"] = [{"index": 0, "kind": "flash", "duration": 0.35, "offset": 0.0}]
    p = capcut.build_plan(rep)
    assert p["transitions"] == [{"join": 0, "kind": "flash", "clip_index": 1, "duration_us": 350_000,
                                 "too_short": False}]  # last clip of take a -> first clip of take b
    assert p["counts"]["transitions_requested"] == 1
    # clip times never move (CapCut plays the transition over the cut): captions stay on the clips
    ends = [c["start_us"] + c["duration_us"] for c in p["clips"]]
    assert [c["start_us"] for c in p["clips"]][1:] == ends[:-1] and p["total_us"] == 5_600_000
    # limited to 40 % of the shorter adjacent clip; a cut join or a zero duration (speech-fitted) stays a cut
    rep["joins"] = [{"index": 0, "kind": "zoomin", "duration": 1.5}]
    assert capcut.build_plan(rep)["transitions"][0]["duration_us"] == int(0.4 * 1_600_000)
    rep["joins"] = [{"index": 0, "kind": "dissolve", "duration": 0.0}]
    assert capcut.build_plan(rep)["transitions"] == []
    # older reports without joins: the configured rotation and duration
    rep = fake_report(transitions={"order": ["hblur"], "duration": 0.3})
    rep.pop("joins")
    assert [(t["kind"], t["duration_us"]) for t in capcut.build_plan(rep)["transitions"]] == [("hblur", 300_000)]


# ------------------------------------------------------------------ caption styling (fonts, per-word ranges)

def test_tiktok_highlights_every_third_word_and_uses_the_style_font(tmp_path):
    p = capcut.build_plan(fake_report(style="tiktok"), fonts_dir=tmp_path / "fonts")
    ts = p["text_style"]
    assert ts["highlight"] == "every3" and ts["highlight_color"] == [1.0, 0.898, 0.0]
    assert ts["font_path"] and Path(ts["font_path"]).is_file() and Path(ts["font_path"]).suffix.lower() == ".ttf"
    first = p["texts"][0]
    assert first["text"] == "HELLO THERE MY" and first["runs"] == [{"start": 0, "end": 5, "highlight": True,
                                                                    "emphasis": False}]
    idx = [w["idx"] for t in p["texts"] for w in t["words"]]
    assert idx == sorted(idx) and len(set(idx)) == len(idx)
    for t in p["texts"]:
        for r in t["runs"]:
            w = t["text"][r["start"]:r["end"]]
            assert w and " " not in w and any(x["text"] == w and x["idx"] % 3 == 0 for x in t["words"])
    assert not any("fonte" in d.lower() for d in p["differences"])


def test_karaoke_active_word_splits_the_caption_without_overlap():
    p = capcut.build_plan(fake_report(style="karaoke"))
    assert p["text_style"]["highlight"] == "active"
    assert_no_overlap(p["texts"])
    by_text: dict = {}
    for t in p["texts"]:
        by_text.setdefault(t["text"], []).append(t)
        assert len(t["runs"]) == 1 and t["runs"][0]["highlight"]
    first = by_text["HELLO THERE MY FRIEND"]
    assert [t["text"][t["runs"][0]["start"]:t["runs"][0]["end"]] for t in first] == ["HELLO", "THERE", "MY", "FRIEND"]
    assert first[0]["end_us"] == first[1]["start_us"] and all(t["end_us"] - t["start_us"] >= capcut.FRAME_US
                                                              for t in p["texts"])


def test_editorial_emphasis_uses_the_italic_serif(tmp_path):
    p = capcut.build_plan(fake_report(style="editorial"), fonts_dir=tmp_path / "fonts")
    ts = p["text_style"]
    assert Path(ts["font_path"]).name == "PlusJakartaSans-SemiBold.ttf"
    assert Path(ts["emphasis_font_path"]).name == "InstrumentSerif-Italic.ttf"
    # bundled fonts are copied to the stable fonts dir (never referenced from a temp/job folder)
    assert Path(ts["font_path"]).parent == tmp_path / "fonts" and Path(ts["emphasis_font_path"]).is_file()
    assert ts["emphasis_size"] > ts["font_size"]
    runs = [r for t in p["texts"] for r in t["runs"]]
    assert runs and all(r["emphasis"] and not r["highlight"] for r in runs)
    for t in p["texts"]:  # at most one automatic emphasis per (estimated) 3-word line
        assert len(t["runs"]) <= max(1, -(-len(t["words"]) // 3))


def _mcp_like_content(plan: dict) -> dict:
    """What capcut_add_text saves (edits.add_text): one style over the whole text."""
    texts, segs = [], []
    for k, t in enumerate(plan["texts"]):
        style = {"fill": {"content": {"render_type": "solid", "solid": {"color": [1.0, 1.0, 1.0]}}},
                 "size": plan["text_style"]["font_size"], "range": [0, len(t["text"])], "useLetterColor": True,
                 "strokes": [{"content": {"render_type": "solid", "solid": {"color": [0.0, 0.0, 0.0]}},
                              "width": 0.08, "mode": 0}]}
        texts.append({"id": f"m{k}", "type": "text", "font_path": "",
                      "content": json.dumps({"text": t["text"], "styles": [style]})})
        segs.append({"id": f"s{k}", "material_id": f"m{k}", "target_timerange": {"start": t["start_us"],
                                                                                  "duration": 1}})
    tracks = [{"type": tr["type"], "segments": []} for tr in plan["tracks"]]
    roles = [tr["role"] for tr in plan["tracks"]]
    tracks[roles.index("captions")]["segments"] = list(reversed(segs))  # matched by time, not by list order
    hl = plan["headline"]
    texts.append({"id": "mh", "type": "text", "font_path": "", "content": json.dumps(
        {"text": hl["text"], "styles": [{"fill": {}, "size": 10.0, "range": [0, len(hl["text"])]}]})})
    tracks[roles.index("headline")]["segments"] = [{"id": "sh", "material_id": "mh",
                                                    "target_timerange": {"start": 0, "duration": 1}}]
    return {"materials": {"texts": texts}, "tracks": tracks}


def test_text_material_post_process_writes_the_schema_seen_in_real_drafts(tmp_path):
    """Schema of FALCS_CAPCUT_TEST_001 after CapCut 9.5 saved it: material font_path + font_name; content styles,
    one per range, each with fill / font {path, id: ""} / size / strokes / range, contiguous over the text."""
    p = capcut.build_plan(fake_report(style="tiktok", captions={"style": "tiktok", "stroke_color": "#112233"}),
                          fonts_dir=tmp_path / "f")
    content = _mcp_like_content(p)
    rep = capcut.style_text_materials(content, p)
    assert rep["styled"] == len(p["texts"]) and rep["mismatch"] == 0 and rep["headline_font"] is True
    font = p["text_style"]["font_path"]
    mats = {m["id"]: m for m in content["materials"]["texts"]}
    for k, t in enumerate(p["texts"]):
        m = mats[f"m{k}"]
        assert m["font_path"] == font and m["font_name"] == Path(font).stem
        c = json.loads(m["content"])
        assert c["text"] == t["text"]
        ranges = [s["range"] for s in c["styles"]]
        assert ranges[0][0] == 0 and ranges[-1][1] == len(t["text"])
        assert all(a[1] == b[0] for a, b in zip(ranges, ranges[1:]))
        for s in c["styles"]:
            assert set(s) <= {"fill", "font", "size", "strokes", "range", "useLetterColor"}
            assert s["font"] == {"path": font, "id": ""}
            assert s["strokes"][0]["content"]["solid"]["color"] == [round(0x11 / 255, 4), round(0x22 / 255, 4), 0.2]
        hl = {tuple(s["range"]) for s in c["styles"] if s["fill"]["content"]["solid"]["color"] == [1.0, 0.898, 0.0]}
        assert hl == {(r["start"], r["end"]) for r in t["runs"]}
    assert mats["mh"]["font_path"] == p["headline"]["font_path"]
    assert capcut.check_text_styling(content, p) == {"fonts": len(p["texts"]), "multi_range": _multi(p)}


def _multi(plan: dict) -> int:
    """Captions whose styling needs more than one range (a run over the whole text is a single style)."""
    return sum(1 for t in plan["texts"] if t["text"].isascii()
               and len(capcut.styled_text_content(t["text"], {}, t["runs"], plan["text_style"])) > 1)


def test_per_word_ranges_skip_accented_captions():
    p = capcut.build_plan(fake_report(style="tiktok"))
    p["texts"] = [dict(p["texts"][0], text="AÇÃO É BOA", runs=[{"start": 0, "end": 4, "highlight": True,
                                                                  "emphasis": False}])]
    p["headline"] = dict(p["headline"], font_path=None)
    content = _mcp_like_content(p)
    rep = capcut.style_text_materials(content, p)
    assert rep["skipped_non_ascii"] == 1 and rep["styled"] == 1
    styles = json.loads(content["materials"]["texts"][0]["content"])["styles"]
    assert len(styles) == 1 and styles[0]["range"] == [0, len("AÇÃO É BOA")]


def test_stable_font_copies_only_non_system_fonts(tmp_path):
    bundled = ROOT / "fonts" / "Montserrat-ExtraBold.ttf"
    got = capcut.stable_font(str(bundled), tmp_path / "fonts")
    assert got == (tmp_path / "fonts" / "Montserrat-ExtraBold.ttf").as_posix()
    assert capcut.stable_font(str(bundled), tmp_path / "fonts") == got  # idempotent
    win = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if win.is_file():
        assert capcut.stable_font(str(win), tmp_path / "fonts") == win.as_posix()
    assert capcut.stable_font(str(tmp_path / "missing.ttf"), tmp_path) is None
    assert capcut.stable_font(None, tmp_path) is None


# ------------------------------------------------------------------ real MCP: transitions + styling (sandbox)

def seed_transitions(root: Path, names=("Hot Flash", "Film Blur")) -> list[str]:
    """A sandbox project holding transition materials copied (read-only) from the user's real drafts, so the MCP's
    catalog -- built from the drafts of ITS store -- has them. Registered with a duration: never a template."""
    found: dict = {}
    for d in sorted(REAL_ROOT.iterdir()) if REAL_ROOT.is_dir() else []:
        f = d / store.CONTENT
        if not f.is_file():
            continue
        try:
            mats = json.loads(f.read_text(encoding="utf-8")).get("materials") or {}
        except (OSError, ValueError):
            continue
        for m in mats.get("transitions") or []:
            if m.get("name") in names and m["name"] not in found:
                found[m["name"]] = m
    folder = root / "Seed transitions"
    folder.mkdir()
    (folder / store.CONTENT).write_text(json.dumps({"materials": {"transitions": list(found.values())},
                                                     "tracks": [], "duration": 1_000_000}), encoding="utf-8")
    reg = store.read_registry(root)
    reg["all_draft_store"].append({"draft_name": "Seed transitions", "draft_fold_path": store.posix(folder),
                                   "draft_id": "SEED", "tm_duration": 1_000_000, "tm_draft_modified": 1})
    (root / store.META_FILE).write_text(json.dumps(reg), encoding="utf-8")
    return sorted(found)


@pytest.mark.slow
@needs_template
@needs_mcp
def test_real_mcp_applies_mapped_transitions_and_caption_styling(tmp_path, capcut_env):
    root = capcut_env
    seeded = seed_transitions(root)
    if "Hot Flash" not in seeded:
        pytest.skip("transição Hot Flash ausente dos rascunhos reais")
    api = _api(tmp_path)
    assert api.update_settings({"transitions": {"order": ["flash", "dissolve"], "duration": 0.35},
                                "captions": {"style": "tiktok"}})["ok"]
    try:
        job = _process(api)
        cc = _wait(lambda: (api.get_job(job["id"])["data"].get("capcut") or {}).get("state") in ("ready", "failed")
                   and api.get_job(job["id"])["data"]["capcut"])
        assert cc["state"] == "ready", cc
        home = Path(os.environ["AUTOCLIP_HOME"])
        plan = json.loads((home / "capcut" / job["id"] / "plan.json").read_text("utf-8"))
        flashes = [t for t in plan["transitions"] if t["kind"] == "flash" and not t["too_short"]]
        dissolves = [t for t in plan["transitions"] if t["kind"] == "dissolve" and not t["too_short"]]
        assert flashes, plan["transitions"]
        assert cc["counts"]["transitions"] == len(flashes)
        if dissolves:
            assert any("(dissolve)" in d and "Aplique a transição Mix uma vez à mão" in d for d in cc["differences"])
        # independent re-read through a fresh MCP process: transitions on the right clips, clips/captions unchanged
        folder = Path(cc["folder"])
        with capcut.McpClient(str(MCP), env={store.ENV_ROOT: str(root)}) as m:
            m.initialize()
            doc = m.call("capcut_timeline", {"project": str(folder)})
        counts = capcut._count_tracks(doc, plan)
        assert counts["transitions"] == len(flashes) and counts["clips"] == plan["counts"]["clips"]
        assert counts["captions"] == plan["counts"]["captions"] and counts["caption_overlaps"] == 0
        main = doc["tracks"][0]["clips"]
        assert {i for i, c in enumerate(main) if c.get("transition")} == {t["clip_index"] for t in flashes}
        assert all(main[t["clip_index"]]["transition"] == "Hot Flash" for t in flashes)
        assert abs(doc["duration"] - plan["total_us"] / 1e6) < 0.01  # transitions do not shorten the timeline
        # the saved file: transition durations, caption fonts and per-word highlight ranges, 4 identical copies
        content = store.load_content(folder)
        durs = sorted(t["duration"] for t in content["materials"]["transitions"])
        assert durs == sorted(t["duration_us"] for t in flashes)
        font = plan["text_style"]["font_path"]
        assert font and Path(font).is_file()
        styled = capcut.check_text_styling(content, plan)
        assert styled["fonts"] == plan["counts"]["captions"]
        assert styled["multi_range"] == _multi(plan) > 0
        assert store.copies_identical(folder)["identical"] and store.backups(folder)
    finally:
        api.shutdown(timeout=10)
