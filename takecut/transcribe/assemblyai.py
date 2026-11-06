"""Optional cloud transcription with the user's own AssemblyAI key."""
from __future__ import annotations

import os
import random
import re
import tempfile
import time
import wave
from pathlib import Path

import httpx

from ..errors import Cancelled, ConfigError, FFmpegError, NetworkError, TranscriptionError
from ..events import null_log
from ..ffmpeg_utils import ffprobe_json, run_ffmpeg
from ..models import Word

BASE_URL = "https://api.assemblyai.com"
POLL_INTERVAL_S = 2.0
MAX_BACKOFF_S = 30.0
DNS_MESSAGE = "Sem conexão com a AssemblyAI (falha de DNS). Verifique a internet ou use o Whisper local."
CONNECT_MESSAGE = "Não foi possível conectar à AssemblyAI. Verifique a internet ou use o Whisper local."
TIMEOUT_MESSAGE = "A AssemblyAI não respondeu a tempo. Verifique a internet ou use o Whisper local."
AUTH_MESSAGE = "A chave da AssemblyAI foi recusada (HTTP {status}). Verifique a chave nas Configurações."
KEY_MESSAGE = ("A chave da AssemblyAI salva contém caracteres inválidos (acentos ou símbolos). "
               "Cole a chave novamente nas Configurações.")
_KEY_JUNK = re.compile(r"[\s​‌‍⁠﻿]+")

_sleep = time.sleep
_now = time.monotonic

_DNS_MARKERS = ("getaddrinfo", "name or service not known", "nodename nor servname", "temporary failure in name resolution",
                "no address associated", "name resolution")


def clean_key(api_key: str) -> str:
    """Pasted keys often carry spaces, line breaks or zero-width characters; those are never part of a key."""
    return _KEY_JUNK.sub("", api_key) if isinstance(api_key, str) else ""


def _key_ok(key: str) -> bool:
    return bool(key) and all(33 <= ord(c) <= 126 for c in key)


def _is_dns_error(exc: BaseException) -> bool:
    seen = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        text = f"{e!r} {e}".lower()
        if any(m in text for m in _DNS_MARKERS):
            return True
        e = e.__cause__ or e.__context__
    return False


def _wait(seconds: float, cancel) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        if cancel:
            cancel.check()
        step = min(0.2, remaining)
        _sleep(step)
        remaining -= step
    if cancel:
        cancel.check()


def _backoff(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            return max(0.5, min(MAX_BACKOFF_S, float(retry_after)))
        except ValueError:
            pass
    return min(MAX_BACKOFF_S, 2.0 ** attempt) + random.uniform(0.0, 0.5)


def _error_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])[:300]
    except ValueError:
        pass
    return (resp.text or "")[:300]


class MaybeSent(Exception):
    """A non-idempotent request failed after it may have reached the server (read timeout, dropped connection,
    5xx): retrying could create a duplicate (billed) resource."""

    def __init__(self, error: NetworkError):
        super().__init__(error.message)
        self.error = error


def _network_error(exc: BaseException) -> NetworkError:
    if isinstance(exc, httpx.TimeoutException):
        return NetworkError(TIMEOUT_MESSAGE, code="timeout", detail=type(exc).__name__)
    if _is_dns_error(exc):
        return NetworkError(DNS_MESSAGE, code="network", detail=f"{type(exc).__name__}: {exc}")
    return NetworkError(CONNECT_MESSAGE, code="network", detail=f"{type(exc).__name__}: {exc}")


def _send(client: httpx.Client, method: str, url: str, *, api_key: str, max_retries: int, cancel=None,
          log=null_log, allow_auth_failure: bool = False, idempotent: bool = True, **kw) -> httpx.Response:
    """Retries with backoff. idempotent=False only retries failures that happened before the request was sent
    (connect errors) or that the server refused without processing (429); anything else raises MaybeSent."""
    if not _key_ok(api_key):  # would fail inside httpx/h11 with the key in the exception text
        raise TranscriptionError(KEY_MESSAGE, code="auth")
    headers = dict(kw.pop("headers", None) or {})
    headers["authorization"] = api_key
    attempt = 0
    while True:
        if cancel:
            cancel.check()
        retry_after = None
        try:
            resp = client.request(method, url, headers=headers, **kw)
        except (httpx.LocalProtocolError, UnicodeEncodeError) as exc:
            # never chain/format the original: its text can contain header values (the key)
            raise TranscriptionError("Não foi possível montar a requisição para a AssemblyAI.", code="bad_request",
                                     detail=type(exc).__name__) from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError) as exc:
            err: TranscriptionError = _network_error(exc)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            err = _network_error(exc)
            if not idempotent:
                raise MaybeSent(err) from exc
        else:
            status = resp.status_code
            if status in (401, 403):
                if allow_auth_failure:
                    return resp
                raise TranscriptionError(AUTH_MESSAGE.format(status=status), code="auth")
            if status == 429 or status >= 500:
                retry_after = resp.headers.get("retry-after")
                err = NetworkError(
                    f"A AssemblyAI está indisponível no momento (HTTP {status}). Tente novamente mais tarde ou use o Whisper local.",
                    code="rate_limited" if status == 429 else "server_unavailable",
                    detail=_error_text(resp),
                )
                if status != 429 and not idempotent:
                    raise MaybeSent(err)
            elif status >= 400:
                raise TranscriptionError(
                    f"A AssemblyAI recusou a requisição (HTTP {status}): {_error_text(resp)}", code=f"http_{status}"
                )
            else:
                return resp
        if attempt >= max_retries:
            raise err
        delay = _backoff(attempt, retry_after)
        attempt += 1
        log(f"AssemblyAI: {err.message} Nova tentativa {attempt}/{max_retries} em {delay:.0f} s…", "warn")
        _wait(delay, cancel)


def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise TranscriptionError("Resposta inválida da AssemblyAI.", code="bad_response", detail=resp.text[:300]) from exc
    if not isinstance(data, dict):
        raise TranscriptionError("Resposta inválida da AssemblyAI.", code="bad_response", detail=str(data)[:300])
    return data


def _language_payload(language: str | None) -> dict:
    if not language or language.lower() == "auto":
        return {"language_detection": True}
    return {"language_code": language.split("-")[0].split("_")[0].lower()}


def _audio_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wf:
            rate = wf.getframerate()
            return wf.getnframes() / float(rate) if rate else 0.0
    except (wave.Error, EOFError, OSError):
        pass
    try:
        return float(ffprobe_json(path).get("format", {}).get("duration") or 0.0)
    except Exception:
        return 0.0


class AssemblyAIProvider:
    id = "assemblyai"

    def __init__(self, api_key: str, *, timeout_s: int = 60, max_retries: int = 4, client: httpx.Client | None = None,
                 base_url: str = BASE_URL, poll_interval_s: float = POLL_INTERVAL_S):
        if not api_key or not isinstance(api_key, str) or not clean_key(api_key):
            raise ConfigError("Chave da AssemblyAI não configurada.", code="assemblyai_key_missing")
        self._api_key = clean_key(api_key)
        self.timeout_s = max(1, int(timeout_s))
        self.max_retries = max(0, int(max_retries))
        self._client = client
        self.base_url = base_url.rstrip("/")
        self.poll_interval_s = poll_interval_s

    def __repr__(self) -> str:
        return f"AssemblyAIProvider(timeout_s={self.timeout_s}, max_retries={self.max_retries})"

    def _make_client(self) -> httpx.Client:
        return httpx.Client(timeout=httpx.Timeout(self.timeout_s, connect=min(20, self.timeout_s)), follow_redirects=True)

    def _encode_flac(self, wav: Path, out: Path, *, cancel=None, log=null_log) -> bytes:
        try:
            run_ffmpeg(["-i", str(wav), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "flac", str(out)],
                       cancel=cancel, log=log, what="Compressão FLAC", timeout=600)
            data = out.read_bytes()
            if data:
                return data
        except Cancelled:
            raise
        except (FFmpegError, ConfigError, OSError) as exc:
            log(f"Não foi possível comprimir o áudio em FLAC ({exc}); enviando WAV.", "warn")
        return wav.read_bytes()

    def transcribe(self, audio_16k_wav, language: str, *, cancel=None, log=null_log) -> list[Word]:
        wav = Path(audio_16k_wav)
        if not wav.exists():
            raise TranscriptionError(f"Áudio para transcrição não encontrado: {wav.name}", code="audio_missing")
        audio_s = _audio_seconds(wav)
        from ..paths import cache_dir

        tmp_root = cache_dir() / "tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        tmpdir = tempfile.mkdtemp(prefix="takecut_aai_", dir=str(tmp_root))
        flac = Path(tmpdir) / "audio.flac"
        client = self._client or self._make_client()
        try:
            data = self._encode_flac(wav, flac, cancel=cancel, log=log)
            return self._run(client, data, audio_s, language, wav.name, cancel=cancel, log=log)
        finally:
            if self._client is None:
                client.close()
            try:
                if flac.exists():
                    flac.unlink()
                os.rmdir(tmpdir)
            except OSError:
                pass

    def _run(self, client: httpx.Client, data: bytes, audio_s: float, language: str, label: str, *, cancel, log) -> list[Word]:
        common = dict(api_key=self._api_key, max_retries=self.max_retries, cancel=cancel, log=log)
        log(f"Enviando {label} para a AssemblyAI ({len(data) / 1048576:.1f} MB)…", "info")
        resp = _send(client, "POST", f"{self.base_url}/v2/upload", content=data,
                     headers={"content-type": "application/octet-stream"}, **common)
        upload_url = _json(resp).get("upload_url")
        if not upload_url:
            raise TranscriptionError("Resposta inválida da AssemblyAI (upload).", code="bad_response")
        payload = {"audio_url": upload_url, "punctuate": True, "format_text": True, **_language_payload(language)}
        try:
            resp = _send(client, "POST", f"{self.base_url}/v2/transcript", json=payload, idempotent=False, **common)
            job = _json(resp)
        except MaybeSent as ms:
            # R31: creating a transcript is billed; never re-POST blindly. Look for the one we may have created.
            log(f"AssemblyAI: {ms.error.message} Verificando se a transcrição já foi criada…", "warn")
            found = self._find_transcript(client, upload_url, common)
            if found is None:
                raise NetworkError(f"{ms.error.message} O pedido de transcrição não foi reenviado para evitar uma "
                                   "cobrança duplicada.", code=ms.error.code, detail=ms.error.detail) from None
            job = {"id": found, "status": None}
        tid = job.get("id")
        if not tid:
            raise TranscriptionError("Resposta inválida da AssemblyAI (transcrição).", code="bad_response")
        log(f"AssemblyAI: transcrevendo {label}…", "info")
        deadline = _now() + max(300.0, 4.0 * audio_s)
        status = job.get("status")
        while status not in ("completed", "error"):
            if _now() > deadline:
                raise TranscriptionError("A transcrição na AssemblyAI demorou demais e foi interrompida.", code="timeout",
                                         retryable=True)
            _wait(self.poll_interval_s, cancel)
            job = _json(_send(client, "GET", f"{self.base_url}/v2/transcript/{tid}", **common))
            status = job.get("status")
        if status == "error":
            raise TranscriptionError(f"A AssemblyAI não conseguiu transcrever o áudio: {job.get('error') or 'erro desconhecido'}",
                                     code="remote_error", detail=str(job.get("error") or ""))
        words: list[Word] = []
        for w in job.get("words") or []:
            text = str(w.get("text") or "").strip()
            if not text or w.get("start") is None or w.get("end") is None:
                continue
            start = float(w["start"]) / 1000.0
            end = max(start, float(w["end"]) / 1000.0)
            words.append(Word(text, start, end, float(w.get("confidence", 1.0) or 0.0)))
        words.sort(key=lambda x: (x.start, x.end))
        log(f"AssemblyAI: {label}: {len(words)} palavras.", "debug")
        return words

    def _find_transcript(self, client: httpx.Client, audio_url: str, common: dict, attempts: int = 3) -> str | None:
        """Id of a recent transcript created for `audio_url` (unique per upload), or None."""
        for i in range(attempts):
            if i:
                _wait(self.poll_interval_s, common.get("cancel"))
            try:
                data = _json(_send(client, "GET", f"{self.base_url}/v2/transcript", params={"limit": 50}, **common))
            except TranscriptionError:
                return None
            for item in data.get("transcripts") or []:
                if isinstance(item, dict) and item.get("audio_url") == audio_url and item.get("id"):
                    return str(item["id"])
        return None


def validate_key(api_key: str, timeout_s: int = 20, *, client: httpx.Client | None = None) -> bool:
    key = clean_key(api_key)
    if not _key_ok(key):
        return False
    own = client is None
    c = client or httpx.Client(timeout=httpx.Timeout(timeout_s, connect=min(15, timeout_s)), follow_redirects=True)
    try:
        resp = _send(c, "GET", f"{BASE_URL}/v2/transcript", params={"limit": 1}, api_key=key,
                     max_retries=1, allow_auth_failure=True)
    finally:
        if own:
            c.close()
    return resp.status_code == 200
