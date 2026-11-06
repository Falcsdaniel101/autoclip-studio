import json
import math
import re
import struct
import threading
import time
import wave

import httpx
import pytest

from takecut import secret_store
from takecut.errors import Cancelled, ConfigError, FFmpegError, NetworkError, TranscriptionError
from takecut.ffmpeg_utils import CancelToken, run_ffmpeg
from takecut.models import AppConfig, CutSettings
from takecut.transcribe import ASSEMBLYAI_SECRET, TranscriptionProvider, get_provider, local_provider
from takecut.transcribe import assemblyai as aai
from takecut.transcribe import local_whisper as lw
from takecut.transcribe.assemblyai import AssemblyAIProvider, validate_key
from takecut.transcribe.local_whisper import LocalWhisperProvider
from takecut.vad import detect_speech, load_audio_16k, refine

KEY = "aai-test-key-0123456789abcdef"


def norm(text: str) -> str:
    return re.sub(r"[^\w]", "", text.lower())


# ================================================================ local whisper helpers


def test_whisper_language_mapping():
    assert lw._whisper_language("auto") is None
    assert lw._whisper_language("") is None
    assert lw._whisper_language("pt-BR") == "pt"
    assert lw._whisper_language("en") == "en"
    assert lw._whisper_language("ES") == "es"


def test_resolve_model_auto_depends_on_ram(monkeypatch):
    monkeypatch.setattr(lw, "total_ram_gb", lambda: 16.0)
    assert lw.resolve_model("auto") == "small"
    monkeypatch.setattr(lw, "total_ram_gb", lambda: 7.3)
    assert lw.resolve_model("auto") == "base"
    assert lw.resolve_model("tiny") == "tiny"
    assert lw.resolve_model("large-v3-turbo") == "large-v3-turbo"
    assert lw.resolve_model("nonsense") == "base"


def test_total_ram_is_plausible():
    assert 0.5 < lw.total_ram_gb() < 4096


def test_models_table():
    assert lw.MODELS["base"] == {"repo": "Systran/faster-whisper-base", "size_mb": 145}
    assert lw.MODELS["large-v3-turbo"]["repo"] == "deepdml/faster-whisper-large-v3-turbo-ct2"
    assert [lw.MODELS[m]["size_mb"] for m in ("tiny", "small", "medium")] == [75, 484, 1530]


def test_is_cached_and_list_models(monkeypatch):
    assert lw.is_cached("base") is True  # cached on the build machine (HF hub cache)
    assert lw.is_cached("not-a-model") is False
    assert lw.is_cached("someone/does-not-exist-ct2") is False
    models = lw.list_models()
    assert [m["id"] for m in models] == list(lw.MODELS)
    assert all(set(m) == {"id", "size_mb", "cached", "recommended"} for m in models)
    assert sum(m["recommended"] for m in models) == 1
    assert next(m for m in models if m["id"] == "base")["cached"] is True
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "try_to_load_from_cache", lambda *a, **k: None)
    assert lw.is_cached("base") is False


def test_download_model_network_failure(monkeypatch):
    import faster_whisper.utils as fwu

    def boom(*a, **k):
        raise OSError("[Errno 11001] getaddrinfo failed")

    monkeypatch.setattr(lw, "is_cached", lambda m: False)
    monkeypatch.setattr(fwu, "download_model", boom)
    logs = []
    with pytest.raises(TranscriptionError) as ei:
        lw.download_model("medium", log=lambda m, l="info": logs.append(m))
    assert ei.value.code == "model_download"
    assert "getaddrinfo" in ei.value.detail
    assert any("Baixando modelo" in m for m in logs)


def test_download_model_success_and_progress(monkeypatch):
    import faster_whisper.utils as fwu

    monkeypatch.setattr(lw, "is_cached", lambda m: False)
    monkeypatch.setattr(fwu, "download_model", lambda repo, **k: f"/fake/{repo}")
    prog = []
    assert lw.download_model("tiny", on_progress=prog.append) == "/fake/Systran/faster-whisper-tiny"
    assert prog[-1] == 1.0


def test_download_model_cancel(monkeypatch):
    import faster_whisper.utils as fwu

    release = threading.Event()

    def slow(repo, **k):
        release.wait(10)
        return "/fake"

    monkeypatch.setattr(lw, "is_cached", lambda m: False)
    monkeypatch.setattr(fwu, "download_model", slow)
    tok = CancelToken()
    threading.Timer(0.2, tok.cancel).start()
    t0 = time.monotonic()
    try:
        with pytest.raises(Cancelled):
            lw.download_model("small", cancel=tok)
        assert time.monotonic() - t0 < 3
    finally:
        release.set()


def test_download_model_unknown():
    with pytest.raises(TranscriptionError) as ei:
        lw.download_model("bogus")
    assert ei.value.code == "model_unknown"


def test_local_provider_identity(monkeypatch, tmp_path):
    monkeypatch.setattr(lw, "_device", lambda: ("cpu", "int8"))
    p = LocalWhisperProvider("base")
    assert p.id == "whisper-base-int8"
    assert isinstance(p, TranscriptionProvider)
    monkeypatch.setattr(lw, "total_ram_gb", lambda: 8.0)
    assert LocalWhisperProvider("auto").model_id == "base"
    with pytest.raises(TranscriptionError) as ei:
        p.transcribe(tmp_path / "missing.wav", "en")
    assert ei.value.code == "audio_missing"


def test_get_provider_selection(monkeypatch):
    monkeypatch.setattr(lw, "total_ram_gb", lambda: 8.0)
    p = get_provider(AppConfig())
    assert isinstance(p, LocalWhisperProvider) and p.model_id == "base"
    assert get_provider(AppConfig(whisper_model="tiny")).model_id == "tiny"
    cfg = AppConfig(engine="assemblyai", network_timeout_s=33, network_max_retries=2)
    with pytest.raises(ConfigError) as ei:
        get_provider(cfg)
    assert ei.value.code == "assemblyai_key_missing"
    secret_store.set_secret(ASSEMBLYAI_SECRET, KEY)
    cloud = get_provider(cfg)
    assert isinstance(cloud, AssemblyAIProvider)
    assert cloud.id == "assemblyai" and cloud.timeout_s == 33 and cloud.max_retries == 2
    assert KEY not in repr(cloud)
    assert isinstance(local_provider(cfg), LocalWhisperProvider)


# ================================================================ local whisper on real audio (slow)


@pytest.fixture(scope="module")
def whisper_base():
    provider = LocalWhisperProvider("base")
    provider.load()
    return provider


@pytest.fixture
def wav_03(tmp_path, fixtures_dir):
    out = tmp_path / "03_16k.wav"
    run_ffmpeg(["-i", str(fixtures_dir / "Videos" / "03.mp4"), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                out.name], cwd=tmp_path)
    return out


@pytest.mark.slow
def test_vad_whisper_refine_end_to_end(whisper_base, wav_03):
    audio = load_audio_16k(wav_03)
    duration = len(audio) / 16000
    assert 7.5 < duration < 9.0
    cut = CutSettings(preset="medium")
    speech = detect_speech(audio, cut)
    assert len(speech) >= 2
    logs = []
    words = whisper_base.transcribe(wav_03, "en", log=lambda m, l="info": logs.append(m))
    texts = [norm(w.text) for w in words]
    for expected in ("second", "sign", "thirsty"):
        assert expected in texts, texts
    assert all(w.text == w.text.strip() and w.text for w in words)
    assert all(0 <= w.start <= w.end <= duration + 0.1 for w in words)
    assert all(0.0 <= w.prob <= 1.0 for w in words)
    r = refine(speech, words, duration, cut)
    assert r.stats["words_kept"] == len(words)
    assert r.stats["removed_s"] >= 2.0
    assert r.keep[0].start > 0.2  # leading silence (and whisper's word-at-0 artifact) removed
    i_simple = next(i for i, w in enumerate(r.words) if norm(w.text) == "simple")
    after = r.words[i_simple + 1]
    pause = [g for g in r.removed if g.start >= r.words[i_simple].end - 1e-6 and g.end <= after.start + 1e-6]
    assert pause and max(g.duration for g in pause) >= 0.8  # the 0.9 s break after "simple." is cut
    for w in r.words:
        assert any(k.start <= w.start and w.end <= k.end for k in r.keep)
    assert any("Transcrevendo" in m for m in logs)


@pytest.mark.slow
def test_whisper_model_is_shared_between_providers(whisper_base, fixtures_dir):
    loaded = len(lw._models)
    other = LocalWhisperProvider("base")
    assert other.load() is whisper_base.load()
    audio = load_audio_16k(fixtures_dir / "Videos" / "01.mp4")
    words = other.transcribe(audio, "auto")
    assert len(lw._models) == loaded
    texts = [norm(w.text) for w in words]
    assert "blood" in texts and "diagnosis" in texts, texts


@pytest.mark.slow
def test_whisper_respects_cancel(whisper_base, wav_03):
    tok = CancelToken()
    tok.cancel()
    with pytest.raises(Cancelled):
        whisper_base.transcribe(wav_03, "en", cancel=tok)


# ================================================================ AssemblyAI (httpx.MockTransport)


@pytest.fixture
def wav_1s(tmp_path):
    path = tmp_path / "audio16k.wav"
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        frames = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 16000))) for i in range(16000))
        wf.writeframes(frames)
    return path


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1000.0, "slept": [], "waits": []}
    real_wait = aai._wait

    def sleep(s):
        state["slept"].append(s)
        state["now"] += s

    def wait(seconds, cancel):
        state["waits"].append(seconds)
        real_wait(seconds, cancel)

    monkeypatch.setattr(aai, "_sleep", sleep)
    monkeypatch.setattr(aai, "_now", lambda: state["now"])
    monkeypatch.setattr(aai, "_wait", wait)
    return state


class Recorder:
    def __init__(self):
        self.messages = []

    def __call__(self, message, level="info"):
        self.messages.append((level, message))

    def text(self):
        return "\n".join(m for _l, m in self.messages)


WORDS_MS = [
    {"text": "Olá,", "start": 120, "end": 480, "confidence": 0.98},
    {"text": "mundo", "start": 500, "end": 910, "confidence": 0.91},
    {"text": "  ", "start": 950, "end": 960, "confidence": 0.5},
]


def make_handler(*, upload=None, create=None, polls=None, calls=None, listing=None):
    calls = calls if calls is not None else []
    polls = list(polls or [{"status": "processing"}, {"status": "completed", "words": WORDS_MS}])

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v2/upload":
            if upload:
                r = upload(request)
                if r is not None:
                    return r
            return httpx.Response(200, json={"upload_url": "https://cdn.assemblyai.com/upload/abc"})
        if request.method == "POST" and path == "/v2/transcript":
            if create:
                r = create(request)
                if r is not None:
                    return r
            return httpx.Response(200, json={"id": "t1", "status": "queued"})
        if request.method == "GET" and path == "/v2/transcript" and listing:
            return listing(request)
        if request.method == "GET" and path == "/v2/transcript/t1":
            item = polls.pop(0) if len(polls) > 1 else polls[0]
            if isinstance(item, Exception):
                raise item
            if callable(item):
                return item(request)
            return httpx.Response(200, json={"id": "t1", **item})
        return httpx.Response(404, json={"error": "not found"})

    return handler, calls


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_assemblyai_success_flow(wav_1s, clock):
    created = {}

    def create(req):
        created.update(json.loads(req.content))

    def upload(req):
        assert req.headers["authorization"] == KEY
        assert req.content[:4] == b"fLaC"  # FLAC-compressed before upload
        assert req.headers["content-type"] == "application/octet-stream"

    handler, calls = make_handler(upload=upload, create=create)
    log = Recorder()
    p = AssemblyAIProvider(KEY, client=client_for(handler), max_retries=2)
    words = p.transcribe(wav_1s, "pt-BR", log=log)
    assert [(w.text, w.start, w.end) for w in words] == [("Olá,", 0.12, 0.48), ("mundo", 0.5, 0.91)]
    assert words[0].prob == pytest.approx(0.98)
    assert created == {"audio_url": "https://cdn.assemblyai.com/upload/abc", "punctuate": True, "format_text": True,
                       "language_code": "pt"}
    assert [(c.method, c.url.path) for c in calls] == [
        ("POST", "/v2/upload"), ("POST", "/v2/transcript"), ("GET", "/v2/transcript/t1"), ("GET", "/v2/transcript/t1")]
    assert all(c.headers["authorization"] == KEY for c in calls)
    assert clock["waits"] == [2.0, 2.0]  # two polls, 2 s apart
    assert sum(clock["slept"]) == pytest.approx(4.0)
    assert KEY not in log.text()
    assert not list(wav_1s.parent.glob("*.flac"))


def test_assemblyai_auto_language_uses_detection(wav_1s, clock):
    created = {}
    handler, _ = make_handler(create=lambda req: created.update(json.loads(req.content)))
    AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "auto")
    assert created["language_detection"] is True and "language_code" not in created


def test_assemblyai_401_is_auth_error_without_retry(wav_1s, clock):
    handler, calls = make_handler(upload=lambda req: httpx.Response(401, json={"error": "Invalid API key"}))
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler), max_retries=4).transcribe(wav_1s, "en")
    assert ei.value.code == "auth" and not isinstance(ei.value, NetworkError)
    assert "401" in ei.value.message and KEY not in ei.value.message
    assert len(calls) == 1 and clock["waits"] == []


def test_assemblyai_dns_failure_becomes_network_error_after_retries(wav_1s, clock):
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("[Errno 11001] getaddrinfo failed", request=request)

    log = Recorder()
    with pytest.raises(NetworkError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler), max_retries=3).transcribe(wav_1s, "en", log=log)
    assert ei.value.message == "Sem conexão com a AssemblyAI (falha de DNS). Verifique a internet ou use o Whisper local."
    assert ei.value.code == "network" and ei.value.retryable
    assert len(calls) == 4  # 1 + 3 retries
    w = clock["waits"]
    assert len(w) == 3 and 1 <= w[0] <= 1.5 and 2 <= w[1] <= 2.5 and 4 <= w[2] <= 4.5  # exponential + jitter
    assert sum(1 for lvl, _m in log.messages if lvl == "warn") == 3
    assert KEY not in log.text()


def test_assemblyai_5xx_retry_then_success(wav_1s, clock):
    statuses = [503, 502]

    def upload(req):
        if statuses:
            return httpx.Response(statuses.pop(0), text="upstream down")

    handler, calls = make_handler(upload=upload)
    log = Recorder()
    words = AssemblyAIProvider(KEY, client=client_for(handler), max_retries=4).transcribe(wav_1s, "en", log=log)
    assert len(words) == 2
    assert [c.url.path for c in calls].count("/v2/upload") == 3
    assert sum(1 for lvl, _m in log.messages if lvl == "warn") == 2


def test_assemblyai_5xx_exhausted(wav_1s, clock):
    handler, calls = make_handler(upload=lambda req: httpx.Response(500, json={"error": "boom"}))
    with pytest.raises(NetworkError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler), max_retries=2).transcribe(wav_1s, "en")
    assert ei.value.code == "server_unavailable" and "500" in ei.value.message
    assert [c.url.path for c in calls].count("/v2/upload") == 3


def test_assemblyai_429_honours_retry_after(wav_1s, clock):
    first = [True]

    def create(req):
        if first:
            first.pop()
            return httpx.Response(429, headers={"Retry-After": "3"}, json={"error": "slow down"})

    handler, _ = make_handler(create=create)
    AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en")
    assert clock["waits"][0] == pytest.approx(3.0)


def test_assemblyai_timeouts_and_poll_glitch(wav_1s, clock):
    handler, calls = make_handler(polls=[httpx.ReadTimeout("slow"), {"status": "processing"},
                                         {"status": "completed", "words": WORDS_MS}])
    words = AssemblyAIProvider(KEY, client=client_for(handler), max_retries=2).transcribe(wav_1s, "en")
    assert len(words) == 2
    calls.clear()

    def always_timeout(request):
        calls.append(request)
        raise httpx.ConnectTimeout("connect timed out", request=request)

    with pytest.raises(NetworkError) as ei:
        AssemblyAIProvider(KEY, client=client_for(always_timeout), max_retries=1).transcribe(wav_1s, "en")
    assert ei.value.code == "timeout" and len(calls) == 2


def test_assemblyai_cancel_during_poll(wav_1s, clock):
    tok = CancelToken()

    def poll(req):
        tok.cancel()
        return httpx.Response(200, json={"id": "t1", "status": "processing"})

    handler, calls = make_handler(polls=[poll])
    with pytest.raises(Cancelled):
        AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en", cancel=tok)
    assert [c.url.path for c in calls].count("/v2/transcript/t1") == 1


def test_assemblyai_remote_error_and_overall_cap(wav_1s, clock):
    handler, _ = make_handler(polls=[{"status": "error", "error": "audio too short"}])
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en")
    assert ei.value.code == "remote_error" and "audio too short" in ei.value.message
    handler, calls = make_handler(polls=[{"status": "processing"}])
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en")
    assert ei.value.code == "timeout"
    polls = [c for c in calls if c.method == "GET"]
    assert 140 <= len(polls) <= 152  # 300 s cap / 2 s


def test_assemblyai_falls_back_to_wav_when_flac_fails(wav_1s, clock, monkeypatch):
    def broken(*a, **k):
        raise FFmpegError("ffmpeg falhou")

    monkeypatch.setattr(aai, "run_ffmpeg", broken)
    seen = {}
    handler, _ = make_handler(upload=lambda req: seen.update(head=req.content[:4]))
    log = Recorder()
    AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en", log=log)
    assert seen["head"] == b"RIFF"
    assert any(lvl == "warn" for lvl, _m in log.messages)


def test_assemblyai_misc_errors(wav_1s, clock, tmp_path):
    with pytest.raises(ConfigError):
        AssemblyAIProvider("")
    handler, _ = make_handler(upload=lambda req: httpx.Response(400, json={"error": "bad audio"}))
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en")
    assert ei.value.code == "http_400" and "bad audio" in ei.value.message
    handler, _ = make_handler(upload=lambda req: httpx.Response(200, text="<html>"))
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(wav_1s, "en")
    assert ei.value.code == "bad_response"
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler)).transcribe(tmp_path / "missing.wav", "en")
    assert ei.value.code == "audio_missing"


def test_validate_key(clock):
    seen = []

    def ok(request):
        seen.append(request)
        return httpx.Response(200, json={"transcripts": []})

    assert validate_key(KEY, client=client_for(ok)) is True
    assert seen[0].url.path == "/v2/transcript" and seen[0].url.params["limit"] == "1"
    assert seen[0].headers["authorization"] == KEY
    assert validate_key(KEY, client=client_for(lambda r: httpx.Response(401, json={"error": "bad"}))) is False
    assert validate_key(KEY, client=client_for(lambda r: httpx.Response(403))) is False
    assert validate_key("  ") is False

    def dns(request):
        raise httpx.ConnectError("getaddrinfo failed", request=request)

    with pytest.raises(NetworkError) as ei:
        validate_key(KEY, client=client_for(dns))
    assert "DNS" in ei.value.message


# ---------------------------------------------------------------- R31: transcript creation is never re-POSTed blindly


def listing_of(created):
    def listing(request):
        items = [{"id": "t1", "status": "processing", "audio_url": url} for url in created]
        items.append({"id": "older", "status": "completed", "audio_url": "https://cdn.assemblyai.com/upload/old"})
        return httpx.Response(200, json={"transcripts": items})

    return listing


def creations(calls):
    return [c for c in calls if c.method == "POST" and c.url.path == "/v2/transcript"]


def test_assemblyai_create_read_timeout_after_creation_is_not_reposted(wav_1s, clock):
    created = []

    def create(req):
        created.append(json.loads(req.content)["audio_url"])
        raise httpx.ReadTimeout("response lost", request=req)  # the server created it; the answer never came

    handler, calls = make_handler(create=create, listing=listing_of(created))
    log = Recorder()
    words = AssemblyAIProvider(KEY, client=client_for(handler), max_retries=4).transcribe(wav_1s, "en", log=log)
    assert [w.text for w in words] == ["Olá,", "mundo"]
    assert len(created) == 1 and len(creations(calls)) == 1
    assert any("Verificando" in m for _l, m in log.messages)


def test_assemblyai_create_5xx_after_creation_is_not_reposted(wav_1s, clock):
    created = []

    def create(req):
        created.append(json.loads(req.content)["audio_url"])
        return httpx.Response(502, text="bad gateway")

    handler, calls = make_handler(create=create, listing=listing_of(created))
    words = AssemblyAIProvider(KEY, client=client_for(handler), max_retries=4).transcribe(wav_1s, "en")
    assert len(words) == 2 and len(created) == 1


def test_assemblyai_create_unconfirmed_fails_clearly_without_duplicate(wav_1s, clock):
    def create(req):
        raise httpx.RemoteProtocolError("server disconnected", request=req)

    handler, calls = make_handler(create=create, listing=listing_of([]))
    with pytest.raises(NetworkError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler), max_retries=4).transcribe(wav_1s, "en")
    assert len(creations(calls)) == 1
    assert "não foi reenviado" in ei.value.message and ei.value.code == "network" and ei.value.retryable
    assert len([c for c in calls if c.method == "GET" and c.url.path == "/v2/transcript"]) == 3
    handler, calls = make_handler(create=lambda req: httpx.Response(500, json={"error": "boom"}))  # lookup fails too
    with pytest.raises(NetworkError) as ei:
        AssemblyAIProvider(KEY, client=client_for(handler), max_retries=2).transcribe(wav_1s, "en")
    assert ei.value.code == "server_unavailable" and "500" in ei.value.message and len(creations(calls)) == 1


def test_assemblyai_create_connect_error_before_sending_is_retried(wav_1s, clock):
    attempts = []

    def create(req):
        attempts.append(req)
        if len(attempts) == 1:
            raise httpx.ConnectError("connection refused", request=req)

    handler, calls = make_handler(create=create)
    words = AssemblyAIProvider(KEY, client=client_for(handler), max_retries=2).transcribe(wav_1s, "en")
    assert len(words) == 2 and len(attempts) == 2


# ---------------------------------------------------------------- R28: one Whisper model in memory


def test_loading_another_whisper_model_releases_the_previous(monkeypatch):
    import gc
    import weakref

    import faster_whisper

    created = []

    class Model:  # stands in for faster_whisper.WhisperModel (third-party, heavy)
        def __init__(self, source, **kw):
            created.append(source)

    monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
    monkeypatch.setattr(lw, "_models", {})
    monkeypatch.setattr(lw, "is_cached", lambda m: True)
    monkeypatch.setattr(lw, "_device", lambda: ("cpu", "int8"))
    tiny = LocalWhisperProvider("tiny").load()
    ref = weakref.ref(tiny)
    del tiny
    base = LocalWhisperProvider("base").load()
    gc.collect()
    assert lw.loaded_models() == ["base"] and ref() is None
    assert LocalWhisperProvider("base").load() is base and len(created) == 2
    assert lw.unload_models() == 1 and lw.loaded_models() == []


@pytest.mark.slow
def test_real_whisper_switch_keeps_one_model_resident():
    import gc
    import weakref

    lw.unload_models()
    tiny = LocalWhisperProvider("tiny")
    model = tiny.load()
    ref = weakref.ref(model)
    del model
    LocalWhisperProvider("base").load()
    gc.collect()
    assert lw.loaded_models() == ["base"]
    assert ref() is None, "the tiny model is still referenced after switching to base"


# ---------------------------------------------------------------- R18 (provider side): a bad stored key never leaks


@pytest.fixture
def local_401_server():
    import http.server

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self):
            hits.append((self.command, self.path, self.headers.get("authorization")))
            length = int(self.headers.get("content-length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(401)
            self.send_header("content-length", "0")
            self.end_headers()

        do_GET = do_POST = _reply

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", hits
    finally:
        srv.shutdown()
        srv.server_close()


SECRET_PART = "0123456789abcdef"


@pytest.mark.parametrize("stored", [f"{SECRET_PART}\n{SECRET_PART}", f" {SECRET_PART}​{SECRET_PART}\xa0",
                                    f"{SECRET_PART}\r\n"])
def test_stored_key_with_pasted_junk_is_cleaned_and_never_leaks(stored, wav_1s, local_401_server):
    base, hits = local_401_server
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(stored, base_url=base, max_retries=0).transcribe(wav_1s, "en")
    assert ei.value.code == "auth" and "HTTP 401" in ei.value.message
    assert SECRET_PART not in f"{ei.value.message} {ei.value.detail}"
    assert len(hits) == 1 and hits[0][2] == "".join(stored.split()).replace("​", "")


@pytest.mark.parametrize("stored", [f"{SECRET_PART}é", f"{SECRET_PART}\x01x", "çhave-ruim"])
def test_stored_key_with_invalid_characters_fails_before_any_request(stored, wav_1s, local_401_server):
    base, hits = local_401_server
    with pytest.raises(TranscriptionError) as ei:
        AssemblyAIProvider(stored, base_url=base, max_retries=0).transcribe(wav_1s, "en")
    assert ei.value.code == "auth" and "caracteres inválidos" in ei.value.message
    assert SECRET_PART not in f"{ei.value.message} {ei.value.detail}" and hits == []
    assert validate_key(stored, client=client_for(lambda r: pytest.fail("no request expected"))) is False


# ---------------------------------------------------------------- distribuicao: modelos por usuario e GPU opcional


def test_models_download_into_this_installation(monkeypatch, tmp_path):
    import faster_whisper.utils as fwu

    assert lw.app_cache_dir() == lw.app_cache_dir().parent / "whisper"
    assert "AUTOCLIP_HOME" in __import__("os").environ and str(lw.app_cache_dir()).startswith(__import__("os").environ["AUTOCLIP_HOME"])
    seen = {}

    def fake(repo, **k):
        seen.update(k)
        return f"/fake/{repo}"

    monkeypatch.setattr(lw, "is_cached", lambda m: False)
    monkeypatch.setattr(fwu, "download_model", fake)
    lw.download_model("tiny")
    assert seen.get("cache_dir") == str(lw.app_cache_dir()), "o download vai para a pasta de dados do AutoClip"


def test_isolated_install_ignores_the_shared_hf_cache(monkeypatch, tmp_path):
    shared = tmp_path / "hf"
    snap = shared / "models--Systran--faster-whisper-tiny" / "snapshots" / "abc"
    snap.mkdir(parents=True)
    for name in ("config.json", "model.bin"):
        (snap / name).write_text("x", encoding="utf-8")
    (shared / "models--Systran--faster-whisper-tiny" / "refs").mkdir()
    (shared / "models--Systran--faster-whisper-tiny" / "refs" / "main").write_text("abc", encoding="utf-8")
    monkeypatch.setattr(lw, "_shared_cache_dir", lambda: shared)
    assert lw.cache_dir_for("tiny") == shared, "um modelo que ja existe no cache comum nao e baixado de novo"
    monkeypatch.setattr(lw, "_shared_cache_dir", lambda: None)
    assert lw.cache_dir_for("tiny") is None and not lw.is_cached("tiny")


def test_nvidia_without_cuda_libraries_falls_back_to_the_processor(monkeypatch, tmp_path):
    import faster_whisper

    monkeypatch.setattr(lw, "_cpu_only", False)
    monkeypatch.setattr(lw, "_device", lambda: ("cuda", "float16"))
    monkeypatch.setattr(lw, "is_cached", lambda m: True)
    monkeypatch.setattr(lw, "cache_dir_for", lambda m: tmp_path)
    monkeypatch.setattr(lw, "_models", {})
    made = []

    class FakeModel:
        def __init__(self, source, device, compute_type, **k):
            made.append(device)
            if device == "cuda":
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            self.device = device

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeModel)
    logs = []
    p = LocalWhisperProvider("tiny")
    model = p.load(log=lambda m, level="info": logs.append((level, m)))
    assert made == ["cuda", "cpu"] and model.device == "cpu"
    assert (p.device, p.compute_type) == ("cpu", "int8") and p.id == "whisper-tiny-int8"
    assert any(level == "warn" and "processador" in m for level, m in logs)
    assert lw._device() == ("cpu", "int8") or lw._cpu_only, "o resto da sessao nao tenta a GPU de novo"
    monkeypatch.setattr(lw, "_cpu_only", False)


def test_cuda_error_at_first_transcription_retries_on_the_processor(monkeypatch, tmp_path):
    monkeypatch.setattr(lw, "_cpu_only", False)
    monkeypatch.setattr(lw, "_device", lambda: ("cuda", "float16"))
    p = LocalWhisperProvider("tiny")
    calls = []

    def fake_transcribe(audio, language, *, cancel=None, log=None):
        calls.append(p.device)
        if p.device == "cuda":
            raise TranscriptionError("Falha na transcrição local de a.wav.", code="whisper_failed",
                                     detail="RuntimeError: cuDNN failed with status CUDNN_STATUS_NOT_INITIALIZED")
        return ["ok"]

    monkeypatch.setattr(p, "_transcribe", fake_transcribe)
    assert p.transcribe(tmp_path / "a.wav", "en") == ["ok"]
    assert calls == ["cuda", "cpu"]
    other = LocalWhisperProvider("tiny")
    monkeypatch.setattr(other, "_transcribe", lambda *a, **k: (_ for _ in ()).throw(
        TranscriptionError("x", code="whisper_failed", detail="ValueError: audio ruim")))
    with pytest.raises(TranscriptionError):
        other.transcribe(tmp_path / "a.wav", "en")  # erro que nao e da GPU nao e mascarado
    monkeypatch.setattr(lw, "_cpu_only", False)
