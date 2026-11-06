"""Offline transcription with faster-whisper (CTranslate2)."""
from __future__ import annotations

import gc
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np

from ..errors import Cancelled, TranscriptionError
from ..events import null_log
from ..models import Word

MODELS = {
    "tiny": {"repo": "Systran/faster-whisper-tiny", "size_mb": 75},
    "base": {"repo": "Systran/faster-whisper-base", "size_mb": 145},
    "small": {"repo": "Systran/faster-whisper-small", "size_mb": 484},
    "medium": {"repo": "Systran/faster-whisper-medium", "size_mb": 1530},
    "large-v3-turbo": {"repo": "deepdml/faster-whisper-large-v3-turbo-ct2", "size_mb": 1620},
}
_REQUIRED_FILES = ("config.json", "model.bin")

_models: dict[tuple, object] = {}
_load_lock = threading.Lock()
_run_locks: dict[tuple, threading.Lock] = {}
_download_locks: dict[str, threading.Lock] = {}


def total_ram_gb() -> float:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return st.ullTotalPhys / (1024 ** 3)
        return 8.0
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3)
    except (AttributeError, ValueError, OSError):
        return 8.0


def resolve_model(choice: str) -> str:
    if choice in MODELS:
        return choice
    if choice in ("auto", "", None):
        return "small" if total_ram_gb() >= 12 else "base"
    return "base"


def _repo(model_id: str) -> str:
    if model_id in MODELS:
        return MODELS[model_id]["repo"]
    if "/" in model_id:
        return model_id
    raise TranscriptionError(f"Modelo Whisper desconhecido: {model_id}", code="model_unknown")


def app_cache_dir() -> Path:
    """Os modelos do Whisper DESTA instalacao: <pasta de dados>/models/whisper (cada usuario do Windows tem os seus).
    E para onde os downloads vao."""
    from ..paths import models_dir

    return models_dir() / "whisper"


def _shared_cache_dir() -> Path | None:
    """O cache comum do HuggingFace (onde versoes anteriores baixavam). So e lido: um modelo que ja esta la nao e
    baixado de novo. AUTOCLIP_WHISPER_SHARED_CACHE=0 desliga (instalacao totalmente isolada)."""
    if os.environ.get("AUTOCLIP_WHISPER_SHARED_CACHE", "1").strip() == "0":
        return None
    try:
        from huggingface_hub import constants

        return Path(constants.HF_HUB_CACHE)
    except Exception:
        return None


def _complete_in(repo: str, cache: Path) -> bool:
    from huggingface_hub import try_to_load_from_cache

    for name in _REQUIRED_FILES:
        try:
            p = try_to_load_from_cache(repo, name, cache_dir=str(cache))
        except Exception:
            return False
        if not isinstance(p, str) or not os.path.isfile(p):
            return False
    return True


def cache_dir_for(model_id: str) -> Path | None:
    """A pasta onde o modelo ja esta completo (a do AutoClip primeiro), ou None."""
    try:
        repo = _repo(model_id)
    except TranscriptionError:
        return None
    for cache in (app_cache_dir(), _shared_cache_dir()):
        if cache is not None and cache.is_dir() and _complete_in(repo, cache):
            return cache
    return None


def is_cached(model_id: str) -> bool:
    return cache_dir_for(model_id) is not None


def list_models() -> list[dict]:
    rec = resolve_model("auto")
    return [
        {"id": mid, "size_mb": info["size_mb"], "cached": is_cached(mid), "recommended": mid == rec}
        for mid, info in MODELS.items()
    ]


def _repo_cache_dir(repo: str) -> Path:
    return app_cache_dir() / ("models--" + repo.replace("/", "--"))


def _dir_bytes(p: Path) -> int:
    total = 0
    if not p.exists():
        return 0
    for root, _d, files in os.walk(p):
        for f in files:
            fp = Path(root) / f
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total


def download_model(model_id: str, *, log=null_log, cancel=None,
                   on_progress: Callable[[float], None] | None = None) -> str:
    repo = _repo(model_id)
    if cancel:
        cancel.check()
    size_mb = MODELS.get(model_id, {}).get("size_mb", 0)
    lock = _download_locks.setdefault(repo, threading.Lock())
    with lock:
        if is_cached(model_id):
            from faster_whisper.utils import download_model as fw_download

            cached = cache_dir_for(model_id)
            return fw_download(repo, local_files_only=True, cache_dir=str(cached) if cached else None)
        log(f"Baixando modelo Whisper '{model_id}' (~{size_mb} MB)…", "info")
        result: dict = {}

        def worker() -> None:
            try:
                from faster_whisper.utils import download_model as fw_download

                app_cache_dir().mkdir(parents=True, exist_ok=True)
                result["path"] = fw_download(repo, cache_dir=str(app_cache_dir()))
            except BaseException as exc:  # reported to the caller thread
                result["error"] = exc

        th = threading.Thread(target=worker, name=f"whisper-download-{model_id}", daemon=True)
        th.start()
        cache = _repo_cache_dir(repo)
        start_bytes = _dir_bytes(cache)
        last_report = 0.0
        while th.is_alive():
            th.join(0.5)
            if cancel and cancel.cancelled:
                log("Download do modelo cancelado.", "warn")
                raise Cancelled()
            if on_progress and size_mb and time.monotonic() - last_report >= 1.0:
                last_report = time.monotonic()
                done = max(0, _dir_bytes(cache) - start_bytes)
                on_progress(min(0.99, done / (size_mb * 1024 * 1024)))
        if "error" in result:
            exc = result["error"]
            if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 206:
                raise TranscriptionError(
                    f"Não foi possível salvar o modelo Whisper '{model_id}': o caminho da pasta de dados é longo demais para "
                    f"o Windows ({app_cache_dir()}).", code="model_path_too_long", detail=f"{type(exc).__name__}: {exc}",
                ) from exc
            raise TranscriptionError(
                f"Não foi possível baixar o modelo Whisper '{model_id}'. Verifique a conexão com a internet.",
                code="model_download",
                detail=f"{type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc
        if on_progress:
            on_progress(1.0)
        log(f"Modelo Whisper '{model_id}' baixado.", "success")
        return result["path"]


def _evict_except(keep: tuple | None) -> int:
    """Drop cached models other than `keep` (caller holds _load_lock). Returns how many were dropped."""
    gone = [k for k in _models if k != keep]
    for k in gone:
        del _models[k]
    if gone:
        gc.collect()
    return len(gone)


def loaded_models() -> list[str]:
    with _load_lock:
        return [k[0] for k in _models]


def unload_models() -> int:
    """Release every loaded Whisper model (e.g. when the user picks another model)."""
    with _load_lock:
        return _evict_except(None)


def unload_except(model_id: str | None) -> int:
    """Release every loaded model whose id is not `model_id` (all of them for None)."""
    with _load_lock:
        gone = [k for k in _models if k[0] != model_id]
        for k in gone:
            del _models[k]
        if gone:
            gc.collect()
        return len(gone)


_cpu_only = False  # a placa NVIDIA falhou nesta sessao: o resto roda no processador
_GPU_ERROR = re.compile(r"cuda|cublas|cudnn|cudart|nvrtc|nvidia|gpu|device", re.IGNORECASE)


def _device() -> tuple[str, str]:
    if _cpu_only:
        return "cpu", "int8"
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:
        pass
    return "cpu", "int8"


def _whisper_language(language: str | None) -> str | None:
    if not language or language.lower() == "auto":
        return None
    return language.split("-")[0].split("_")[0].lower()


class LocalWhisperProvider:
    def __init__(self, model_id: str, *, cpu_threads: int = 0):
        model_id = str(model_id or "auto")
        self.model_id = model_id if (model_id in MODELS or "/" in model_id) else resolve_model(model_id)
        self.cpu_threads = int(cpu_threads or 0)
        self.device, self.compute_type = _device()
        self.id = f"whisper-{self.model_id.replace('/', '_')}-{self.compute_type}"

    @property
    def _key(self) -> tuple:
        return (self.model_id, self.device, self.compute_type)

    def __repr__(self) -> str:
        return f"LocalWhisperProvider({self.model_id!r}, device={self.device!r}, compute={self.compute_type!r})"

    def load(self, *, log=null_log, cancel=None):
        key = self._key
        with _load_lock:
            model = _models.get(key)
            if model is not None:
                return model
        from faster_whisper import WhisperModel

        repo = _repo(self.model_id)
        if is_cached(self.model_id):
            cached = cache_dir_for(self.model_id)
            source, local_only, root = repo, True, str(cached) if cached else None
        else:
            source, local_only, root = download_model(self.model_id, log=log, cancel=cancel), True, None
        if cancel:
            cancel.check()
        with _load_lock:
            model = _models.get(key)
            if model is not None:
                return model
            # R28: at most one model stays resident. A transcription still using an evicted model keeps its own
            # reference, so the memory is released as soon as it finishes.
            if _evict_except(key):
                log("Modelo Whisper anterior descarregado da memória.", "debug")
            log(f"Carregando modelo Whisper '{self.model_id}' ({self.device}/{self.compute_type})…", "info")
            t0 = time.monotonic()
            try:
                model = WhisperModel(source, device=self.device, compute_type=self.compute_type,
                                     cpu_threads=self.cpu_threads, local_files_only=local_only, download_root=root)
            except Exception as exc:
                if self.device == "cuda":
                    self._fall_back_to_cpu(log, f"{type(exc).__name__}: {exc}", locked=True)
                    model = WhisperModel(source, device=self.device, compute_type=self.compute_type,
                                         cpu_threads=self.cpu_threads, local_files_only=local_only, download_root=root)
                    key = self._key
                    _models[key] = model
                    _run_locks.setdefault(key, threading.Lock())
                    log(f"Modelo carregado no processador em {time.monotonic() - t0:.1f} s.", "debug")
                    return model
                raise TranscriptionError(
                    f"Não foi possível carregar o modelo Whisper '{self.model_id}'.",
                    code="model_load", detail=f"{type(exc).__name__}: {exc}",
                ) from exc
            _models[key] = model
            _run_locks.setdefault(key, threading.Lock())
            log(f"Modelo carregado em {time.monotonic() - t0:.1f} s.", "debug")
            return model

    def _fall_back_to_cpu(self, log, why: str, *, locked: bool = False) -> None:
        """A placa NVIDIA existe mas o Whisper nao consegue usa-la (faltam as bibliotecas CUDA/cuDNN, driver antigo):
        a transcricao continua no processador, nesta e nas proximas, e o log diz por que."""
        global _cpu_only
        _cpu_only = True
        if locked:  # chamado de dentro do load(), que ja segura a trava
            for k in [k for k in _models if k[1] == "cuda"]:
                del _models[k]
        else:
            with _load_lock:
                for k in [k for k in _models if k[1] == "cuda"]:
                    del _models[k]
        self.device, self.compute_type = "cpu", "int8"
        self.id = f"whisper-{self.model_id.replace('/', '_')}-{self.compute_type}"
        log("A placa de vídeo NVIDIA não pôde ser usada pelo Whisper (faltam as bibliotecas CUDA no computador): "
            "a transcrição continua no processador, um pouco mais devagar.", "warn")
        log(f"Detalhe da GPU: {why[:300]}", "debug")

    def transcribe(self, audio_16k_wav, language: str, *, cancel=None, log=null_log) -> list[Word]:
        try:
            return self._transcribe(audio_16k_wav, language, cancel=cancel, log=log)
        except TranscriptionError as exc:
            # o erro da CUDA as vezes so aparece na primeira transcricao (ex.: cublas64_12.dll ausente)
            if self.device == "cuda" and exc.code == "whisper_failed" and _GPU_ERROR.search(exc.detail or ""):
                self._fall_back_to_cpu(log, exc.detail or "")
                return self._transcribe(audio_16k_wav, language, cancel=cancel, log=log)
            raise

    def _transcribe(self, audio_16k_wav, language: str, *, cancel=None, log=null_log) -> list[Word]:
        if isinstance(audio_16k_wav, np.ndarray):
            audio = audio_16k_wav
            label = "áudio"
        else:
            p = Path(audio_16k_wav)
            if not p.exists():
                raise TranscriptionError(f"Áudio para transcrição não encontrado: {p.name}", code="audio_missing")
            audio = str(p)
            label = p.name
        if cancel:
            cancel.check()
        model = self.load(log=log, cancel=cancel)
        lang = _whisper_language(language)
        lock = _run_locks.setdefault(self._key, threading.Lock())
        words: list[Word] = []
        with lock:
            if cancel:
                cancel.check()
            log(f"Transcrevendo {label} com Whisper ({self.model_id}, idioma {lang or 'auto'})…", "info")
            t0 = time.monotonic()
            try:
                segments, info = model.transcribe(
                    audio, language=lang, word_timestamps=True, vad_filter=False, beam_size=5,
                    condition_on_previous_text=False,
                )
                for seg in segments:
                    if cancel:
                        cancel.check()
                    for w in seg.words or []:
                        text = (w.word or "").strip()
                        if not text:
                            continue
                        start = float(w.start)
                        end = max(start, float(w.end))
                        words.append(Word(text, start, end, float(w.probability)))
            except Cancelled:
                raise
            except Exception as exc:
                raise TranscriptionError(
                    f"Falha na transcrição local de {label}.", code="whisper_failed",
                    detail=f"{type(exc).__name__}: {exc}",
                ) from exc
            detected = getattr(info, "language", None) or lang or "?"
            log(f"{label}: {len(words)} palavras ({detected}) em {time.monotonic() - t0:.1f} s.", "debug")
        return words
