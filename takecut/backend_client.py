"""HTTP client for the single AutoClip Studio backend process (used by the MCP server).

Finds the running backend through backend.json (takecut.backend), starts a headless one when none is running,
and calls POST /api/<method> with the session token. Never prints: stdout belongs to the MCP protocol."""
from __future__ import annotations

import logging
import threading
from typing import Any

import httpx

from .errors import ConfigError, TakeCutError

TOKEN_HEADER = "X-TakeCut-Token"
DEFAULT_TIMEOUT = 60.0
log = logging.getLogger("autoclip.mcp.backend")


class BackendUnavailable(ConfigError):
    def __init__(self, message: str, *, detail: str = ""):
        super().__init__(message, code="backend_unavailable", detail=detail, retryable=True)


class BackendCallError(TakeCutError):
    """An {ok: false} envelope returned by the backend, keeping its kind/code."""

    def __init__(self, error: dict):
        error = error if isinstance(error, dict) else {}
        super().__init__(str(error.get("message") or "Erro desconhecido no AutoClip Studio."),
                         code=str(error.get("code") or "error"), detail=str(error.get("detail") or ""),
                         retryable=bool(error.get("retryable")))
        self.kind = str(error.get("kind") or "internal")


def _backend_log() -> str:
    try:
        from .paths import logs_dir

        return str(logs_dir() / "backend.log")
    except OSError:
        return "logs\\backend.log"


def _alive(pid: Any) -> bool:
    try:
        from .backend import pid_alive

        return pid_alive(pid)
    except Exception:
        return True


class _Stale(Exception):
    """The discovered backend is gone or restarted (new token): rediscover and retry once."""


class BackendClient:
    def __init__(self, *, spawn: bool = True, timeout: float = DEFAULT_TIMEOUT, spawn_wait: float = 45.0,
                 python: str | None = None):
        self._spawn = spawn
        self._timeout = float(timeout)
        self._spawn_wait = float(spawn_wait)
        self._python = python
        self._lock = threading.Lock()
        self._info: dict | None = None
        # No keep-alive: a pooled socket to a backend that died would fail mid-request instead of at connect time.
        self._http = httpx.Client(trust_env=False, timeout=self._timeout,
                                  limits=httpx.Limits(max_keepalive_connections=0))

    @property
    def info(self) -> dict | None:
        return dict(self._info) if self._info else None

    def close(self) -> None:
        self._http.close()

    def ensure_backend(self, *, refresh: bool = False) -> dict:
        with self._lock:
            if self._info is not None and not refresh:
                return self._info
            self._info = None
            try:
                from . import backend
            except Exception as exc:  # pragma: no cover - broken install
                raise BackendUnavailable("O módulo do serviço do AutoClip Studio não pôde ser carregado.",
                                         detail=f"{type(exc).__name__}: {exc}") from exc
            try:
                info = backend.find_running()
            except Exception as exc:
                log.warning("find_running falhou: %s", exc)
                info = None
            if info is None:
                if not self._spawn:
                    raise BackendUnavailable("O AutoClip Studio não está em execução. Abra o aplicativo e tente de novo.")
                log.info("Nenhum serviço do AutoClip Studio em execução; iniciando em segundo plano.")
                try:
                    info = backend.spawn_headless(python=self._python, wait=self._spawn_wait)
                except Exception as exc:
                    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
                    raise BackendUnavailable(
                        "Não foi possível iniciar o AutoClip Studio em segundo plano. Verifique a instalação "
                        f"(log em {_backend_log()}) e tente novamente.", detail=message) from exc
            if not isinstance(info, dict) or not info.get("port") or not info.get("token"):
                raise BackendUnavailable("O serviço do AutoClip Studio respondeu com dados de conexão inválidos.")
            self._info = info
            log.info("Conectado ao AutoClip Studio (pid %s, porta %s, modo %s).", info.get("pid"), info.get("port"),
                     info.get("mode"))
            return info

    def call(self, method: str, *args: Any, timeout: float | None = None) -> Any:
        info = self.ensure_backend()
        try:
            return self._post(info, method, args, timeout)
        except _Stale as first:
            log.info("Reconectando ao AutoClip Studio (%s).", first)
            info = self.ensure_backend(refresh=True)
            try:
                return self._post(info, method, args, timeout)
            except _Stale as exc:
                raise BackendUnavailable("O AutoClip Studio não está respondendo. Tente novamente em instantes.",
                                         detail=str(exc)) from exc

    def _post(self, info: dict, method: str, args: tuple, timeout: float | None) -> Any:
        url = f"http://127.0.0.1:{int(info['port'])}/api/{method}"
        headers = {TOKEN_HEADER: str(info["token"])}
        try:
            resp = self._http.post(url, json={"args": list(args)}, headers=headers,
                                   timeout=self._timeout if timeout is None else timeout)
        except httpx.ConnectError as exc:
            # Nothing reached the server, so even a non-idempotent call is safe to retry after rediscovery.
            raise _Stale(f"conexão recusada na porta {info.get('port')}") from exc
        except httpx.TimeoutException as exc:
            raise BackendUnavailable(f"O AutoClip Studio não respondeu a tempo ({method}).", detail=str(exc)) from exc
        except httpx.HTTPError as exc:
            # The request may have reached the server: retry only if that process is gone (its state died with it).
            if not _alive(info.get("pid")):
                raise _Stale(f"o processo {info.get('pid')} do serviço terminou") from exc
            raise BackendUnavailable(f"Falha de comunicação com o AutoClip Studio ({method}).",
                                     detail=f"{type(exc).__name__}: {exc}") from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if resp.status_code == 403 and isinstance(payload, dict) and \
                (payload.get("error") or {}).get("code") == "forbidden_token":
            raise _Stale("token recusado (o serviço foi reiniciado)")
        if not isinstance(payload, dict) or "ok" not in payload:
            raise BackendUnavailable(f"Resposta inválida do AutoClip Studio (HTTP {resp.status_code}).")
        if not payload.get("ok"):
            raise BackendCallError(payload.get("error") or {})
        return payload.get("data")


__all__ = ["BackendClient", "BackendUnavailable", "BackendCallError", "TOKEN_HEADER"]
