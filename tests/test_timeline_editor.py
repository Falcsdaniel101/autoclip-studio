"""Editar na timeline: abrir um video exportado com a montagem do AutoClip, salvar revisoes, exportar para a MESMA pasta
e as rotas do servidor (pagina, cookie de midia, Range, quadros, forma de onda, fontes, envio)."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

import pytest

from takecut import timeline_editor as tle
from takecut.api import Api
from takecut.errors import InputError
from takecut.events import EventBus
from takecut.ffmpeg_utils import ffprobe_json
from takecut.models import AppConfig, FolderItem, Settings, deep_merge
from takecut.pipeline import JobRunner
from takecut.server import BOOT_MARKER, BrowserServer

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
ENGINE_READY = tle.engine_status()["ok"]


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _request(port, method, path, *, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


# ---------------------------------------------------------------- unidades


def test_key_and_unique_names(tmp_path):
    if os.name == "nt":
        assert tle.key_of(tmp_path / "A.mp4") == tle.key_of(str(tmp_path / "a.mp4")), "Windows nao diferencia maiusculas"
    assert re.fullmatch(r"[0-9a-f]{16}", tle.key_of(tmp_path / "x.mp4"))
    (tmp_path / "V1 (editado).mp4").write_bytes(b"x")
    (tmp_path / "V1 (editado) (2).mp4").write_bytes(b"x")
    assert tle.unique_path(tmp_path, "V1 (editado)").name == "V1 (editado) (3).mp4"
    assert tle.safe_name('a<b>:c"d/e\\f|g?h*') == "a b c d e f g h"
    assert tle.safe_name("   ") == "video"


def test_snapshot_keeps_this_videos_montage(tmp_path):
    final = tmp_path / "cache" / "final"
    (final / "fonts").mkdir(parents=True)
    out = tmp_path / "out" / "V1.mp4"
    report = {"job": {"id": "j1", "folder": "x"}, "output": str(out), "captions": {"enabled": True, "file": "captions.ass"},
              "overlays": [{"png": "arrow.png"}, {"png": "headline.png"}]}
    (final / "report.json").write_text(json.dumps(report), encoding="utf-8")
    (final / "captions.ass").write_text("[Script Info]", encoding="utf-8")
    (final / "arrow.png").write_bytes(b"png")
    (final / "fonts" / "F.ttf").write_bytes(b"ttf")
    root = tmp_path / "timeline"
    dest = tle.snapshot_bundle(final / "report.json", root)
    assert dest == root / tle.key_of(out) / "bundle"
    assert sorted(p.name for p in dest.iterdir()) == ["arrow.png", "captions.ass", "fonts", "report.json"]
    # o cache e reescrito no proximo processamento: o guardado continua o desta edicao
    (final / "report.json").write_text(json.dumps({**report, "job": {"id": "j2"}}), encoding="utf-8")
    assert json.loads((dest / "report.json").read_text(encoding="utf-8"))["job"]["id"] == "j1"


def test_open_refuses_files_the_autoclip_did_not_export(tmp_path):
    other = tmp_path / "qualquer.mp4"
    other.write_bytes(b"x")
    tm = tle.TimelineManager(records=lambda: {}, output_dir=lambda: tmp_path, root=tmp_path / "tl")
    with pytest.raises(InputError, match="não é um vídeo exportado"):
        tm.open(str(other))
    with pytest.raises(InputError):
        tm.save("../../etc", 1, {})
    with pytest.raises(InputError):
        tm.asset_file("0123456789abcdef-../x")
    with pytest.raises(InputError):
        tm.font_file("../secret.ttf")


# ---------------------------------------------------------------- servidor (rotas, sem processar video)


class _FakeTimeline:
    def __init__(self, media: Path):
        self.media = media
        self.uploads = []

    def asset_file(self, asset_id):
        if asset_id != "0123456789abcdef-t1":
            raise InputError("Arquivo não encontrado.", code="asset_missing")
        return self.media, "video/mp4"

    def font_file(self, name):
        return tle.TimelineManager.font_file(name)

    def activity(self, key):
        return {"active": [{"id": "e1", "percent": 42, "stage": "Exportando"}]}

    def busy(self):
        return False

    def upload(self, key, name, body, length):
        data = body.read(length)
        self.uploads.append((key, name, data))
        return {"assetId": f"{key}-u1", "kind": "audio", "label": name}


@pytest.fixture
def media_server(tmp_path):
    front = tmp_path / "front"
    front.mkdir()
    page = "<!doctype html><html><head>" + BOOT_MARKER + "</head><body>{}</body></html>"
    (front / "index.html").write_text(page.format("AutoClip"), encoding="utf-8")
    (front / "timeline.html").write_text(page.format("Timeline"), encoding="utf-8")
    media = tmp_path / "take.mp4"
    media.write_bytes(bytes(range(256)) * 40)
    api = Api(mode="browser")
    api.timeline = _FakeTimeline(media)
    seen = []
    srv = BrowserServer(api, port=0, frontend_root=front, activity=seen.append).start()
    srv.seen = seen
    yield srv, media, api.timeline
    srv.stop()
    api.shutdown(timeout=5)


def _cookie(srv) -> str:
    status, headers, body = _request(srv.port, "GET", f"/timeline.html?k={srv.ui_key}")
    assert status == 200 and b"Timeline" in body and b"TAKECUT_TOKEN" in body
    cookie = headers["set-cookie"]
    assert f"tc_media_{srv.port}=" in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    return cookie.split(";", 1)[0]


def test_timeline_page_needs_the_key_and_media_needs_the_cookie(media_server):
    srv, media, _ = media_server
    assert _request(srv.port, "GET", "/timeline.html")[0] == 403
    assert _request(srv.port, "GET", "/media/0123456789abcdef-t1")[0] == 403
    cookie = _cookie(srv)
    status, headers, body = _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": cookie})
    assert status == 200 and body == media.read_bytes() and headers["accept-ranges"] == "bytes"
    # cookie de outra porta (outra janela do AutoClip) nao vale aqui
    other = cookie.replace(f"tc_media_{srv.port}=", "tc_media_1=")
    assert _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": other})[0] == 403
    assert _request(srv.port, "GET", "/media/0123456789abcdef-zz", headers={"Cookie": cookie})[0] == 404


def test_watching_the_timeline_counts_as_use_and_an_export_as_work(media_server):
    srv, _, _ = media_server
    cookie = _cookie(srv)
    srv.seen.clear()
    _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": cookie, "Range": "bytes=0-9"})
    assert "timeline_media" in srv.seen, "o servico nao pode se desligar enquanto a pessoa assiste a previa"
    api = Api(mode="browser")
    try:
        api.timeline = type("T", (), {"busy": lambda self: True})()
        assert api.has_work(), "exportacao em andamento segura o servico"
    finally:
        api.timeline = type("T", (), {"busy": lambda self: False})()
        api.shutdown(timeout=5)


def test_media_range_requests_let_the_player_seek(media_server):
    srv, media, _ = media_server
    cookie = _cookie(srv)
    data = media.read_bytes()
    status, headers, body = _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": cookie, "Range": "bytes=100-199"})
    assert status == 206 and body == data[100:200] and headers["content-range"] == f"bytes 100-199/{len(data)}"
    status, headers, body = _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": cookie, "Range": "bytes=-10"})
    assert status == 206 and body == data[-10:]
    status, headers, body = _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": cookie, "Range": "bytes=10-"})
    assert status == 206 and body == data[10:]
    status, headers, _ = _request(srv.port, "GET", "/media/0123456789abcdef-t1", headers={"Cookie": cookie, "Range": f"bytes={len(data)}-"})
    assert status == 416 and headers["content-range"] == f"bytes */{len(data)}"


def test_fonts_activity_and_upload_routes(media_server):
    srv, _, fake = media_server
    status, headers, body = _request(srv.port, "GET", "/api/editor/fonts/Montserrat-Black.ttf")
    assert status == 200 and len(body) > 10_000 and headers["content-type"] == "font/ttf"
    assert _request(srv.port, "GET", "/api/editor/fonts/..%5Cserver.py")[0] == 404
    cookie = _cookie(srv)
    status, _, body = _request(srv.port, "GET", "/api/projects/0123456789abcdef/activity", headers={"Cookie": cookie})
    assert status == 200 and json.loads(body)["active"][0]["percent"] == 42
    payload = b"\x00\x01musica" * 1000
    status, _, body = _request(srv.port, "POST", "/upload/0123456789abcdef?name=m%C3%BAsica.mp3", body=payload,
                               headers={"X-TakeCut-Token": "errado", "Content-Type": "application/octet-stream"})
    assert status == 403 and not fake.uploads
    status, _, body = _request(srv.port, "POST", "/upload/0123456789abcdef?name=m%C3%BAsica.mp3", body=payload,
                               headers={"X-TakeCut-Token": srv.token, "Content-Type": "application/octet-stream"})
    assert status == 200 and json.loads(body)["ok"] is True
    assert fake.uploads == [("0123456789abcdef", "música.mp3", payload)]


def test_header_button_opens_the_timeline_page_and_hides_inside_content_factory():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-timeline"' in html and 'href="timeline.html"' in html
    app = (ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    assert "window.AUTOCLIP_EMBEDDED" in app and "'timeline.html' + window.location.search" in app
    for loc in ("pt-BR", "en"):
        text = (ROOT / "frontend" / "js" / "locales" / f"{loc}.js").read_text(encoding="utf-8")
        assert "'menu.timeline'" in text and "'menu.timeline_title'" in text


@pytest.mark.skipif(not ENGINE_READY, reason="o editor da timeline nao esta compilado (npm run autoclip:timeline)")
def test_compiled_editor_is_present():
    page = (ROOT / "frontend" / "timeline.html").read_text(encoding="utf-8")
    assert BOOT_MARKER in page and "timeline/editor.js" in page and "timeline/editor.css" in page
    # a pagina avisa que esta aberta (poll_events), como a interface principal: sem isso o servico se desligava
    assert "poll_events" in (ROOT / "frontend" / "timeline" / "editor.js").read_text(encoding="utf-8")
    build = json.loads((ROOT / "timeline" / "BUILD.json").read_text(encoding="utf-8"))
    for rel, digest in build["files"].items():
        assert _sha(ROOT / rel) == digest, f"{rel} mudou depois da compilacao"


# ---------------------------------------------------------------- de verdade: processar, abrir, salvar, exportar

def _settings():
    base = {
        "audio": {"language": "en", "noise_reduction": True, "noise_strength": "medium"},
        "captions": {"enabled": True, "style": "tiktok"},
        "headline": {"enabled": True, "text": "Teste da timeline", "duration_mode": "entire"},
        "arrow": {"enabled": True, "mode": "entire", "label": "COMMENT YES", "pulse_speed": 2.0},
        "transitions": {"order": ["dissolve"], "duration": 0.35},
        "export": {"encoder": "auto", "quality": "standard"},
        "cut": {"preset": "medium"},
    }
    return Settings().merged(deep_merge({}, base))


@pytest.fixture(scope="module")
def processed(tmp_path_factory):
    if not ENGINE_READY:
        pytest.skip("o editor da timeline nao esta compilado (npm run autoclip:timeline)")
    home = tmp_path_factory.mktemp("tl_home")
    out_dir = tmp_path_factory.mktemp("tl_out")
    folder = tmp_path_factory.mktemp("tl_takes") / "Timeline Teste"
    folder.mkdir()
    for name in ("01.mp4", "02.mp4"):
        shutil.copy2(FIXTURES / "Videos" / name, folder / name)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AUTOCLIP_HOME", str(home))
        mp.setenv("TAKECUT_HOME", str(home))
        cfg = AppConfig.from_dict({"engine": "whisper", "whisper_model": "base", "output_dir": str(out_dir)})
        runner = JobRunner(EventBus(), lambda: cfg)
        job = runner.submit(FolderItem(str(folder)), _settings())
        assert runner.wait(900), "processamento passou do tempo"
        runner.shutdown()
    assert job.state == "done", job.error
    rec = job.to_dict()
    tm = tle.TimelineManager(records=lambda: {rec["id"]: rec}, output_dir=lambda: out_dir, root=home / "timeline")
    return {"home": home, "out": out_dir, "folder": folder, "job": job, "rec": rec, "tm": tm}


def _wait_export(tm, key, timeout=600):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = tm.export_status(key)
        if st["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
            return st
        time.sleep(0.5)
    raise AssertionError("exportacao passou do tempo")


@pytest.mark.slow
def test_open_rebuilds_the_autoclip_montage(processed):
    tm, rec = processed["tm"], processed["rec"]
    key = tle.key_of(rec["output"])
    assert (processed["home"] / "timeline" / key / "bundle" / "report.json").is_file(), "o pipeline guardou a montagem"
    listed = tm.videos()["videos"]
    assert [v["path"] for v in listed] == [rec["output"]] and listed[0]["revision"] is None
    payload = tm.open(rec["output"])
    project = payload["project"]
    report = json.loads((processed["home"] / "timeline" / key / "bundle" / "report.json").read_text(encoding="utf-8"))
    assert project["origin"]["kind"] == "AUTOCLIP_REPORT", project["origin"]
    kept = sum(len(t["keep"]) for t in report["takes"] if not t["skipped"])
    videos = [i for i in project["items"] if i["type"] == "video"]
    assert len(videos) == kept, "um clipe por trecho mantido de cada take"
    assert {v["sourceId"] for v in videos} <= {s["id"] for s in project["sources"]}
    assert any(v.get("transitionIn") for v in videos), "a junta virou transicao"
    assert len([i for i in project["items"] if i["type"] == "caption"]) > 0
    images = [i for i in project["items"] if i["type"] == "image"]
    assert len(images) == 2 and len({i["trackId"] for i in images}) == 2, "titulo e balao, cada um na sua pista"
    balloon = next(i for i in images if i.get("pulse"))
    assert balloon["pulse"]["hz"] == pytest.approx(2.0)
    assert payload["destination"]["folder"] == str(processed["out"])
    assert all(url.startswith("/media/") for url in payload["urls"].values())
    takes = [e for e in payload["library"] if e["group"] == "Cenas"]
    assert [e["label"] for e in takes] == ["01.mp4", "02.mp4"]
    # abrir de novo devolve a MESMA timeline (nao reconstroi)
    assert tm.open(rec["output"])["revision"] == payload["revision"] == 1


@pytest.mark.slow
def test_save_is_a_new_revision_and_refuses_a_stale_window(processed):
    tm, rec = processed["tm"], processed["rec"]
    payload = tm.open(rec["output"])
    key, project = payload["key"], payload["project"]
    rev = payload["revision"]
    caption = next(i for i in project["items"] if i["type"] == "caption")
    caption["text"] = "LEGENDA EDITADA"
    caption["words"] = []
    assert tm.save(key, rev, project) == {"revision": rev + 1}
    with pytest.raises(InputError, match="outra janela"):
        tm.save(key, rev, project)
    bad = json.loads(json.dumps(project))
    bad["sources"][0]["assetId"] = f"{key}-x9"
    with pytest.raises(InputError, match="não conhece"):
        tm.save(key, rev + 1, bad)
    assert (processed["home"] / "timeline" / key / "revisions" / f"{rev + 1:04d}.json").is_file()
    assert (processed["home"] / "timeline" / key / "revisions" / "0001.json").is_file(), "a reconstrucao fica no historico"


@pytest.mark.slow
def test_export_goes_to_the_same_folder_without_overwriting(processed):
    tm, rec = processed["tm"], processed["rec"]
    original = Path(rec["output"])
    before = _sha(original)
    payload = tm.open(str(original))
    key = payload["key"]
    first = tm.export(key)
    assert tm.busy(), "a exportacao conta como trabalho (o servico nao se desliga no meio)"
    again = tm.export(key)
    assert again["reused"] is True and again["jobId"] == first["jobId"], "duplo clique nao exporta duas vezes"
    st = _wait_export(tm, key)
    assert st["status"] == "COMPLETED", st
    dest = Path(st["copiedTo"])
    assert dest.parent == original.parent and dest.name == f"{original.stem} (editado).mp4"
    assert _sha(original) == before, "o video original nunca muda"
    info = ffprobe_json(dest)
    assert any(s.get("codec_type") == "audio" for s in info["streams"])
    expected = max(i["startMs"] + (i.get("durationMs") or (i.get("outMs", 0) - i.get("inMs", 0)) / i.get("speed", 1))
                   for i in tm.open(str(original))["project"]["items"]) / 1000
    assert abs(float(info["format"]["duration"]) - expected) < 0.35
    tm.export(key)
    st2 = _wait_export(tm, key)
    assert Path(st2["copiedTo"]).name == f"{original.stem} (editado) (2).mp4"
    assert tm.export_status(key)["lastVersion"] == 2
    # a versao exportada abre a MESMA timeline
    assert tm.open(str(dest))["key"] == key
    listed = tm.videos()["videos"]
    assert len(listed) == 1 and len(listed[0]["exports"]) == 2


@pytest.mark.slow
def test_frames_waveform_and_upload(processed, tmp_path):
    tm, rec = processed["tm"], processed["rec"]
    payload = tm.open(rec["output"])
    key = payload["key"]
    take = next(e["assetId"] for e in payload["library"] if e["label"] == "01.mp4")
    assert take == f"{key}-t1", "o take 1 do relatorio e o t1"
    frame = tm.frame(take, 1000)
    assert frame.read_bytes()[:2] == b"\xff\xd8"
    wave = json.loads(tm.waveform(take))
    assert wave["bucketMs"] == 20 and len(wave["peaks"]) > 50 and max(wave["peaks"]) > 0.05
    music = tmp_path / "trilha.m4a"
    import subprocess

    from takecut.ffmpeg_utils import ffmpeg

    subprocess.run([ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=3", "-c:a", "aac", str(music)], check=True)
    with open(music, "rb") as f:
        entry = tm.upload(key, "trilha.m4a", f, music.stat().st_size)
    assert entry["kind"] == "audio" and entry["group"] == "Enviados" and entry["durationMs"] > 2500
    source = tm.library_source(key, entry["assetId"])
    assert source["kind"] == "audio" and source["assetId"] == entry["assetId"] and source["generationId"] is None


@pytest.mark.slow
def test_without_the_proof_it_opens_the_whole_file(processed, tmp_path):
    rec = dict(processed["rec"])
    rec["id"] = "outra-tarefa"  # o relatorio guardado e de outra edicao
    root = tmp_path / "tl"
    tm = tle.TimelineManager(records=lambda: {rec["id"]: rec}, output_dir=lambda: processed["out"], root=root)
    shutil.copytree(processed["home"] / "timeline" / tle.key_of(rec["output"]) / "bundle", root / tle.key_of(rec["output"]) / "bundle")
    project = tm.open(rec["output"])["project"]
    assert project["origin"]["kind"] == "FLAT_VIDEO"
    assert any("não é desta edição" in line for line in project["origin"]["notRecovered"])
    assert [i["type"] for i in project["items"]] == ["video"]


def test_bundled_node_comes_first(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "node.exe").write_bytes(b"MZ")
    monkeypatch.setattr(tle, "app_root", lambda: tmp_path)
    assert tle.find_node() == str(tmp_path / "bin" / "node.exe"), "o AutoClip instalado usa o Node que vem com ele"


def test_installed_build_never_uses_the_authors_paths(monkeypatch, tmp_path):
    import sys

    from takecut import models

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv(models.CAPCUT_MCP_ENV, raising=False)
    cfg = models.AppConfig()
    assert cfg.capcut_auto is False and cfg.capcut_mcp_path == "", "copia instalada: CapCut automatico desligado"
    own = tmp_path / "capcut-mcp.exe"
    own.write_bytes(b"MZ")
    monkeypatch.setenv(models.CAPCUT_MCP_ENV, str(own))
    assert models.default_capcut_mcp_path() == str(own), "quem tem o proprio capcut-mcp informa o caminho"
