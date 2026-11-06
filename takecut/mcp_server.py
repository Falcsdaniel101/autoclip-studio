"""AutoClip Studio MCP server (stdio). Every tool talks to the single backend process over its authenticated local
HTTP API (takecut.backend_client); no editing logic lives here, only validation, path security and formatting.
stdout is the protocol channel: nothing in this module prints; logs go to stderr and logs_dir()/mcp.log."""
from __future__ import annotations

import argparse
import base64
import copy
import functools
import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.tools import Tool
from mcp_types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import APP_NAME, __version__
from .backend_client import BackendClient
from .errors import InputError, TakeCutError
from .models import (ARROW_MODES, ARROW_STYLES, CASES, CUT_PRESETS, DURATION_MODES, ENCODERS, FIT_MODES, HIGHLIGHT_MODES,
                     LANGUAGE_RE, NOISE_STRENGTHS, ORIENTATIONS, QUALITIES, RESOLUTIONS, SAFE_ZONE_PLATFORMS,
                     TRANSITIONS, WHISPER_MODELS, MAX_EMPHASIS_WORD_LEN, MAX_EMPHASIS_WORDS, FolderItem, Settings,
                     deep_merge, parse_time_ranges)

SERVER_NAME = "autoclip-studio"
log = logging.getLogger("autoclip.mcp")

JOB_STATES = ("queued", "running", "done", "failed", "cancelled")
ACTIVE_STATES = ("queued", "running")
FINAL_STATES = ("done", "failed", "cancelled")
APP_PATCH_KEYS = ("engine", "whisper_model", "fallback_to_local", "word_alignment", "output_dir", "ui_language", "keep_cache",
                  "max_parallel_jobs", "network_timeout_s", "network_max_retries", "capcut_auto")
APP_FORBIDDEN_KEYS = ("ffmpeg_path", "deepfilter_path", "mcp_allowed_roots", "capcut_mcp_path", "capcut_template")
GLOBAL_ALIASES = {"", "global", "(global)"}
_RESERVED_DEVICES = {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"com{i}" for i in range(10)),
                     *(f"lpt{i}" for i in range(10))}
PREVIEW_TIMEOUT = 180.0
POLL_INTERVAL = 0.4
RECURSIVE_MAX_DEPTH = 4
RECURSIVE_MAX_DIRS = 2000
RECURSIVE_MAX_FOLDERS = 200

try:
    from .captions import CAPTION_STYLES as _STYLES

    CAPTION_STYLE_IDS: tuple[str, ...] = tuple(_STYLES) or ("tiktok",)
except Exception:  # pragma: no cover - captions module unavailable
    CAPTION_STYLE_IDS = ("tiktok", "karaoke", "box", "word", "classic")

# ------------------------------------------------------------------ input schemas (settings patches)

HEX = r"^#[0-9A-Fa-f]{6}$"
Hex = Annotated[Optional[str], Field(pattern=HEX, description="Cor hexadecimal #RRGGBB.")]


def _f(lo: float, hi: float, desc: str) -> Any:
    return Field(default=None, ge=lo, le=hi, description=desc)


class _Patch(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BoxPatch(_Patch):
    x: Optional[float] = _f(0, 1, "Centro horizontal (0 = borda esquerda, 1 = borda direita).")
    y: Optional[float] = _f(0, 1, "Centro vertical (0 = topo, 1 = base).")
    w: Optional[float] = _f(0.1, 1.0, "Largura da caixa (fração da largura do vídeo; na seta, fração do lado menor).")
    scale: Optional[float] = _f(0.3, 3.0, "Multiplicador de tamanho.")


class FormatPatch(_Patch):
    orientation: Optional[Literal[ORIENTATIONS]] = Field(None, description="vertical = 9:16 (TikTok/Reels/Shorts); horizontal = 16:9.")
    fit_mode: Optional[Literal[FIT_MODES]] = Field(None, description="Encaixe de vídeos com outra proporção: blur = fundo desfocado, pad = barras, crop = cortar.")
    pad_color: Hex = None
    resolution: Optional[Literal[RESOLUTIONS]] = None
    fps: Optional[int] = _f(24, 60, "Quadros por segundo do vídeo final.")


class AudioPatch(_Patch):
    language: Optional[str] = Field(None, pattern=r"^(auto|[a-z]{2,3}(-[A-Za-z]{2})?)$",
                                    description="Idioma da fala para a transcrição: auto, pt, pt-BR, en, es, fr, de, it, ja...")
    noise_reduction: Optional[bool] = Field(None, description="Redução de ruído (só o áudio é tratado).")
    noise_strength: Optional[Literal[NOISE_STRENGTHS]] = None
    normalize_loudness: Optional[bool] = Field(None, description="Normalizar volume (-14 LUFS).")


class CaptionsPatch(_Patch):
    enabled: Optional[bool] = None
    style: Optional[Literal[CAPTION_STYLE_IDS]] = Field(None, description="Estilo das legendas.")
    font: Optional[str] = Field(None, max_length=120, description="Família de fonte instalada; vazio = fonte do estilo.")
    text_color: Hex = None
    highlight_color: Hex = None
    highlight_mode: Optional[Literal[HIGHLIGHT_MODES]] = Field(None, description='"" = padrão do estilo; active = palavra ativa; every3 = a cada 3 palavras; none.')
    stroke: Optional[int] = _f(0, 15, "Contorno em px (referência 1080 px).")
    stroke_color: Hex = None
    size: Optional[float] = _f(0.4, 2.0, "Multiplicador do tamanho do estilo.")
    case: Optional[Literal[CASES]] = Field(None, description="upper = MAIÚSCULAS, lower, title, none = original.")
    max_words: Optional[int] = _f(0, 12, "Palavras por legenda (0 = padrão do estilo).")
    position: Optional[BoxPatch] = None
    safe_zone: Optional[Literal[SAFE_ZONE_PLATFORMS]] = Field(None, description="Zona segura verificada na pré-visualização.")
    emphasis_font: Optional[str] = Field(None, max_length=120, description=(
        "Estilos com destaque (editorial): família da fonte das palavras em destaque (usa a versão itálica dela); "
        'vazio = fonte do estilo. Ex.: "Cormorant Garamond".'))
    emphasis_words: Optional[list[Annotated[str, Field(max_length=MAX_EMPHASIS_WORD_LEN)]]] = Field(
        None, max_length=MAX_EMPHASIS_WORDS, description=(
            "Estilos com destaque: palavras (ou expressões) sempre mostradas na fonte de destaque; maiúsculas, acentos "
            "e pontuação são ignorados. Lista inteira (substitui a anterior); [] = nenhuma. Também vale por pasta "
            "(set_folder_settings)."))
    emphasis_auto: Optional[bool] = Field(None, description=(
        "Estilos com destaque: true = o app escolhe palavras de destaque automaticamente (somadas às de "
        "emphasis_words); false = só as palavras de emphasis_words."))
    reveal_ms: Optional[int] = _f(0, 600, "Duração (ms) do fade de cada palavra nos estilos com revelação "
                                         "(editorial, bold_reveal): 0 = padrão do estilo (100 ms); 30..600.")
    one_word: Optional[bool] = Field(None, description="true = só a palavra falada aparece, trocada palavra por palavra "
                                                       "(em vez de revelar a frase aos poucos).")


class HeadlinePatch(_Patch):
    enabled: Optional[bool] = None
    text: Optional[str] = Field(None, max_length=500, description="Texto do título (\\n = quebra de linha; emojis permitidos).")
    text_color: Hex = None
    bg_color: Optional[str] = Field(None, pattern=r"^(#[0-9A-Fa-f]{6})?$", description='Cor do fundo; "" = sem fundo.')
    font: Optional[str] = Field(None, max_length=120)
    size: Optional[float] = _f(0.4, 2.5, "Multiplicador de tamanho.")
    position: Optional[BoxPatch] = None
    duration_mode: Optional[Literal[DURATION_MODES]] = Field(None, description="entire = vídeo inteiro; first = primeiros N s; custom = início/fim.")
    first_seconds: Optional[float] = _f(0.5, 600, "N segundos do modo first.")
    custom_start: Optional[float] = _f(0, 36000, "Início (s) do modo custom.")
    custom_end: Optional[float] = _f(0, 36000, "Fim (s) do modo custom.")


class CutPatch(_Patch):
    preset: Optional[Literal[CUT_PRESETS]] = Field(None, description="Corte de pausas: aggressive = mais cortes; conservative = menos; off = sem cortes; custom = parâmetros abaixo.")
    vad_threshold: Optional[float] = _f(0.1, 0.95, "Sensibilidade (custom).")
    min_silence_ms: Optional[int] = _f(100, 5000, "Silêncio mínimo para cortar (custom).")
    speech_pad_ms: Optional[int] = _f(0, 1000, "Margem mantida em volta da fala (custom).")
    min_segment_ms: Optional[int] = _f(0, 2000, "Trecho mínimo mantido (custom).")
    keep_unmatched_speech: Optional[bool] = None
    preserve_visual: Optional[bool] = Field(
        None, description="Não cortar pausas que mostram uma tela com texto/logo ou uma imagem parada (padrão: true).")


class TransitionsPatch(_Patch):
    order: Optional[list[Literal[TRANSITIONS]]] = Field(None, min_length=1, max_length=len(TRANSITIONS),
                                                         description="Transições em rotação entre os takes (cut = corte seco).")
    duration: Optional[float] = _f(0.1, 1.5, "Duração de cada transição (s).")


class ArrowPatch(_Patch):
    enabled: Optional[bool] = None
    mode: Optional[Literal[ARROW_MODES]] = Field(None, description="entire = vídeo inteiro; first/last = primeiros/últimos N s; custom = intervalos.")
    first_seconds: Optional[float] = _f(0.5, 600, "N do modo first.")
    last_seconds: Optional[float] = _f(0.5, 600, "N do modo last.")
    custom_ranges: Optional[str | list[list[float]]] = Field(
        None, description='Intervalos do modo custom em segundos do vídeo final: "5-10, 25-30" ou [[5,10],[25,30]].')
    color: Hex = None
    label: Optional[str] = Field(None, max_length=40, description='Texto do botão pulsante acima da seta (ex.: "COMMENT YES"); vazio = só a seta.')
    style: Optional[Literal[ARROW_STYLES]] = Field(None, description="Estilo do balão: pill (pílula), box (caixa), bubble (balão de fala), outline (contorno).")
    pulse_speed: Optional[float] = _f(0.3, 4.0, "Pulsos por segundo do balão.")
    position: Optional[BoxPatch] = None

    @field_validator("custom_ranges")
    @classmethod
    def _ranges(cls, v: Any) -> Any:
        return None if v is None else parse_time_ranges(v)


class ExportPatch(_Patch):
    speed: Optional[float] = _f(1.0, 2.0, "Velocidade (1.0 = normal; o tom da voz é preservado).")
    encoder: Optional[Literal[ENCODERS]] = None
    quality: Optional[Literal[QUALITIES]] = None


class SettingsPatch(_Patch):
    """Alteração parcial das configurações de edição (só os campos enviados mudam)."""

    format: Optional[FormatPatch] = None
    audio: Optional[AudioPatch] = None
    captions: Optional[CaptionsPatch] = None
    headline: Optional[HeadlinePatch] = None
    cut: Optional[CutPatch] = None
    transitions: Optional[TransitionsPatch] = None
    arrow: Optional[ArrowPatch] = None
    export: Optional[ExportPatch] = None


class AppPatch(_Patch):
    """Preferências do aplicativo alteráveis pelo MCP."""

    engine: Optional[Literal["whisper", "assemblyai"]] = Field(None, description="Transcrição: whisper (local, grátis) ou assemblyai (nuvem, exige chave já salva no app).")
    whisper_model: Optional[Literal[WHISPER_MODELS]] = None
    fallback_to_local: Optional[bool] = Field(None, description="Usar o Whisper local se a nuvem falhar.")
    word_alignment: Optional[bool] = Field(None, description="Sincronia precisa das legendas: realinha cada palavra ao áudio (inglês).")
    output_dir: Optional[str] = Field(None, max_length=1000, description='Pasta de saída (deve existir e ficar dentro das pastas permitidas); "" = padrão.')
    ui_language: Optional[Literal["pt-BR", "en"]] = None
    keep_cache: Optional[bool] = None
    max_parallel_jobs: Optional[int] = _f(0, 8, "Vídeos processados ao mesmo tempo (0 = automático).")
    network_timeout_s: Optional[int] = _f(5, 600, "Tempo limite de rede (s).")
    network_max_retries: Optional[int] = _f(0, 10, "Tentativas de rede.")
    capcut_auto: Optional[bool] = Field(None, description="Preparar automaticamente um projeto editável do CapCut após "
                                                          "cada vídeo concluído (opcional; não afeta a exportação).")

    @model_validator(mode="before")
    @classmethod
    def _only_allowed(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = [k for k in data if k in APP_FORBIDDEN_KEYS]
            if forbidden:
                raise ValueError(f"{', '.join(forbidden)} não pode(m) ser alterado(s) pelo MCP por segurança; "
                                 "altere no aplicativo (Configurações).")
            unknown = [k for k in data if k not in APP_PATCH_KEYS]
            if unknown:
                raise ValueError(f"Chave(s) desconhecida(s) em app_patch: {', '.join(map(str, unknown))}. "
                                 f"Permitidas: {', '.join(APP_PATCH_KEYS)}.")
        return data


def patch_dict(model: BaseModel | None) -> dict:
    return model.model_dump(exclude_unset=True, exclude_none=True) if model is not None else {}


# ------------------------------------------------------------------ path security


def _err(message: str, code: str) -> InputError:
    return InputError(message, code=code)


def _normcase_real(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def _within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _is_unc_or_device(p: str) -> bool:
    return p.startswith(("\\\\", "//", "\\/", "/\\")) or p.lower().startswith(("\\??\\", "\\\\?\\", "\\\\.\\"))


def allowed_roots(app_config: dict | None) -> list[str]:
    raw = (app_config or {}).get("mcp_allowed_roots") or []
    raw = [r for r in raw if isinstance(r, str) and r.strip()] if isinstance(raw, list) else []
    if not raw:
        raw = [str(Path.home())]
    roots: list[str] = []
    for r in raw:
        p = os.path.expanduser(r.strip().strip('"'))
        if not os.path.isabs(p) or _is_unc_or_device(p):
            continue
        real = os.path.realpath(p)
        if _is_unc_or_device(real) or not os.path.isdir(real):
            continue
        key = os.path.normcase(real)
        if key not in roots:
            roots.append(key)
    return roots


def check_path(raw: Any, roots: list[str], *, must_exist: bool = True, kind: str = "dir") -> str:
    """Validate a model-supplied path and return its resolved real path. kind: "dir" | "any"."""
    if not isinstance(raw, str) or not raw.strip():
        raise _err("Informe um caminho.", "invalid_path")
    s = raw.strip().strip('"').strip("'").strip()
    if "\x00" in s or len(s) > 1000:
        raise _err("Caminho inválido.", "invalid_path")
    if _is_unc_or_device(s):
        raise _err("Caminhos de rede (\\\\servidor\\...) ou de dispositivo (\\\\?\\, \\\\.\\) não são permitidos.",
                   "path_unc")
    if s.startswith("~"):
        s = os.path.expanduser(s)
    parts = [p for p in re.split(r"[\\/]+", s) if p]
    if any(p.strip() == ".." for p in parts):
        raise _err("Caminhos com \"..\" não são permitidos; use o caminho absoluto da pasta.", "path_traversal")
    if os.name == "nt":
        if not re.match(r"^[A-Za-z]:[\\/]", s):
            raise _err("Use um caminho absoluto, ex.: C:\\Users\\voce\\Videos\\Aula 1", "path_not_absolute")
        if ":" in s[2:]:
            raise _err("Caminho inválido (\":\" fora da letra da unidade).", "invalid_path")
        for comp in parts[1:]:
            if comp.split(".")[0].strip().lower() in _RESERVED_DEVICES or comp.endswith((" ", ".")) and comp.strip(". "):
                raise _err(f"Nome reservado ou inválido no caminho: \"{comp}\".", "invalid_path")
    elif not os.path.isabs(s):
        raise _err("Use um caminho absoluto.", "path_not_absolute")
    real = os.path.realpath(s)
    if _is_unc_or_device(real):
        raise _err("O caminho aponta para um local de rede ou dispositivo, o que não é permitido.", "path_unc")
    key = os.path.normcase(real)
    if not roots:
        raise _err("Nenhuma pasta permitida para o MCP está configurada (mcp_allowed_roots).", "path_not_allowed")
    if not any(_within(key, r) for r in roots):
        raise _err(f"Por segurança, o MCP só acessa pastas dentro de: {'; '.join(roots)}. \"{real}\" está fora delas "
                   "(ajuste mcp_allowed_roots no app_config.json do AutoClip Studio).", "path_not_allowed")
    if must_exist and not os.path.exists(real):
        raise _err(f"Caminho não encontrado: {real}", "not_found")
    if must_exist and kind == "dir" and not os.path.isdir(real):
        raise _err(f"O caminho não é uma pasta: {real}", "not_a_folder")
    return real


def looks_like_path(s: str) -> bool:
    return bool(re.search(r"[\\/]", s)) or bool(re.match(r"^[A-Za-z]:", s)) or s.startswith("~")


# ------------------------------------------------------------------ result helpers


def error_result(err: dict) -> CallToolResult:
    err = {k: err.get(k) for k in ("kind", "code", "message", "detail", "retryable")}
    if isinstance(err.get("detail"), str) and len(err["detail"]) > 1500:
        err["detail"] = err["detail"][-1500:]
    text = f"Erro ({err.get('kind')}/{err.get('code')}): {err.get('message')}"
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content={"ok": False, "error": err},
                          is_error=True)


def guarded(fn: Callable) -> Callable:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        try:
            result = fn(*args, **kwargs)
            log.info("%s ok (%.0f ms)", fn.__name__, (time.monotonic() - started) * 1000)
            return result
        except TakeCutError as exc:
            log.info("%s falhou: %s/%s %s", fn.__name__, exc.kind, exc.code, exc.message)
            return error_result(exc.to_dict())
        except Exception as exc:
            log.exception("%s: erro inesperado", fn.__name__)
            return error_result({"kind": "internal", "code": type(exc).__name__,
                                 "message": "Erro interno no servidor MCP do AutoClip Studio (veja mcp.log).",
                                 "detail": f"{type(exc).__name__}: {exc}", "retryable": False})

    return wrapper


def _num_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(a)))
    if isinstance(a, str) and isinstance(b, str) and a.startswith("#"):
        return a.casefold() == b.casefold()
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_num_eq(x, y) for x, y in zip(a, b))
    return a == b


def adjustments(requested: dict, applied: dict, prefix: str = "") -> list[str]:
    """Leaf values of a patch that the app clamped or normalized differently from what was asked."""
    out: list[str] = []
    for k, v in (requested or {}).items():
        path = f"{prefix}{k}"
        got = applied.get(k) if isinstance(applied, dict) else None
        if isinstance(v, dict):
            out += adjustments(v, got if isinstance(got, dict) else {}, path + ".")
        elif not _num_eq(v, got):
            out.append(f"{path}: pedido {json.dumps(v, ensure_ascii=False)}, aplicado {json.dumps(got, ensure_ascii=False)}")
    return out


def job_view(j: dict, *, detail: bool = False) -> dict:
    keys = ["id", "name", "folder", "state", "stage", "progress", "message", "output", "created", "started", "finished",
            "elapsed", "profile", "language", "headline_text"]
    v = {k: j.get(k) for k in keys if k in j}
    try:
        v["progress_percent"] = int(round(float(j.get("progress") or 0) * 100))
    except (TypeError, ValueError):
        v["progress_percent"] = 0
    err = j.get("error")
    if isinstance(err, dict):
        e = {k: err.get(k) for k in ("kind", "code", "message", "retryable", "stage") if k in err}
        if detail and err.get("detail"):
            e["detail"] = str(err["detail"])[-1500:]
        v["error"] = e
    else:
        v["error"] = None
    warnings = j.get("warnings") or []
    v["warnings"] = warnings if detail else warnings[:5]
    if not detail and len(warnings) > 5:
        v["warnings_total"] = len(warnings)
    if detail:
        for k in ("report", "log", "stats"):
            if k in j:
                v[k] = j.get(k)
    v["capcut"] = capcut_view(j.get("capcut"), detail=detail)
    return v


def capcut_view(cc: Any, *, detail: bool = False) -> dict | None:
    """The optional CapCut project of a done job: state + project name (+ reason/differences/counts in detail)."""
    if not isinstance(cc, dict):
        return None
    keys = ["state", "project", "message", "reason", "error"] + (["differences", "counts", "folder"] if detail else [])
    return {k: cc.get(k) for k in keys if cc.get(k) not in (None, "", [])}


def _last_job(j: dict | None) -> dict | None:
    if not j:
        return None
    out = {k: j.get(k) for k in ("id", "state", "output", "finished")}
    out["error"] = (j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else None
    return out


def settings_summary(s: dict) -> dict:
    s = Settings.from_dict(s).to_dict()
    arrow = s["arrow"]
    return {
        "orientation": s["format"]["orientation"],
        "resolution": s["format"]["resolution"],
        "language": s["audio"]["language"],
        "noise_reduction": s["audio"]["noise_strength"] if s["audio"]["noise_reduction"] else "off",
        "captions": s["captions"]["style"] if s["captions"]["enabled"] else "off",
        "headline": (s["headline"]["text"] or "(sem texto)") if s["headline"]["enabled"] else "off",
        "arrow": arrow["mode"] if arrow["enabled"] else "off",
        "cut": s["cut"]["preset"],
        "transitions": s["transitions"]["order"],
        "speed": s["export"]["speed"],
        "quality": s["export"]["quality"],
    }


# ------------------------------------------------------------------ service (tool logic)


class Service:
    def __init__(self, client: BackendClient | None = None):
        self._client = client
        self._client_lock = threading.Lock()

    @property
    def client(self) -> BackendClient:
        with self._client_lock:
            if self._client is None:
                self._client = BackendClient()
            return self._client

    def call(self, method: str, *args: Any, timeout: float | None = None) -> Any:
        return self.client.call(method, *args, timeout=timeout)

    # -------------------------------------------------------------- shared lookups

    def state(self) -> dict:
        st = self.call("get_state")
        if not isinstance(st, dict):
            raise TakeCutError("Resposta inesperada do AutoClip Studio (get_state).", code="bad_response")
        return st

    @staticmethod
    def roots(st: dict) -> list[str]:
        return allowed_roots(st.get("app_config"))

    def profile_settings(self, name: str, cache: dict | None = None) -> dict:
        if cache is not None and name in cache:
            return cache[name]
        data = self.call("get_profile", name)
        data = data.get("settings", data) if isinstance(data, dict) and isinstance(data.get("settings"), dict) else data
        if cache is not None:
            cache[name] = data
        return data

    def resolve_profile_name(self, name: str, st: dict) -> str:
        n = (name or "").strip()
        names = st.get("profiles") or self.call("list_profiles") or []
        for p in names:
            if p.casefold() == n.casefold():
                return p
        raise _err(f"Perfil \"{n}\" não encontrado. Perfis: {', '.join(names) or '(nenhum)'}.", "profile_not_found")

    @staticmethod
    def _folder_name(f: dict) -> str:
        return str(f.get("name") or os.path.basename(str(f.get("path", "")).rstrip("\\/")))

    def resolve_folder(self, ident: Any, st: dict, *, require_roots: bool = True) -> dict:
        if not isinstance(ident, str) or not ident.strip():
            raise _err("Informe a pasta (caminho completo ou nome).", "invalid_folder")
        ident = ident.strip().strip('"').strip()
        folders = st.get("folders") or []
        roots = self.roots(st)
        if looks_like_path(ident):
            if require_roots:
                real = check_path(ident, roots, must_exist=False)
                keys = {os.path.normcase(real)}
            else:
                if _is_unc_or_device(ident) or "\x00" in ident:
                    raise _err("Caminho inválido.", "invalid_path")
                keys = set()
            if os.path.isabs(os.path.expanduser(ident)):
                keys.add(os.path.normcase(os.path.abspath(os.path.expanduser(ident))))
            for f in folders:
                p = str(f.get("path", ""))
                if os.path.normcase(os.path.abspath(p)) in keys or _normcase_real(p) in keys:
                    if require_roots:
                        check_path(p, roots, must_exist=False)
                    return f
            raise _err(f"A pasta \"{ident}\" não está na lista do AutoClip Studio. Use add_video_folder primeiro.",
                       "folder_not_listed")
        matches = [f for f in folders if self._folder_name(f).casefold() == ident.casefold()]
        if not matches:
            names = ", ".join(self._folder_name(f) for f in folders) or "(lista vazia)"
            raise _err(f"Nenhuma pasta chamada \"{ident}\" na lista. Pastas: {names}.", "folder_not_listed")
        if len(matches) > 1:
            paths = "; ".join(str(f.get("path")) for f in matches)
            raise _err(f"Há {len(matches)} pastas chamadas \"{ident}\": {paths}. Informe o caminho completo.",
                       "folder_ambiguous")
        f = matches[0]
        if require_roots:
            check_path(str(f.get("path")), roots, must_exist=False)
        return f

    def folder_views(self, st: dict) -> list[dict]:
        roots = self.roots(st)
        global_lang = ((st.get("settings") or {}).get("audio") or {}).get("language", "")
        cache: dict = {}
        jobs = st.get("jobs") or []
        out = []
        for f in st.get("folders") or []:
            path = str(f.get("path", ""))
            key = os.path.normcase(os.path.abspath(path))
            mine = [j for j in jobs if os.path.normcase(os.path.abspath(str(j.get("folder", "")))) == key]
            mine.sort(key=lambda j: j.get("created") or 0, reverse=True)
            active = next((j for j in mine if j.get("state") in ACTIVE_STATES), None)
            last = next((j for j in mine if j.get("state") in FINAL_STATES), None)
            profile = f.get("profile") or ""
            lang = f.get("effective_language")
            if f.get("language"):
                source = "pasta"
            elif profile and not f.get("profile_missing"):
                source = "perfil"
            else:
                source = "global" if not profile else "global (perfil ausente)"
            if lang is None:
                lang = f.get("language") or global_lang
                if source == "perfil":
                    try:
                        lang = (self.profile_settings(profile, cache).get("audio") or {}).get("language", global_lang)
                    except TakeCutError:
                        pass
            try:
                inside = any(_within(_normcase_real(path), r) for r in roots)
            except (OSError, ValueError):
                inside = False
            takes = f.get("takes") or 0
            status = f.get("status") or ("ok" if takes else "empty")
            out.append({
                "name": self._folder_name(f),
                "path": path,
                "takes": takes,
                "status": status,
                "error": None if takes else f.get("error"),
                "processable": bool(takes),
                "profile": profile or "Global",
                "language": {"effective": lang, "folder_override": f.get("language") or "", "source": source},
                "headline_override": f.get("headline_text"),
                "overrides": f.get("overrides") or {},
                "inside_allowed_roots": inside,
                "active_job": job_view(active) if active else (f.get("active_job") or None),
                "last_job": _last_job(last),
            })
        return out

    def folder_view(self, path: str) -> dict:
        st = self.state()
        key = os.path.normcase(os.path.abspath(path))
        for v in self.folder_views(st):
            if os.path.normcase(os.path.abspath(v["path"])) == key:
                return v
        raise _err("A pasta não está mais na lista.", "folder_not_listed")

    # -------------------------------------------------------------- inspection

    def get_app_status(self) -> dict:
        status = self.call("get_app_status")
        st = self.state()
        info = self.client.info or {}
        out = dict(status) if isinstance(status, dict) else {"status": status}
        out["mcp"] = {"server": SERVER_NAME, "version": __version__, "backend_pid": info.get("pid"),
                      "backend_port": info.get("port"), "allowed_roots": self.roots(st)}
        return out

    def get_app_settings(self) -> dict:
        st = self.state()
        cfg = dict(st.get("app_config") or {})
        try:
            key = self.call("api_key_status", "assemblyai") or {}
        except TakeCutError:
            key = {}
        return {
            "settings": st.get("settings"),
            "app_config": cfg,
            "assemblyai_key": {"configured": bool(key.get("configured")), "masked": key.get("masked")},
            "output_dir": st.get("output_dir"),
            "allowed_roots": self.roots(st),
            "not_settable_via_mcp": list(APP_FORBIDDEN_KEYS),
            "profiles": st.get("profiles") or [],
            "folders": [{"name": v["name"], "path": v["path"], "takes": v["takes"], "profile": v["profile"],
                         "language": v["language"]["effective"], "has_overrides": bool(v["overrides"]),
                         "processable": v["processable"]} for v in self.folder_views(st)],
        }

    def list_profiles(self) -> dict:
        st = self.state()
        names = st.get("profiles") or self.call("list_profiles") or []
        views = self.folder_views(st)
        profiles = []
        for n in names:
            try:
                summary = settings_summary(self.profile_settings(n))
            except TakeCutError as exc:
                summary = {"error": exc.message}
            profiles.append({"name": n, "summary": summary,
                             "folders_using": [v["name"] for v in views if v["profile"] == n]})
        return {"global": settings_summary(st.get("settings") or {}), "profiles": profiles}

    def list_video_folders(self) -> dict:
        st = self.state()
        views = self.folder_views(st)
        return {"folders": views, "total": len(views), "processable": sum(1 for v in views if v["processable"]),
                "output_dir": st.get("output_dir")}

    def list_jobs(self, state: str | None, limit: int) -> dict:
        jobs = self.call("list_jobs", state, limit) or []
        return {"jobs": [job_view(j) for j in jobs], "count": len(jobs)}

    def get_job_status(self, job_id: str, wait_seconds: float) -> dict:
        job = self.call("get_job", job_id)
        first = (job.get("state"), job.get("stage"))
        deadline = time.monotonic() + max(0.0, min(30.0, float(wait_seconds)))
        changed = False
        while job.get("state") not in FINAL_STATES and time.monotonic() < deadline:
            time.sleep(min(POLL_INTERVAL, max(0.0, deadline - time.monotonic())))
            job = self.call("get_job", job_id)
            if (job.get("state"), job.get("stage")) != first:
                changed = True
                break
        out = job_view(job, detail=True)
        out["changed"] = changed
        out["final"] = job.get("state") in FINAL_STATES
        return out

    def get_job_logs(self, job_id: str, tail: int) -> dict:
        return self.call("get_job_logs", job_id, tail)

    def list_outputs(self, limit: int) -> dict:
        items = self.call("list_outputs", limit) or []
        return {"outputs": items, "count": len(items)}

    # -------------------------------------------------------------- configuration

    def update_app_settings(self, settings_patch: dict, app_patch: dict) -> dict:
        if not settings_patch and not app_patch:
            raise _err("Nada para alterar: envie settings_patch e/ou app_patch.", "empty_patch")
        st = self.state()
        out: dict = {}
        if "output_dir" in app_patch and str(app_patch["output_dir"]).strip():
            app_patch = dict(app_patch, output_dir=check_path(app_patch["output_dir"], self.roots(st)))
        if app_patch.get("engine") == "assemblyai":
            key = self.call("api_key_status", "assemblyai") or {}
            if not key.get("configured"):
                raise _err("A AssemblyAI precisa de uma chave salva no aplicativo (Configurações > Transcrição). "
                           "A chave não pode ser enviada pelo MCP.", "assemblyai_key_missing")
        if settings_patch:
            applied = self.call("update_settings", settings_patch)
            out["settings"] = applied
            out["adjusted"] = adjustments(settings_patch, applied or {})
        if app_patch:
            rest = {k: v for k, v in app_patch.items() if k != "output_dir"}
            cfg = None
            if "output_dir" in app_patch:
                cfg = self.call("set_output_folder", app_patch["output_dir"])
            if rest:
                cfg = self.call("update_app_config", rest)
            out["app_config"] = cfg
            out.setdefault("adjusted", [])
            out["adjusted"] += adjustments(rest, cfg or {})
        out["message"] = "Configurações atualizadas; o aplicativo aberto mostra as mudanças automaticamente."
        return out

    def create_or_update_profile(self, name: str, settings_patch: dict, base: str | None) -> dict:
        st = self.state()
        n = (name or "").strip()
        existing = next((p for p in st.get("profiles") or [] if p.casefold() == n.casefold()), None)
        b = (base or "").strip()
        if b.casefold() in ("global", "defaults"):
            b = b.casefold()
        elif b:
            b = self.resolve_profile_name(b, st)
        if existing and b:
            src = Settings() if b == "defaults" else Settings.from_dict(
                st.get("settings") if b == "global" else self.profile_settings(b))
            res = self.call("update_profile", existing, deep_merge(src.to_dict(), settings_patch), False)
        else:
            res = self.call("update_profile", existing or n, settings_patch, True, b or "global")
        saved = res.get("settings") or {}
        created = bool(res.get("created", existing is None))
        return {"name": res.get("name", existing or n), "created": created,
                "base": b or ("perfil existente" if existing else "global"),
                "summary": settings_summary(saved), "settings": saved, "adjusted": adjustments(settings_patch, saved)}

    def assign_profile(self, folder: str, profile: str) -> dict:
        st = self.state()
        f = self.resolve_folder(folder, st)
        p = (profile or "").strip()
        name = "" if p.casefold() in GLOBAL_ALIASES else self.resolve_profile_name(p, st)
        self.call("set_folder_options", f["path"], {"profile": name})
        return self.folder_view(f["path"])

    def set_folder_language(self, folder: str, language: str) -> dict:
        st = self.state()
        f = self.resolve_folder(folder, st)
        lang = (language or "").strip()
        if lang.casefold() in GLOBAL_ALIASES:
            lang = ""
        else:
            m = re.fullmatch(r"([A-Za-z]{2,3})(?:[-_]([A-Za-z]{2}))?", lang)
            if lang.casefold() == "auto":
                lang = "auto"
            elif m:
                lang = m.group(1).lower() + (f"-{m.group(2).upper()}" if m.group(2) else "")
            if not LANGUAGE_RE.fullmatch(lang):
                raise _err(f"Idioma inválido: \"{language}\". Use um código como pt, pt-BR, en, es, auto ou \"\" "
                           "(Global).", "invalid_language")
        self.call("set_folder_options", f["path"], {"language": lang})
        return self.folder_view(f["path"])

    def set_folder_settings(self, folder: str, overrides_patch: dict | None, replace: bool,
                            headline_text: str | None) -> dict:
        st = self.state()
        f = self.resolve_folder(folder, st)
        options: dict = {}
        if overrides_patch is not None or replace:
            current = f.get("overrides") or {}
            patch = overrides_patch or {}
            options["overrides"] = copy.deepcopy(patch) if replace else deep_merge(current, patch)
        if headline_text is not None:
            options["headline_text"] = headline_text
        if not options:
            raise _err("Nada para alterar: envie overrides_patch, replace=true ou headline_text.", "empty_patch")
        self.call("set_folder_options", f["path"], options)
        view = self.folder_view(f["path"])
        view["effective_summary"] = settings_summary(self.effective_settings(view_path=f["path"]))
        return view

    def effective_settings(self, *, view_path: str | None = None, st: dict | None = None, folder: dict | None = None,
                           patch: dict | None = None) -> dict:
        st = st or self.state()
        if folder is None and view_path:
            key = os.path.normcase(os.path.abspath(view_path))
            folder = next((f for f in st.get("folders") or []
                           if os.path.normcase(os.path.abspath(str(f.get("path")))) == key), None)
        base = st.get("settings") or {}
        if folder and folder.get("profile"):
            try:
                base = self.profile_settings(folder["profile"])
            except TakeCutError:
                pass
        s = Settings.from_dict(base)
        if folder:
            item = FolderItem.from_dict({k: folder.get(k) for k in ("path", "profile", "headline_text", "language",
                                                                    "overrides")})
            s = item.effective_settings(s)
        if patch:
            s = s.merged(patch)
        return s.to_dict()

    # -------------------------------------------------------------- videos

    def add_video_folder(self, path: str, recursive: bool) -> dict:
        st = self.state()
        roots = self.roots(st)
        real = check_path(path, roots, kind="any")
        if os.path.isfile(real):
            real = os.path.dirname(real)
        before = {os.path.normcase(os.path.abspath(str(f.get("path")))) for f in st.get("folders") or []}
        targets = self._discover(real, roots, st.get("output_dir")) if recursive else [real]
        if recursive and not targets:
            raise _err(f"Nenhuma subpasta com vídeos encontrada em {real}.", "no_videos")
        self.call("add_folders", targets)
        views = self.folder_views(self.state())
        wanted = {os.path.normcase(os.path.abspath(t)) for t in targets}
        added, already = [], []
        for v in views:
            k = os.path.normcase(os.path.abspath(v["path"]))
            if k in before:
                if k in wanted:
                    already.append(v)
            elif k in wanted or not recursive:
                added.append(v)
        return {"added": added, "already_listed": already, "folders_total": len(views),
                "message": f"{len(added)} pasta(s) adicionada(s). Cada pasta vira 1 vídeo final."}

    @staticmethod
    def _discover(root: str, roots: list[str], output_dir: str | None) -> list[str]:
        from .media import folder_summary, natural_key

        out_key = _normcase_real(output_dir) if output_dir else None
        found: list[str] = []
        stack: list[tuple[str, int]] = [(root, 0)]
        seen = 0
        while stack and seen < RECURSIVE_MAX_DIRS and len(found) < RECURSIVE_MAX_FOLDERS:
            d, depth = stack.pop()
            seen += 1
            key = _normcase_real(d)
            if out_key and _within(key, out_key) or not any(_within(key, r) for r in roots):
                continue
            try:
                if folder_summary(d).get("takes"):
                    found.append(d)
            except Exception:
                pass
            if depth >= RECURSIVE_MAX_DEPTH:
                continue
            try:
                with os.scandir(d) as it:
                    subs = [e.path for e in it if e.is_dir(follow_symlinks=False) and not e.name.startswith((".", "~"))]
            except OSError:
                continue
            subs.sort(key=lambda p: natural_key(os.path.basename(p)), reverse=True)
            stack.extend((s, depth + 1) for s in subs)
        found.sort(key=lambda p: [natural_key(part) for part in Path(p).parts])
        return found

    def remove_video_folder(self, folder: str) -> dict:
        st = self.state()
        f = self.resolve_folder(folder, st, require_roots=False)
        folders = self.call("remove_folders", [f["path"]]) or []
        return {"removed": {"name": self._folder_name(f), "path": f["path"]}, "folders_total": len(folders),
                "message": "Pasta removida apenas da lista; nenhum arquivo foi apagado."}

    def preview(self, folder: str | None, settings_patch: dict) -> CallToolResult:
        st = self.state()
        roots = self.roots(st)
        f = None
        if folder:
            f = self.resolve_folder(folder, st)
        else:
            with_videos = [c for c in st.get("folders") or [] if c.get("takes")]
            for cand in with_videos:
                try:
                    check_path(str(cand.get("path")), roots)
                except TakeCutError:
                    continue
                f = cand
                break
            if f is None and with_videos:
                raise _err("Nenhuma pasta com vídeos dentro das pastas permitidas; informe folder.", "path_not_allowed")
        eff = self.effective_settings(st=st, folder=f, patch=settings_patch)
        opts: dict = {"settings": settings_patch, "max_width": 540}
        if f:
            opts.update(folder=f["path"], use_folder_settings=True)
        res = self.call("render_preview", opts, timeout=PREVIEW_TIMEOUT)
        image = str((res or {}).get("image") or "")
        m = re.match(r"^data:(image/[a-z]+);base64,(.+)$", image, re.S)
        if not m:
            raise TakeCutError("A pré-visualização não retornou uma imagem.", code="preview_failed")
        conflicts = res.get("conflicts") or {}
        hits = {k: v for k, v in conflicts.items() if v}
        info = {
            "folder": f["path"] if f else None,
            "background": res.get("background"),
            "canvas": res.get("canvas"),
            "image_size": [res.get("width"), res.get("height")],
            "conflicts": conflicts,
            "boxes": res.get("boxes"),
            "warnings": res.get("warnings") or [],
            "words_source": res.get("words_source"),
            "settings_summary": settings_summary(eff),
            "summary": ("Sem conflitos com a zona segura." if not hits else
                        "Conflitos com a zona segura: " + "; ".join(f"{k}: {', '.join(v)}" for k, v in hits.items())),
        }
        return CallToolResult(content=[ImageContent(type="image", data=m.group(2), mime_type=m.group(1)),
                                       TextContent(type="text", text=json.dumps(info, ensure_ascii=False, indent=1))],
                              structured_content=info)

    def _active_ids(self) -> set[str]:
        return {j.get("id") for j in self.call("list_jobs", "active", 1000) or []}

    def process_video_folder(self, folder: str, force: bool) -> dict:
        st = self.state()
        f = self.resolve_folder(folder, st)
        before = self._active_ids()
        jobs = self.call("start_processing", [f["path"]], bool(force)) or []
        if not jobs:
            raise TakeCutError("O AutoClip Studio não criou nenhuma tarefa.", code="no_job")
        job = jobs[0]
        reused = job.get("id") in before
        return {"job": job_view(job), "reused_existing": reused,
                "message": ("Esta pasta já estava sendo processada; acompanhe a tarefa existente (use force=true para "
                            "enfileirar outra)." if reused else
                            "Processamento iniciado. Acompanhe com get_job_status(job_id, wait_seconds=30). "
                            "O vídeo final nunca sobrescreve arquivos existentes.")}

    def process_all_videos(self, folders: list[str] | None, force: bool) -> dict:
        st = self.state()
        roots = self.roots(st)
        skipped: list[dict] = []
        items: list[dict] = []
        if folders:
            seen: set[str] = set()
            for ident in folders:
                f = self.resolve_folder(ident, st)
                k = os.path.normcase(os.path.abspath(str(f["path"])))
                if k not in seen:
                    seen.add(k)
                    items.append(f)
        else:
            for f in st.get("folders") or []:
                reason = None
                if not f.get("takes"):
                    reason = {"missing": "pasta não encontrada", "unreadable": "pasta ilegível"}.get(
                        str(f.get("status")), "sem vídeos")
                else:
                    try:
                        check_path(str(f.get("path")), roots)
                    except TakeCutError as exc:
                        reason = exc.message
                if reason:
                    skipped.append({"name": self._folder_name(f), "path": f.get("path"), "reason": reason})
                else:
                    items.append(f)
        if not items:
            raise _err("Nenhuma pasta com vídeos para processar. Use add_video_folder primeiro.", "no_folders")
        before = self._active_ids()
        jobs = self.call("start_processing", [f["path"] for f in items], bool(force)) or []
        return {"jobs": [job_view(j) for j in jobs], "reused_existing": [j.get("id") for j in jobs if j.get("id") in before],
                "skipped": skipped,
                "message": f"{len(jobs)} vídeo(s) na fila. Acompanhe com get_job_status ou list_jobs(state=\"active\")."}

    def _check_job_folder(self, job_id: str) -> None:
        """Jobs of folders outside the allowed roots (added from the app) can't be touched through MCP."""
        job = self.call("get_job", job_id)
        check_path(str((job or {}).get("folder") or ""), self.roots(self.state()), must_exist=False)

    def cancel_job(self, job_id: str) -> dict:
        self._check_job_folder(job_id)
        return {"job": job_view(self.call("cancel_job", job_id)), "message": "Cancelamento solicitado."}

    def cancel_all_jobs(self, confirm: bool) -> dict:
        if confirm is not True:
            raise _err("Para cancelar TODAS as tarefas, chame de novo com confirm=true.", "confirm_required")
        res = self.call("cancel_all") or {}
        return {"cancelled": res.get("cancelled", res) if isinstance(res, dict) else res,
                "message": "Todas as tarefas ativas foram canceladas."}

    def retry_job(self, job_id: str) -> dict:
        self._check_job_folder(job_id)
        before = self._active_ids()
        job = self.call("retry_job", job_id)
        if job.get("id") in before:
            msg = "A pasta já tem uma tarefa ativa; acompanhe essa tarefa (job.id)."
        else:
            msg = "Tarefa reenviada como uma nova tarefa (job.id), com as configurações ATUAIS da pasta."
        return {"job": job_view(job), "new_job": job.get("id") not in before, "message": msg}

    def prepare_capcut_project(self, job_id: str) -> dict:
        self._check_job_folder(job_id)
        cc = self.call("prepare_capcut", job_id) or {}
        state = cc.get("state")
        msg = {
            "preparing": "Preparando o projeto do CapCut em segundo plano; acompanhe com get_job_status (campo capcut).",
            "ready": f"Projeto pronto: abra \"{cc.get('project')}\" na lista de projetos do CapCut.",
            "waiting_capcut_closed": "O CapCut está aberto: feche-o; o projeto será preparado automaticamente.",
            "unavailable": f"Integração com o CapCut indisponível: {cc.get('reason') or ''}".strip(),
            "failed": f"Não foi possível preparar o projeto: {cc.get('error') or ''}".strip(),
        }.get(state, "")
        return {"capcut": capcut_view(cc, detail=True), "message": msg}

    def open_output_folder(self) -> dict:
        res = self.call("open_output_folder") or {}
        opened = bool(res.get("opened"))
        return {"path": res.get("path"), "opened": opened,
                "message": "Pasta de saída aberta no Explorador de Arquivos." if opened else
                "O AutoClip Studio não tem uma sessão de área de trabalho para abrir janelas; use o caminho informado."}


# ------------------------------------------------------------------ MCP server

INSTRUCTIONS = """AutoClip Studio edita vídeos curtos automaticamente no PC do usuário: remove pausas, gera legendas \
dinâmicas, adiciona título e seta do TikTok Shop, junta os takes com transições e exporta. Regra central: cada PASTA \
da lista vira 1 vídeo final; os arquivos de vídeo da pasta são os takes, em ordem natural (take2 antes de take10).
Fluxo típico: get_app_status -> list_video_folders (ou add_video_folder) -> opcionalmente create_or_update_profile, \
assign_profile, set_folder_language, set_folder_settings, update_app_settings -> preview_video_settings para conferir \
legenda/título/seta -> process_video_folder ou process_all_videos -> get_job_status(job_id, wait_seconds=30) até \
final=true -> list_outputs.
Os vídeos originais nunca são alterados e os finais nunca sobrescrevem arquivos (nomes únicos). Caminhos só são \
aceitos dentro das pastas permitidas (allowed_roots em get_app_status). As mudanças aparecem ao vivo no aplicativo."""

RO = dict(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

FolderArg = Annotated[str, Field(min_length=1, max_length=1000,
                                 description="Pasta da lista: caminho completo ou nome da pasta (se não houver outra com o mesmo nome).")]
JobIdArg = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$",
                                description="ID da tarefa (campo id de list_jobs/process_*).")]


def compact_schema(node: Any) -> Any:
    """Smaller advertised input schema: drop pydantic's auto titles and unwrap `anyOf [X, null]` of optional fields.
    Arguments are still validated by the full pydantic model, so this only trims what the model has to read."""
    if isinstance(node, list):
        return [compact_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {k: compact_schema(v) for k, v in node.items() if k != "title" or not isinstance(v, str)}
    if "properties" in node:
        out["properties"] = {k: compact_schema(v) for k, v in node["properties"].items()}
    variants = out.get("anyOf")
    if isinstance(variants, list):
        rest = [v for v in variants if v != {"type": "null"}]
        if len(rest) == 1 and len(rest) < len(variants):
            out.pop("anyOf")
            if out.get("default", 0) is None:
                out.pop("default")
            out = {**rest[0], **out}
    return out


def build_server(service: Service | None = None) -> MCPServer:
    svc = service or Service()
    tools: list[Tool] = []

    def tool(name: str, title: str, description: str, **hints: Any) -> Callable:
        ann = ToolAnnotations(title=title, open_world_hint=False, **hints)

        def deco(fn: Callable) -> Callable:
            t = Tool.from_function(guarded(fn), name=name, title=title, description=description, annotations=ann)
            t.parameters = compact_schema(t.parameters)
            tools.append(t)
            return fn

        return deco

    # ---------------------------------------------------------- inspection

    @tool("get_app_status", "Status do AutoClip Studio",
          "Mostra se o AutoClip Studio está rodando (inicia o serviço em segundo plano se preciso): versão, modo "
          "(desktop/headless/browser), tarefas ativas/na fila, FFmpeg, motor de transcrição, pasta de saída e as "
          "pastas permitidas ao MCP.", **RO)
    def get_app_status() -> dict[str, Any]:
        return svc.get_app_status()

    @tool("get_app_settings", "Configurações atuais",
          "Configurações de edição globais (formato, áudio, legendas, título, corte, transições, seta, exportação), "
          "preferências do app (sem segredos: a chave da AssemblyAI aparece só mascarada), perfis e resumo das pastas.",
          **RO)
    def get_app_settings() -> dict[str, Any]:
        return svc.get_app_settings()

    @tool("list_profiles", "Listar perfis",
          "Perfis salvos (ex.: um por avatar/apresentador) com um resumo das principais configurações e as pastas que "
          "usam cada um. 'global' resume as configurações atuais usadas por pastas sem perfil.",
          **RO)
    def list_profiles() -> dict[str, Any]:
        return svc.list_profiles()

    @tool("list_video_folders", "Listar pastas de vídeo",
          "Pastas da lista (1 pasta = 1 vídeo final): caminho, nome, nº de takes, perfil, idioma (efetivo e "
          "ajuste da pasta), título próprio, ajustes da pasta, se dá para processar e a tarefa ativa/última tarefa.",
          **RO)
    def list_video_folders() -> dict[str, Any]:
        return svc.list_video_folders()

    @tool("list_jobs", "Listar tarefas",
          "Tarefas de processamento (mais novas primeiro, inclui o histórico). state filtra: queued, running, done, "
          "failed, cancelled ou active (na fila + rodando).", **RO)
    def list_jobs(
        state: Annotated[Optional[Literal["queued", "running", "done", "failed", "cancelled", "active"]],
                         Field(description="Filtro de estado (opcional).")] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="Máximo de tarefas.")] = 50,
    ) -> dict[str, Any]:
        return svc.list_jobs(state, limit)

    @tool("get_job_status", "Status de uma tarefa",
          "Estado, etapa, progresso, erro (tipo + mensagem), avisos, arquivo final e o projeto opcional do CapCut "
          "(campo capcut) de uma tarefa. Com wait_seconds > 0 "
          "espera (até 30 s) a tarefa mudar de estado/etapa antes de responder; chame de novo até final=true.",
          **RO)
    def get_job_status(
        job_id: JobIdArg,
        wait_seconds: Annotated[float, Field(ge=0, le=30, description="Espera máxima por mudança (0 a 30 s).")] = 0,
    ) -> dict[str, Any]:
        return svc.get_job_status(job_id, wait_seconds)

    @tool("get_job_logs", "Log de uma tarefa",
          "Últimas linhas do log de uma tarefa (útil para entender falhas).",
          **RO)
    def get_job_logs(
        job_id: JobIdArg,
        tail: Annotated[int, Field(ge=1, le=2000, description="Quantidade de linhas finais.")] = 200,
    ) -> dict[str, Any]:
        return svc.get_job_logs(job_id, tail)

    @tool("list_outputs", "Listar vídeos finais",
          "Vídeos finais (.mp4) na pasta de saída, mais novos primeiro: caminho, tamanho, duração, tarefa e pasta de "
          "origem.", **RO)
    def list_outputs(limit: Annotated[int, Field(ge=1, le=500, description="Máximo de arquivos.")] = 50) -> dict[str, Any]:
        return svc.list_outputs(limit)

    # ---------------------------------------------------------- configuration

    @tool("update_app_settings", "Alterar configurações",
          "Altera as configurações GLOBAIS de edição (settings_patch: só os campos enviados mudam; valem para pastas "
          "sem perfil) e/ou preferências do app (app_patch: engine, whisper_model, fallback_to_local, output_dir, "
          "ui_language, keep_cache, max_parallel_jobs, network_timeout_s, network_max_retries, capcut_auto). "
          "ffmpeg_path, deepfilter_path, mcp_allowed_roots, capcut_mcp_path e capcut_template não podem ser alterados "
          "pelo MCP. Retorna o que foi aplicado.",
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def update_app_settings(
        settings_patch: Annotated[Optional[SettingsPatch], Field(description="Alteração parcial das configurações globais.")] = None,
        app_patch: Annotated[Optional[AppPatch], Field(description="Alteração parcial das preferências do app.")] = None,
    ) -> dict[str, Any]:
        return svc.update_app_settings(patch_dict(settings_patch), patch_dict(app_patch))

    @tool("create_or_update_profile", "Criar/alterar perfil",
          "Cria ou altera um perfil (ex.: por avatar). Perfil novo parte de base (global = configurações atuais, "
          "defaults = padrão de fábrica, ou o nome de outro perfil) e recebe settings_patch. Perfil existente recebe "
          "settings_patch por cima do que já tem, a menos que base seja informada (aí é recriado a partir da base). "
          "Nomes iguais ignorando maiúsculas são o mesmo perfil. Não altera as configurações globais.",
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def create_or_update_profile(
        name: Annotated[str, Field(min_length=1, max_length=60, description="Nome do perfil: até 60 letras (com acentos), números, espaço e . _ - – — ' ( ); sem barras nem dois-pontos.")],
        settings_patch: Annotated[Optional[SettingsPatch], Field(description="Campos a definir no perfil.")] = None,
        base: Annotated[Optional[str], Field(max_length=60, description='"global", "defaults" ou nome de um perfil existente.')] = None,
    ) -> dict[str, Any]:
        return svc.create_or_update_profile(name, patch_dict(settings_patch), base)

    @tool("assign_profile", "Usar perfil na pasta",
          'Define o perfil usado por uma pasta; profile "" (ou "Global") volta às configurações globais.',
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def assign_profile(
        folder: FolderArg,
        profile: Annotated[str, Field(max_length=60, description='Nome do perfil ou "" para Global.')] = "",
    ) -> dict[str, Any]:
        return svc.assign_profile(folder, profile)

    @tool("set_folder_language", "Idioma da pasta",
          'Define o idioma da fala de uma pasta (pt, pt-BR, en, es, fr, de, it, ja, auto...); "" = herdar do '
          "perfil/global. Tem prioridade sobre o idioma do perfil.",
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def set_folder_language(
        folder: FolderArg,
        language: Annotated[str, Field(max_length=12, description='Código do idioma ou "" para Global.')] = "",
    ) -> dict[str, Any]:
        return svc.set_folder_language(folder, language)

    @tool("set_folder_settings", "Ajustes só desta pasta",
          "Ajustes de edição só para uma pasta (aplicados por cima do perfil/global). Por padrão mescla com os ajustes "
          "existentes; replace=true substitui todos (replace=true sem overrides_patch limpa os ajustes). headline_text "
          'define o título próprio do vídeo ("" remove o título próprio).',
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def set_folder_settings(
        folder: FolderArg,
        overrides_patch: Annotated[Optional[SettingsPatch], Field(description="Ajustes desta pasta.")] = None,
        replace: Annotated[bool, Field(description="Substituir todos os ajustes da pasta em vez de mesclar.")] = False,
        headline_text: Annotated[Optional[str], Field(max_length=500, description='Título próprio deste vídeo ("" remove).')] = None,
    ) -> dict[str, Any]:
        return svc.set_folder_settings(folder, patch_dict(overrides_patch) if overrides_patch is not None else None,
                                       replace, headline_text)

    # ---------------------------------------------------------- videos

    @tool("add_video_folder", "Adicionar pasta de vídeos",
          "Adiciona uma pasta à lista (1 pasta = 1 vídeo final; os vídeos dentro dela são os takes). Um arquivo de "
          "vídeo adiciona a pasta dele. recursive=true adiciona cada subpasta (até 4 níveis) que tenha vídeos. "
          "O caminho precisa existir e estar dentro das pastas permitidas. Nada é alterado nos arquivos.",
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def add_video_folder(
        path: Annotated[str, Field(min_length=1, max_length=1000, description="Caminho absoluto da pasta (ou de um vídeo dela).")],
        recursive: Annotated[bool, Field(description="Adicionar todas as subpastas que tenham vídeos.")] = False,
    ) -> dict[str, Any]:
        return svc.add_video_folder(path, recursive)

    @tool("remove_video_folder", "Remover pasta da lista",
          "Remove uma pasta da LISTA do AutoClip Studio (perde o perfil, idioma e ajustes atribuídos a ela). Nunca "
          "apaga arquivos do disco.", read_only_hint=False, destructive_hint=True, idempotent_hint=True)
    def remove_video_folder(folder: FolderArg) -> dict[str, Any]:
        return svc.remove_video_folder(folder)

    @tool("preview_video_settings", "Pré-visualizar",
          "Renderiza um quadro de pré-visualização (PNG) exatamente como o vídeo final: fundo do primeiro take, "
          "legendas, título e seta, com as configurações efetivas da pasta (perfil + ajustes) e settings_patch "
          "temporário por cima (nada é salvo). Retorna a imagem e os conflitos com a zona segura da plataforma.",
          **RO)
    def preview_video_settings(
        folder: Annotated[Optional[str], Field(max_length=1000, description="Pasta da lista (opcional; padrão = primeira com vídeos).")] = None,
        settings_patch: Annotated[Optional[SettingsPatch], Field(description="Alterações temporárias só para a prévia.")] = None,
    ) -> CallToolResult:
        return svc.preview(folder, patch_dict(settings_patch))

    @tool("process_video_folder", "Processar uma pasta",
          "Gera o vídeo final de uma pasta (em segundo plano). Se a pasta já tem tarefa ativa, devolve essa tarefa em "
          "vez de duplicar (force=true enfileira outra). O vídeo final ganha um nome único e nunca sobrescreve "
          "arquivos; os originais não são alterados. Acompanhe com get_job_status.",
          read_only_hint=False, destructive_hint=False, idempotent_hint=False)
    def process_video_folder(
        folder: FolderArg,
        force: Annotated[bool, Field(description="Enfileirar mesmo se já houver tarefa ativa para a pasta.")] = False,
    ) -> dict[str, Any]:
        return svc.process_video_folder(folder, force)

    @tool("process_all_videos", "Processar várias pastas",
          "Processa as pastas informadas (ou, sem lista, todas as pastas com vídeos dentro das pastas permitidas; as "
          "demais aparecem em skipped). Pastas com tarefa ativa reutilizam a tarefa (force=true duplica). Vídeos finais "
          "nunca sobrescrevem arquivos.", read_only_hint=False, destructive_hint=False, idempotent_hint=False)
    def process_all_videos(
        folders: Annotated[Optional[list[str]], Field(max_length=200, description="Pastas (caminho ou nome); vazio = todas.")] = None,
        force: Annotated[bool, Field(description="Enfileirar mesmo se já houver tarefa ativa.")] = False,
    ) -> dict[str, Any]:
        return svc.process_all_videos(folders, force)

    @tool("cancel_job", "Cancelar tarefa", "Cancela uma tarefa na fila ou em andamento (o trabalho parcial é descartado; "
          "os arquivos originais não são afetados). Só tarefas de pastas dentro das pastas permitidas.",
          read_only_hint=False, destructive_hint=True, idempotent_hint=True)
    def cancel_job(job_id: JobIdArg) -> dict[str, Any]:
        return svc.cancel_job(job_id)

    @tool("cancel_all_jobs", "Cancelar todas as tarefas",
          "Cancela TODAS as tarefas ativas. Exige confirm=true (confirme com o usuário antes).",
          read_only_hint=False, destructive_hint=True, idempotent_hint=True)
    def cancel_all_jobs(
        confirm: Annotated[bool, Field(description="Precisa ser true para cancelar tudo.")] = False,
    ) -> dict[str, Any]:
        return svc.cancel_all_jobs(confirm)

    @tool("retry_job", "Tentar novamente",
          "Reprocessa uma tarefa que falhou ou foi cancelada, usando as configurações ATUAIS da pasta (aproveita o cache). "
          "Só tarefas de pastas dentro das pastas permitidas.",
          read_only_hint=False, destructive_hint=False, idempotent_hint=False)
    def retry_job(job_id: JobIdArg) -> dict[str, Any]:
        return svc.retry_job(job_id)

    @tool("prepare_capcut_project", "Preparar projeto do CapCut",
          "Cria (em segundo plano) UM projeto editável do CapCut para uma tarefa CONCLUÍDA: um clipe por trecho mantido "
          "de cada take, legendas e título como textos editáveis e a seta como imagem, no formato do vídeo. É opcional: "
          "o vídeo exportado nunca é alterado, os takes originais também não, e projetos existentes do CapCut nunca são "
          "sobrescritos. Idempotente: chamar de novo devolve o mesmo projeto (ou tenta de novo se falhou ou se o CapCut "
          "estava aberto). O CapCut precisa estar FECHADO para gravar. Acompanhe com get_job_status (campo capcut: "
          "preparing, waiting_capcut_closed, ready, failed, unavailable). Transições viram cortes secos e o destaque "
          "palavra a palavra não é reproduzido (lista em capcut.differences).",
          read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def prepare_capcut_project(job_id: JobIdArg) -> dict[str, Any]:
        return svc.prepare_capcut_project(job_id)

    @tool("open_output_folder", "Abrir pasta de saída",
          "Abre a pasta de saída no Explorador de Arquivos quando o aplicativo está aberto na área de trabalho; "
          "sempre retorna o caminho.", read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    def open_output_folder() -> dict[str, Any]:
        return svc.open_output_folder()

    return MCPServer(SERVER_NAME, title=APP_NAME, version=__version__, instructions=INSTRUCTIONS, tools=tools,
                     log_level="WARNING")


# ------------------------------------------------------------------ entry point


def _setup_logging() -> None:
    root = logging.getLogger("autoclip")
    if any(getattr(h, "_autoclip", False) for h in root.handlers):
        return
    root.setLevel(logging.INFO)
    try:
        from .paths import logs_dir

        fh = logging.handlers.RotatingFileHandler(logs_dir() / "mcp.log", maxBytes=1_000_000, backupCount=3,
                                                  encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        fh._autoclip = True  # type: ignore[attr-defined]
        root.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(logging.Formatter("[autoclip-mcp] %(levelname)s: %(message)s"))
    sh._autoclip = True  # type: ignore[attr-defined]
    root.addHandler(sh)
    root.propagate = False


def _check() -> int:
    import anyio

    server = build_server(Service(BackendClient(spawn=False)))
    tools = anyio.run(server.list_tools)
    sys.stdout.write(f"{APP_NAME} MCP {__version__}: {len(tools)} ferramentas OK\n")
    try:
        from . import backend

        info = backend.find_running()
    except Exception as exc:
        info = None
        sys.stdout.write(f"Serviço: não foi possível verificar ({exc})\n")
    if info:
        sys.stdout.write(f"Serviço em execução: pid {info.get('pid')}, porta {info.get('port')}, modo {info.get('mode')}\n")
    else:
        sys.stdout.write("Serviço não está em execução (será iniciado em segundo plano na primeira chamada).\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp_server.py", description=f"{APP_NAME} MCP server (stdio).")
    parser.add_argument("--check", action="store_true", help="verifica a instalação e sai (não inicia o protocolo)")
    args = parser.parse_args(argv)
    _setup_logging()
    if args.check:
        return _check()
    log.info("Servidor MCP %s iniciado (pid %s, python %s).", __version__, os.getpid(), sys.executable)
    server = build_server()
    try:
        server.run("stdio")
    finally:
        log.info("Servidor MCP encerrado.")
    return 0


__all__ = ["build_server", "main", "Service", "SettingsPatch", "AppPatch", "check_path", "allowed_roots"]
