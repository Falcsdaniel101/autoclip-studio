import base64
import io
import json
import os
import random
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

import pytest
from PIL import Image

from takecut import api as api_mod
from takecut import ffmpeg_utils, secret_store
from takecut.api import PUBLIC_METHODS, Api
from takecut.errors import NetworkError
from takecut.models import CaptionSettings, Settings
from takecut.paths import cache_dir, config_dir, profiles_dir


@pytest.fixture
def api():
    a = Api(mode="browser")
    yield a
    a.shutdown(timeout=5)


def ok(res):
    assert isinstance(res, dict) and res.get("ok") is True, res
    return res["data"]


def err(res):
    assert isinstance(res, dict) and res.get("ok") is False, res
    e = res["error"]
    assert set(e) >= {"kind", "code", "message", "detail", "retryable"}
    return e


def make_folder(base: Path, name: str, files=("take1.mp4", "take2.mp4")) -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    for f in files:
        (d / f).write_bytes(b"\x00" * 16)
    return d


def test_public_methods_cover_contract():
    expected = {
        "get_state", "get_system_info", "add_folders", "add_folders_dialog", "remove_folders", "clear_folders",
        "set_folder_options", "update_settings", "reset_settings", "update_app_config", "list_profiles",
        "save_profile", "load_profile", "delete_profile", "choose_output_folder", "set_output_folder",
        "open_output_folder", "open_path", "set_api_key", "delete_api_key", "api_key_status", "list_models",
        "download_model", "render_preview", "start_processing", "cancel_job", "cancel_all", "retry_job",
        "poll_events", "get_diagnostic", "clear_cache", "cache_size",
        "get_app_status", "get_settings", "get_profile", "update_profile", "rescan_folders", "list_jobs", "get_job",
        "get_job_logs", "list_outputs", "prepare_capcut", "open_in_capcut",
    }
    assert expected <= PUBLIC_METHODS
    assert not any(m.startswith("_") for m in PUBLIC_METHODS)
    for hidden in ("attach_window", "attach_host", "has_work", "shutdown", "event_bus", "add_dropped_paths", "mode"):
        assert hidden not in PUBLIC_METHODS
        assert getattr(getattr(Api, hidden), "_serializable", True) is False


def test_get_state_shape(api):
    st = ok(api.get_state())
    for k in ("version", "app_config", "settings", "folders", "jobs", "profiles", "busy", "platform", "mode", "last_seq"):
        assert k in st
    assert st["app_name"] == "AutoClip Studio" and st["version"] == "2.0.0"
    assert st["mode"] == "browser"
    assert st["busy"] is False
    json.dumps(st)


def test_settings_patch_merge_persist_roundtrip(api):
    s = ok(api.update_settings({"captions": {"size": 1.5, "position": {"x": 0.3}},
                                "transitions": {"order": ["flash", "zoomin"]}, "export": {"speed": 1.25}}))
    assert s["captions"]["size"] == 1.5
    assert s["captions"]["position"]["x"] == 0.3
    assert s["captions"]["position"]["y"] == pytest.approx(CaptionSettings().position.y)
    assert s["transitions"]["order"] == ["flash", "zoomin"]
    s = ok(api.update_settings({"captions": {"stroke": 99, "case": "nonsense"}}))
    assert s["captions"]["stroke"] == 15
    assert s["captions"]["case"] == "upper"
    assert s["captions"]["size"] == 1.5
    assert s["headline"]["bg_color"] == "#FFFFFF"

    stored = json.loads((config_dir() / "settings.json").read_text(encoding="utf-8"))
    assert stored["export"]["speed"] == 1.25

    api2 = Api(mode="browser")
    try:
        s2 = ok(api2.get_state())["settings"]
        assert s2 == s
        assert s2["headline"]["bg_color"] == "#FFFFFF"
    finally:
        api2.shutdown(timeout=5)

    assert err(api.update_settings("not a dict"))["code"] == "bad_arguments"
    d = ok(api.reset_settings())
    assert d["captions"]["size"] == 1.0
    assert d["transitions"]["order"] == ["dissolve"]


def test_app_config_update_and_persist(api, tmp_path):
    c = ok(api.update_app_config({"engine": "assemblyai", "network_timeout_s": 30, "unknown": 1}))
    assert c["engine"] == "assemblyai" and c["network_timeout_s"] == 30 and "unknown" not in c
    stored = json.loads((config_dir() / "app_config.json").read_text(encoding="utf-8"))
    assert stored["engine"] == "assemblyai"
    e = err(api.update_app_config({"ffmpeg_path": str(tmp_path / "nope")}))
    assert e["code"] == "ffmpeg_path_invalid"
    assert ok(api.get_state())["app_config"]["ffmpeg_path"] == ""


def test_profiles_save_load_delete(api):
    ok(api.update_settings({"captions": {"style": "karaoke", "text_color": "#00FF00"}}))
    names = ok(api.save_profile("Avatar Ana"))
    assert "Avatar Ana" in names
    assert (profiles_dir() / "Avatar Ana.json").is_file()
    assert ok(api.list_profiles()) == names
    assert ok(api.get_state())["app_config"]["last_profile"] == "Avatar Ana"

    ok(api.update_settings({"captions": {"style": "classic"}}))
    s = ok(api.load_profile("Avatar Ana"))
    assert s["captions"]["style"] == "karaoke" and s["captions"]["text_color"] == "#00FF00"
    assert ok(api.get_state())["settings"]["captions"]["style"] == "karaoke"

    ok(api.save_profile("Ção_2 v1.0"))
    assert ok(api.delete_profile("Avatar Ana")) == ["Ção_2 v1.0"]
    assert not (profiles_dir() / "Avatar Ana.json").exists()
    assert err(api.load_profile("Avatar Ana"))["code"] == "profile_not_found"
    assert err(api.delete_profile("Avatar Ana"))["code"] == "profile_not_found"


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "   ", "..", ".", "a\\b", "C:x", "CON", "x" * 61, "nome.", None, 5])
def test_profile_names_rejected(api, bad):
    before = set(os.listdir(profiles_dir()))
    e = err(api.save_profile(bad))
    assert e["code"] == "invalid_profile_name"
    assert err(api.load_profile(bad))["code"] == "invalid_profile_name"
    assert err(api.delete_profile(bad))["code"] == "invalid_profile_name"
    assert set(os.listdir(profiles_dir())) == before
    assert not (profiles_dir().parent / "x.json").exists()


def test_add_folders_file_parent_dedupe(api, tmp_path, vertical_takes):
    folders = ok(api.add_folders([str(vertical_takes[0])]))
    assert len(folders) == 1
    assert Path(folders[0]["path"]) == vertical_takes[0].parent
    assert folders[0]["takes"] == 6 and folders[0]["error"] is None and folders[0]["name"] == "Videos"

    same = [str(vertical_takes[0].parent), str(vertical_takes[0].parent) + os.sep, str(vertical_takes[1])]
    if os.name == "nt":
        same.append(str(vertical_takes[0].parent).upper())
    assert len(ok(api.add_folders(same))) == 1

    a = make_folder(tmp_path, "Video A")
    b = make_folder(tmp_path, "Video B", files=("x.mov",))
    folders = ok(api.add_folders([str(a), str(b / "x.mov"), str(tmp_path / "missing")]))
    assert [Path(f["path"]).name for f in folders] == ["Videos", "Video A", "Video B"]
    assert folders[1]["takes"] == 2

    e = err(api.add_folders([str(tmp_path / "missing")]))
    assert e["kind"] == "input"
    assert err(api.add_folders([]))["code"] == "no_paths"

    api2 = Api(mode="browser")
    try:
        assert [f["path"] for f in ok(api2.get_state())["folders"]] == [f["path"] for f in folders]
    finally:
        api2.shutdown(timeout=5)

    folders = ok(api.remove_folders([str(a)]))
    assert [Path(f["path"]).name for f in folders] == ["Videos", "Video B"]
    assert ok(api.clear_folders()) == []
    assert ok(api.get_state())["folders"] == []


def test_add_container_folder_expands_subfolders(api, tmp_path):
    root = tmp_path / "Projetos"
    make_folder(root, "video10")
    make_folder(root, "video2")
    (root / "vazia").mkdir()
    folders = ok(api.add_folders(str(root)))
    assert [Path(f["path"]).name for f in folders] == ["video2", "video10"]


def test_folder_options(api, tmp_path):
    a = make_folder(tmp_path, "A")
    ok(api.add_folders([str(a)]))
    ok(api.save_profile("Perfil 1"))
    f = ok(api.set_folder_options(str(a), {"profile": "Perfil 1", "headline_text": "Título\nlinha 2"}))
    assert f[0]["profile"] == "Perfil 1" and f[0]["headline_text"] == "Título\nlinha 2"
    assert err(api.set_folder_options(str(a), {"profile": "Não existe"}))["code"] == "profile_not_found"
    assert err(api.set_folder_options(str(tmp_path / "other"), {"profile": ""}))["code"] == "folder_not_listed"
    f = ok(api.set_folder_options(str(a), {"headline_text": "   "}))
    assert f[0]["headline_text"] is None
    ok(api.delete_profile("Perfil 1"))
    assert ok(api.get_state())["folders"][0]["profile"] == ""


def test_open_path_allowlist(api, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(api_mod, "_open_in_os", lambda p, reveal=False: opened.append((p, reveal)))
    out = tmp_path / "saida"
    ok(api.set_output_folder(str(out)))
    video = out / "final.mp4"
    video.write_bytes(b"x")
    outside = tmp_path / "fora"
    outside.mkdir()
    secret = outside / "segredo.txt"
    secret.write_text("x")
    exe = out / "virus.exe"
    exe.write_bytes(b"MZ")

    assert err(api.open_path(str(secret)))["code"] == "path_not_allowed"
    assert err(api.open_path(str(outside)))["code"] == "path_not_allowed"
    assert err(api.open_path(str(out / ".." / "fora" / "segredo.txt")))["code"] == "path_not_allowed"
    assert err(api.open_path(os.environ.get("WINDIR", "/etc")))["code"] == "path_not_allowed"
    assert err(api.open_path(str(exe)))["code"] == "path_not_allowed"
    assert err(api.open_path(str(out / "missing.mp4")))["code"] == "not_found"
    assert opened == []

    ok(api.open_path(str(video)))
    ok(api.open_path(str(out)))
    ok(api.open_path(str(cache_dir())))
    folder = make_folder(tmp_path, "takes")
    ok(api.add_folders([str(folder)]))
    ok(api.open_path(str(folder / "take1.mp4"), True))
    assert len(opened) == 4 and opened[-1][1] is True
    assert ok(api.open_output_folder())["path"] == str(out)
    assert len(opened) == 5


def test_set_output_folder(api, tmp_path):
    target = tmp_path / "novo" / "saida"
    cfg = ok(api.set_output_folder(str(target)))
    assert cfg["output_dir"] == str(target) and target.is_dir()
    assert ok(api.get_state())["output_dir"] == str(target)
    f = tmp_path / "arquivo.txt"
    f.write_text("x")
    assert err(api.set_output_folder(str(f)))["code"] == "not_a_folder"
    assert ok(api.set_output_folder(""))["output_dir"] == ""


def test_dialogs_unavailable_in_browser(api):
    assert err(api.add_folders_dialog())["code"] == "dialog_unavailable"
    assert err(api.choose_output_folder())["code"] == "dialog_unavailable"


def test_api_keys_and_diagnostic_without_secret(api, monkeypatch):
    from takecut.transcribe import assemblyai

    key = "sk_live_SECRETVALUE_0123456789abcdef"
    calls = []

    def fake_validate(k, timeout_s=20, **kw):
        calls.append(k)
        if k == "network":
            raise NetworkError("Sem conexão com a AssemblyAI (falha de DNS).")
        return k == key

    monkeypatch.setattr(assemblyai, "validate_key", fake_validate)
    assert err(api.set_api_key("assemblyai", "wrong-key", True))["code"] == "auth"
    e = err(api.set_api_key("assemblyai", "network", True))
    assert e["kind"] == "transcription" and e["code"] == "network"
    assert err(api.set_api_key("assemblyai", "", True))["code"] == "empty_key"
    assert err(api.set_api_key("openai", key, True))["code"] == "unknown_provider"
    assert ok(api.api_key_status("assemblyai")) == {"configured": False, "masked": None}

    # sem a autorizacao explicita da pessoa a chave nao e salva (nem validada na nuvem)
    before = len(calls)
    assert err(api.set_api_key("assemblyai", key))["code"] == "consent_required"
    assert err(api.set_api_key("assemblyai", key, "sim"))["code"] == "consent_required"
    assert len(calls) == before and secret_store.get_secret("assemblyai") is None
    res = ok(api.set_api_key("assemblyai", key, True))
    assert secret_store.get_secret("assemblyai.consent"), "a hora da autorizacao fica gravada (cifrada)"
    assert res["configured"] is True and res["masked"].endswith("cdef") and key not in res["masked"]
    assert secret_store.get_secret("assemblyai") == key
    assert ok(api.api_key_status("assemblyai"))["configured"] is True
    ok(api.update_app_config({"engine": "assemblyai"}))

    api.event_bus().log(f"linha de log que vazou a chave {key}", "info")
    diag = ok(api.get_diagnostic())
    assert isinstance(diag, str) and "AutoClip Studio" in diag and "FFmpeg" in diag and "Encoders" in diag
    assert key not in diag
    assert "SECRETVALUE" not in diag
    assert "== Log" in diag
    assert ok(api.get_system_info())["assemblyai_key"] == res["masked"]
    for name in ("app_config.json", "settings.json"):
        p = config_dir() / name
        if p.exists():
            assert key not in p.read_text(encoding="utf-8")

    d = ok(api.delete_api_key("assemblyai"))
    assert d["configured"] is False and d["app_config"]["engine"] == "whisper"
    assert secret_store.get_secret("assemblyai") is None


def test_poll_events_returns_new_events(api):
    first = ok(api.poll_events(0))
    last = first["last_seq"]
    api.event_bus().log("evento novo", "info")
    api.event_bus().publish("queue", busy=False)
    res = ok(api.poll_events(last))
    assert [e["type"] for e in res["events"]] == ["log", "queue"]
    assert res["events"][0]["message"] == "evento novo"
    assert res["last_seq"] > last
    again = ok(api.poll_events(res["last_seq"]))
    assert again["events"] == [] and again["last_seq"] == res["last_seq"]
    assert ok(api.poll_events(None))["last_seq"] == res["last_seq"]


def test_download_model_events(api, monkeypatch):
    from takecut.transcribe import local_whisper

    assert err(api.download_model("gigante"))["code"] == "model_unknown"
    monkeypatch.setattr(local_whisper, "is_cached", lambda mid: False)

    def fake_download(model_id, *, log=None, cancel=None, on_progress=None):
        log(f"Baixando {model_id}", "info")
        for f in (0.25, 0.5, 1.0):
            on_progress(f)
            time.sleep(0.02)
        return "C:/fake"

    monkeypatch.setattr(local_whisper, "download_model", fake_download)
    since = ok(api.poll_events(0))["last_seq"]
    assert ok(api.download_model("tiny")) == {"started": True, "id": "tiny"}
    deadline = time.time() + 10
    states = []
    while time.time() < deadline:
        evs = ok(api.poll_events(since))
        states = [e for e in evs["events"] if e["type"] == "model"]
        if states and states[-1]["state"] == "done":
            break
        time.sleep(0.05)
    assert states[-1]["state"] == "done" and states[-1]["id"] == "tiny"
    assert any(e["state"] == "downloading" and e.get("progress") == 0.5 for e in states)
    models = ok(api.list_models())
    assert {m["id"] for m in models} >= {"tiny", "base", "small"}
    assert all("downloading" in m for m in models)


def test_download_model_already_cached(api, monkeypatch):
    from takecut.transcribe import local_whisper

    monkeypatch.setattr(local_whisper, "is_cached", lambda mid: True)
    assert ok(api.download_model("base")) == {"started": False, "id": "base", "cached": True}


def test_envelope_bad_arguments_and_internal_errors(api, monkeypatch):
    e = err(api.get_state("extra", "args"))
    assert e["code"] == "bad_arguments"

    def boom():
        raise RuntimeError("falhou feio")

    monkeypatch.setattr(api, "_profile_names", boom)
    e = err(api.get_state())
    assert e["kind"] == "internal" and "falhou feio" in e["message"]
    assert "Traceback" not in e["detail"]


def test_cache_size_and_clear(api):
    junk = cache_dir() / "jobs" / "abc" / "takes"
    junk.mkdir(parents=True, exist_ok=True)
    (junk / "clip.mkv").write_bytes(b"\x00" * 50_000)
    assert ok(api.cache_size())["bytes"] >= 50_000
    res = ok(api.clear_cache())
    assert res["freed_bytes"] >= 50_000
    assert ok(api.cache_size())["bytes"] < 50_000


def test_start_processing_requires_folders(api):
    assert err(api.start_processing())["code"] == "no_folders"
    assert err(api.cancel_job("nope"))["code"] == "job_not_found"
    assert err(api.retry_job("nope"))["code"] == "job_not_found"
    assert ok(api.cancel_all()) == {"cancelled": 0}


def test_start_processing_empty_folder_fails_cleanly(api, tmp_path):
    empty = tmp_path / "SemVideos"
    empty.mkdir()
    jobs = ok(api.start_processing([str(empty)]))
    assert len(jobs) == 1 and jobs[0]["name"] == "SemVideos"
    assert api._runner.wait(timeout=60)
    st = ok(api.get_state())
    job = next(j for j in st["jobs"] if j["id"] == jobs[0]["id"])
    assert job["state"] == "failed"
    assert job["error"]["kind"] == "input" and job["error"]["code"] == "no_takes"
    assert st["busy"] is False
    assert [Path(f["path"]).name for f in st["folders"]] == ["SemVideos"]
    retried = ok(api.retry_job(job["id"]))
    assert retried["id"] != job["id"]
    assert api._runner.wait(timeout=60)


def test_system_info(api):
    info = ok(api.get_system_info())
    assert info["ffmpeg"]["ok"] is True and info["ffmpeg"]["missing_filters"] == []
    assert info["encoders"]["libx264"] is True
    assert info["picked_encoder"] in info["encoders"] and info["encoders"][info["picked_encoder"]]
    assert info["canvas"] == {"vertical": [1080, 1920], "horizontal": [1920, 1080]}
    assert "tiktok" in {s["id"] for s in info["caption_styles"]}
    assert "zoomout" in info["transitions"]
    assert "vertical" in info["safe_zones"]
    assert len(info["fonts"]) > 0 and info["cpu_count"] >= 1
    assert info["assemblyai_key"] is None
    json.dumps(info)


def _decode(data_url: str) -> Image.Image:
    assert data_url.startswith("data:image/png;base64,")
    return Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1])))


@pytest.mark.slow
def test_render_preview_vertical_and_horizontal(api, vertical_takes, horizontal_takes):
    ok(api.add_folders([str(vertical_takes[0].parent)]))
    ok(api.update_settings({"headline": {"enabled": True, "text": "Título 🔥"}, "arrow": {"enabled": True}}))
    res = ok(api.render_preview({"request_id": 7}))
    img = _decode(res["image"])
    assert img.size == (res["width"], res["height"]) == (540, 960)
    assert res["canvas"] == [1080, 1920] and res["request_id"] == 7
    assert res["background"] == "frame" and res["words_source"] == "sample"
    assert set(res["conflicts"]) == {"captions", "headline", "arrow"}
    assert res["boxes"]["headline"] is not None and res["boxes"]["arrow"] is not None
    assert res["warnings"] == []
    bg_dir = cache_dir() / "preview" / "bg"
    assert len(list(bg_dir.glob("*.png"))) == 1

    t0 = time.time()
    res2 = ok(api.render_preview({"settings": {"captions": {"position": {"y": 0.88}}}}))
    assert time.time() - t0 < 15
    assert len(list(bg_dir.glob("*.png"))) == 1
    assert any("TikTok" in c for c in res2["conflicts"]["captions"])
    off = ok(api.render_preview({"settings": {"captions": {"position": {"y": 0.88}, "safe_zone": "off"}}}))
    assert off["conflicts"] == {"captions": [], "headline": [], "arrow": []}
    assert ok(api.get_state())["settings"]["captions"]["position"]["y"] == pytest.approx(CaptionSettings().position.y)

    res_h = ok(api.render_preview({"folder": str(horizontal_takes[0].parent),
                                   "settings": {"format": {"orientation": "horizontal"}, "captions": {"style": "box"}}}))
    img_h = _decode(res_h["image"])
    assert res_h["canvas"] == [1920, 1080]
    assert img_h.size == (res_h["width"], res_h["height"])
    assert res_h["width"] == 540
    assert abs(res_h["width"] / res_h["height"] - 16 / 9) < 0.02
    assert len(list(bg_dir.glob("*.png"))) == 2

    lo = img.convert("L").resize((54, 96))
    hi = img_h.convert("L").resize((54, 96))
    assert lo.tobytes() != hi.tobytes()


@pytest.mark.slow
def test_render_preview_neutral_background_and_cached_words(api, tmp_path, monkeypatch):
    res = ok(api.render_preview({"sample_text": "TEXTO DE TESTE AQUI", "max_width": 360}))
    assert res["background"] == "neutral" and res["width"] == 360 and res["height"] == 640
    img = _decode(res["image"]).convert("RGB")
    w, h = img.size
    row = [img.getpixel((x, int(h * CaptionSettings().position.y))) for x in range(w)]
    assert any(min(p) > 200 for p in row)

    from takecut import pipeline
    from takecut.models import Word

    monkeypatch.setattr(pipeline, "cached_words", lambda folder, idx=0: [Word("olá", 0.1, 0.4), Word("mundo", 0.5, 0.9)])
    folder = make_folder(tmp_path, "comcache")
    res = ok(api.render_preview({"folder": str(folder)}))
    assert res["words_source"] == "transcript"
    assert res["background"] == "neutral"
    assert res["warnings"] and "fundo" in res["warnings"][0]


def test_default_layout_no_overlap_no_safe_zone_conflict(api):
    for style in ("tiktok", "karaoke", "box", "word", "classic"):
        res = ok(api.render_preview({"settings": {"captions": {"style": style}, "arrow": {"enabled": True},
                                                  "headline": {"enabled": True, "text": "Nobody told you this \U0001F4AA"}},
                                     "sample_text": "ONE LINE OF TEXT HERE"}))
        assert res["conflicts"] == {"captions": [], "headline": [], "arrow": []}, style
        cap, arrow, head = res["boxes"]["captions"], res["boxes"]["arrow"], res["boxes"]["headline"]
        assert cap["y1"] < arrow["y0"] and head["y1"] < cap["y0"], style


# ---------------------------------------------------------------- v2: service layer contract + review fixes


def _stacks() -> str:
    return "\n".join("".join(traceback.format_stack(f)) for f in sys._current_frames().values())


def _events(api, since, type_=None):
    evs = ok(api.poll_events(since))["events"]
    return [e for e in evs if type_ is None or e["type"] == type_]


def test_no_deadlock_between_state_calls_and_job_pump(api, tmp_path):
    """R15/R22: get_state/get_diagnostic/update_app_config hammered while jobs start and finish must never hang."""
    folders = []
    for i in range(30):
        d = tmp_path / f"vazia{i:02d}"
        d.mkdir()
        folders.append(str(d))
    ok(api.add_folders(folders))
    ok(api.get_system_info())
    stop = threading.Event()
    errors = []

    def loop(fn):
        def run():
            try:
                while not stop.is_set():
                    fn()
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
        return threading.Thread(target=run, daemon=True)

    threads = [
        loop(lambda: api.start_processing(folders)),
        loop(lambda: api.start_processing(random.sample(folders, 5), True)),
        loop(api.get_state),
        loop(api.get_diagnostic),
        loop(lambda: api.update_app_config({"max_parallel_jobs": random.choice([1, 2, 3])})),
        loop(lambda: api.list_jobs()),
        loop(api.get_app_status),
        loop(api.rescan_folders),
    ]
    for t in threads:
        t.start()
    time.sleep(4)
    stop.set()
    deadline = time.time() + 30
    for t in threads:
        t.join(timeout=max(0.1, deadline - time.time()))
    assert not any(t.is_alive() for t in threads), "deadlock:\n" + _stacks()
    assert not errors, errors
    assert api._runner.wait(timeout=60), _stacks()
    assert len(ok(api.list_jobs(None, 1000))) > 30


def test_get_state_last_seq_and_state_events(api, tmp_path):
    api.event_bus().log("antigo", "info")
    st = ok(api.get_state())
    assert st["last_seq"] == api.event_bus().last_seq()
    assert _events(api, st["last_seq"]) == []
    since = st["last_seq"]
    ok(api.update_settings({"captions": {"size": 1.2}}))
    ok(api.add_folders([str(make_folder(tmp_path, "A"))]))
    ok(api.save_profile("P1"))
    ok(api.update_app_config({"keep_cache": False}))
    ok(api.start_processing([str(tmp_path / "A")]))
    whats = [e["what"] for e in _events(api, since, "state")]
    for w in ("settings", "folders", "profiles", "app_config", "jobs"):
        assert w in whats, whats
    assert api._runner.wait(timeout=60)


def test_get_app_status_and_get_settings(api):
    s = ok(api.get_app_status())
    for k in ("app", "version", "pid", "mode", "uptime_s", "ui_attached", "busy", "jobs_active", "jobs_queued",
              "ffmpeg_ok", "engine", "whisper_model", "output_dir", "home"):
        assert k in s
    assert s["app"] == "AutoClip Studio" and s["pid"] == os.getpid() and s["mode"] == "browser"
    assert s["ui_attached"] is False and s["busy"] is False and s["ffmpeg_ok"] is True
    assert ok(api.get_settings()) == ok(api.get_state())["settings"]


def test_profiles_case_insensitive_overwrite_and_extended_names(api):
    """R20/R4: a case-different name never silently replaces a profile; listed odd names stay usable."""
    ok(api.update_settings({"export": {"speed": 1.5}}))
    assert ok(api.save_profile("Avatar EN")) == ["Avatar EN"]
    ok(api.update_settings({"export": {"speed": 1.0}}))
    e = err(api.save_profile("avatar en"))
    assert e["code"] == "profile_exists" and e["detail"] == "Avatar EN"
    assert ok(api.get_profile("Avatar EN"))["export"]["speed"] == 1.5
    assert err(api.save_profile("Avatar EN"))["code"] == "profile_exists"
    assert ok(api.save_profile("avatar en", True)) == ["Avatar EN"]
    assert sorted(p.name for p in profiles_dir().glob("*.json")) == ["Avatar EN.json"]
    assert ok(api.get_profile("AVATAR en"))["export"]["speed"] == 1.0
    for n in ("Ana \u2013 EN", "Ana \u2014 PT", "D'\u00c1vila (1)", "\u00c7\u00e3o_2 v1.0"):
        assert n in ok(api.save_profile(n))
    shutil.copy(profiles_dir() / "Avatar EN.json", profiles_dir() / "Avatar & Co.json")
    assert "Avatar & Co" in ok(api.list_profiles())
    assert ok(api.load_profile("avatar & co"))["export"]["speed"] == 1.0
    assert ok(api.get_state())["app_config"]["last_profile"] == "Avatar & Co"
    assert "Avatar & Co" not in ok(api.delete_profile("Avatar & Co"))
    assert not (profiles_dir() / "Avatar & Co.json").exists()
    assert err(api.save_profile("Avatar & Co"))["code"] == "invalid_profile_name"


def test_update_profile_never_touches_global_settings(api):
    before = ok(api.get_settings())
    res = ok(api.update_profile("Novo", {"captions": {"style": "karaoke"}}))
    assert res["name"] == "Novo" and res["created"] is True and res["settings"]["captions"]["style"] == "karaoke"
    assert ok(api.get_settings()) == before
    res = ok(api.update_profile("novo", {"export": {"speed": 1.25}}))
    assert res["name"] == "Novo" and res["created"] is False
    assert res["settings"]["captions"]["style"] == "karaoke" and res["settings"]["export"]["speed"] == 1.25
    assert ok(api.get_profile("Novo")) == res["settings"]
    assert err(api.update_profile("Outro", {"bogus": {}}))["code"] == "invalid_settings"
    assert err(api.update_profile("Outro", {"captions": {"colour": "#FFFFFF"}}))["code"] == "invalid_settings"
    assert err(api.update_profile("Outro", {"captions": {"position": 5}}))["code"] == "invalid_settings"
    assert err(api.update_profile("Outro", {"arrow": {"custom_ranges": "5-x"}}))["code"] == "invalid_ranges"
    assert err(api.update_profile("Nada", {}, False))["code"] == "profile_not_found"
    assert err(api.update_profile("../x", {}))["code"] == "invalid_profile_name"
    assert ok(api.update_profile("Padr\u00e3o", {}, True, "defaults"))["settings"] == Settings().to_dict()
    assert ok(api.update_profile("C\u00f3pia", {}, True, "Novo"))["settings"]["export"]["speed"] == 1.25
    assert err(api.update_profile("Outra", {}, True, "Inexistente"))["code"] == "profile_not_found"
    assert ok(api.update_profile("Faixas", {"arrow": {"mode": "custom", "custom_ranges": "5-10, 25-30"}}))[
        "settings"]["arrow"]["custom_ranges"] == [[5.0, 10.0], [25.0, 30.0]]
    assert ok(api.get_settings()) == before
    assert not (profiles_dir() / "Outro.json").exists()


def test_folder_language_overrides_and_effective_job_settings(api, tmp_path):
    a = make_folder(tmp_path, "A")
    ok(api.add_folders([str(a)]))
    f = ok(api.set_folder_options(str(a), {"language": "en", "overrides": {"export": {"speed": 9},
                                                                           "captions": {"position": {"y": 0.3}}}}))[0]
    assert f["language"] == "en" and f["effective_language"] == "en" and f["has_overrides"] is True
    assert f["overrides"] == {"export": {"speed": 2.0}, "captions": {"position": {"y": 0.3}}}
    assert err(api.set_folder_options(str(a), {"language": "Portugu\u00eas"}))["code"] == "invalid_language"
    assert err(api.set_folder_options(str(a), {"overrides": {"bogus": {}}}))["code"] == "invalid_settings"
    assert err(api.set_folder_options(str(a), {"overrides": "x"}))["code"] == "invalid_settings"
    assert err(api.set_folder_options(str(a), {"cor": 1}))["code"] == "unknown_option"
    assert err(api.set_folder_options(str(a), {"profile": "Fantasma"}))["code"] == "profile_not_found"

    ok(api.update_settings({"headline": {"text": "Global"}}))
    ok(api.set_folder_options(str(a), {"headline_text": "Por v\u00eddeo"}))
    job = ok(api.start_processing([str(a)]))[0]
    s = api._runner.get(job["id"]).settings
    assert s.audio.language == "en" and s.export.speed == 2.0 and s.captions.position.y == 0.3
    assert s.headline.text == "Por v\u00eddeo"
    assert api._runner.wait(timeout=60)

    api2 = Api(mode="browser")
    try:
        f2 = ok(api2.get_state())["folders"][0]
        assert f2["language"] == "en" and f2["overrides"]["export"] == {"speed": 2.0}
    finally:
        api2.shutdown(timeout=5)

    ok(api.update_settings({"audio": {"language": "es"}}))
    ok(api.save_profile("Perfil X"))
    f = ok(api.set_folder_options(str(a), {"profile": "perfil x", "language": "", "overrides": {}}))[0]
    assert f["profile"] == "Perfil X" and f["language"] == "" and f["overrides"] == {}
    assert f["effective_language"] == "es" and f["has_overrides"] is False


def test_rescan_folders_counts_new_takes(api, tmp_path):
    """R2: a folder that receives videos after being added becomes processable."""
    d = tmp_path / "Depois"
    d.mkdir()
    f = ok(api.add_folders([str(d)]))[0]
    assert f["takes"] == 0 and f["status"] == "empty"
    since = ok(api.poll_events(0))["last_seq"]
    (d / "take1.mp4").write_bytes(b"\x00" * 16)
    f = ok(api.rescan_folders())[0]
    assert f["takes"] == 1 and f["status"] == "ok" and f["error"] is None
    assert [e["what"] for e in _events(api, since, "state")] == ["folders"]
    since = ok(api.poll_events(0))["last_seq"]
    ok(api.rescan_folders())
    assert _events(api, since, "state") == []
    shutil.rmtree(d)
    assert ok(api.rescan_folders())[0]["status"] == "missing"


def test_process_all_skips_folders_without_videos(api, tmp_path):
    """R5: "Processar tudo" (paths=None) only creates jobs for processable folders."""
    empty = tmp_path / "vazia"
    empty.mkdir()
    good = make_folder(tmp_path, "Boa")
    ok(api.add_folders([str(empty), str(good)]))
    jobs = ok(api.start_processing())
    assert [j["name"] for j in jobs] == ["Boa"]
    assert api._runner.wait(timeout=60)
    ok(api.remove_folders([str(good)]))
    assert err(api.start_processing())["code"] == "no_processable_folders"


def test_start_processing_returns_active_job_instead_of_duplicate(api, vertical_takes):
    folder = str(vertical_takes[0].parent)
    first = ok(api.start_processing([folder]))[0]
    try:
        again = ok(api.start_processing([folder]))[0]
        assert again["id"] == first["id"]
        assert ok(api.retry_job(first["id"]))["id"] == first["id"]
        assert sum(1 for j in ok(api.list_jobs("active")) if j["folder"] == first["folder"]) == 1
        forced = ok(api.start_processing([folder], True))[0]
        assert forced["id"] != first["id"] and forced["state"] == "queued"
        assert sum(1 for j in ok(api.list_jobs("active")) if j["folder"] == first["folder"]) == 2
        assert ok(api.start_processing([folder]))[0]["id"] == first["id"]
    finally:
        ok(api.cancel_all())
        assert api._runner.wait(timeout=120)
    assert ok(api.get_job(first["id"]))["state"] == "cancelled"
    assert ok(api.get_job(forced["id"]))["state"] == "cancelled"


def test_retry_uses_current_settings_and_folder_options(api, tmp_path):
    """R23: retry re-runs with the folder's CURRENT effective settings."""
    d = make_folder(tmp_path, "Falha")
    ok(api.add_folders([str(d)]))
    ok(api.update_settings({"headline": {"text": "Antigo"}}))
    ok(api.set_folder_options(str(d), {"headline_text": "Velho"}))
    job = ok(api.start_processing([str(d)]))[0]
    assert api._runner.wait(timeout=60)
    assert ok(api.get_job(job["id"]))["state"] == "failed"
    ok(api.update_settings({"export": {"speed": 1.5}}))
    ok(api.set_folder_options(str(d), {"headline_text": "Corrigido", "language": "en"}))
    new = ok(api.retry_job(job["id"]))
    assert new["id"] != job["id"]
    j = api._runner.get(new["id"])
    assert j.settings.export.speed == 1.5 and j.settings.audio.language == "en"
    assert j.settings.headline.text == "Corrigido" and j.headline_text == "Corrigido"
    assert api._runner.wait(timeout=60)


def test_job_history_persisted_and_interrupted_jobs_marked(api, tmp_path):
    empty = tmp_path / "SemVideos"
    empty.mkdir()
    job = ok(api.start_processing([str(empty)]))[0]
    assert api._runner.wait(timeout=60)
    data = json.loads((config_dir() / "jobs.json").read_text(encoding="utf-8"))
    rec = next(r for r in data["jobs"] if r["id"] == job["id"])
    assert rec["state"] == "failed" and rec["error"]["code"] == "no_takes"
    logs = ok(api.get_job_logs(job["id"], 50))
    assert logs["state"] == "failed" and logs["lines"] and logs["source"] == "memory"
    assert err(api.get_job_logs("nope"))["code"] == "job_not_found"

    data["jobs"].append({"id": "deadbeef0001", "folder": str(empty), "name": "SemVideos", "state": "running",
                         "stage": "transcribe", "progress": 0.4, "created": time.time() + 5})
    data["jobs"].append("lixo")
    (config_dir() / "jobs.json").write_text(json.dumps(data), encoding="utf-8")
    api2 = Api(mode="browser")
    try:
        ids = [j["id"] for j in ok(api2.list_jobs())]
        assert ids[:2] == ["deadbeef0001", job["id"]]
        crashed = ok(api2.get_job("deadbeef0001"))
        assert crashed["state"] == "failed" and crashed["message"] == "Interrompido"
        assert crashed["error"]["code"] == "interrupted"
        assert [j["id"] for j in ok(api2.list_jobs("failed", 1))] == ["deadbeef0001"]
        assert ok(api2.list_jobs("active")) == []
        assert err(api2.list_jobs("bogus"))["code"] == "bad_arguments"
        assert ok(api2.cancel_job(job["id"]))["state"] == "failed"
        new = ok(api2.retry_job("deadbeef0001"))
        assert new["id"] not in ("deadbeef0001", job["id"]) and new["folder"] == str(empty)
        assert api2._runner.wait(timeout=60)
        stored = json.loads((config_dir() / "jobs.json").read_text(encoding="utf-8"))["jobs"]
        assert {r["id"] for r in stored} >= {"deadbeef0001", job["id"], new["id"]}
        assert next(r for r in stored if r["id"] == "deadbeef0001")["state"] == "failed"
    finally:
        api2.shutdown(timeout=5)


def test_job_history_keeps_last_200(tmp_path):
    folder = str(tmp_path)
    recs = [{"id": f"old{i:04d}", "folder": folder, "name": "x", "state": "done", "created": 1000.0 + i}
            for i in range(250)]
    (config_dir() / "jobs.json").write_text(json.dumps({"version": 1, "jobs": recs}), encoding="utf-8")
    a = Api(mode="browser")
    try:
        assert len(ok(a.list_jobs(None, 1000))) == 250
        empty = tmp_path / "vazia"
        empty.mkdir()
        ok(a.start_processing([str(empty)]))
        assert a._runner.wait(timeout=60)
        stored = json.loads((config_dir() / "jobs.json").read_text(encoding="utf-8"))["jobs"]
        ids = {r["id"] for r in stored}
        assert len(stored) == 200 and "old0249" in ids and "old0000" not in ids
    finally:
        a.shutdown(timeout=5)


def test_list_outputs_merges_output_dir_and_job_records(tmp_path, vertical_takes):
    out = tmp_path / "saida"
    out.mkdir()
    elsewhere = tmp_path / "outro"
    elsewhere.mkdir()
    shutil.copy(vertical_takes[0], out / "Video A.mp4")
    shutil.copy(vertical_takes[1], out / "Video C.mp4")
    (out / "Video B.partial.mp4").write_bytes(b"x")
    (out / "notas.txt").write_text("x")
    shutil.copy(vertical_takes[2], elsewhere / "Externo.mp4")
    now = time.time()
    os.utime(out / "Video A.mp4", (now - 300, now - 300))
    os.utime(out / "Video C.mp4", (now - 100, now - 100))
    os.utime(elsewhere / "Externo.mp4", (now - 200, now - 200))
    rec = {"id": "job00000001", "folder": str(tmp_path / "Externo"), "name": "Externo", "state": "done",
           "output": str(elsewhere / "Externo.mp4"), "created": now - 250, "stats": {"output_duration": 7.25}}
    gone = {"id": "job00000002", "folder": str(tmp_path / "X"), "name": "X", "state": "done",
            "output": str(elsewhere / "Apagado.mp4"), "created": now - 240}
    (config_dir() / "jobs.json").write_text(json.dumps({"version": 1, "jobs": [rec, gone]}), encoding="utf-8")
    a = Api(mode="browser")
    try:
        ok(a.set_output_folder(str(out)))
        res = ok(a.list_outputs())
        assert [r["name"] for r in res] == ["Video C.mp4", "Externo.mp4", "Video A.mp4"]
        assert res[1]["job_id"] == "job00000001" and res[1]["duration"] == 7.25 and res[1]["folder"] == rec["folder"]
        assert res[0]["job_id"] is None and res[0]["size"] > 0 and 5 < res[0]["duration"] < 10
        assert [r["name"] for r in ok(a.list_outputs(1))] == ["Video C.mp4"]
        assert err(a.list_outputs("muitos"))["code"] == "bad_arguments"
    finally:
        a.shutdown(timeout=5)


_DEEP = "[" * 50000 + "]" * 50000


@pytest.mark.parametrize("payload, expected, moved", [
    ('{"folders": ["C:\\\\Videos\\\\Aula 1", null, 5, {"path": null}, {"path": ""}, {"path": "a\\u0000b"}, '
     '{"path": "C:\\\\Videos\\\\Aula 2", "profile": 7, "overrides": [1]}]}', ["Aula 1", "Aula 2"], False),
    ('{"folders": [null]}', [], False),
    ('[null]', [], True),
    ('{"folders": ' + _DEEP + '}', [], True),
    ('{"folders": [', [], True),
], ids=["bad-entries", "null-entry", "not-a-dict", "deeply-nested", "truncated"])
def test_malformed_session_does_not_break_startup(payload, expected, moved):
    """R17: bad session.json entries are skipped; an unparseable file is moved aside, not fatal."""
    (config_dir() / "session.json").write_text(payload, encoding="utf-8")
    a = Api(mode="browser")
    try:
        names = [f["path"].replace("\\", "/").rsplit("/", 1)[-1] for f in ok(a.get_state())["folders"]]
        assert names == expected
    finally:
        a.shutdown(timeout=5)
    assert (config_dir() / "session.json.bad").exists() == moved


def test_settings_with_utf8_bom_are_loaded():
    """R17: a settings/app_config file saved with a BOM keeps the user's values."""
    s = Settings().merged({"captions": {"size": 1.8}, "export": {"speed": 1.5}}).to_dict()
    (config_dir() / "settings.json").write_text(json.dumps(s), encoding="utf-8-sig")
    (config_dir() / "app_config.json").write_text(json.dumps({"engine": "assemblyai"}), encoding="utf-8-sig")
    a = Api(mode="browser")
    try:
        st = ok(a.get_state())
        assert st["settings"]["captions"]["size"] == 1.8 and st["settings"]["export"]["speed"] == 1.5
        assert st["app_config"]["engine"] == "assemblyai"
    finally:
        a.shutdown(timeout=5)


def test_corrupt_settings_file_is_kept_aside():
    (config_dir() / "settings.json").write_text('{"captions": {"size": 1.8', encoding="utf-8")
    a = Api(mode="browser")
    try:
        assert ok(a.get_settings())["captions"]["size"] == 1.0
        assert (config_dir() / "settings.json.bad").read_text(encoding="utf-8").startswith('{"captions"')
    finally:
        a.shutdown(timeout=5)


def test_api_key_is_normalized_before_any_network_use(api, monkeypatch):
    """R18: whitespace pasted into a key is removed; non-ASCII keys are rejected as input, never as internal errors."""
    from takecut.transcribe import assemblyai

    seen = []
    monkeypatch.setattr(assemblyai, "validate_key", lambda k, timeout_s=20, **kw: seen.append(k) or True)
    key = "0123456789abcdef0123456789abcdef"
    ok(api.set_api_key("assemblyai", " 0123456789abcdef\n0123456789abcdef\u00a0", True))
    assert seen == [key] and secret_store.get_secret("assemblyai") == key
    bad = "0123456789abcdef\u200b9876543210fedcb\u00e9"
    e = err(api.set_api_key("assemblyai", bad, True))
    assert e["kind"] == "input" and e["code"] == "invalid_key" and len(seen) == 1
    assert "9876543210fedcb" not in ok(api.get_diagnostic())


def test_tool_paths_are_normalized_and_validated(api, tmp_path, monkeypatch):
    """R19 + R16 defense: %VAR%/~/quotes are expanded once and the expanded path is stored and used."""
    exe = ".exe" if os.name == "nt" else ""
    fake = tmp_path / "ff dir"
    fake.mkdir()
    (fake / f"ffmpeg{exe}").write_bytes(b"MZ")
    (fake / f"ffprobe{exe}").write_bytes(b"MZ")
    monkeypatch.setenv("AC_TEST_FF", str(tmp_path))
    raw = '"%AC_TEST_FF%\\ff dir"' if os.name == "nt" else '"$AC_TEST_FF/ff dir"'
    try:
        cfg = ok(api.update_app_config({"ffmpeg_path": raw}))  # a folder is stored as the ffmpeg inside it
        assert cfg["ffmpeg_path"] == str(fake / f"ffmpeg{exe}")
        assert ffmpeg_utils.ffmpeg() == str(fake / f"ffmpeg{exe}")
        stored = json.loads((config_dir() / "app_config.json").read_text(encoding="utf-8"))["ffmpeg_path"]
        assert stored == str(fake / f"ffmpeg{exe}")
    finally:
        ok(api.update_app_config({"ffmpeg_path": ""}))
        ffmpeg_utils.configure(None)
        ffmpeg_utils.reset_cache()
    assert ffmpeg_utils.ffmpeg() != str(fake / f"ffmpeg{exe}")
    e = err(api.update_app_config({"deepfilter_path": str(tmp_path / "nao-existe.exe")}))
    assert e["code"] == "deepfilter_path_invalid"
    df = tmp_path / "deep-filter.exe"
    df.write_bytes(b"MZ")
    assert ok(api.update_app_config({"deepfilter_path": f'"{df}"'}))["deepfilter_path"] == str(df)
    assert ok(api.update_app_config({"deepfilter_path": ""}))["deepfilter_path"] == ""


EXE = ".exe" if os.name == "nt" else ""


def _fake_ffmpeg(d: Path, probe: bool = True) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / f"ffmpeg{EXE}").write_bytes(b"MZ")
    if probe:
        (d / f"ffprobe{EXE}").write_bytes(b"MZ")
    return d / f"ffmpeg{EXE}"


@pytest.fixture
def reset_ffmpeg():
    yield
    ffmpeg_utils.configure(None)
    ffmpeg_utils.reset_cache()


def test_tool_paths_accept_only_the_real_tool_files(api, tmp_path, reset_ffmpeg):
    """R16 defense in depth: ffmpeg_path must be ffmpeg(.exe) with ffprobe beside it, deepfilter_path a deep-filter
    executable; never another program, a script or a folder without the tools."""
    good = _fake_ffmpeg(tmp_path / "ok")
    evil = tmp_path / "evil"
    evil.mkdir()
    for name in (f"calc{EXE}", f"ffmpeg-evil{EXE}", f"ffprobe{EXE}", "ffmpeg.bat", "ffmpeg.cmd", "deep-filter.bat",
                 "deep-filter.cmd", f"other{EXE}", "deep-filter.ps1"):
        (evil / name).write_bytes(b"MZ")
    no_probe = _fake_ffmpeg(tmp_path / "noprobe", probe=False)
    for bad in (evil, evil / f"calc{EXE}", evil / f"ffmpeg-evil{EXE}", evil / "ffmpeg.bat", evil / "ffmpeg.cmd",
                no_probe, no_probe.parent, tmp_path / "missing" / f"ffmpeg{EXE}"):
        e = err(api.update_app_config({"ffmpeg_path": str(bad)}))
        assert e["code"] == "ffmpeg_path_invalid", bad
    assert ok(api.get_state())["app_config"]["ffmpeg_path"] == ""
    assert ok(api.update_app_config({"ffmpeg_path": str(good)}))["ffmpeg_path"] == str(good)
    assert ok(api.update_app_config({"ffmpeg_path": str(good.parent)}))["ffmpeg_path"] == str(good)

    for bad in (evil, evil / "deep-filter.bat", evil / "deep-filter.cmd", evil / "deep-filter.ps1", evil / f"other{EXE}",
                tmp_path / f"deep-filter{EXE}"):
        e = err(api.update_app_config({"deepfilter_path": str(bad)}))
        assert e["code"] == "deepfilter_path_invalid", bad
    for name in (f"deep-filter{EXE}", f"deep-filter-0.5.6-x86_64-pc-windows-msvc{EXE}"):
        df = tmp_path / "df" / name
        df.parent.mkdir(exist_ok=True)
        df.write_bytes(b"MZ")
        assert ok(api.update_app_config({"deepfilter_path": str(df)}))["deepfilter_path"] == str(df)


def test_invalid_custom_ffmpeg_at_run_time_is_reported_not_silently_replaced(api, tmp_path, reset_ffmpeg):
    """R19: a configured FFmpeg that disappears later must not be swapped for another one silently."""
    good = _fake_ffmpeg(tmp_path / "ff")
    ok(api.update_app_config({"ffmpeg_path": str(good)}))
    st = ok(api.get_app_status())
    assert st["ffmpeg_custom_ok"] is True and st["ffmpeg_warning"] is None
    assert api._get_config().ffmpeg_path == str(good)
    (good.parent / f"ffprobe{EXE}").unlink()
    st = ok(api.get_app_status())
    assert st["ffmpeg_custom_ok"] is False and str(good) in st["ffmpeg_warning"]
    info = ok(api.get_system_info())
    assert info["ffmpeg"]["custom_path"] == str(good) and info["ffmpeg"]["custom_ok"] is False
    assert str(good) in info["ffmpeg"]["warning"] and info["ffmpeg"]["path"] != str(good)
    assert api._get_config().ffmpeg_path == ""  # the runner is never handed the broken custom path
    assert ok(api.get_state())["app_config"]["ffmpeg_path"] == str(good)  # the user's choice is kept
    (good.parent / f"ffprobe{EXE}").write_bytes(b"MZ")
    assert ok(api.get_app_status())["ffmpeg_custom_ok"] is True
    assert ffmpeg_utils.ffmpeg() == str(good) and api._get_config().ffmpeg_path == str(good)


def test_tool_paths_are_validated_on_load(tmp_path, reset_ffmpeg):
    good = _fake_ffmpeg(tmp_path / "bin")
    evil = tmp_path / f"evil{EXE}"
    evil.write_bytes(b"MZ")
    (config_dir() / "app_config.json").write_text(json.dumps(
        {"ffmpeg_path": str(good.parent), "deepfilter_path": str(evil)}), encoding="utf-8")
    a = Api(mode="browser")
    try:
        assert ok(a.get_state())["app_config"]["ffmpeg_path"] == str(good)  # legacy folder value -> the exe in it
        assert ffmpeg_utils.ffmpeg() == str(good)
        assert a._get_config().deepfilter_path == ""
        info = ok(a.get_system_info())
        assert info["deepfilter"]["ok"] is False and str(evil) in info["deepfilter"]["warning"]
        assert "DeepFilterNet" in a.event_bus().log_text(50)
    finally:
        a.shutdown(timeout=5)
    (config_dir() / "app_config.json").write_text(json.dumps({"ffmpeg_path": str(evil)}), encoding="utf-8")
    a = Api(mode="browser")
    try:
        st = ok(a.get_app_status())
        assert st["ffmpeg_custom_ok"] is False and str(evil) in st["ffmpeg_warning"]
        assert ffmpeg_utils.ffmpeg() != str(evil) and a._get_config().ffmpeg_path == ""
    finally:
        a.shutdown(timeout=5)


def test_whisper_model_change_unloads_loaded_models(api):
    from takecut.transcribe import local_whisper

    sentinel = object()
    with local_whisper._load_lock:
        local_whisper._models[("base", "cpu", "int8", 0)] = sentinel
    try:
        ok(api.update_app_config({"whisper_model": api._get_config().whisper_model}))
        assert local_whisper.loaded_models() == ["base"]  # same model: kept
        ok(api.update_app_config({"whisper_model": "tiny" if api._get_config().whisper_model != "tiny" else "base"}))
        assert local_whisper.loaded_models() == []
    finally:
        local_whisper.unload_models()


def test_profile_cache_is_consistent_under_concurrent_access(api, tmp_path):
    folder = make_folder(tmp_path, "Aula")
    ok(api.add_folders([str(folder)]))
    ok(api.update_profile("Avatar", {"audio": {"language": "en"}}))
    ok(api.set_folder_options(str(folder), {"profile": "Avatar"}))
    errors: list = []

    def reader():
        try:
            for _ in range(40):
                api._folder_dicts()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def writer():
        try:
            for i in range(40):
                ok(api.update_profile("Avatar", {"audio": {"language": "es" if i % 2 else "en"}}, False))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(3)] + [threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors and not any(t.is_alive() for t in threads)
    ok(api.update_profile("Avatar", {"audio": {"language": "es"}}, False))
    assert api._folder_dicts()[0]["effective_language"] == "es"


def test_legacy_unexpanded_ffmpeg_path_is_normalized_on_load(tmp_path, monkeypatch):
    monkeypatch.setenv("AC_TEST_FF2", str(tmp_path))
    raw = "%AC_TEST_FF2%\\bin" if os.name == "nt" else "$AC_TEST_FF2/bin"
    (config_dir() / "app_config.json").write_text(json.dumps({"ffmpeg_path": raw}), encoding="utf-8")
    a = Api(mode="browser")
    try:
        assert ok(a.get_state())["app_config"]["ffmpeg_path"] == str(tmp_path / "bin")
    finally:
        a.shutdown(timeout=5)
        ffmpeg_utils.configure(None)
        ffmpeg_utils.reset_cache()


def test_open_output_folder_reports_path_without_desktop(api, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(api_mod, "_open_in_os", lambda p, reveal=False: opened.append(p))
    ok(api.set_output_folder(str(tmp_path / "out")))
    monkeypatch.setenv("AUTOCLIP_NO_SHELL_OPEN", "1")
    assert ok(api.open_output_folder()) == {"path": str(tmp_path / "out"), "opened": False}
    assert opened == []


@pytest.mark.slow
def test_preview_background_cached_before_bt709_tone_mapping_is_not_reused(api, vertical_takes):
    """Preview frames cached before render.extract_frame converted every source to BT.709 (HDR tone mapping) must be
    re-extracted, not served from the old cache key."""
    from takecut.models import FormatSettings
    from takecut.models import stable_hash

    folder = str(vertical_takes[0].parent)
    fmt = FormatSettings()
    pkey, _ = api._probe_cached(Path(api_mod.media.discover_takes(folder)[0]))
    stale_key = stable_hash({"v": 1, "take": list(pkey), "o": fmt.orientation, "fit": fmt.fit_mode,
                             "pad": fmt.pad_color, "res": fmt.resolution})
    bgdir = cache_dir() / "preview" / "bg"
    bgdir.mkdir(parents=True, exist_ok=True)
    stale = bgdir / f"{stale_key}.png"
    Image.new("RGB", (8, 8), (255, 0, 255)).save(stale)
    out = api._background(folder, fmt)
    assert out != stale and out.stat().st_size > 0
    assert Image.open(out).convert("RGB").getpixel((0, 0)) != (255, 0, 255)


def test_switching_to_cloud_engine_without_local_fallback_releases_whisper(api):
    from takecut.transcribe import local_whisper

    ok(api.update_app_config({"whisper_model": "base", "engine": "whisper", "fallback_to_local": True}))
    with local_whisper._load_lock:
        local_whisper._models[("base", "cpu", "int8", 0)] = object()
    try:
        ok(api.update_app_config({"engine": "assemblyai"}))
        assert local_whisper.loaded_models() == ["base"]  # still the local fallback
        ok(api.update_app_config({"fallback_to_local": False}))
        assert local_whisper.loaded_models() == []
    finally:
        local_whisper.unload_models()
