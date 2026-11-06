"""Backend service layer. One backend process owns it (takecut.backend.BackendHost); the desktop window, the browser
UI and the MCP server all reach it through server.BrowserServer (POST /api/<method>).

Every public method returns {"ok": True, "data": ...} or {"ok": False, "error": {...}} and never raises.
Lock rule (R15/R22): Api never calls into the JobRunner (or scans folders) while holding Api._lock; the runner's
config callback (_get_config) is lock-free."""
from __future__ import annotations

import base64
import copy
import functools
import inspect
import io
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, __version__
from . import align, capcut, captions, encoders, ffmpeg_utils, fonts, media, overlays, pipeline, render, safezones, scenes, secret_store
from . import timeline_editor
from .errors import ConfigError, InputError, TakeCutError, TranscriptionError
from .events import EventBus
from .ffmpeg_utils import CancelToken
from .models import (LANGUAGE_RE, SECTIONS, TRANSITIONS, AppConfig, FolderItem, FormatSettings, Settings, canvas_size,
                     clean_preserve_entries, parse_time_ranges, sanitize_overrides, stable_hash)
from .paths import cache_dir, config_dir, default_output_dir, dir_size, home_dir, profiles_dir

CONFIG_FILE = "app_config.json"
SETTINGS_FILE = "settings.json"
SESSION_FILE = "session.json"
JOBS_FILE = "jobs.json"
HISTORY_MAX = 200
PROFILE_RE = re.compile(r"^[\w .\-–—'()]{1,60}$")
_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
SECRET_PROVIDERS = {"assemblyai": "assemblyai"}
API_KEY_RE = re.compile(r"[A-Za-z0-9_\-.]{4,512}")
_KEY_JUNK = re.compile(r"[\s​‌‍⁠﻿]+")
PREVIEW_AT_S = 0.2
PREVIEW_MAX_WORDS = 5
PREVIEW_BG_KEEP = 24
PREVIEW_BG_VERSION = 2  # 2: frames are converted to BT.709 (HDR tone-mapped) like the export
OPENABLE_EXTS = media.VIDEO_EXTS | {".json", ".log", ".txt", ".png", ".jpg", ".jpeg", ".ass", ".srt", ".wav"}
ACTIVE_STATES = ("queued", "running")
FINAL_STATES = ("done", "failed", "cancelled")
JOB_STATE_FILTERS = ("active", *ACTIVE_STATES, *FINAL_STATES)
FOLDER_OPTIONS = ("profile", "headline_text", "language", "overrides", "preserve")
_DEFAULTS = Settings().to_dict()


def _clean(o: Any) -> Any:
    if o is None or isinstance(o, (bool, int, str)):
        return o
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set, frozenset)):
        return [_clean(v) for v in o]
    if is_dataclass(o) and not isinstance(o, type):
        return _clean(asdict(o))
    if isinstance(o, os.PathLike):
        return os.fspath(o)
    if hasattr(o, "to_dict"):
        return _clean(o.to_dict())
    return str(o)


def _api(fn: Callable) -> Callable:
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(self: "Api", *args: Any, **kwargs: Any) -> dict:
        try:
            sig.bind(self, *args, **kwargs)
        except TypeError as exc:
            err = InputError(f"Parâmetros inválidos para {fn.__name__}.", code="bad_arguments", detail=str(exc))
            return {"ok": False, "error": err.to_dict()}
        try:
            return {"ok": True, "data": _clean(fn(self, *args, **kwargs))}
        except TakeCutError as exc:
            self._bus.log(f"{fn.__name__}: {exc.message}", "debug")
            return {"ok": False, "error": _clean(exc.to_dict())}
        except Exception as exc:
            tb = traceback.format_exc()
            self._bus.log(f"Erro interno em {fn.__name__}: {type(exc).__name__}: {exc}", "error")
            self._bus.log(tb, "debug")
            return {"ok": False, "error": {
                "kind": "internal",
                "code": type(exc).__name__,
                "message": f"Erro interno: {exc}" if str(exc) else f"Erro interno ({type(exc).__name__}).",
                "detail": f"{type(exc).__name__}: {exc}",
                "retryable": False,
            }}

    wrapper._takecut_api = True  # type: ignore[attr-defined]
    return wrapper


def _internal(fn: Callable) -> Callable:
    fn._serializable = False  # type: ignore[attr-defined]  # hidden from pywebview's js_api
    return fn


def _read_json(path: Path) -> Any:
    """None when missing, unreadable or corrupt. Accepts a UTF-8 BOM (files saved by text editors)."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _load_json_file(path: Path, bus: EventBus | None = None, expect: type = dict) -> Any:
    """Startup loader: a corrupt or wrongly-shaped file is renamed to *.bad (never silently overwritten later)."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError as exc:
        if bus:
            bus.log(f"Não foi possível ler {p.name}: {exc}", "warn")
        return None
    except ValueError:
        text = None
    data: Any = None
    if text is not None:
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
    if isinstance(data, expect):
        return data
    bad = p.with_name(p.name + ".bad")
    try:
        os.replace(p, bad)
        if bus:
            bus.log(f"O arquivo {p.name} estava corrompido e foi renomeado para {bad.name}; usando os valores padrão.",
                    "warn")
    except OSError:
        pass
    return None


def _write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(_clean(data), ensure_ascii=False, indent=1), encoding="utf-8")
    for i in range(30):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 29:
                raise
            time.sleep(0.1)


def _norm(p: str | os.PathLike) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(p)))


def _real(p: str | os.PathLike) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(p)))


def _within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _expand(raw: Any) -> str:
    if not isinstance(raw, (str, os.PathLike)):
        raise InputError("Caminho inválido.", code="invalid_path")
    s = os.fspath(raw).strip().strip('"').strip("'").strip()
    if s.lower().startswith("file:///"):
        from urllib.parse import unquote

        s = unquote(s[8:] if os.name == "nt" else s[7:])
    if not s:
        raise InputError("Caminho vazio.", code="invalid_path")
    if "\x00" in s:
        raise InputError("Caminho inválido.", code="invalid_path")
    return os.path.abspath(os.path.expandvars(os.path.expanduser(s)))


_EXE = ".exe" if os.name == "nt" else ""
_DEEPFILTER_NAME = re.compile(r"deep-filter(-[0-9a-z][0-9a-z._-]*)?" + re.escape(_EXE), re.IGNORECASE)


def ffmpeg_file(path: str) -> str:
    """The ffmpeg executable a configured ffmpeg_path means (a folder means the ffmpeg inside it)."""
    return os.path.join(path, f"ffmpeg{_EXE}") if os.path.isdir(path) else path


def ffmpeg_path_problem(path: str) -> str | None:
    """None when `path` is an existing ffmpeg(.exe) with ffprobe(.exe) beside it (R16/R19), else the reason."""
    p = Path(path)
    if os.path.normcase(p.name) != os.path.normcase(f"ffmpeg{_EXE}"):
        return f"o arquivo precisa ser o ffmpeg{_EXE}"
    if not p.is_file():
        return "o arquivo não existe"
    if not p.with_name(f"ffprobe{_EXE}").is_file():
        return f"falta o ffprobe{_EXE} na mesma pasta"
    return None


def deepfilter_path_problem(path: str) -> str | None:
    p = Path(path)
    if not _DEEPFILTER_NAME.fullmatch(p.name):
        return f"o arquivo precisa ser o deep-filter{_EXE} do DeepFilterNet"
    if not p.is_file():
        return "o arquivo não existe"
    return None


def _open_in_os(path: str, reveal: bool = False) -> None:
    if os.name == "nt":
        if reveal and os.path.isfile(path):
            subprocess.Popen(["explorer", f"/select,{path}"])
        else:
            os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if reveal else ["open", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if reveal else path])


def desktop_session() -> bool:
    """True when this process can show windows to the user (Explorer, default player)."""
    if os.environ.get("AUTOCLIP_NO_SHELL_OPEN"):
        return False
    if os.name == "nt":
        try:
            import ctypes

            sid = ctypes.c_ulong(0)
            k32 = ctypes.windll.kernel32
            if k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid)) and sid.value == 0:
                return False
        except Exception:
            pass
        return True
    return sys.platform == "darwin" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def validate_profile_name(name: Any) -> str:
    n = name.strip() if isinstance(name, str) else ""
    bad = (
        not n
        or not PROFILE_RE.fullmatch(n)
        or any(c in n for c in "/\\:")
        or n.strip(".") == ""
        or n.endswith(".")
        or n.split(".")[0].strip().lower() in _RESERVED_NAMES
    )
    if bad:
        raise InputError(
            "Nome de perfil inválido. Use até 60 letras, números, espaços, hífen, travessão, ponto, sublinhado, "
            "apóstrofo ou parênteses (sem barras).",
            code="invalid_profile_name",
        )
    return n


def _settings_payload(data: Any) -> dict:
    if isinstance(data, dict) and isinstance(data.get("settings"), dict):
        return data["settings"]
    return data if isinstance(data, dict) else {}


def check_settings_patch(patch: Any) -> dict:
    """Validate a partial Settings patch: known sections/keys only, custom arrow ranges parseable."""
    if not isinstance(patch, dict):
        raise InputError("As configurações devem ser um objeto JSON.", code="invalid_settings")

    def walk(p: dict, ref: dict, where: str) -> None:
        for k, v in p.items():
            if k not in ref:
                raise InputError(f"Configuração desconhecida: \"{where}{k}\".", code="invalid_settings")
            if isinstance(ref[k], dict):
                if not isinstance(v, dict):
                    raise InputError(f"\"{where}{k}\" deve ser um objeto.", code="invalid_settings")
                walk(v, ref[k], f"{where}{k}.")

    for sec, v in patch.items():
        if sec == "schema_version":
            continue
        if sec not in SECTIONS:
            raise InputError(f"Seção de configurações desconhecida: \"{sec}\".", code="invalid_settings")
        if not isinstance(v, dict):
            raise InputError(f"A seção \"{sec}\" deve ser um objeto.", code="invalid_settings")
        walk(v, _DEFAULTS[sec], f"{sec}.")
    arrow = patch.get("arrow")
    if isinstance(arrow, dict) and "custom_ranges" in arrow:
        try:
            parse_time_ranges(arrow["custom_ranges"])
        except ValueError as exc:
            raise InputError(str(exc), code="invalid_ranges") from None
    return patch


def normalize_settings_patch(patch: dict) -> dict:
    """Same keys as `patch`, values clamped/normalized exactly as Settings would store them."""
    full = Settings().merged(patch).to_dict()

    def proj(p: dict, f: dict) -> dict:
        out = {}
        for k, v in p.items():
            if k not in f:
                continue
            out[k] = proj(v, f[k]) if isinstance(v, dict) and isinstance(f[k], dict) else copy.deepcopy(f[k])
        return out

    return {sec: proj(v, full[sec]) for sec, v in patch.items() if sec in SECTIONS and isinstance(v, dict) and v}


class Api:
    def __init__(self, mode: str = "desktop", *, bus: EventBus | None = None):
        self._mode = mode if mode in ("desktop", "browser", "headless") else "desktop"
        self._bus = bus or EventBus()
        self._lock = threading.RLock()
        self._hist_lock = threading.Lock()
        self._preview_lock = threading.Lock()
        self._sysinfo_lock = threading.Lock()
        self._sysinfo: dict | None = None
        self._window: Any = None
        self._host: Any = None
        self._started = time.time()
        self._probe_cache: dict[tuple, Any] = {}
        self._profile_cache: dict[str, tuple] = {}
        self._profile_cache_lock = threading.Lock()
        self._ff_lock = threading.Lock()
        self._ff_state: tuple | None = None
        self._downloads: dict[str, dict] = {}
        self._last_counts: dict[str, tuple] = {}
        self._cfg = self._load_config()
        self._settings = Settings().merged(_settings_payload(_load_json_file(config_dir() / SETTINGS_FILE, self._bus)))
        self._folders: list[FolderItem] = self._load_session()
        self._history: dict[str, dict] = self._load_history()
        self._ffmpeg_custom()
        self._bus.subscribe(self._on_event)
        self._runner = pipeline.JobRunner(self._bus, self._get_config)
        # optional "Editar no CapCut": one background worker, never part of a job (see takecut.capcut)
        self._capcut = capcut.CapCutManager(get_config=self._get_config, get_record=self._capcut_record,
                                            set_capcut=self._set_capcut, log=self._capcut_log,
                                            manifest_path=config_dir() / capcut.MANIFEST_FILE,
                                            assets_root=home_dir() / "capcut")
        self._bus.log(f"{APP_NAME} {__version__} iniciado ({self._mode}).", "debug")
        with self._hist_lock:
            recs = [dict(r) for r in self._history.values()]
        self._capcut.resume_interrupted(recs)
        # "Editar na timeline" (frontend/timeline.html): o editor multipista sobre os videos ja exportados
        self.timeline = timeline_editor.TimelineManager(records=self._job_records, output_dir=self._output_dir,
                                                        log=lambda msg, level="info": self._bus.log(msg, level))

    # ------------------------------------------------------------ host integration (not exposed)

    @_internal
    def attach_window(self, window: Any) -> None:
        self._window = window

    @_internal
    def attach_host(self, host: Any) -> None:
        self._host = host

    @_internal
    def event_bus(self) -> EventBus:
        return self._bus

    @_internal
    def mode(self) -> str:
        return self._mode

    @_internal
    def has_work(self) -> bool:
        if self._runner.busy() or self.timeline.busy():
            return True
        with self._lock:
            return any(d["thread"].is_alive() for d in self._downloads.values())

    @_internal
    def add_dropped_paths(self, paths: list[str]) -> list[dict]:
        folders = self._add_paths(paths)
        self._bus.publish("folders", folders=_clean(folders))
        return folders

    @_internal
    def shutdown(self, timeout: float = 10.0) -> None:
        with self._lock:
            for d in self._downloads.values():
                d["token"].cancel()
            self._save_session()
        self._capcut.shutdown()
        self._runner.shutdown(timeout=timeout)

    # ------------------------------------------------------------ persistence

    def _get_config(self) -> AppConfig:
        cfg = self._cfg  # replaced atomically, never mutated: no lock (the runner calls this under its own lock)
        d = cfg.to_dict()
        # The runner only ever gets tool paths that pass validation right now (R16/R19); the saved value is kept.
        if d["ffmpeg_path"] and ffmpeg_path_problem(d["ffmpeg_path"]):
            d["ffmpeg_path"] = ""
        if d["deepfilter_path"] and deepfilter_path_problem(d["deepfilter_path"]):
            d["deepfilter_path"] = ""
        return AppConfig.from_dict(d)

    def _load_config(self) -> AppConfig:
        cfg = AppConfig.from_dict(_load_json_file(config_dir() / CONFIG_FILE, self._bus) or {})
        fixed = {}
        for key in ("ffmpeg_path", "deepfilter_path"):
            raw = getattr(cfg, key)
            if raw.strip() and (raw != raw.strip() or any(c in raw for c in "%~\"'")):
                try:
                    fixed[key] = _expand(raw)
                except InputError:
                    fixed[key] = ""
        if fixed:
            cfg = cfg.merged(fixed)
        if cfg.ffmpeg_path:
            exe = ffmpeg_file(cfg.ffmpeg_path)
            problem = ffmpeg_path_problem(exe)
            if problem is None and exe != cfg.ffmpeg_path:
                cfg = cfg.merged({"ffmpeg_path": exe})  # older versions stored the folder
            elif problem:
                self._bus.log(self._ffmpeg_warning(cfg.ffmpeg_path, problem), "warn")
        if cfg.deepfilter_path:
            problem = deepfilter_path_problem(cfg.deepfilter_path)
            if problem:
                self._bus.log(self._deepfilter_warning(cfg.deepfilter_path, problem), "warn")
        return cfg

    @staticmethod
    def _ffmpeg_warning(path: str, problem: str) -> str:
        return (f"O FFmpeg configurado ({path}) não pode ser usado: {problem}. Usando o FFmpeg detectado "
                "automaticamente; corrija o caminho em Configurações › Desempenho.")

    @staticmethod
    def _deepfilter_warning(path: str, problem: str) -> str:
        return (f"O DeepFilterNet configurado ({path}) não será usado: {problem}. A redução de ruído Forte usa o "
                "filtro interno; corrija o caminho em Configurações › Desempenho.")

    def _ffmpeg_custom(self) -> dict:
        """Live state of the configured ffmpeg_path (R19). A path that stops (or starts) being valid re-points
        ffmpeg_utils and drops the caches tied to the old binary, so the fallback is never silent or stale."""
        raw = self._cfg.ffmpeg_path
        problem = ffmpeg_path_problem(raw) if raw else None
        state = (raw, problem is None)
        with self._ff_lock:
            if state != self._ff_state:
                changed = self._ff_state is not None
                self._ff_state = state
                ffmpeg_utils.configure(raw if raw and problem is None else None)
                ffmpeg_utils.reset_cache()
                if changed:
                    self._reset_ffmpeg_caches()
        return {"custom_path": raw or None, "custom_ok": (problem is None) if raw else None,
                "warning": self._ffmpeg_warning(raw, problem) if raw and problem else None}

    def _deepfilter_custom(self) -> dict:
        raw = self._cfg.deepfilter_path
        problem = deepfilter_path_problem(raw) if raw else None
        return {"path": raw or None, "ok": (problem is None) if raw else None,
                "warning": self._deepfilter_warning(raw, problem) if raw and problem else None}

    def _load_session(self) -> list[FolderItem]:
        data = _load_json_file(config_dir() / SESSION_FILE, self._bus)
        items = data.get("folders") if isinstance(data, dict) else None
        out: list[FolderItem] = []
        seen: set[str] = set()
        for d in items if isinstance(items, list) else []:
            try:
                if isinstance(d, str):
                    d = {"path": d}
                if not isinstance(d, dict):
                    continue
                p = d.get("path")
                if not isinstance(p, str) or not p.strip() or "\x00" in p:
                    continue
                it = FolderItem.from_dict(d)
                key = _norm(it.path)
            except Exception:
                continue
            if key not in seen:
                seen.add(key)
                out.append(it)
        return out

    def _save_session(self) -> None:
        _write_json(config_dir() / SESSION_FILE, {"version": 2, "folders": [f.to_dict() for f in self._folders]})

    def _save_settings(self) -> None:
        _write_json(config_dir() / SETTINGS_FILE, self._settings.to_dict())

    def _save_config(self) -> None:
        _write_json(config_dir() / CONFIG_FILE, self._cfg.to_dict())

    # ------------------------------------------------------------ job history (config_dir()/jobs.json)

    def _load_history(self) -> dict[str, dict]:
        data = _load_json_file(config_dir() / JOBS_FILE, self._bus)
        items = data.get("jobs") if isinstance(data, dict) else None
        out: dict[str, dict] = {}
        interrupted = False
        now = time.time()
        for d in items if isinstance(items, list) else []:
            if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("folder"), str):
                continue
            d = _clean(d)
            if d.get("state") in ACTIVE_STATES:
                interrupted = True
                d.update(state="failed", message="Interrompido", finished=d.get("finished") or now, error={
                    "kind": "processing", "code": "interrupted", "message": "Interrompido",
                    "detail": "O AutoClip Studio foi encerrado durante o processamento.", "retryable": True,
                    "stage": d.get("stage")})
            if d.get("state") not in FINAL_STATES:
                continue
            out[d["id"]] = d
        if interrupted:
            self._save_history(out)
        return out

    def _save_history(self, records: dict[str, dict]) -> None:
        keep = sorted(records.values(), key=lambda r: float(r.get("created") or 0), reverse=True)
        active = [r for r in keep if r.get("state") in ACTIVE_STATES]
        final = [r for r in keep if r.get("state") not in ACTIVE_STATES][:max(0, HISTORY_MAX - len(active))]
        ids = {r["id"] for r in active + final}
        for k in [k for k in records if k not in ids]:
            del records[k]
        try:
            _write_json(config_dir() / JOBS_FILE, {"version": 1, "jobs": active + final})
        except OSError as exc:
            self._bus.log(f"Não foi possível salvar o histórico de tarefas: {exc}", "debug")

    def _on_event(self, ev: dict) -> None:
        # Bus listener (runs in the publisher's thread): only the history lock is taken here.
        if ev.get("type") != "job":
            return
        job = ev.get("job")
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):
            return
        state = job.get("state")
        with self._hist_lock:
            prev = self._history.get(job["id"])
            if prev is not None and prev.get("state") == state and (state in ACTIVE_STATES or prev == job):
                return
            became_done = state == "done" and (prev is None or prev.get("state") != "done") and not job.get("capcut")
            self._history[job["id"]] = _clean(job)
            self._save_history(self._history)
        mgr = getattr(self, "_capcut", None)
        if became_done and mgr is not None:
            mgr.on_job_done(job["id"])  # only queues work: the export is already finished and never waits for it

    # ------------------------------------------------------------ CapCut integration (callbacks of CapCutManager)

    def _capcut_record(self, job_id: str) -> dict | None:
        try:
            return self._job_record(job_id)
        except InputError:
            return None

    def _set_capcut(self, job_id: str, cc: dict) -> None:
        if self._runner.set_capcut(job_id, cc):
            return
        with self._hist_lock:
            rec = self._history.get(job_id)
            rec = dict(rec, capcut=_clean(cc)) if rec is not None else None
        if rec is not None:
            self._bus.publish("job", job=rec)  # _on_event persists it in the job history

    def _capcut_log(self, message: str, level: str = "info", job_id: str | None = None) -> None:
        rec = self._capcut_record(job_id) if job_id else None
        self._bus.log(message, level, job_id=job_id or "", job_name=(rec or {}).get("name") or "")
        log_file = (rec or {}).get("log")
        if log_file and level != "debug":
            try:
                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level.upper()}] {message}\n")
            except OSError:
                pass

    def _job_records(self) -> dict[str, dict]:
        with self._hist_lock:
            recs = {k: dict(v) for k, v in self._history.items()}
        for j in self._runner.jobs():
            recs[j.id] = j.to_dict()
        return recs

    def _job_record(self, job_id: Any) -> dict:
        jid = str(job_id or "")
        job = self._runner.get(jid) if jid else None
        if job is not None:
            return job.to_dict()
        with self._hist_lock:
            rec = self._history.get(jid)
            if rec is not None:
                return dict(rec)
        raise InputError("Tarefa não encontrada.", code="job_not_found")

    # ------------------------------------------------------------ helpers

    def _output_dir(self) -> Path:
        raw = (self._cfg.output_dir or "").strip()
        return Path(os.path.expandvars(os.path.expanduser(raw))) if raw else default_output_dir()

    def _copy_items(self) -> list[FolderItem]:
        with self._lock:
            return [FolderItem.from_dict(f.to_dict()) for f in self._folders]

    def _active_jobs_by_folder(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for j in self._runner.jobs():
            if j.state in ACTIVE_STATES:
                out.setdefault(_norm(j.folder), j)
        return out

    def _active_job_for(self, folder: str) -> Any:
        return self._active_jobs_by_folder().get(_norm(folder))

    @staticmethod
    def _folder_status(path: str, summary: dict) -> str:
        if summary.get("takes", 0) > 0:
            return "ok"
        if not os.path.isdir(path):
            return "missing"
        try:
            with os.scandir(path) as it:
                next(it, None)
        except OSError:
            return "unreadable"
        return "empty"

    def _folder_dicts(self, items: list[FolderItem] | None = None) -> list[dict]:
        # Never call with self._lock held: scans the disk and asks the runner.
        with self._lock:
            if items is None:
                items = [FolderItem.from_dict(f.to_dict()) for f in self._folders]
            base = self._settings.copy()
        active = self._active_jobs_by_folder()
        out = []
        counts: dict[str, tuple] = {}
        for it in items:
            d = it.to_dict()
            s = media.folder_summary(it.path)
            status = self._folder_status(it.path, s)
            d.update(name=s["name"], takes=s["takes"], error=s["error"], status=status)
            prof = None
            if it.profile:
                prof = self._cached_profile(it.profile)
                d["profile_missing"] = prof is None
            eff = it.effective_settings(prof or base)
            d["effective_language"] = eff.audio.language
            d["effective_style"] = eff.captions.style
            d["has_overrides"] = bool(it.overrides)
            j = active.get(_norm(it.path))
            d["active_job"] = {"id": j.id, "state": j.state, "stage": j.stage, "progress": j.progress} if j else None
            counts[_norm(it.path)] = (s["takes"], status)
            out.append(d)
        with self._lock:
            self._last_counts = counts
        return out

    def _publish_state(self, *what: str) -> None:
        for w in what:
            self._bus.publish("state", what=w)

    # ------------------------------------------------------------ profiles (files in profiles_dir())

    def _profile_names(self) -> list[str]:
        try:
            names = [p.stem for p in profiles_dir().glob("*.json") if p.is_file()]
        except OSError:
            names = []
        return sorted(names, key=lambda s: s.casefold())

    def _existing_profile(self, name: Any) -> Path | None:
        """Existing profile file whose stem equals `name` ignoring case (also for listed stems that would not pass
        validate_profile_name, e.g. files copied by hand)."""
        if not isinstance(name, str):
            return None
        n = name.strip()
        if not n or any(c in n for c in "/\\:\x00") or n in (".", ".."):
            return None
        key = n.casefold()
        try:
            for p in profiles_dir().glob("*.json"):
                if p.is_file() and p.stem.casefold() == key:
                    return p
        except OSError:
            return None
        return None

    def _resolve_profile(self, name: Any) -> Path:
        p = self._existing_profile(name)
        if p is not None:
            return p
        n = validate_profile_name(name)
        raise InputError(f"Perfil \"{n}\" não encontrado.", code="profile_not_found")

    def _new_profile_path(self, name: Any) -> Path:
        n = validate_profile_name(name)
        base = profiles_dir().resolve()
        p = (base / f"{n}.json").resolve()
        if p.parent != base:
            raise InputError("Nome de perfil inválido.", code="invalid_profile_name")
        return p

    @staticmethod
    def _read_profile(p: Path) -> Settings:
        data = _read_json(p)
        if not isinstance(data, dict):
            if not p.exists():
                raise InputError(f"Perfil \"{p.stem}\" não encontrado.", code="profile_not_found")
            raise InputError(f"O perfil \"{p.stem}\" está corrompido.", code="profile_corrupt")
        return Settings().merged(_settings_payload(data))

    def _profile_settings(self, name: str) -> Settings:
        return self._read_profile(self._resolve_profile(name))

    def _cached_profile(self, name: str) -> Settings | None:
        p = self._existing_profile(name)
        if p is None:
            return None
        try:
            st = p.stat()
        except OSError:
            return None
        sig = (st.st_mtime_ns, st.st_size)
        key = str(p).casefold()
        with self._profile_cache_lock:
            hit = self._profile_cache.get(key)
        if hit and hit[0] == sig:
            return hit[1].copy()
        try:
            s = self._read_profile(p)
        except InputError:
            return None
        with self._profile_cache_lock:
            self._profile_cache[key] = (sig, s)
        return s.copy()

    def _forget_profile(self, p: Path) -> None:
        with self._profile_cache_lock:
            self._profile_cache.pop(str(p).casefold(), None)

    def _write_profile(self, p: Path, settings: Settings) -> None:
        _write_json(p, {"name": p.stem, "saved": time.time(), "version": __version__, "settings": settings.to_dict()})
        self._forget_profile(p)

    def _base_settings(self, item: FolderItem, global_settings: Settings) -> Settings:
        if item.profile:
            try:
                return self._profile_settings(item.profile)
            except InputError:
                self._bus.log(f"Perfil \"{item.profile}\" não encontrado; usando as configurações atuais para "
                              f"\"{os.path.basename(item.path)}\".", "warn")
        return global_settings.copy()

    # ------------------------------------------------------------ folders (helpers)

    def _find_item(self, path: Any) -> FolderItem | None:
        if not path:
            return None
        try:
            key = _norm(_expand(path))
        except InputError:
            return None
        with self._lock:
            for it in self._folders:
                if _norm(it.path) == key:
                    return it
        return None

    def _check_dir(self, path: str) -> None:
        if not os.path.exists(path):
            raise InputError(f"Pasta não encontrada: {path}", code="folder_missing")
        if not os.path.isdir(path):
            raise InputError(f"O caminho não é uma pasta: {path}", code="not_a_folder")
        try:
            with os.scandir(path) as it:
                next(it, None)
        except OSError as exc:
            raise InputError(f"Sem permissão para ler a pasta: {path}", code="folder_unreadable", detail=str(exc)) from exc

    def _expand_container(self, folder: str) -> list[str]:
        if media.folder_summary(folder)["takes"] > 0:
            return [folder]
        try:
            with os.scandir(folder) as it:
                subs = [e.path for e in it if e.is_dir() and not e.name.startswith((".", "~"))]
        except OSError:
            return [folder]
        subs.sort(key=lambda p: media.natural_key(os.path.basename(p)))
        found = [s for s in subs if media.folder_summary(s)["takes"] > 0]
        if found:
            self._bus.log(f"\"{os.path.basename(folder)}\" não tem vídeos; {len(found)} subpasta(s) com vídeos adicionada(s).",
                          "info")
            return found
        return [folder]

    def _add_paths(self, paths: Any) -> list[dict]:
        self._add_resolved(paths)
        return self._folder_dicts()

    def _add_resolved(self, paths: Any) -> list[str]:
        if isinstance(paths, (str, os.PathLike)):
            paths = [paths]
        if not isinstance(paths, (list, tuple)) or not paths:
            raise InputError("Nenhuma pasta informada.", code="no_paths")
        errors: list[str] = []
        new: list[str] = []
        for raw in paths:
            try:
                p = _expand(raw)
                if os.path.isfile(p):
                    p = os.path.dirname(p)
                self._check_dir(p)
                new.extend(self._expand_container(p))
            except InputError as exc:
                errors.append(exc.message)
        added = 0
        with self._lock:
            known = {_norm(f.path) for f in self._folders}
            for p in new:
                if _norm(p) not in known:
                    known.add(_norm(p))
                    self._folders.append(FolderItem(path=p))
                    added += 1
            if added:
                self._save_session()
        if added:
            self._publish_state("folders")
        for e in errors:
            self._bus.log(e, "warn")
        if errors and not new:
            raise InputError(errors[0] if len(errors) == 1 else "Nenhuma das pastas pôde ser adicionada: " + "; ".join(errors),
                             code="invalid_folder")
        return new

    def _dialog(self, kind: str, directory: str = "", multiple: bool = False) -> list[str] | None:
        if self._mode != "desktop" or self._window is None:
            raise InputError("A janela de seleção só está disponível no aplicativo de desktop. Digite o caminho da pasta.",
                             code="dialog_unavailable")
        import webview

        dtype = getattr(getattr(webview, "FileDialog", None), kind, None)
        if dtype is None:
            dtype = getattr(webview, f"{kind}_DIALOG")
        res = self._window.create_file_dialog(dtype, directory=directory or "", allow_multiple=multiple)
        if not res:
            return None
        return [str(r) for r in (res if isinstance(res, (list, tuple)) else [res])]

    def _reset_ffmpeg_caches(self) -> None:
        ffmpeg_utils.reset_cache()
        ffmpeg_utils._filters_cache = None
        encoders.reset_cache()
        with self._sysinfo_lock:
            self._sysinfo = None

    # ------------------------------------------------------------ state

    @_api
    def get_state(self) -> dict:
        seq = self._bus.last_seq()  # taken first: anything newer is delivered by poll_events(last_seq)
        with self._lock:
            cfg = self._cfg.to_dict()
            settings = self._settings.to_dict()
            items = [FolderItem.from_dict(f.to_dict()) for f in self._folders]
        folders = self._folder_dicts(items)
        jobs = [j.to_dict() for j in self._runner.jobs()]
        return {
            "version": __version__,
            "app_name": APP_NAME,
            "app_config": cfg,
            "settings": settings,
            "folders": folders,
            "jobs": jobs,
            "profiles": self._profile_names(),
            "busy": self._runner.busy(),
            "platform": sys.platform,
            "mode": self._mode,
            "output_dir": str(self._output_dir()),
            "home": str(home_dir()),
            "capcut": self._capcut.availability(),
            "last_seq": seq,
        }

    @_api
    def get_app_status(self) -> dict:
        cfg = self._cfg
        jobs = self._runner.jobs()
        host = self._host
        custom = self._ffmpeg_custom()
        try:
            ffmpeg_utils.ffmpeg()
            ff_ok = True
        except Exception:
            ff_ok = False
        return {
            "app": APP_NAME,
            "version": __version__,
            "pid": os.getpid(),
            "mode": getattr(host, "mode", None) or self._mode,
            "port": getattr(getattr(host, "server", None), "port", None),
            "uptime_s": round(time.time() - (getattr(host, "started", None) or self._started), 1),
            "ui_attached": bool(host.ui_attached()) if host is not None else False,
            "busy": self._runner.busy(),
            "jobs_active": sum(1 for j in jobs if j.state == "running"),
            "jobs_queued": sum(1 for j in jobs if j.state == "queued"),
            "ffmpeg_ok": ff_ok,
            "ffmpeg_custom_ok": custom["custom_ok"],
            "ffmpeg_warning": custom["warning"],
            "engine": cfg.engine,
            "whisper_model": cfg.whisper_model,
            "output_dir": str(self._output_dir()),
            "home": str(home_dir()),
            "desktop_session": desktop_session(),
        }

    @_api
    def get_settings(self) -> dict:
        with self._lock:
            return self._settings.to_dict()

    @_api
    def get_system_info(self, refresh: bool = False) -> dict:
        custom = self._ffmpeg_custom()  # before _sysinfo_lock: a change resets the cached info
        with self._sysinfo_lock:
            if self._sysinfo is not None and not refresh:
                info = dict(self._sysinfo)
            else:
                self._sysinfo = self._collect_system_info(bool(refresh))
                info = dict(self._sysinfo)
        info["ffmpeg"] = {**info["ffmpeg"], **custom}
        info["deepfilter"] = self._deepfilter_custom()
        with self._lock:
            pref = self._settings.export.encoder
            res = self._settings.format.resolution
        info["canvas"] = {o: list(canvas_size(FormatSettings(orientation=o, resolution=res))) for o in ("vertical", "horizontal")}
        info["picked_encoder"] = encoders.pick_encoder(pref, info["encoders"]) if info["ffmpeg"]["ok"] else "libx264"
        info["assemblyai_key"] = secret_store.masked(SECRET_PROVIDERS["assemblyai"])
        info["output_dir"] = str(self._output_dir())
        return info

    def _collect_system_info(self, refresh: bool) -> dict:
        from . import denoise
        from .transcribe import local_whisper

        if refresh:
            ffmpeg_utils.reset_cache()
            ffmpeg_utils._filters_cache = None
            encoders.reset_cache()
            fonts.reset_font_index()
        ff: dict[str, Any] = {"ok": False, "path": None, "version": None, "missing_filters": [], "error": None}
        enc = {n: False for n in encoders.CANDIDATES}
        try:
            ff["path"] = ffmpeg_utils.ffmpeg()
            ff["version"] = ffmpeg_utils.ffmpeg_version()
            ff["missing_filters"] = ffmpeg_utils.missing_filters()
            ff["ok"] = True
            enc = encoders.detect_encoders(force=refresh)
        except TakeCutError as exc:
            ff["error"] = exc.message
        except Exception as exc:
            ff["error"] = f"{type(exc).__name__}: {exc}"
        try:
            families = fonts.get_font_index().families()
        except Exception:
            families = []
        try:
            ram = round(local_whisper.total_ram_gb(), 1)
        except Exception:
            ram = None
        try:
            models = local_whisper.list_models()
        except Exception:
            models = []
        return {
            "version": __version__,
            "ffmpeg": ff,
            "encoders": enc,
            "cpu_count": os.cpu_count() or 1,
            "ram_gb": ram,
            "os": platform.platform(),
            "python": platform.python_version(),
            "whisper_models": models,
            "aligner": align.status(),
            "fonts": families,
            "caption_styles": captions.list_styles(),
            "transitions": list(TRANSITIONS),
            "safe_zones": safezones.SAFE_ZONES,
            "rnnoise_model": denoise.rnnoise_model() is not None,
            "home_dir": str(home_dir()),
            "default_output_dir": str(default_output_dir()),
        }

    # ------------------------------------------------------------ folders

    @_api
    def add_folders(self, paths: Any) -> list[dict]:
        return self._add_paths(paths)

    @_api
    def add_folders_dialog(self) -> list[dict]:
        chosen = self._dialog("FOLDER", multiple=True)
        if chosen:
            return self._add_paths(chosen)
        return self._folder_dicts()

    @_api
    def remove_folders(self, paths: Any) -> list[dict]:
        if isinstance(paths, (str, os.PathLike)):
            paths = [paths]
        if paths is not None and not isinstance(paths, (list, tuple)):
            raise InputError("Lista de pastas inválida.", code="bad_arguments")
        keys = set()
        for p in paths or []:
            try:
                keys.add(_norm(_expand(p)))
            except InputError:
                continue
        with self._lock:
            before = len(self._folders)
            self._folders = [f for f in self._folders if _norm(f.path) not in keys]
            changed = len(self._folders) != before
            if changed:
                self._save_session()
        if changed:
            self._publish_state("folders")
        return self._folder_dicts()

    @_api
    def clear_folders(self) -> list[dict]:
        with self._lock:
            had = bool(self._folders)
            self._folders = []
            self._save_session()
        if had:
            self._publish_state("folders")
        return []

    @_api
    def rescan_folders(self) -> list[dict]:
        with self._lock:
            before = dict(self._last_counts)
        folders = self._folder_dicts()
        after = {_norm(f["path"]): (f["takes"], f["status"]) for f in folders}
        if any(before.get(k) != v for k, v in after.items()):
            self._publish_state("folders")
        return folders

    @_api
    def set_folder_options(self, path: Any, options: Any) -> list[dict]:
        if not isinstance(options, dict):
            raise InputError("Opções inválidas.", code="bad_arguments")
        unknown = [k for k in options if k not in FOLDER_OPTIONS]
        if unknown:
            raise InputError(f"Opção desconhecida: {', '.join(map(str, unknown))}.", code="unknown_option")
        updates: dict[str, Any] = {}
        if "profile" in options:
            prof = options.get("profile") or ""
            if not isinstance(prof, str):
                raise InputError("Perfil inválido.", code="invalid_profile_name")
            updates["profile"] = self._resolve_profile(prof).stem if prof.strip() else ""
        if "headline_text" in options:
            ht = options.get("headline_text")
            updates["headline_text"] = ht[:500] if isinstance(ht, str) and ht.strip() else None
        if "language" in options:
            lang = options.get("language")
            lang = "" if lang is None else lang
            if not isinstance(lang, str) or (lang.strip() and not LANGUAGE_RE.fullmatch(lang.strip())):
                raise InputError("Idioma inválido. Use um código como \"pt\", \"en\", \"pt-BR\" ou \"auto\" "
                                 "(vazio = Global).", code="invalid_language")
            updates["language"] = lang.strip()
        if "overrides" in options:
            ov = options.get("overrides")
            ov = {} if ov is None else ov
            check_settings_patch(ov)
            updates["overrides"] = normalize_settings_patch(sanitize_overrides(ov))
        if "preserve" in options:
            pv = options.get("preserve")
            pv = [] if pv is None else pv
            if not isinstance(pv, list):
                raise InputError("Lista de cenas protegidas inválida.", code="bad_arguments")
            updates["preserve"] = clean_preserve_entries(pv)
        with self._lock:
            item = self._find_item(path)
            if item is None:
                raise InputError("Esta pasta não está na lista.", code="folder_not_listed")
            for k, v in updates.items():
                setattr(item, k, v)
            self._save_session()
        self._publish_state("folders")
        return self._folder_dicts()

    # ------------------------------------------------------------ protected scenes ("Preservar cena")

    def _folder_takes(self, path: Any) -> tuple[FolderItem, list[Any]]:
        item = self._find_item(path)
        if item is None:
            raise InputError("Esta pasta não está na lista.", code="folder_not_listed")
        with self._lock:
            item = FolderItem.from_dict(item.to_dict())
        self._check_dir(item.path)
        out_dir = self._output_dir()
        paths = [Path(p) for p in media.discover_takes(item.path)]
        paths, _ = pipeline.JobRunner._without_outputs(paths, Path(item.path), out_dir, os.path.basename(item.path))
        infos = []
        for p in paths:
            try:
                infos.append(self._probe_cached(p)[1])
            except TakeCutError as exc:
                infos.append(exc)
        return item, list(zip(paths, infos))

    def _scenes_view(self, item: FolderItem, takes: list[Any], scans: dict[str, Any]) -> dict:
        with self._lock:
            base = self._settings.copy()
        prof = self._cached_profile(item.profile) if item.profile else None
        eff = item.effective_settings(prof or base)
        rows = []
        for p, info in takes:
            row: dict[str, Any] = {"name": p.name}
            if isinstance(info, TakeCutError):
                row.update(error=info.message)
            else:
                scan = scans.get(p.name)
                row.update(duration=round(float(info.duration), 3), has_audio=bool(info.has_audio),
                           width=info.width, height=info.height,
                           scenes=[sc.to_dict() for sc in scan.scenes] if scan is not None else None)
            row["protected"] = [e for e in item.preserve if e["take"].casefold() == p.name.casefold()]
            rows.append(row)
        names = {p.name.casefold() for p, _ in takes}
        return {
            "folder": item.path,
            "takes": rows,
            "preserve": item.preserve,
            "missing": [e for e in item.preserve if e["take"].casefold() not in names],
            "preserve_visual": bool(eff.cut.preserve_visual),
            "cut_off": eff.cut.preset == "off",
        }

    @_api
    def folder_scenes(self, path: Any, scan: Any = False) -> dict:
        """The takes of a folder for the "Preservar cenas" review: duration, the scenes the visual check found
        (None = not checked yet) and what the person protected. scan=True runs the check for the takes that do not
        have it yet (the next processing of the folder reuses it)."""
        item, takes = self._folder_takes(path)
        scans: dict[str, Any] = {}
        for p, info in takes:
            if isinstance(info, TakeCutError):
                continue
            try:
                scans[p.name] = pipeline.visual_scan(item.path, info, analyze=scan is True)
            except TakeCutError as exc:
                self._bus.log(f"Análise visual de {p.name}: {exc.message}", "warn")
                scans[p.name] = None
        return self._scenes_view(item, takes, scans)

    @_api
    def take_frame(self, path: Any, take: Any, at: Any = 0.0, width: Any = 200) -> dict:
        """A small picture of one take of a listed folder at `at` seconds (data URL)."""
        _, takes = self._folder_takes(path)
        match = next((p for p, info in takes if isinstance(take, str) and p.name == take
                      and not isinstance(info, TakeCutError)), None)
        if match is None:
            raise InputError("Este vídeo não está na pasta.", code="take_not_found")
        try:
            at_s = max(0.0, float(at))
            w = int(width)
        except (TypeError, ValueError):
            raise InputError("Tempo inválido.", code="bad_arguments")
        png = scenes.frame_png(match, at_s, w)
        return {"image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"), "at": at_s}

    # ------------------------------------------------------------ settings / config

    @_api
    def update_settings(self, patch: Any) -> dict:
        if patch is None:
            patch = {}
        if not isinstance(patch, dict):
            raise InputError("Alteração de configurações inválida.", code="bad_arguments")
        check_settings_patch(patch)
        with self._lock:
            self._settings = self._settings.merged(patch)
            self._save_settings()
            out = self._settings.to_dict()
        self._publish_state("settings")
        return out

    @_api
    def reset_settings(self) -> dict:
        with self._lock:
            self._settings = Settings()
            self._save_settings()
            out = self._settings.to_dict()
        self._publish_state("settings")
        return out

    @staticmethod
    def _tool_path(raw: str, what: str) -> str:
        """Normalized absolute path (quotes stripped, %VARS%/~ expanded) or "" (R19)."""
        if not raw or not raw.strip():
            return ""
        try:
            return _expand(raw)
        except InputError:
            raise ConfigError(f"Caminho inválido para {what}.", code=f"{what.lower()}_path_invalid") from None

    @_api
    def update_app_config(self, patch: Any) -> dict:
        if patch is None:
            patch = {}
        if not isinstance(patch, dict):
            raise InputError("Alteração de configurações inválida.", code="bad_arguments")
        patch = dict(patch)
        if "ffmpeg_path" in patch and isinstance(patch["ffmpeg_path"], str):
            value = self._tool_path(patch["ffmpeg_path"], "ffmpeg")
            patch["ffmpeg_path"] = ffmpeg_file(value) if value else ""
        if "deepfilter_path" in patch and isinstance(patch["deepfilter_path"], str):
            patch["deepfilter_path"] = self._tool_path(patch["deepfilter_path"], "deepfilter")
        if isinstance(patch.get("capcut_mcp_path"), str):
            raw = patch["capcut_mcp_path"].strip().strip('"')
            value = _expand(raw) if raw else ""
            if value and not os.path.isfile(value):
                raise ConfigError(f"capcut-mcp.exe não encontrado em \"{value}\".", code="capcut_mcp_path_invalid")
            patch["capcut_mcp_path"] = value
        if isinstance(patch.get("mcp_allowed_roots"), list):
            roots = []
            for r in patch["mcp_allowed_roots"]:
                try:
                    roots.append(_expand(r))
                except InputError:
                    raise InputError(f"Pasta permitida inválida: {r!r}", code="invalid_path") from None
            patch["mcp_allowed_roots"] = roots
        with self._lock:
            old = self._cfg
            new = old.merged(patch)
            # Only the real tools are accepted, whoever calls (R16): ffmpeg(.exe) + ffprobe(.exe), deep-filter(.exe).
            if new.ffmpeg_path != old.ffmpeg_path and new.ffmpeg_path:
                problem = ffmpeg_path_problem(new.ffmpeg_path)
                if problem:
                    raise ConfigError(f"FFmpeg inválido em \"{new.ffmpeg_path}\": {problem}. Informe o ffmpeg{_EXE} "
                                      f"(ou a pasta que o contém) com o ffprobe{_EXE} na mesma pasta.",
                                      code="ffmpeg_path_invalid")
            if new.deepfilter_path != old.deepfilter_path and new.deepfilter_path:
                problem = deepfilter_path_problem(new.deepfilter_path)
                if problem:
                    raise ConfigError(f"DeepFilterNet inválido em \"{new.deepfilter_path}\": {problem}.",
                                      code="deepfilter_path_invalid")
            self._cfg = new
            self._save_config()
            out = new.to_dict()
        self._ffmpeg_custom()
        sig = lambda c: (c.engine, c.whisper_model, c.fallback_to_local)  # noqa: E731
        if sig(new) != sig(old) and not self._runner.busy():
            from .transcribe import release_unused_models

            release_unused_models(new)  # free models the new config no longer uses now, not at the next transcription
        self._publish_state("app_config")
        return out

    # ------------------------------------------------------------ profiles

    @_api
    def list_profiles(self) -> list[str]:
        return self._profile_names()

    @_api
    def get_profile(self, name: Any) -> dict:
        return self._profile_settings(name).to_dict()

    @_api
    def save_profile(self, name: Any, overwrite: bool = False) -> list[str]:
        n = validate_profile_name(name)
        existing = self._existing_profile(n)
        if existing is not None and overwrite is not True:
            raise InputError(f"Já existe um perfil chamado \"{existing.stem}\". Confirme para substituí-lo.",
                             code="profile_exists", detail=existing.stem)
        p = existing or self._new_profile_path(n)
        with self._lock:
            settings = self._settings.copy()
            self._write_profile(p, settings)
            self._cfg = self._cfg.merged({"last_profile": p.stem})
            self._save_config()
        self._bus.log(f"Perfil \"{p.stem}\" salvo.", "info")
        self._publish_state("profiles", "app_config")
        return self._profile_names()

    @_api
    def update_profile(self, name: Any, patch: Any = None, create: bool = True, base: Any = None) -> dict:
        patch = {} if patch is None else patch
        check_settings_patch(patch)
        existing = self._existing_profile(name)
        if existing is not None:
            p = existing
            settings = self._read_profile(p)
        else:
            if create is not True:
                n = validate_profile_name(name)
                raise InputError(f"Perfil \"{n}\" não encontrado.", code="profile_not_found")
            p = self._new_profile_path(name)
            b = base.strip() if isinstance(base, str) else ""
            if b in ("", "global"):
                with self._lock:
                    settings = self._settings.copy()
            elif b == "defaults":
                settings = Settings()
            else:
                settings = self._profile_settings(b)
        settings = settings.merged(patch)
        self._write_profile(p, settings)
        self._bus.log(f"Perfil \"{p.stem}\" {'atualizado' if existing else 'criado'}.", "info")
        self._publish_state("profiles")
        if existing is not None:
            self._publish_state("folders")
        return {"name": p.stem, "settings": settings.to_dict(), "created": existing is None}

    @_api
    def load_profile(self, name: Any) -> dict:
        p = self._resolve_profile(name)
        settings = self._read_profile(p)
        with self._lock:
            self._settings = settings
            self._save_settings()
            self._cfg = self._cfg.merged({"last_profile": p.stem})
            self._save_config()
            out = self._settings.to_dict()
        self._publish_state("settings", "app_config")
        return out

    @_api
    def delete_profile(self, name: Any) -> list[str]:
        p = self._resolve_profile(name)
        n = p.stem
        with self._lock:
            p.unlink()
            self._forget_profile(p)
            changed = False
            for it in self._folders:
                if it.profile and it.profile.casefold() == n.casefold():
                    it.profile = ""
                    changed = True
            if changed:
                self._save_session()
            if self._cfg.last_profile.casefold() == n.casefold():
                self._cfg = self._cfg.merged({"last_profile": ""})
                self._save_config()
        self._publish_state("profiles", *(("folders",) if changed else ()))
        return self._profile_names()

    # ------------------------------------------------------------ output folder / opening files

    @_api
    def choose_output_folder(self) -> dict:
        chosen = self._dialog("FOLDER", directory=str(self._output_dir()) if self._output_dir().exists() else "")
        if chosen:
            return self._set_output(chosen[0])
        return self._cfg.to_dict()

    @_api
    def set_output_folder(self, path: Any) -> dict:
        return self._set_output(path)

    def _set_output(self, path: Any) -> dict:
        if path is None or (isinstance(path, str) and not path.strip()):
            value = ""
        else:
            p = _expand(path)
            if os.path.exists(p) and not os.path.isdir(p):
                raise InputError(f"O caminho não é uma pasta: {p}", code="not_a_folder")
            try:
                os.makedirs(p, exist_ok=True)
            except OSError as exc:
                raise ConfigError(f"Não foi possível criar a pasta de saída: {p}", code="output_dir", detail=str(exc)) from exc
            value = p
        with self._lock:
            self._cfg = self._cfg.merged({"output_dir": value})
            self._save_config()
            out = self._cfg.to_dict()
        self._publish_state("app_config")
        return out

    @_api
    def open_output_folder(self) -> dict:
        out = self._output_dir()
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"Não foi possível criar a pasta de saída: {out}", code="output_dir", detail=str(exc)) from exc
        opened = False
        if desktop_session():
            try:
                _open_in_os(str(out))
                opened = True
            except OSError as exc:
                self._bus.log(f"Não foi possível abrir a pasta de saída: {exc}", "warn")
        return {"path": str(out), "opened": opened}

    def _allowed_roots(self) -> list[str]:
        roots = [str(self._output_dir()), str(cache_dir())]
        with self._lock:
            roots += [f.path for f in self._folders]
        for j in self._job_records().values():
            if j.get("output"):
                roots.append(os.path.dirname(j["output"]))
            if j.get("report"):
                roots.append(os.path.dirname(j["report"]))
        return [_real(r) for r in roots if r]

    @_api
    def open_path(self, path: Any, reveal: bool = False) -> dict:
        p = _expand(path)
        real = _real(p)
        if not any(_within(real, r) for r in self._allowed_roots()):
            raise InputError("Por segurança, só é possível abrir arquivos da pasta de saída, das pastas da lista ou do cache.",
                             code="path_not_allowed")
        if not os.path.exists(p):
            raise InputError(f"Arquivo ou pasta não encontrado: {p}", code="not_found")
        if os.path.isfile(p) and Path(p).suffix.lower() not in OPENABLE_EXTS:
            raise InputError(f"Este tipo de arquivo não pode ser aberto pelo {APP_NAME}.", code="path_not_allowed")
        _open_in_os(os.path.realpath(p), bool(reveal))
        return {"path": p}

    # ------------------------------------------------------------ API keys

    def _secret_name(self, provider: Any) -> str:
        name = SECRET_PROVIDERS.get(provider if isinstance(provider, str) else "")
        if not name:
            raise InputError("Provedor desconhecido.", code="unknown_provider")
        return name

    @_api
    def set_api_key(self, provider: Any, key: Any, consent: Any = False) -> dict:
        """A chave e da pessoa e o envio do audio para o servico pago so vale com a autorizacao EXPLICITA dela
        (`consent=True`, a caixa "Confirmo que a chave e minha e autorizo enviar o audio"): o servidor confere e
        grava quando foi dada (cifrada junto da chave, presa ao usuario do Windows)."""
        name = self._secret_name(provider)
        k = _KEY_JUNK.sub("", key) if isinstance(key, str) else ""
        if not k:
            raise InputError("Informe a chave da API.", code="empty_key")
        if consent is not True:
            raise InputError("Para usar a transcrição na nuvem, confirme que a chave é sua e autorize o envio do áudio "
                             "dos takes para a AssemblyAI.", code="consent_required")
        if not API_KEY_RE.fullmatch(k):
            raise InputError("A chave contém caracteres inválidos. Copie somente a chave (letras e números), sem "
                             "espaços ou símbolos.", code="invalid_key")
        from .transcribe import assemblyai

        timeout = max(5, min(30, int(self._cfg.network_timeout_s)))
        if not assemblyai.validate_key(k, timeout_s=timeout):
            raise TranscriptionError("A AssemblyAI recusou esta chave. Confira se ela foi copiada corretamente.", code="auth")
        secret_store.set_secret(name, k)
        secret_store.set_secret(f"{name}.consent", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        self._bus.log("Chave da AssemblyAI salva com segurança (envio do áudio autorizado por você).", "success")
        self._publish_state("app_config")
        return {"configured": True, "masked": secret_store.masked(name)}

    @_api
    def delete_api_key(self, provider: Any) -> dict:
        name = self._secret_name(provider)
        secret_store.delete_secret(name)
        secret_store.delete_secret(f"{name}.consent")
        with self._lock:
            if provider == "assemblyai" and self._cfg.engine == "assemblyai":
                self._cfg = self._cfg.merged({"engine": "whisper"})
                self._save_config()
                self._bus.log("Chave removida: a transcrição voltou para o Whisper local.", "info")
            out = {"configured": False, "masked": None, "app_config": self._cfg.to_dict()}
        self._publish_state("app_config")
        return out

    @_api
    def api_key_status(self, provider: Any) -> dict:
        name = self._secret_name(provider)
        m = secret_store.masked(name)
        return {"configured": m is not None, "masked": m}

    # ------------------------------------------------------------ whisper models

    @_api
    def list_models(self) -> list[dict]:
        from .transcribe import local_whisper

        out = []
        with self._lock:
            downloads = {k: dict(v) for k, v in self._downloads.items()}
        for m in local_whisper.list_models():
            d = downloads.get(m["id"])
            active = bool(d and d["thread"].is_alive())
            out.append({**m, "downloading": active, "progress": d["progress"] if active else None})
        return out

    @_api
    def download_model(self, model_id: Any) -> dict:
        from .transcribe import local_whisper

        if not isinstance(model_id, str) or model_id not in local_whisper.MODELS:
            raise InputError("Modelo desconhecido.", code="model_unknown")
        with self._lock:
            cur = self._downloads.get(model_id)
            if cur and cur["thread"].is_alive():
                return {"started": False, "id": model_id, "downloading": True}
        if local_whisper.is_cached(model_id):
            return {"started": False, "id": model_id, "cached": True}
        token = CancelToken()
        th = threading.Thread(target=self._download_worker, args=(model_id, token), name=f"takecut-model-{model_id}",
                              daemon=True)
        with self._lock:
            self._downloads[model_id] = {"thread": th, "token": token, "progress": 0.0}
        th.start()
        return {"started": True, "id": model_id}

    def _download_worker(self, model_id: str, token: CancelToken) -> None:
        from .transcribe import local_whisper

        bus = self._bus
        last = {"p": -1.0}

        def progress(f: float) -> None:
            f = max(0.0, min(1.0, float(f)))
            with self._lock:
                if model_id in self._downloads:
                    self._downloads[model_id]["progress"] = f
            if f - last["p"] >= 0.01 or f >= 1.0:
                last["p"] = f
                bus.publish("model", id=model_id, state="downloading", progress=round(f, 4))

        def log(message: str, level: str = "info") -> None:
            bus.log(message, level, job_name="Whisper")

        bus.publish("model", id=model_id, state="downloading", progress=0.0)
        try:
            local_whisper.download_model(model_id, log=log, cancel=token, on_progress=progress)
            bus.publish("model", id=model_id, state="done", progress=1.0, cached=True)
        except TakeCutError as exc:
            state = "cancelled" if exc.kind == "cancelled" else "failed"
            if state == "failed":
                bus.log(exc.message, "error", job_name="Whisper")
            bus.publish("model", id=model_id, state=state, error=_clean(exc.to_dict()))
        except Exception as exc:
            err = TranscriptionError(f"Falha ao baixar o modelo '{model_id}': {exc}", code="model_download",
                                     detail=traceback.format_exc())
            bus.log(err.message, "error", job_name="Whisper")
            bus.publish("model", id=model_id, state="failed", error=_clean(err.to_dict()))
        finally:
            with self._sysinfo_lock:
                self._sysinfo = None

    # ------------------------------------------------------------ preview

    @_api
    def render_preview(self, options: Any = None) -> dict:
        opts = options if isinstance(options, dict) else {}
        patch = opts.get("settings")
        if patch is not None and not isinstance(patch, dict):
            raise InputError("Configurações de pré-visualização inválidas.", code="bad_arguments")
        folder = opts.get("folder")
        folder = folder if isinstance(folder, str) and folder.strip() else None
        if folder is None:
            for it in self._copy_items():  # "Auto": first folder that has videos (R10)
                if media.folder_summary(it.path)["takes"] > 0:
                    folder = it.path
                    break
        item = self._find_item(folder) if folder else None
        with self._lock:
            base = self._settings.copy()
            item = FolderItem.from_dict(item.to_dict()) if item is not None else None
        if item is not None and opts.get("use_folder_settings") is True:
            base = item.effective_settings(self._base_settings(item, base))
        settings = base.merged(patch) if patch else base
        try:
            max_width = int(opts.get("max_width") or 540)
        except (TypeError, ValueError):
            max_width = 540
        max_width = max(120, min(1920, max_width))
        sample = opts.get("sample_text") if isinstance(opts.get("sample_text"), str) else None
        hl_override = opts.get("headline_text") if isinstance(opts.get("headline_text"), str) else None
        if not (hl_override and hl_override.strip()):
            hl_override = item.headline_text if item and item.headline_text and item.headline_text.strip() else None
        custom = self._ffmpeg_custom()
        live = opts.get("live_arrow") is True
        with self._preview_lock:
            res = self._render_preview_locked(settings, folder, sample, hl_override, max_width, live_arrow=live)
        if custom["warning"]:
            res["warnings"].append(custom["warning"])
        res["request_id"] = opts.get("request_id")
        res["folder"] = folder
        return res

    def _render_preview_locked(self, s: Settings, folder: str | None, sample: str | None, hl_override: str | None,
                               max_width: int, live_arrow: bool = False) -> dict:
        """live_arrow: the balloon is left out of the still and returned apart (`arrow_live`), so the panel can show
        it pulsing over the frame exactly as the final video does."""
        work = cache_dir() / "preview"
        work.mkdir(parents=True, exist_ok=True)
        canvas = canvas_size(s.format)
        W, H = canvas
        warnings: list[str] = []
        bg: Path | None = None
        if folder:
            try:
                bg = self._background(folder, s.format)
            except TakeCutError as exc:
                warnings.append(f"Não foi possível usar o vídeo como fundo da pré-visualização: {exc.message}")
            except Exception as exc:
                warnings.append(f"Não foi possível usar o vídeo como fundo da pré-visualização: {exc}")
        index = fonts.get_font_index()
        ass_name = None
        rects: dict[str, tuple | None] = {"captions": None, "headline": None, "arrow": None}
        words_source = None
        preview_at = PREVIEW_AT_S
        if s.captions.enabled:
            texts: list[str] = []
            if folder:
                try:
                    cached = pipeline.cached_words(folder, 0) or []
                except Exception:
                    cached = []
                texts = [w.text.strip() for w in cached if str(w.text).strip()][:PREVIEW_MAX_WORDS]
            if texts:
                words_source = "transcript"
                words = captions.sample_words(" ".join(texts))
            else:
                words_source = "sample"
                words = captions.sample_words(sample) if sample and sample.strip() else captions.sample_words()
            if s.captions.font and index.resolve(s.captions.font) is None:
                warnings.append(f"A fonte \"{s.captions.font}\" não foi encontrada; usando a fonte padrão do estilo.")
            doc = captions.build_ass(words, s.captions, canvas, duration=words[-1].end + 1.0, fonts=index)
            (work / "preview.ass").write_text(doc.text, encoding="utf-8")
            self._sync_fonts(work / "fonts", doc.font_files or [])
            ass_name = "preview.ass"
            rects["captions"] = self._caption_rect(s, canvas)
            if getattr(captions.get_style(s.captions.style), "reveal", "none") == "fade":
                preview_at = _first_chunk_complete_at(doc.text, words)
        ovs = []
        if s.headline.enabled:
            spec = overlays.render_headline(s.headline, canvas, work / "headline.png", fonts=index, text_override=hl_override)
            if spec is None:
                warnings.append("O título está ativado, mas sem texto.")
            else:
                ovs.append(self._local_overlay(spec, work))
                rects["headline"] = self._ink_rect(spec, work / "headline.png")
        arrow_live = None
        if s.arrow.enabled:
            spec = overlays.render_arrow(s.arrow, canvas, work / "arrow.png", 60.0)
            if spec is not None:
                rects["arrow"] = self._ink_rect(spec, work / "arrow.png")
                if live_arrow:
                    arrow_live = {
                        "image": "data:image/png;base64," + base64.b64encode((work / "arrow.png").read_bytes()).decode("ascii"),
                        "x": spec.x / W, "y": spec.y / H, "w": spec.w / W, "h": spec.h / H,
                        "pulse_min": float(spec.pulse_min), "pulse_hz": float(spec.pulse_hz),
                    }
                else:
                    ovs.append(self._local_overlay(spec, work))
        out = work / "preview.png"
        render.render_preview(out, canvas, work_dir=work, background_png=bg, ass_name=ass_name, overlays=ovs,
                              at_s=preview_at, max_width=max_width)
        data = out.read_bytes()
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
        platform_ = s.captions.safe_zone
        conflicts = {k: (safezones.conflicts(r, s.format.orientation, platform_, canvas) if r else []) for k, r in rects.items()}
        boxes = {k: ({"x0": r[0] / W, "y0": r[1] / H, "x1": r[2] / W, "y1": r[3] / H} if r else None) for k, r in rects.items()}
        return {
            "image": "data:image/png;base64," + base64.b64encode(data).decode("ascii"),
            "width": width,
            "height": height,
            "canvas": [W, H],
            "warnings": warnings,
            "conflicts": conflicts,
            "boxes": boxes,
            "background": "frame" if bg is not None else "neutral",
            "words_source": words_source,
            "safe_zones": safezones.zones(s.format.orientation, platform_),
            "arrow_live": arrow_live,
        }

    @staticmethod
    def _caption_rect(s: Settings, canvas: tuple[int, int]) -> tuple[float, float, float, float]:
        W, H = canvas
        cap = s.captions
        preset = captions.get_style(cap.style)
        k = min(W, H) / 1080.0
        fs = preset.base_size * cap.size * cap.position.scale * k
        words = cap.max_words if cap.max_words > 0 else preset.max_words
        lines = max(1, min(preset.max_lines, words))
        edge = max(cap.stroke * k, fs * 0.16 if preset.box else 0.0)
        return safezones.element_rect(cap.position, canvas, lines * fs + 2 * edge)

    @staticmethod
    def _ink_rect(spec: Any, png: Path) -> tuple[float, float, float, float]:
        """Canvas rect of the visibly opaque part of an overlay PNG (its soft shadow/padding is not counted)."""
        full = (spec.x, spec.y, spec.x + spec.w, spec.y + spec.h)
        try:
            from PIL import Image

            with Image.open(png) as im:
                alpha = im.convert("RGBA").getchannel("A")
                sx, sy = spec.w / max(1, im.width), spec.h / max(1, im.height)
            bb = alpha.point(lambda v: 255 if v >= 128 else 0).getbbox()
        except Exception:
            return full
        if not bb:
            return full
        return (spec.x + bb[0] * sx, spec.y + bb[1] * sy, spec.x + bb[2] * sx, spec.y + bb[3] * sy)

    @staticmethod
    def _local_overlay(spec: Any, work: Path) -> Any:
        p = Path(str(spec.png))
        if not p.is_absolute():
            return spec
        if p.parent.resolve() != work.resolve():
            shutil.copy2(p, work / p.name)
        return replace(spec, png=p.name)

    @staticmethod
    def _sync_fonts(fonts_dir: Path, files: list[str]) -> None:
        fonts_dir.mkdir(parents=True, exist_ok=True)
        wanted = {Path(f).name.lower(): Path(f) for f in files if f and Path(f).is_file()}
        for existing in fonts_dir.iterdir():
            if existing.name.lower() not in wanted:
                try:
                    existing.unlink()
                except OSError:
                    pass
        for name, src in wanted.items():
            dst = fonts_dir / src.name
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dst)

    def _probe_cached(self, path: Path) -> Any:
        st = path.stat()
        pkey = (os.path.normcase(str(path.resolve())), st.st_size, st.st_mtime_ns)
        info = self._probe_cache.get(pkey)
        if info is None:
            info = media.probe(path)
            if len(self._probe_cache) > 400:
                self._probe_cache.clear()
            self._probe_cache[pkey] = info
        return pkey, info

    def _background(self, folder: str, fmt: FormatSettings) -> Path | None:
        takes = media.discover_takes(folder)
        if not takes:
            return None
        take = Path(takes[0])
        pkey, info = self._probe_cached(take)
        key = stable_hash({"v": PREVIEW_BG_VERSION, "take": list(pkey), "o": fmt.orientation, "fit": fmt.fit_mode, "pad": fmt.pad_color,
                           "res": fmt.resolution})
        bgdir = cache_dir() / "preview" / "bg"
        bgdir.mkdir(parents=True, exist_ok=True)
        out = bgdir / f"{key}.png"
        if out.exists() and out.stat().st_size > 0:
            return out
        at = min(1.0, max(0.0, float(info.duration) * 0.3))
        render.extract_frame(take, at, out, fmt, int(info.width), int(info.height))
        files = sorted(bgdir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[PREVIEW_BG_KEEP:]:
            try:
                old.unlink()
            except OSError:
                pass
        return out

    # ------------------------------------------------------------ processing

    def _warn_tool_fallbacks(self) -> None:
        custom = self._ffmpeg_custom()
        if custom["warning"]:
            self._bus.log(custom["warning"], "warn")

    def _submit(self, item: FolderItem, global_settings: Settings, force: bool = False) -> Any:
        # The runner renders with item.effective_settings(base): pass the BASE (profile or global settings).
        return self._runner.submit(item, self._base_settings(item, global_settings), force=force)

    @_api
    def start_processing(self, paths: Any = None, force: bool = False) -> list[dict]:
        if paths is not None and not isinstance(paths, (list, tuple, str)):
            raise InputError("Lista de pastas inválida.", code="bad_arguments")
        if isinstance(paths, str):
            paths = [paths]
        explicit = bool(paths)
        keys: set[str] = set()
        for p in paths or []:
            it = self._find_item(p)
            if it is not None:
                keys.add(_norm(it.path))
            else:
                keys.update(_norm(x) for x in self._add_resolved([p]))
        items = [it for it in self._copy_items() if not explicit or _norm(it.path) in keys]
        if not items:
            raise InputError("Adicione pelo menos uma pasta com vídeos.", code="no_folders")
        if not explicit:  # "Processar tudo": folders without readable videos are skipped (R5)
            ready = [it for it in items if media.folder_summary(it.path)["takes"] > 0]
            for it in items:
                if it not in ready:
                    self._bus.log(f"\"{os.path.basename(it.path)}\" ignorada: nenhum vídeo legível na pasta.", "warn")
            if not ready:
                raise InputError("Nenhuma das pastas da lista contém vídeos legíveis.", code="no_processable_folders")
            items = ready
        with self._lock:
            global_settings = self._settings.copy()
        self._warn_tool_fallbacks()
        forced = force is True
        jobs = []
        for it in items:
            active = None if forced else self._active_job_for(it.path)
            job = active if active is not None else self._submit(it, global_settings, forced)
            jobs.append(job.to_dict())
        self._publish_state("jobs")
        return jobs

    @_api
    def cancel_job(self, job_id: Any) -> dict:
        job = self._runner.cancel(str(job_id or ""))
        if job is None:
            return self._job_record(job_id)
        self._publish_state("jobs")
        return job.to_dict()

    @_api
    def cancel_all(self) -> dict:
        n = self._runner.cancel_all()
        if n:
            self._publish_state("jobs")
        return {"cancelled": n}

    @_api
    def retry_job(self, job_id: Any) -> dict:
        rec = self._job_record(job_id)
        if rec.get("state") in ACTIVE_STATES:
            return rec
        folder = str(rec.get("folder") or "")
        listed = self._find_item(folder)
        with self._lock:
            item = FolderItem.from_dict(listed.to_dict()) if listed is not None else None
            global_settings = self._settings.copy()
        if item is None:
            item = FolderItem(path=folder, profile=rec.get("profile") or "", headline_text=rec.get("headline_text"))
        active = self._active_job_for(folder)
        if active is not None:
            return active.to_dict()
        base = self._base_settings(item, global_settings)
        self._warn_tool_fallbacks()
        job = self._runner.retry(rec["id"], item=item, settings=base)
        self._publish_state("jobs")
        return job.to_dict()

    @_api
    def list_jobs(self, state: Any = None, limit: Any = 100) -> list[dict]:
        if state not in (None, "", "all") and state not in JOB_STATE_FILTERS:
            raise InputError(f"Estado inválido. Use um destes: {', '.join(JOB_STATE_FILTERS)}.", code="bad_arguments")
        try:
            n = max(1, min(1000, int(limit if limit is not None else 100)))
        except (TypeError, ValueError):
            raise InputError("Limite inválido.", code="bad_arguments") from None
        recs = list(self._job_records().values())
        if state == "active":
            recs = [r for r in recs if r.get("state") in ACTIVE_STATES]
        elif state not in (None, "", "all"):
            recs = [r for r in recs if r.get("state") == state]
        recs.sort(key=lambda r: float(r.get("created") or 0), reverse=True)
        return recs[:n]

    @_api
    def get_job(self, job_id: Any) -> dict:
        return self._job_record(job_id)

    @_api
    def prepare_capcut(self, job_id: Any) -> dict:
        """Start (or retry) the optional CapCut project of a done job. Idempotent: returns the current capcut state."""
        rec = self._job_record(job_id)
        if rec.get("state") != "done":
            raise InputError("O projeto do CapCut só pode ser preparado para vídeos concluídos.", code="job_not_done")
        return self._capcut.request(rec["id"], manual=True)

    @_api
    def open_in_capcut(self, job_id: Any) -> dict:
        """Launch CapCut for a ready project. CapCut has no deep link: the user picks the project in its list."""
        rec = self._job_record(job_id)
        cc = rec.get("capcut") if isinstance(rec.get("capcut"), dict) else {}
        if cc.get("state") != "ready" or not cc.get("project"):
            raise InputError("O projeto do CapCut desta tarefa ainda não está pronto.", code="capcut_not_ready")
        if not cc.get("folder") or not os.path.isdir(cc["folder"]):
            raise InputError(f"O projeto \"{cc['project']}\" não existe mais na pasta de projetos do CapCut.",
                             code="capcut_project_missing")
        exe = None
        if desktop_session():
            try:
                exe = capcut.open_capcut()
            except OSError as exc:
                self._bus.log(f"Não foi possível abrir o CapCut: {exc}", "warn")
        msg = f"Abra o projeto {cc['project']} na lista de projetos do CapCut"
        return {"project": cc["project"], "folder": cc["folder"], "opened": bool(exe), "message": msg,
                "note": "O CapCut não permite abrir um projeto direto por link: escolha-o na lista de projetos."}

    @_api
    def get_job_logs(self, job_id: Any, tail: Any = 200) -> dict:
        rec = self._job_record(job_id)
        try:
            n = max(1, min(5000, int(tail if tail is not None else 200)))
        except (TypeError, ValueError):
            raise InputError("Quantidade de linhas inválida.", code="bad_arguments") from None
        lines = self._bus.logs_for(rec["id"], n)
        source = "memory" if lines else "none"
        if not lines:
            log_file = rec.get("log") or str(pipeline.folder_work_dir(rec.get("folder") or "") / "final" / "job.log")
            newest = max((r for r in self._job_records().values() if _norm(r.get("folder") or "") == _norm(rec["folder"])),
                         key=lambda r: float(r.get("created") or 0), default=rec)
            if newest.get("id") == rec["id"] and os.path.isfile(log_file):
                try:
                    with open(log_file, encoding="utf-8", errors="replace") as fh:
                        lines = [ln.rstrip("\n") for ln in fh.readlines()[-n:]]
                    source = "file"
                except OSError:
                    lines = []
        return {"job_id": rec["id"], "name": rec.get("name"), "state": rec.get("state"), "stage": rec.get("stage"),
                "error": rec.get("error"), "lines": lines, "source": source}

    @_api
    def list_outputs(self, limit: Any = 100) -> list[dict]:
        try:
            n = max(1, min(1000, int(limit if limit is not None else 100)))
        except (TypeError, ValueError):
            raise InputError("Limite inválido.", code="bad_arguments") from None
        files: dict[str, str] = {}
        out_dir = self._output_dir()
        try:
            with os.scandir(out_dir) as it:
                for e in it:
                    low = e.name.lower()
                    if e.is_file() and low.endswith(".mp4") and ".partial" not in low and not low.startswith("."):
                        files[_norm(e.path)] = e.path
        except OSError:
            pass
        by_path: dict[str, dict] = {}
        for r in sorted(self._job_records().values(), key=lambda r: float(r.get("created") or 0)):
            outp = r.get("output")
            if r.get("state") == "done" and isinstance(outp, str) and outp:
                by_path[_norm(outp)] = r
                if os.path.isfile(outp):
                    files.setdefault(_norm(outp), outp)
        entries = []
        for key, path in files.items():
            try:
                st = os.stat(path)
            except OSError:
                continue
            entries.append((st.st_mtime, key, path, st.st_size))
        entries.sort(reverse=True)
        out = []
        for mtime, key, path, size in entries[:n]:
            r = by_path.get(key)
            dur = None
            stats = (r or {}).get("stats") or {}
            if isinstance(stats.get("output_duration"), (int, float)):
                dur = float(stats["output_duration"])
            else:
                try:
                    dur = round(float(self._probe_cached(Path(path))[1].duration), 3)
                except Exception:
                    dur = None
            out.append({"path": path, "name": os.path.basename(path), "size": size, "mtime": mtime, "duration": dur,
                        "job_id": (r or {}).get("id"), "folder": (r or {}).get("folder")})
        return out

    # ------------------------------------------------------------ editar na timeline

    @_api
    def timeline_videos(self) -> dict:
        return self.timeline.videos()

    @_api
    def timeline_open(self, target: Any) -> dict:
        return self.timeline.open(target)

    @_api
    def timeline_save(self, key: Any, base_revision: Any, project: Any) -> dict:
        return self.timeline.save(key, base_revision, project)

    @_api
    def timeline_export(self, key: Any) -> dict:
        return self.timeline.export(key)

    @_api
    def timeline_export_status(self, key: Any) -> dict:
        return self.timeline.export_status(key)

    @_api
    def timeline_export_cancel(self, key: Any, job_id: Any) -> dict:
        return self.timeline.export_cancel(key, job_id)

    @_api
    def timeline_library_source(self, key: Any, asset_id: Any) -> dict:
        return self.timeline.library_source(key, asset_id)

    @_api
    def poll_events(self, since: Any = 0) -> dict:
        try:
            n = int(since or 0)
        except (TypeError, ValueError):
            n = 0
        return self._bus.poll(n)

    # ------------------------------------------------------------ diagnostics / cache

    @_api
    def get_diagnostic(self) -> str:
        info = self.get_system_info()
        sys_info = info["data"] if info.get("ok") else {}
        with self._lock:
            cfg = self._cfg.to_dict()
            settings = self._settings.to_dict()
            items = [FolderItem.from_dict(f.to_dict()) for f in self._folders]
        folders = self._folder_dicts(items)
        jobs = [j.to_dict() for j in self._runner.jobs()]
        host = self._host
        lines = [
            f"{APP_NAME} {__version__} — diagnóstico ({time.strftime('%Y-%m-%d %H:%M:%S')})",
            f"Modo: {getattr(host, 'mode', None) or self._mode} | pid {os.getpid()} | Python {platform.python_version()} | "
            f"{platform.platform()}",
            f"CPU: {os.cpu_count()} núcleos lógicos | RAM: {sys_info.get('ram_gb')} GB",
        ]
        ff = sys_info.get("ffmpeg") or {}
        lines.append(f"FFmpeg: {'ok' if ff.get('ok') else 'NÃO ENCONTRADO'} | {ff.get('path')} | {ff.get('version')}")
        if ff.get("missing_filters"):
            lines.append(f"Filtros ausentes: {', '.join(ff['missing_filters'])}")
        if ff.get("error"):
            lines.append(f"Erro do FFmpeg: {ff['error']}")
        for warning in (ff.get("warning"), (sys_info.get("deepfilter") or {}).get("warning")):
            if warning:
                lines.append(f"Aviso: {warning}")
        enc = sys_info.get("encoders") or {}
        lines.append("Encoders: " + ", ".join(f"{k}={'sim' if v else 'não'}" for k, v in enc.items()))
        lines.append(f"Encoder escolhido: {sys_info.get('picked_encoder')}")
        models = sys_info.get("whisper_models") or []
        lines.append("Modelos Whisper em cache: " + (", ".join(m["id"] for m in models if m.get("cached")) or "nenhum"))
        lines.append(f"Chave AssemblyAI configurada: {'sim' if secret_store.masked('assemblyai') else 'não'}")
        lines.append(f"Pasta de dados: {home_dir()} | Saída: {self._output_dir()}")
        lines.append(f"Cache: {dir_size(cache_dir()) / 1e6:.1f} MB")
        lines += ["", "== Configuração do aplicativo ==", json.dumps(cfg, ensure_ascii=False, indent=1)]
        lines += ["", "== Configurações atuais ==", json.dumps(settings, ensure_ascii=False, indent=1)]
        lines += ["", f"== Pastas ({len(folders)}) =="]
        for f in folders:
            lines.append(f"- {f['path']} | takes={f['takes']} | perfil={f['profile'] or 'Global'}"
                         + (f" | idioma={f['language']}" if f.get("language") else "")
                         + (" | ajustes próprios" if f.get("overrides") else "")
                         + (f" | erro: {f['error']}" if f.get("error") else ""))
        lines += ["", f"== Tarefas ({len(jobs)}) =="]
        for j in jobs:
            line = f"- {j['name']} [{j['id']}] {j['state']}/{j['stage']} {round(j['progress'] * 100)}% {j['message']}"
            if j.get("error"):
                e = j["error"]
                line += f" | erro {e.get('kind')}/{e.get('code')}: {e.get('message')}"
            if j.get("output"):
                line += f" | saída: {j['output']}"
            lines.append(line)
            for w in j.get("warnings") or []:
                lines.append(f"    aviso: {w}")
        lines += ["", "== Log (últimas 400 linhas) ==", self._bus.log_text(400)]
        return self._redact("\n".join(lines))

    @staticmethod
    def _redact(text: str) -> str:
        for name in SECRET_PROVIDERS.values():
            try:
                value = secret_store.get_secret(name)
            except Exception:
                value = None
            if value and len(value) >= 4:
                text = text.replace(value, "••••")
        return re.sub(r"(?i)(authorization|api[_-]?key|token)(\"?\s*[:=]\s*\"?)([A-Za-z0-9_\-\.]{12,})", r"\1\2••••", text)

    @_api
    def clear_cache(self) -> dict:
        if self._runner.busy():
            raise InputError("Aguarde o término do processamento para limpar o cache.", code="busy")
        root = cache_dir()
        with self._preview_lock:
            before = dir_size(root)
            for child in list(root.iterdir()):
                try:
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink()
                except OSError:
                    pass
            self._probe_cache.clear()
            after = dir_size(root)
        freed = max(0, before - after)
        self._bus.log(f"Cache limpo: {freed / 1e6:.1f} MB liberados.", "info")
        return {"freed_bytes": freed, "bytes": after}

    @_api
    def cache_size(self) -> dict:
        return {"bytes": dir_size(cache_dir())}


PUBLIC_METHODS: frozenset[str] = frozenset(
    name for name, value in vars(Api).items() if not name.startswith("_") and getattr(value, "_takecut_api", False)
)


def _first_chunk_complete_at(ass_text: str, words: list) -> float:
    """Preview instant for word-reveal styles: just before the first chunk leaves the screen, when every word of it
    has already faded in (the default instant would show only the first word). Every line of a chunk is its own
    event and all of them end together, so the first END time marks the chunk (a later line STARTS mid-chunk)."""
    ends = []
    for line in ass_text.splitlines():
        if line.startswith("Dialogue:"):
            h, m, sec = line.split(",", 3)[2].split(":")
            ends.append(round(int(h) * 3600 + int(m) * 60 + float(sec), 2))
    if ends:
        return max(PREVIEW_AT_S, min(ends) - 0.04)
    return (words[-1].start + 0.15) if words else PREVIEW_AT_S


def is_api_method(name: str) -> bool:
    return name in PUBLIC_METHODS


__all__ = ["Api", "PUBLIC_METHODS", "is_api_method", "validate_profile_name", "check_settings_patch",
           "normalize_settings_patch", "desktop_session"]
