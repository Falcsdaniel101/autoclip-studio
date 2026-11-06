"""Transcription providers: local faster-whisper (default) and optional AssemblyAI cloud."""
from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from ..errors import ConfigError
from ..events import null_log
from ..models import AppConfig, Word

ASSEMBLYAI_SECRET = "assemblyai"


@runtime_checkable
class TranscriptionProvider(Protocol):
    id: str

    def transcribe(self, audio_16k_wav: Path, language: str, *, cancel=None, log=null_log) -> list[Word]: ...


def local_provider(cfg: AppConfig) -> TranscriptionProvider:
    from .local_whisper import LocalWhisperProvider, resolve_model

    return LocalWhisperProvider(resolve_model(cfg.whisper_model))


def release_unused_models(cfg: AppConfig) -> int:
    """Free the local Whisper models the configuration no longer uses (another model picked, or the cloud engine
    without local fallback). Returns how many were released; never imports faster-whisper just to do this."""
    import sys

    lw = sys.modules.get(__name__ + ".local_whisper")
    if lw is None:
        return 0
    keep = lw.resolve_model(cfg.whisper_model)
    if cfg.engine == "assemblyai" and not cfg.fallback_to_local:
        keep = None
    return lw.unload_except(keep)


def get_provider(cfg: AppConfig, *, log=null_log) -> TranscriptionProvider:
    if cfg.engine == "assemblyai":
        from .. import secret_store
        from .assemblyai import AssemblyAIProvider

        key = secret_store.get_secret(ASSEMBLYAI_SECRET)
        if not key:
            raise ConfigError(
                "A transcrição pela AssemblyAI está selecionada, mas nenhuma chave foi configurada. "
                "Informe sua chave nas Configurações ou use o Whisper local.",
                code="assemblyai_key_missing",
            )
        log("Transcrição: AssemblyAI (nuvem).", "debug")
        return AssemblyAIProvider(key, timeout_s=cfg.network_timeout_s, max_retries=cfg.network_max_retries)
    provider = local_provider(cfg)
    log(f"Transcrição: Whisper local ({provider.model_id}).", "debug")
    return provider


__all__ = ["TranscriptionProvider", "get_provider", "local_provider", "release_unused_models", "ASSEMBLYAI_SECRET"]
