"""Job orchestration: one folder of takes -> one finished video.

Stages: prepare -> (audio -> VAD | transcription | visual check, pipelined per take) -> refine (+ protected scenes,
takecut.scenes) -> cut -> assemble/export.
Per-take artifacts are cached under jobs_cache_dir()/<folder hash>/takes/<fingerprint>/ (keyed by the file,
not by its position) so a retry or a re-run with the same settings only redoes what changed.
`submit(item, base)` renders with item.effective_settings(base): base = profile or global settings."""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, __version__
from . import align, captions, denoise, encoders, ffmpeg_utils, fonts, media, overlays, render, scenes, timeline, vad
from . import timeline_editor
from . import transcribe as transcription
from .errors import (
    Cancelled,
    ConfigError,
    ExportError,
    FFmpegError,
    InputError,
    NetworkError,
    ProcessingError,
    TakeCutError,
    TranscriptionError,
)
from .events import EventBus, JobLogger, null_log
from .ffmpeg_utils import CancelToken
from .models import (
    LANGUAGE_RE,
    AppConfig,
    FolderItem,
    Segment,
    Settings,
    TakeInfo,
    Word,
    canvas_size,
    clean_preserve_entries,
    sanitize_overrides,
    stable_hash,
)
from .paths import config_dir, default_output_dir, jobs_cache_dir

CACHE_VERSION = 2  # 2: gap-aware audio alignment (aresample async)
SEGMENTS_CACHE_VERSION = 2
CLIP_CACHE_VERSION = 3  # 3: container-start video alignment, HDR tone mapping, BT.709 tags
DEEPFILTER_CACHE_VERSION = 2
STALE_TAKE_TTL_S = 24 * 3600
OUTPUT_INDEX_FILE = "outputs_index.json"
OUTPUT_INDEX_MAX = 500
JOB_LOGS_KEEP = 30
STAGE_WEIGHTS = {"prepare": 0.02, "audio": 0.13, "transcribe": 0.25, "refine": 0.03, "cut": 0.25, "export": 0.32}
STATES = ("queued", "running", "done", "failed", "cancelled")
STAGES = ("queued", "prepare", "audio", "transcribe", "cut", "assemble", "export", "done")
ACTIVE_STATES = ("queued", "running")
CLOUD_ASR_PARALLEL = 3
MIN_KEEP_S = 0.2
PUBLISH_MIN_DELTA = 0.01
PUBLISH_MIN_INTERVAL = 0.3

PRESERVED_LABELS = {"take": "vídeo inteiro marcado", "range": "trecho marcado", "text": "texto/gráfico na tela",
                    "still": "imagem parada na tela"}

_STAGE_LABELS = {
    "prepare": "preparação",
    "audio": "áudio",
    "transcribe": "transcrição",
    "cut": "corte",
    "assemble": "montagem",
    "export": "exportação",
}


# ---------------------------------------------------------------- small helpers


def _json_default(o: Any) -> Any:
    if is_dataclass(o) and not isinstance(o, type):
        return asdict(o)
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, (set, tuple)):
        return list(o)
    return str(o)


def _jsonable(o: Any) -> Any:
    return json.loads(json.dumps(o, default=_json_default, ensure_ascii=False))


def _replace(src: Path, dst: Path, attempts: int = 30) -> None:
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.1)


def _unlink(path: Path | str | None) -> bool:
    if not path:
        return True
    p = Path(path)
    for _ in range(15):
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return True
        except PermissionError:
            time.sleep(0.15)
        except OSError:
            return False
    return False


def _write_json(path: Path, data: Any) -> None:
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=_json_default), encoding="utf-8")
    _replace(tmp, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _ram_gb() -> float:
    try:
        from .transcribe.local_whisper import total_ram_gb

        return float(total_ram_gb())
    except Exception:
        return 8.0


def resolve_parallel_jobs(cfg: AppConfig) -> int:
    if cfg.max_parallel_jobs and cfg.max_parallel_jobs > 0:
        return int(cfg.max_parallel_jobs)
    return 1 if _ram_gb() < 12 else 2


def resolve_ffmpeg_workers(cfg: AppConfig) -> int:
    if cfg.max_ffmpeg_workers and cfg.max_ffmpeg_workers > 0:
        return int(cfg.max_ffmpeg_workers)
    n = max(1, min(3, (os.cpu_count() or 2) // 2))
    if _ram_gb() < 8:
        n = min(n, 2)
    return n


def _norm_folder(folder: str | os.PathLike) -> str:
    return os.path.normcase(os.path.abspath(str(folder)))


def _job_item(item: Any) -> FolderItem:
    """Own copy of the folder options; a blank headline override means "no override"."""
    if isinstance(item, dict):
        item = FolderItem.from_dict(item)
    elif not isinstance(item, FolderItem):
        item = FolderItem(path=str(item))
    ht = item.headline_text if isinstance(item.headline_text, str) and item.headline_text.strip() else None
    lang = item.language if isinstance(item.language, str) and LANGUAGE_RE.fullmatch(item.language) else ""
    return FolderItem(path=os.path.abspath(str(item.path)), profile=item.profile or "", headline_text=ht,
                      language=lang, overrides=sanitize_overrides(item.overrides),
                      preserve=clean_preserve_entries(item.preserve))


def folder_work_dir(folder: str | os.PathLike) -> Path:
    return jobs_cache_dir() / hashlib.sha1(_norm_folder(folder).encode("utf-8")).hexdigest()[:12]


def take_dir_name(info: TakeInfo) -> str:
    return info.fingerprint()


def take_fingerprint(path: str | os.PathLike) -> str:
    """TakeInfo.fingerprint() of a file without probing it (same path/size/mtime identity)."""
    st = os.stat(path)
    return TakeInfo(os.path.abspath(str(path)), 0.0, 0, 0, 0.0, 0, False, "", "", int(st.st_size),
                    float(st.st_mtime)).fingerprint()


def _same_dir(a: str | os.PathLike, b: str | os.PathLike) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- outputs index (R24)

_outputs_lock = threading.Lock()


def _outputs_index_path() -> Path:
    return config_dir() / OUTPUT_INDEX_FILE


def recorded_outputs() -> list[dict]:
    """Final videos written by this app, newest last: [{"path","size","job_id","folder","created"}]."""
    data = _read_json(_outputs_index_path())
    items = data.get("outputs") if isinstance(data, dict) else None
    return [d for d in items if isinstance(d, dict) and isinstance(d.get("path"), str)] if isinstance(items, list) else []


def record_output(path: Path, job: "Job") -> None:
    try:
        size = Path(path).stat().st_size
    except OSError:
        return
    entry = {"path": os.path.abspath(str(path)), "size": size, "job_id": job.id, "folder": job.folder,
             "created": time.time()}
    key = os.path.normcase(entry["path"])
    with _outputs_lock:
        items = [d for d in recorded_outputs() if os.path.normcase(d["path"]) != key]
        items.append(entry)
        try:
            _write_json(_outputs_index_path(), {"version": 1, "outputs": items[-OUTPUT_INDEX_MAX:]})
        except OSError:
            pass


def is_recorded_output(path: str | os.PathLike) -> bool:
    key = os.path.normcase(os.path.abspath(str(path)))
    try:
        size = os.stat(path).st_size
    except OSError:
        return False
    return any(os.path.normcase(d["path"]) == key and d.get("size") == size for d in recorded_outputs())


def safe_stem(name: str) -> str:
    stem = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in str(name)).strip().rstrip(". ")
    return stem or "video"


def partial_path_for(out_path: Path) -> Path:
    return out_path.with_name(out_path.stem + ".partial.mp4")


def unique_output_path(out_dir: Path, stem: str, reserved: set[str] | frozenset = frozenset()) -> Path:
    n = 1
    while True:
        p = Path(out_dir) / (f"{stem}.mp4" if n == 1 else f"{stem} ({n}).mp4")
        if not p.exists() and os.path.normcase(str(p)) not in reserved:
            return p
        n += 1


def _take_cache_dir(takes_root: Path, fp: str) -> Path | None:
    d = takes_root / fp
    if d.is_dir():
        return d
    legacy = sorted(p for p in takes_root.glob(f"*_{glob.escape(fp)}") if p.is_dir())
    return legacy[0] if legacy else None


def cached_words(folder: str | os.PathLike, take_index: int = 0) -> list[Word] | None:
    """Words of an already transcribed take (original take timing), or None."""
    takes = folder_work_dir(folder) / "takes"
    if not takes.is_dir():
        return None
    try:
        paths = [p for p in media.discover_takes(folder) if not is_recorded_output(p)]
        if not 0 <= take_index < len(paths):
            return None
        d = _take_cache_dir(takes, take_fingerprint(paths[take_index]))
    except (TakeCutError, OSError):
        return None
    if d is None or not (d / "words.json").exists():
        return None
    data = _read_json(d / "words.json")
    if not isinstance(data, list):
        return None
    try:
        return [Word.from_dict(w) for w in data]
    except (KeyError, TypeError, ValueError):
        return None


def visual_scan(folder: str | os.PathLike, info: TakeInfo, *, analyze: bool = False,
                cancel: CancelToken | None = None) -> scenes.VisualScan | None:
    """The visual check of a take (cards with text, still images), from the same take cache the jobs use; with
    analyze=True a missing one is made now (and the next job reuses it). None when not made yet."""
    cache = ArtifactCache(folder_work_dir(folder) / "takes" / take_dir_name(info))
    key = scenes.scan_key(info)
    if cache.valid("visual.json", key):
        scan = scenes.VisualScan.from_dict(_read_json(cache.path("visual.json")))
        if scan is not None or not analyze:
            return scan
    if not analyze:
        return None
    scan = scenes.analyze_take(info.path, info, cancel=cancel)
    cache.invalidate("visual.json")
    _write_json(cache.path("visual.json"), scan.to_dict())
    cache.commit("visual.json", key, {"scenes": len(scan.scenes)})
    return scan


def _is_cloud(provider: Any) -> bool:
    return not str(getattr(provider, "id", "")).startswith("whisper")


def _is_network_error(exc: TakeCutError) -> bool:
    return isinstance(exc, NetworkError) or exc.code in ("network", "timeout")


@contextmanager
def _acquire(sem: threading.Semaphore, token: CancelToken):
    while not sem.acquire(timeout=0.25):
        token.check()
    try:
        yield
    finally:
        sem.release()


# ---------------------------------------------------------------- job + cache


@dataclass
class Job:
    id: str
    folder: str
    name: str
    settings: Settings
    headline_text: str | None = None
    state: str = "queued"
    stage: str = "queued"
    progress: float = 0.0
    message: str = ""
    error: dict | None = None
    output: str | None = None
    report: str | None = None
    warnings: list = field(default_factory=list)
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    stats: dict = field(default_factory=dict)
    profile: str = ""
    log_path: str | None = None
    capcut: dict | None = None  # optional "Editar no CapCut" project state (takecut.capcut); never affects the job
    _lock: Any = field(default_factory=threading.RLock, repr=False, compare=False)
    _pub_progress: float = field(default=-1.0, repr=False, compare=False)
    _pub_time: float = field(default=0.0, repr=False, compare=False)
    _pub_message: str = field(default="", repr=False, compare=False)

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def language(self) -> str:
        return self.settings.audio.language

    def to_dict(self) -> dict:
        with self._lock:
            end = self.finished or (time.time() if self.started else None)
            return _jsonable({
                "id": self.id,
                "folder": self.folder,
                "name": self.name,
                "profile": self.profile,
                "language": self.language,
                "headline_text": self.headline_text,
                "state": self.state,
                "stage": self.stage,
                "progress": round(float(self.progress), 4),
                "message": self.message,
                "error": dict(self.error) if self.error else None,
                "output": self.output,
                "report": self.report,
                "log": self.log_path,
                "warnings": list(self.warnings),
                "created": self.created,
                "started": self.started,
                "finished": self.finished,
                "elapsed": round(end - self.started, 2) if (self.started and end) else None,
                "stats": self.stats,
                "capcut": dict(self.capcut) if isinstance(self.capcut, dict) else None,
            })

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        """Rebuild a persisted job (history). Jobs that were queued/running when saved come back as failed."""
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("folder"), str):
            raise ValueError("Tarefa inválida.")

        def num(v: Any) -> float | None:
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        def text(v: Any) -> str | None:
            return v if isinstance(v, str) else None

        lang = d.get("language")
        settings = Settings()
        if isinstance(lang, str) and LANGUAGE_RE.fullmatch(lang):
            settings.audio.language = lang
        state = d.get("state") if d.get("state") in STATES else "failed"
        job = cls(
            id=d["id"], folder=d["folder"], name=text(d.get("name")) or Path(d["folder"]).name, settings=settings,
            headline_text=text(d.get("headline_text")), state=state,
            stage=d.get("stage") if d.get("stage") in STAGES else "queued",
            progress=max(0.0, min(1.0, num(d.get("progress")) or 0.0)), message=text(d.get("message")) or "",
            error=dict(d["error"]) if isinstance(d.get("error"), dict) else None, output=text(d.get("output")),
            report=text(d.get("report")), warnings=[w for w in d.get("warnings") or [] if isinstance(w, str)],
            created=num(d.get("created")) or time.time(), started=num(d.get("started")),
            finished=num(d.get("finished")), stats=dict(d["stats"]) if isinstance(d.get("stats"), dict) else {},
            profile=text(d.get("profile")) or "", log_path=text(d.get("log")),
            capcut=dict(d["capcut"]) if isinstance(d.get("capcut"), dict) else None,
        )
        if job.active:
            job.state = "failed"
            job.message = "Interrompido"
            job.error = ProcessingError("Interrompido", code="interrupted", retryable=True).to_dict()
            job.finished = job.finished or time.time()
        return job


class ArtifactCache:
    """Files in one directory, each validated by a sidecar "<name>.meta.json" holding its cache key."""

    def __init__(self, dir: Path):
        self.dir = Path(dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, name: str) -> Path:
        return self.dir / name

    def meta_path(self, name: str) -> Path:
        return self.dir / f"{name}.meta.json"

    def meta(self, name: str) -> dict | None:
        data = _read_json(self.meta_path(name))
        return data if isinstance(data, dict) else None

    def valid(self, name: str, key: str) -> bool:
        m = self.meta(name)
        if not m or m.get("key") != key:
            return False
        try:
            return self.path(name).stat().st_size > 0
        except OSError:
            return False

    def info(self, name: str) -> dict:
        m = self.meta(name)
        info = m.get("info") if m else None
        return dict(info) if isinstance(info, dict) else {}

    def commit(self, name: str, key: str, info: dict | None = None) -> None:
        _write_json(self.meta_path(name), {"key": key, "created": time.time(), "info": info or {}})

    def invalidate(self, name: str) -> None:
        _unlink(self.meta_path(name))


# ---------------------------------------------------------------- per-run state


class _Take:
    def __init__(self, index: int, info: TakeInfo, work: Path):
        self.index = index
        self.info = info
        self.name = Path(info.path).name
        self.dir = work / "takes" / take_dir_name(info)
        self.cache = ArtifactCache(self.dir)
        self.audio_key = ""
        self.vad_key = ""
        self.words_key = ""
        self.seg_key = ""
        self.audio48: Path | None = None
        self.audio16: Path | None = None
        self.audio_info: dict = {}
        self.speech: list[Segment] | None = None
        self.words: list[Word] | None = None
        self.align_info: dict = {}
        self.provider_id = ""
        self.keep: list[Segment] = []
        self.removed: list[Segment] = []
        self.refined_words: list[Word] = []
        self.stats: dict = {}
        # protected scenes ("Preservar cena"): the visual check of the frames and what refine put back
        self.visual: scenes.VisualScan | None = None
        self.visual_key = "off"
        self.visual_done = False
        self.tx_done = False
        self.preserved: list[dict] = []
        self.skipped = False
        self.clip: Path | None = None
        self.clip_duration = 0.0
        self.cut_frac = 0.0
        self.cut_done = False


class _Ctx:
    def __init__(self, runner: "JobRunner", job: Job, cfg: AppConfig, token: CancelToken):
        self.runner = runner
        self.job = job
        self.cfg = cfg
        self.token = token
        self.log: Callable[..., None] = null_log
        self.work = folder_work_dir(job.folder)
        self.final_dir = self.work / "final"
        self.takes: list[_Take] = []
        self.provider: Any = None
        self._local: Any = None
        self._lock = threading.Lock()
        self.cloud_down = False
        self.need_tx = True
        self.need_visual = False
        self.preserve: list[dict] = []  # FolderItem.preserve of this job (manual "Preservar cena")
        self.encoder = "libx264"
        self.out_path: Path | None = None
        self.partial: Path | None = None
        self.stage = "prepare"
        self.timings: dict[str, float] = {}
        self.hits = {"audio": 0, "vad": 0, "words": 0, "align": 0, "visual": 0, "segments": 0, "clips": 0}
        self.count = {"audio": 0, "transcribe": 0, "refine": 0}
        self.frac_prepare = 0.0
        self.frac_export = 0.0
        self.futures: list[Future] = []
        self.ff_pool: ThreadPoolExecutor | None = None
        self.asr_pool: ThreadPoolExecutor | None = None

    def submit(self, pool: ThreadPoolExecutor, fn: Callable, *args: Any, **kw: Any) -> Future:
        fut = pool.submit(fn, *args, **kw)
        self.futures.append(fut)
        return fut

    def local_provider(self) -> Any:
        with self._lock:
            if self._local is None:
                self._local = transcription.local_provider(self.cfg)
            return self._local

    def hit(self, kind: str, take: _Take, label: str) -> None:
        with self._lock:
            self.hits[kind] += 1
        self.log(f"{take.name}: {label} em cache", "debug")

    def warn(self, message: str, log: bool = True) -> None:
        with self.job._lock:
            self.job.warnings.append(message)
        if log:
            self.log(message, "warn")

    def user_cancelled(self) -> bool:
        return self.runner._is_user_cancelled(self.job.id)

    def stop_tasks(self, timeout: float = 90.0) -> None:
        for f in self.futures:
            f.cancel()
        if not self.token.cancelled:
            self.token.cancel()
        running = [f for f in self.futures if not f.done()]
        if running:
            wait_futures(running, timeout=timeout)


# ---------------------------------------------------------------- runner


class JobRunner:
    def __init__(self, bus: EventBus, get_config: Callable[[], AppConfig]):
        self.bus = bus
        self._get_config = get_config
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, Job] = {}
        self._items: dict[str, FolderItem] = {}
        self._bases: dict[str, Settings] = {}
        self._tokens: dict[str, CancelToken] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._user_cancel: set[str] = set()
        self._reserved: dict[str, str] = {}
        self._align_dl_lock = threading.Lock()
        self._ff_pool: ThreadPoolExecutor | None = None
        self._ff_workers = 0
        self._asr_pool: ThreadPoolExecutor | None = None
        self._cloud_sem = threading.Semaphore(CLOUD_ASR_PARALLEL)
        self._busy = False
        self._closed = False

    # ------------------------------------------------------------ public API

    def submit(self, item: FolderItem, settings: Settings, *, force: bool = False) -> Job:
        """`settings` is the BASE (the folder's profile, or the global settings); the job renders with
        item.effective_settings(base). A folder that already has a queued/running job returns that job
        unless force=True (then the new job waits for the active one)."""
        item = _job_item(item)
        base = settings.copy() if isinstance(settings, Settings) else \
            Settings().merged(settings if isinstance(settings, dict) else {})
        effective = item.effective_settings(base)
        key = _norm_folder(item.path)
        with self._lock:
            if self._closed:
                raise ProcessingError("O processamento foi encerrado.", code="shutdown")
            if not force:
                for j in self._jobs.values():
                    if j.active and _norm_folder(j.folder) == key:
                        return j
            job = Job(
                id=uuid.uuid4().hex[:12],
                folder=item.path,
                name=Path(item.path).name or item.path,
                settings=effective,
                headline_text=item.headline_text,
                message="Na fila",
                profile=item.profile,
            )
            self._jobs[job.id] = job
            self._items[job.id] = item
            self._bases[job.id] = base
        self._publish(job)
        self._pump()
        return job

    def active_job_for(self, folder_path: str | os.PathLike) -> Job | None:
        key = _norm_folder(folder_path)
        with self._lock:
            active = [j for j in self._jobs.values() if j.active and _norm_folder(j.folder) == key]
        return min(active, key=lambda j: j.created) if active else None

    def cancel(self, job_id: str) -> Job | None:
        token = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.id in self._threads:
                self._user_cancel.add(job.id)
                token = self._tokens.get(job.id)
                with job._lock:
                    job.message = "Cancelando…"
            elif job.state == "queued":
                with job._lock:
                    job.state = "cancelled"
                    job.message = "Cancelado"
                    job.error = Cancelled().to_dict()
                    job.finished = time.time()
            else:
                return job
        if token is not None:
            token.cancel()  # kills processes (can take a while): never under our lock
        self._publish(job, force=True)
        self._update_busy()
        return job

    def cancel_all(self) -> int:
        with self._lock:
            ids = [j.id for j in self._jobs.values() if j.active]
        for jid in ids:
            self.cancel(jid)
        return len(ids)

    def retry(self, job_id: str, item: FolderItem | None = None, settings: Settings | None = None) -> Job:
        """Re-run a finished job. `item` / `settings` (base) are the folder's CURRENT options; when omitted the
        ones of the original submission are reused. An unknown id (e.g. a job from a previous session) can
        still be retried when both are given."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                if item is None or settings is None:
                    raise InputError("Tarefa não encontrada.", code="job_not_found")
            elif job.active:
                return job
            else:
                if item is None:
                    item = self._items.get(job_id) or FolderItem(path=job.folder, headline_text=job.headline_text,
                                                                 profile=job.profile)
                if settings is None:
                    settings = self._bases.get(job_id) or job.settings
        return self.submit(item, settings)

    def jobs(self) -> list[Job]:
        with self._lock:
            return list(self._jobs.values())

    def set_capcut(self, job_id: str, capcut: dict | None) -> bool:
        """Record the CapCut project state of a FINISHED job and publish it. False when the job is not in this
        session (a history-only job). Never touches the job's own state or output."""
        job = self.get(job_id)
        if job is None:
            return False
        with job._lock:
            job.capcut = dict(capcut) if isinstance(capcut, dict) else None
        self._publish(job)
        return True

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def busy(self) -> bool:
        with self._lock:
            return self._has_active()

    def wait(self, timeout: float | None = None) -> bool:
        """Block until no job is queued or running. Returns False on timeout."""
        end = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._has_active():
                remaining = 0.5 if end is None else end - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(0.5, remaining))
        return True

    def shutdown(self, timeout: float = 15.0) -> None:
        with self._lock:
            self._closed = True
            threads = list(self._threads.values())
        self.cancel_all()
        end = time.monotonic() + timeout
        for th in threads:
            th.join(timeout=max(0.1, end - time.monotonic()))
        with self._lock:
            pools = [p for p in (self._ff_pool, self._asr_pool) if p is not None]
            self._ff_pool = self._asr_pool = None
        for p in pools:
            p.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------ scheduling

    def _config(self) -> AppConfig:
        try:
            cfg = self._get_config()
        except Exception:
            return AppConfig()
        if not isinstance(cfg, AppConfig):
            cfg = AppConfig.from_dict(cfg if isinstance(cfg, dict) else {})
        self._release_stale_models(cfg)
        return cfg

    def _release_stale_models(self, cfg: AppConfig) -> None:
        """When the configured Whisper model (or engine) changes, free the old model instead of keeping it resident
        until the next load. Skipped while a job runs: its provider still uses the old model."""
        sig = (cfg.engine, cfg.whisper_model, cfg.fallback_to_local)
        if sig == getattr(self, "_model_sig", None) or self._threads:
            return
        self._model_sig = sig
        try:
            transcription.release_unused_models(cfg)
        except Exception:  # never block scheduling over a memory cleanup
            pass

    def _has_active(self) -> bool:
        return bool(self._threads) or any(j.state == "queued" for j in self._jobs.values())

    def _is_user_cancelled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._user_cancel

    def _update_busy(self) -> None:
        with self._lock:
            busy = self._has_active()
            changed = busy != self._busy
            self._busy = busy
            if not busy:
                self._cond.notify_all()
        if changed:
            self.bus.publish("queue", busy=busy)

    def _pump(self) -> None:
        # Deadlock rule (R22): never call the config callback (it takes the owner's lock) while holding ours.
        limit = resolve_parallel_jobs(self._config())
        started: list[threading.Thread] = []
        with self._lock:
            if self._closed:
                return
            running_dirs = {_norm_folder(self._jobs[jid].folder) for jid in self._threads}
            for job in self._jobs.values():
                if len(self._threads) >= limit:
                    break
                if job.state != "queued" or job.id in self._threads:
                    continue
                key = _norm_folder(job.folder)
                if key in running_dirs:
                    continue
                token = CancelToken()
                th = threading.Thread(target=self._thread_main, args=(job, token), name=f"takecut-job-{job.id}", daemon=True)
                self._tokens[job.id] = token
                self._threads[job.id] = th
                running_dirs.add(key)
                started.append(th)
        self._update_busy()
        for th in started:
            th.start()

    def _thread_main(self, job: Job, token: CancelToken) -> None:
        try:
            self._run_job(job, token)
        except BaseException as exc:  # last resort: never leave a job "running"
            with job._lock:
                if job.state in ACTIVE_STATES:
                    job.state = "failed"
                    job.error = ProcessingError(f"Erro inesperado: {exc}", code="internal",
                                                detail=traceback.format_exc()).to_dict()
                    job.finished = time.time()
            self._publish(job, force=True)
        finally:
            with self._lock:
                self._threads.pop(job.id, None)
                self._tokens.pop(job.id, None)
                self._user_cancel.discard(job.id)
                self._reserved.pop(job.id, None)
            self._pump()
            self._update_busy()

    def _ensure_pools(self, cfg: AppConfig) -> tuple[ThreadPoolExecutor, ThreadPoolExecutor]:
        with self._lock:
            n = resolve_ffmpeg_workers(cfg)
            if self._ff_pool is None or (n != self._ff_workers and len(self._threads) <= 1):
                old = self._ff_pool
                self._ff_pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="takecut-ffmpeg")
                self._ff_workers = n
                if old is not None:
                    old.shutdown(wait=False)
            if self._asr_pool is None:
                self._asr_pool = ThreadPoolExecutor(max_workers=CLOUD_ASR_PARALLEL, thread_name_prefix="takecut-asr")
            return self._ff_pool, self._asr_pool

    def _reserve_output(self, job: Job, out_dir: Path) -> Path:
        with self._lock:
            reserved = {v for k, v in self._reserved.items() if k != job.id}
            p = unique_output_path(out_dir, safe_stem(job.name), reserved)
            self._reserved[job.id] = os.path.normcase(str(p))
            return p

    # ------------------------------------------------------------ events

    def _publish(self, job: Job, force: bool = True) -> None:
        with job._lock:
            job._pub_progress = job.progress
            job._pub_time = time.monotonic()
            job._pub_message = job.message
        self.bus.publish("job", job=job.to_dict())

    def _update(self, job: Job, *, force: bool = False, **fields: Any) -> None:
        with job._lock:
            major = any(k in ("state", "stage") and getattr(job, k) != v for k, v in fields.items())
            for k, v in fields.items():
                if k == "progress":
                    v = max(0.0, min(1.0, float(v)))
                    if job.state == "running" and "state" not in fields:
                        v = max(job.progress, v)
                    v = round(v, 4)
                setattr(job, k, v)
            now = time.monotonic()
            moved = abs(job.progress - job._pub_progress)
            due = now - job._pub_time >= PUBLISH_MIN_INTERVAL and (moved > 0 or job.message != job._pub_message)
            publish = force or major or moved >= PUBLISH_MIN_DELTA or due
        if publish:
            self._publish(job)

    def _refresh(self, ctx: _Ctx, force: bool = False) -> None:
        if ctx.job.state != "running":
            return
        n = max(1, len(ctx.takes))
        c = ctx.count
        cut_done = sum(1 for t in ctx.takes if t.skipped or t.cut_done)
        cut_sum = sum(1.0 if (t.skipped or t.cut_done) else max(0.0, min(1.0, t.cut_frac)) for t in ctx.takes)
        fr = {
            "prepare": ctx.frac_prepare,
            "audio": c["audio"] / n,
            "transcribe": c["transcribe"] / n,
            "refine": c["refine"] / n,
            "cut": cut_sum / n if ctx.takes else 0.0,
            "export": ctx.frac_export,
        }
        progress = sum(STAGE_WEIGHTS[k] * max(0.0, min(1.0, v)) for k, v in fr.items())
        total = len(ctx.takes)
        if ctx.stage in ("prepare", "assemble"):
            stage = ctx.stage
            message = "Preparando…" if stage == "prepare" else "Montando legendas e títulos…"
        elif ctx.stage == "export":
            stage = "export"
            message = f"Exportando vídeo ({int(ctx.frac_export * 100)}%)"
        elif c["audio"] < total:
            stage, message = "audio", f"Processando áudio ({c['audio']}/{total})"
        elif c["transcribe"] < total:
            stage, message = "transcribe", f"Transcrevendo ({c['transcribe']}/{total})"
        else:
            stage, message = "cut", f"Cortando pausas ({cut_done}/{total})"
        self._update(ctx.job, stage=stage, progress=progress, message=message, force=force)

    # ------------------------------------------------------------ job execution

    def _run_job(self, job: Job, token: CancelToken) -> None:
        cfg = self._config()
        ctx = _Ctx(self, job, cfg, token)
        logger: JobLogger | None = None
        # One stable log file per job (history keeps pointing at it); final/job.log gets a copy at the end.
        log_path: Path | None = ctx.work / "logs" / f"{job.id}.log"
        try:
            ctx.final_dir.mkdir(parents=True, exist_ok=True)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _unlink(ctx.final_dir / "job.log")
            logger = JobLogger(self.bus, job.id, job.name, file_path=log_path)
        except OSError:
            logger = JobLogger(self.bus, job.id, job.name)
            log_path = None
        with job._lock:
            job.log_path = str(log_path) if log_path else None
        ctx.log = logger
        t_start = time.monotonic()
        with job._lock:
            job.warnings = []
            job.error = None
            job.output = None
            job.report = None
            job.stats = {}
            job.finished = None
        self._update(job, state="running", stage="prepare", started=time.time(), progress=0.0,
                     message="Preparando…", force=True)
        logger(f"Iniciando \"{job.name}\" ({job.folder})", "info")
        try:
            token.check()
            ctx.ff_pool, ctx.asr_pool = self._ensure_pools(cfg)
            self._stage_prepare(ctx)
            self._stage_takes(ctx)
            final = self._stage_export(ctx, t_start)
            self._update(job, state="done", stage="done", progress=1.0, output=str(final), finished=time.time(),
                         message=f"Concluído: {final.name}", force=True)
            logger(f"Vídeo pronto: {final} ({time.monotonic() - t_start:.1f} s de processamento)", "success")
        except Exception as exc:
            err = self._classify(exc, ctx)
            ctx.stop_tasks()
            self._cleanup_failed(ctx)
            with job._lock:
                job.stats["timings"] = dict(ctx.timings, total=round(time.monotonic() - t_start, 3))
                job.stats["cache_hits"] = dict(ctx.hits)
            if isinstance(err, Cancelled):
                logger("Processamento cancelado.", "warn")
                self._update(job, state="cancelled", error=err.to_dict(), finished=time.time(), message="Cancelado",
                             force=True)
            else:
                d = err.to_dict()
                d["stage"] = ctx.stage
                logger(f"Falhou ({_STAGE_LABELS.get(ctx.stage, ctx.stage)}): {err.message}", "error")
                if err.detail:
                    logger(err.detail[-4000:], "debug")
                self._update(job, state="failed", stage=ctx.stage, error=d, finished=time.time(),
                             message=err.message, force=True)
        finally:
            if logger is not None:
                logger.close()
            if log_path is not None:
                self._keep_job_log(ctx, log_path)

    @staticmethod
    def _keep_job_log(ctx: _Ctx, log_path: Path) -> None:
        try:
            shutil.copyfile(log_path, ctx.final_dir / "job.log")
        except OSError:
            pass
        try:
            old = sorted(log_path.parent.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[JOB_LOGS_KEEP:]
        except OSError:
            old = []
        for p in old:
            if p != log_path:
                _unlink(p)

    def _classify(self, exc: BaseException, ctx: _Ctx) -> TakeCutError:
        if isinstance(exc, Cancelled):
            return exc
        if ctx.user_cancelled():
            return Cancelled()
        late = ctx.stage in ("assemble", "export")
        if isinstance(exc, FFmpegError):
            detail = exc.stderr_tail or exc.detail
            if re.search(r"No space left on device|Disk quota exceeded", detail or "", re.I):
                cls = ExportError if late else ProcessingError
                return cls("Sem espaço em disco. Libere espaço (na pasta de saída e no disco do cache) e tente de novo.",
                           code="disk_full", detail=detail, retryable=True)
            if re.search(r"Error opening input|No such file or directory", detail or "", re.I):
                return InputError("Um dos vídeos foi movido, renomeado ou apagado durante o processamento. "
                                  "Confira a pasta e tente de novo.", code="input_missing", detail=detail,
                                  retryable=True)
            if late:
                return ExportError(f"Falha ao exportar o vídeo: {exc.message}", code="ffmpeg", detail=detail,
                                   retryable=True)
            label = _STAGE_LABELS.get(ctx.stage, ctx.stage)
            return ProcessingError(f"Falha no processamento ({label}): {exc.message}", code="ffmpeg", detail=detail,
                                   retryable=True)
        if isinstance(exc, TakeCutError):
            return exc
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        if isinstance(exc, MemoryError):
            return ProcessingError("Memória insuficiente para processar este vídeo. Feche outros programas ou "
                                   "reduza o número de tarefas em paralelo.", code="out_of_memory", detail=tb)
        if isinstance(exc, OSError) and late:
            return ExportError(f"Não foi possível gravar o vídeo final: {exc}", code="io", detail=tb, retryable=True)
        return ProcessingError(f"Erro inesperado: {type(exc).__name__}: {exc}", code="internal", detail=tb)

    def _cleanup_failed(self, ctx: _Ctx) -> None:
        if ctx.partial is not None:
            _unlink(ctx.partial)
            try:
                for p in ctx.partial.parent.glob(glob.escape(ctx.partial.stem) + ".*"):
                    _unlink(p)
            except OSError:
                pass
        for t in ctx.takes:
            try:
                for p in t.dir.glob("*.tmp*"):
                    _unlink(p)
            except OSError:
                pass

    def _wait_future(self, ctx: _Ctx, fut: Future) -> Any:
        while True:
            done, _ = wait_futures([fut], timeout=0.25)
            if done:
                return fut.result()
            ctx.token.check()

    # ------------------------------------------------------------ stage 0: prepare

    def _stage_prepare(self, ctx: _Ctx) -> None:
        job, cfg, s = ctx.job, ctx.cfg, ctx.job.settings
        ctx.stage = "prepare"
        t0 = time.monotonic()
        ffmpeg_utils.configure(cfg.ffmpeg_path or None)
        ffmpeg_utils.ffmpeg()
        missing = ffmpeg_utils.missing_filters()
        if missing:
            raise ConfigError(
                f"O FFmpeg instalado não tem os filtros necessários: {', '.join(missing)}. "
                "Instale uma versão completa (\"full\") do FFmpeg.",
                code="ffmpeg_filters",
            )
        folder = Path(job.folder)
        if not folder.is_dir():
            raise InputError(f"A pasta \"{job.name}\" não existe ou não pode ser aberta.", code="folder_missing")
        out_dir = Path(os.path.expandvars(os.path.expanduser(cfg.output_dir.strip()))) if cfg.output_dir.strip() \
            else default_output_dir()
        try:
            paths = [Path(p) for p in media.discover_takes(folder)]
        except OSError as exc:
            raise InputError(f"Não foi possível ler a pasta \"{job.name}\".", code="folder_unreadable",
                             detail=str(exc)) from exc
        paths, ignored = self._without_outputs(paths, folder, out_dir, job.name)
        if ignored:
            ctx.log(f"Ignorado(s) por ser(em) vídeo(s) final(is) gerado(s) pelo app: {', '.join(p.name for p in ignored)}",
                    "info")
        if not paths:
            raise InputError(f"Nenhum vídeo encontrado na pasta \"{job.name}\".", code="no_takes")
        ctx.token.check()
        ctx.log(f"{len(paths)} take(s): {', '.join(p.name for p in paths)}", "info")
        futs = [ctx.submit(ctx.ff_pool, self._probe_one, ctx, p) for p in paths]
        infos = [self._wait_future(ctx, f) for f in futs]

        ctx.takes = self._take_dirs(ctx.work / "takes", infos)

        ctx.encoder = encoders.pick_encoder(s.export.encoder)
        ctx.need_tx = bool(s.captions.enabled) or vad.resolve_cut_params(s.cut) is not None
        # the frames are only checked when something can be cut: with the cut off nothing is removed anyway
        ctx.need_visual = bool(s.cut.preserve_visual) and vad.resolve_cut_params(s.cut) is not None
        with self._lock:
            item = self._items.get(job.id)
        ctx.preserve = [dict(e) for e in (item.preserve if item else [])]
        if ctx.preserve:
            ctx.log(f"{len(ctx.preserve)} cena(s) marcada(s) para preservar (não remover).", "info")
        if ctx.need_tx:
            ctx.provider = transcription.get_provider(cfg, log=ctx.log)

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"Não foi possível criar a pasta de saída: {out_dir}", code="output_dir",
                              detail=str(exc)) from exc
        ctx.out_path = self._reserve_output(job, out_dir)
        ctx.partial = partial_path_for(ctx.out_path)

        raw = sum(t.info.duration for t in ctx.takes)
        prov = getattr(ctx.provider, "id", None) or "desligada"
        ctx.log(f"Duração bruta {raw:.1f} s · codificador {ctx.encoder} · transcrição {prov} · saída {ctx.out_path.name}",
                "info")
        with job._lock:
            job.stats.update(takes=len(ctx.takes), raw_duration=round(raw, 3), encoder=ctx.encoder,
                             provider=getattr(ctx.provider, "id", None))
        ctx.timings["prepare"] = round(time.monotonic() - t0, 3)
        ctx.frac_prepare = 1.0
        self._refresh(ctx)

    def _probe_one(self, ctx: _Ctx, path: Path) -> TakeInfo:
        ctx.token.check()
        try:
            info = media.probe(path)
        except FFmpegError as exc:
            raise InputError(f"Não foi possível ler o vídeo \"{path.name}\". O arquivo pode estar corrompido.",
                             code="unreadable", detail=exc.detail) from exc
        if info.duration <= 0.05 or info.width <= 0 or info.height <= 0:
            raise InputError(f"O vídeo \"{path.name}\" está vazio ou corrompido.", code="unreadable")
        return info

    @staticmethod
    def _without_outputs(paths: list[Path], folder: Path, out_dir: Path, name: str) -> tuple[list[Path], list[Path]]:
        """Final videos this app wrote (recorded in the outputs index, or named like this folder's output when
        the output folder IS the takes folder) are never treated as takes."""
        same = _same_dir(out_dir, folder)
        own = re.compile(rf"{re.escape(safe_stem(name))}(?: \(\d+\))?\.mp4", re.IGNORECASE)
        keep, ignored = [], []
        for p in paths:
            if is_recorded_output(p) or (same and own.fullmatch(p.name)):
                ignored.append(p)
            else:
                keep.append(p)
        return keep, ignored

    @staticmethod
    def _take_dirs(root: Path, infos: list[TakeInfo]) -> list[_Take]:
        """Cache dirs are keyed by fingerprint: removing/inserting a take never invalidates the others. Old
        "NN_<fingerprint>" dirs are adopted; dirs of takes no longer present are kept for a day (undo)."""
        root.mkdir(parents=True, exist_ok=True)
        for info in infos:
            fp = info.fingerprint()
            target = root / fp
            if not target.exists():
                legacy = _take_cache_dir(root, fp)
                if legacy is not None:
                    try:
                        legacy.rename(target)
                    except OSError:
                        pass
        takes = [_Take(i, info, root.parent) for i, info in enumerate(infos)]
        wanted = {t.dir.name for t in takes}
        now = time.time()
        for t in takes:
            try:
                os.utime(t.dir)
            except OSError:
                pass
        for d in root.iterdir():
            if d.is_dir() and d.name not in wanted:
                try:
                    stale = now - d.stat().st_mtime > STALE_TAKE_TTL_S
                except OSError:
                    stale = True
                if stale:
                    shutil.rmtree(d, ignore_errors=True)
        return takes

    # ------------------------------------------------------------ stages 1-3: per-take pipeline

    def _stage_takes(self, ctx: _Ctx) -> None:
        ctx.stage = "audio"
        n = len(ctx.takes)
        t1 = time.monotonic()
        pending: dict[Future, tuple[str, _Take]] = {}
        for t in ctx.takes:
            pending[ctx.submit(ctx.ff_pool, self._task_audio, ctx, t)] = ("audio", t)
        self._refresh(ctx, force=True)
        while pending:
            done, _ = wait_futures(list(pending), timeout=0.25, return_when=FIRST_COMPLETED)
            ctx.token.check()
            for f in done:
                kind, t = pending.pop(f)
                if f.exception() is not None:
                    ctx.stage = kind  # the failure is reported with the stage of the task that failed (R29)
                    f.result()
                if kind == "audio":
                    ctx.count["audio"] += 1
                    if ctx.count["audio"] == n:
                        ctx.timings["audio"] = round(time.monotonic() - t1, 3)
                    if ctx.need_visual:
                        # runs while the take is transcribed; refine waits for both
                        pending[ctx.submit(ctx.ff_pool, self._task_visual, ctx, t)] = ("visual", t)
                    else:
                        t.visual_done = True
                    if ctx.need_tx:
                        pending[ctx.submit(ctx.asr_pool, self._task_transcribe, ctx, t)] = ("transcribe", t)
                        continue
                    t.words, t.words_key, t.provider_id = [], "none", ""
                if kind in ("audio", "transcribe"):
                    ctx.count["transcribe"] += 1
                    t.tx_done = True
                    if ctx.count["transcribe"] == n:
                        ctx.timings["transcribe"] = round(time.monotonic() - t1, 3)
                elif kind == "visual":
                    t.visual_done = True
                if kind in ("audio", "transcribe", "visual") and t.tx_done and t.visual_done:
                    try:
                        kept = self._refine(ctx, t)
                    except Exception:
                        ctx.stage = "cut"
                        raise
                    if kept:
                        pending[ctx.submit(ctx.ff_pool, self._task_cut, ctx, t)] = ("cut", t)
                elif kind == "cut":
                    t.cut_done, t.cut_frac = True, 1.0
            self._refresh(ctx)
        ctx.timings["cut"] = round(time.monotonic() - t1, 3)
        used = [t for t in ctx.takes if not t.skipped]
        if not used:
            ctx.stage = "cut"
            raise ProcessingError("Nenhuma fala foi detectada em nenhum take desta pasta; nada para exportar.",
                                  code="nothing_kept")
        kept = sum(sum(s.duration for s in t.keep) for t in used)
        removed = sum(sum(s.duration for s in t.removed) for t in ctx.takes)
        # a protection counts when it kept something the cut would have removed (a mark over speech changes nothing)
        preserved = [p for t in used for p in t.preserved if float(p.get("added_s") or 0.0) > 0.0]
        with ctx.job._lock:
            ctx.job.stats.update(takes_used=len(used), takes_skipped=n - len(used), kept_duration=round(kept, 3),
                                 removed_duration=round(removed, 3),
                                 words=sum(len(t.refined_words) for t in used),
                                 preserved_scenes=len(preserved),
                                 preserved_manual=sum(1 for p in preserved if p.get("source") == "manual"),
                                 preserved_s=round(sum(float(p.get("added_s") or 0.0) for p in preserved), 3))

    def _task_audio(self, ctx: _Ctx, t: _Take) -> None:
        ctx.token.check()
        s, cfg = ctx.job.settings, ctx.cfg
        try:
            t.audio_key = self._audio_key(t, s, cfg)
            deepfilter = bool(cfg.deepfilter_path) and s.audio.noise_reduction and s.audio.noise_strength == "strong"
            a48, a16 = t.cache.path("audio48.wav"), t.cache.path("audio16.wav")
            if t.cache.valid("audio48.wav", t.audio_key) and t.cache.valid("audio16.wav", t.audio_key):
                t.audio_info = t.cache.info("audio48.wav")
                ctx.hit("audio", t, "áudio")
            else:
                tmp48, tmp16 = t.dir / "audio48.tmp.wav", t.dir / "audio16.tmp.wav"
                try:
                    info = denoise.prepare_audio(t.info, tmp48, tmp16, s.audio, deepfilter_path=cfg.deepfilter_path,
                                                 cancel=ctx.token, log=ctx.log)
                    t.cache.invalidate("audio48.wav")
                    t.cache.invalidate("audio16.wav")
                    _replace(tmp48, a48)
                    _replace(tmp16, a16)
                finally:
                    _unlink(tmp48)
                    _unlink(tmp16)
                t.audio_info = _jsonable(info) if isinstance(info, dict) else {}
                method = t.audio_info.get("method")
                if deepfilter and method != "deepfilter":
                    # R26: the fallback audio gets its own key, so the next run tries DeepFilterNet again and the
                    # transcription/cuts made from the fallback are never mistaken for DeepFilterNet ones.
                    t.audio_key = stable_hash({"requested": t.audio_key, "method": method})
                    ctx.warn(f"{t.name}: o DeepFilterNet falhou; foi usada a redução de ruído do FFmpeg.", log=False)
                t.cache.commit("audio48.wav", t.audio_key, t.audio_info)
                t.cache.commit("audio16.wav", t.audio_key, t.audio_info)
            t.audio48, t.audio16 = a48, a16

            params = vad.resolve_cut_params(s.cut)
            if params is None:
                t.vad_key, t.speech = "off", []
                return
            t.vad_key = stable_hash({"v": CACHE_VERSION, "audio": t.audio_key, "cut": params})
            data = _read_json(t.cache.path("vad.json")) if t.cache.valid("vad.json", t.vad_key) else None
            if isinstance(data, list):
                t.speech = [Segment.from_dict(d) for d in data]
                ctx.hit("vad", t, "detecção de fala")
                return
            ctx.token.check()
            speech = vad.detect_speech(vad.load_audio_16k(a16), s.cut)
            t.cache.invalidate("vad.json")
            _write_json(t.cache.path("vad.json"), [seg.to_dict() for seg in speech])
            t.cache.commit("vad.json", t.vad_key, {"segments": len(speech)})
            t.speech = speech
        except Cancelled:
            raise
        except TakeCutError as exc:
            self._tag(exc, t)
            raise

    @staticmethod
    def _audio_key(t: _Take, s: Settings, cfg: AppConfig) -> str:
        nr = s.audio.noise_reduction
        strong = nr and s.audio.noise_strength == "strong"
        key = {
            "v": CACHE_VERSION,
            "fp": t.info.fingerprint(),
            "dur": round(t.info.duration, 3),
            "nr": nr,
            "strength": s.audio.noise_strength if nr else "",  # R30: no effect without noise reduction
            "filter": denoise.audio_filter_chain(s.audio),
            "deepfilter": cfg.deepfilter_path if strong else "",
        }
        if key["deepfilter"]:
            key["dfv"] = DEEPFILTER_CACHE_VERSION
        return stable_hash(key)

    def _task_transcribe(self, ctx: _Ctx, t: _Take) -> None:
        self._transcribe_words(ctx, t)
        self._align_words(ctx, t)

    def _task_visual(self, ctx: _Ctx, t: _Take) -> None:
        """Visual check of the take's frames (takecut.scenes): cards with text and still images that a pause may not
        remove. Never a reason to fail the video: on any error the take is cut exactly as without the check."""
        ctx.token.check()
        key = scenes.scan_key(t.info)
        data = _read_json(t.cache.path("visual.json")) if t.cache.valid("visual.json", key) else None
        scan = scenes.VisualScan.from_dict(data)
        if scan is not None:
            t.visual, t.visual_key = scan, key
            ctx.hit("visual", t, "análise visual")
            return
        try:
            scan = scenes.analyze_take(t.info.path, t.info, cancel=ctx.token, log=ctx.log)
        except Cancelled:
            raise
        except Exception as exc:
            if ctx.token.cancelled:
                raise Cancelled() from exc
            reason = exc.message if isinstance(exc, TakeCutError) else str(exc)
            ctx.warn(f"{t.name}: a análise visual falhou ({reason}); cenas com texto deste take não foram "
                     "verificadas (as marcadas à mão continuam preservadas).")
            t.visual, t.visual_key = None, "failed"
            return
        t.cache.invalidate("visual.json")
        _write_json(t.cache.path("visual.json"), scan.to_dict())
        t.cache.commit("visual.json", key, {"scenes": len(scan.scenes)})
        t.visual, t.visual_key = scan, key

    def _align_words(self, ctx: _Ctx, t: _Take) -> None:
        """Re-time the transcript's words on the audio (align.py). Text never changes; any failure keeps Whisper's
        timing so the job always continues exactly as before."""
        lang = ctx.job.settings.audio.language
        if not t.words or not getattr(ctx.cfg, "word_alignment", True) or not align.supported(lang):
            return
        key = stable_hash({"v": align.ALIGN_VERSION, "words": t.words_key, "model": align.MODELS[align.lang_key(lang)]["id"]})
        data = _read_json(t.cache.path("words_aligned.json")) if t.cache.valid("words_aligned.json", key) else None
        if isinstance(data, dict) and isinstance(data.get("words"), list):
            try:
                t.words = [Word.from_dict(w) for w in data["words"]]
                t.words_key, t.align_info = key, dict(data.get("info") or {})
                ctx.hit("align", t, "alinhamento")
                return
            except (KeyError, TypeError, ValueError):
                pass
        try:
            if not align.is_installed(lang) and align.can_download():
                with self._align_dl_lock:
                    if not align.is_installed(lang):
                        align.download(lang, log=ctx.log, cancel=ctx.token)
            ctx.token.check()
            t0 = time.monotonic()
            res = align.align_words(vad.load_audio_16k(t.audio16), t.words, lang, cancel=ctx.token, log=ctx.log)
        except Cancelled:
            raise
        except Exception as exc:  # alignment is an improvement, never a reason to fail the video
            ctx.warn(f"{t.name}: alinhamento preciso indisponível ({exc}); usando os tempos da transcrição.")
            t.align_info = {"method": "whisper", "reason": str(exc)}
            return
        info = {"method": res.method, "aligned": res.aligned, "total": res.total, "reason": res.reason,
                "seconds": round(time.monotonic() - t0, 2)}
        if res.method != "ctc":
            ctx.log(f"{t.name}: tempos da transcrição mantidos ({res.reason}).", "debug")
        else:
            ctx.log(f"{t.name}: {res.aligned}/{res.total} palavras alinhadas ao áudio.", "debug")
        t.cache.invalidate("words_aligned.json")
        _write_json(t.cache.path("words_aligned.json"), {"words": [w.to_dict() for w in res.words], "info": info})
        t.cache.commit("words_aligned.json", key, info)
        t.words, t.words_key, t.align_info = res.words, key, info

    def _transcribe_words(self, ctx: _Ctx, t: _Take) -> None:
        ctx.token.check()
        lang = ctx.job.settings.audio.language
        provider = ctx.provider
        if ctx.cloud_down and _is_cloud(provider):
            provider = ctx.local_provider()
        try:
            if self._load_words(ctx, t, provider, lang):
                return
            try:
                words = self._run_asr(ctx, provider, t, lang)
            except Cancelled:
                raise
            except TranscriptionError as exc:
                if not (_is_cloud(provider) and ctx.cfg.fallback_to_local and _is_network_error(exc)):
                    raise
                ctx.cloud_down = True
                ctx.warn(f"{t.name}: {exc.message} Usando o Whisper local para este take.")
                provider = ctx.local_provider()
                if self._load_words(ctx, t, provider, lang):
                    return
                words = self._run_asr(ctx, provider, t, lang)
            key = self._words_key(t, provider, lang)
            t.cache.invalidate("words.json")
            _write_json(t.cache.path("words.json"), [w.to_dict() for w in words])
            t.cache.commit("words.json", key, {"provider": provider.id, "language": lang, "words": len(words)})
            t.words, t.words_key, t.provider_id = words, key, provider.id
        except Cancelled:
            raise
        except TakeCutError as exc:
            self._tag(exc, t)
            raise

    @staticmethod
    def _words_key(t: _Take, provider: Any, lang: str) -> str:
        return stable_hash({"v": CACHE_VERSION, "audio": t.audio_key, "provider": provider.id, "lang": lang})

    def _load_words(self, ctx: _Ctx, t: _Take, provider: Any, lang: str) -> bool:
        key = self._words_key(t, provider, lang)
        if not t.cache.valid("words.json", key):
            return False
        data = _read_json(t.cache.path("words.json"))
        if not isinstance(data, list):
            return False
        try:
            t.words = [Word.from_dict(w) for w in data]
        except (KeyError, TypeError, ValueError):
            return False
        t.words_key, t.provider_id = key, provider.id
        ctx.hit("words", t, "transcrição")
        return True

    def _run_asr(self, ctx: _Ctx, provider: Any, t: _Take, lang: str) -> list[Word]:
        guard = _acquire(self._cloud_sem, ctx.token) if _is_cloud(provider) else _nullguard()
        audio_name = t.audio16.name if t.audio16 is not None else ""

        def log(message: str, level: str = "info") -> None:
            ctx.log(str(message).replace(audio_name, t.name) if audio_name else message, level)

        with guard:
            ctx.token.check()
            try:
                words = provider.transcribe(t.audio16, lang, cancel=ctx.token, log=log)
            except TakeCutError:
                raise
            except Exception as exc:
                raise TranscriptionError(f"Falha na transcrição de {t.name}: {exc}", code="engine",
                                         detail=traceback.format_exc()) from exc
        out = []
        for w in words or []:
            out.append(w if isinstance(w, Word) else Word.from_dict(w))
        return out

    def _refine(self, ctx: _Ctx, t: _Take) -> bool:
        s = ctx.job.settings
        params = vad.resolve_cut_params(s.cut)
        t.seg_key = stable_hash({
            "v": SEGMENTS_CACHE_VERSION,
            "vad": t.vad_key,
            "words": t.words_key,
            # refine() only reads the resolved params (+ keep_unmatched): custom values under a preset are inert
            "cut": {"params": params, "keep_unmatched": s.cut.keep_unmatched_speech} if params is not None else "off",
            "dur": round(t.info.duration, 3),
            "protect": self._protect_key(ctx, t),
        })
        data = _read_json(t.cache.path("segments.json")) if t.cache.valid("segments.json", t.seg_key) else None
        if isinstance(data, dict) and "keep" in data:
            ctx.hit("segments", t, "cortes")
        else:
            rr = vad.refine(t.speech or [], t.words or [], t.info.duration, s.cut)
            # protected scenes come back AFTER the silence cut: the words and the speech cut stay exactly as refine
            # decided them; keep only grows by the protected parts of the removed pauses
            pr = scenes.protect(rr.keep, rr.removed, t.info.duration,
                                manual=scenes.manual_spans(ctx.preserve, t.name, t.info.duration),
                                scenes=t.visual.scenes if t.visual is not None else [])
            stats = dict(_jsonable(rr.stats))
            if pr.preserved:
                stats.update(kept_segments=len(pr.keep), kept_s=round(sum(x.duration for x in pr.keep), 3),
                             removed_s=round(sum(x.duration for x in pr.removed), 3), preserved_s=pr.added_s)
            data = {
                "keep": [seg.to_dict() for seg in pr.keep],
                "removed": [seg.to_dict() for seg in pr.removed],
                "words": [w.to_dict() for w in rr.words],
                "stats": stats,
                "preserved": pr.preserved,
            }
            t.cache.invalidate("segments.json")
            _write_json(t.cache.path("segments.json"), data)
            t.cache.commit("segments.json", t.seg_key, {"kept_s": data["stats"].get("kept_s")})
        t.keep = [Segment.from_dict(d) for d in data.get("keep", [])]
        t.removed = [Segment.from_dict(d) for d in data.get("removed", [])]
        t.refined_words = [Word.from_dict(w) for w in data.get("words", [])]
        t.stats = dict(data.get("stats") or {})
        t.preserved = [dict(p) for p in data.get("preserved") or [] if isinstance(p, dict)]
        ctx.count["refine"] += 1
        for p in t.preserved:
            label = PRESERVED_LABELS.get(p.get("kind"), "protegida")
            ctx.log(f"{t.name}: cena preservada {float(p['start']):.1f}–{float(p['end']):.1f} s ({label}; "
                    f"{float(p.get('added_s') or 0):.1f} s que seriam cortados)", "info")
        kept = sum(seg.duration for seg in t.keep)
        removed = sum(seg.duration for seg in t.removed)
        if kept < MIN_KEEP_S:
            t.skipped = True
            ctx.warn(f"{t.name}: nenhuma fala detectada — take ignorado.")
            return False
        ctx.log(f"{t.name}: {len(t.keep)} trecho{'s' if len(t.keep) != 1 else ''}, {removed:.1f} s de pausa removidos",
                "info")
        return True

    @staticmethod
    def _protect_key(ctx: _Ctx, t: _Take) -> Any:
        manual = [[round(seg.start, 3), round(seg.end, 3), kind]
                  for seg, kind in scenes.manual_spans(ctx.preserve, t.name, t.info.duration)]
        visual = "off"
        if ctx.need_visual:
            visual = stable_hash([sc.to_dict() for sc in t.visual.scenes]) if t.visual is not None else t.visual_key
        if not manual and visual == "off":
            return None
        return {"v": scenes.PROTECT_VERSION, "manual": manual, "visual": visual, "min": scenes.MIN_RESTORE_S}

    def _task_cut(self, ctx: _Ctx, t: _Take) -> None:
        ctx.token.check()
        s = ctx.job.settings
        try:
            fmt = asdict(s.format)
            if s.format.fit_mode != "pad":
                fmt.pop("pad_color", None)  # R30: the pad colour is only painted in pad mode
            clip_key = stable_hash({
                "v": CLIP_CACHE_VERSION,
                "audio": t.audio_key,
                "segments": stable_hash([seg.to_dict() for seg in t.keep]),
                "format": fmt,
                "encoder": ctx.encoder,
            })
            clip = t.cache.path("clip.mkv")
            info = t.cache.info("clip.mkv") if t.cache.valid("clip.mkv", clip_key) else {}
            if isinstance(info.get("duration"), (int, float)) and info["duration"] > 0:
                t.clip, t.clip_duration = clip, float(info["duration"])
                ctx.hit("clips", t, "trecho cortado")
                for msg in info.get("warnings") or []:
                    if isinstance(msg, str):
                        ctx.warn(msg)
                return
            tmp = t.dir / "clip.tmp.mkv"
            notices: list[str] = []

            def on_progress(f: float) -> None:
                t.cut_frac = max(t.cut_frac, min(0.99, float(f)))

            def warn(msg: str) -> None:
                notices.append(msg)
                ctx.warn(msg)

            try:
                dur = render.render_intermediate(t.info, t.keep, t.audio48, tmp, s.format, encoder=ctx.encoder,
                                                 cancel=ctx.token, on_progress=on_progress, log=ctx.log, warn=warn)
                t.cache.invalidate("clip.mkv")
                _replace(tmp, clip)
            finally:
                _unlink(tmp)
            t.cache.commit("clip.mkv", clip_key, {"duration": float(dur), "warnings": notices})
            t.clip, t.clip_duration = clip, float(dur)
        except Cancelled:
            raise
        except TakeCutError as exc:
            self._tag(exc, t)
            raise

    @staticmethod
    def _tag(exc: TakeCutError, t: _Take) -> None:
        if t.name not in exc.message:
            exc.message = f"{t.name}: {exc.message}"
            exc.args = (exc.message,)

    # ------------------------------------------------------------ stage 4-5: assemble, export, report

    def _stage_export(self, ctx: _Ctx, t_start: float) -> Path:
        job, s = ctx.job, ctx.job.settings
        ctx.stage = "assemble"
        self._refresh(ctx, force=True)
        t0 = time.monotonic()
        used = [t for t in ctx.takes if not t.skipped]
        words_per_clip, keeps = [t.refined_words for t in used], [t.keep for t in used]
        # with the words, every transition is limited to the silence at its join (two voices never overlap, R13);
        # and none covers a protected scene (it stays on screen for its whole length)
        tl = timeline.build_timeline([t.clip_duration for t in used], s.transitions, s.export.speed,
                                     words_per_clip=words_per_clip, keeps=keeps,
                                     guards_per_clip=[scenes.clip_guards(t.preserved, t.keep) for t in used])
        canvas = canvas_size(s.format)
        fd = ctx.final_dir
        fd.mkdir(parents=True, exist_ok=True)
        for name in ("captions.ass", "headline.png", "arrow.png", "report.json"):
            _unlink(fd / name)
        shutil.rmtree(fd / "fonts", ignore_errors=True)
        (fd / "fonts").mkdir(parents=True, exist_ok=True)
        font_index = fonts.get_font_index()

        words_final = timeline.map_words(words_per_clip, keeps, tl)
        ass_name = None
        caption_events = 0
        if s.captions.enabled:
            if words_final:
                doc = captions.build_ass(words_final, s.captions, canvas, duration=tl.final_duration, fonts=font_index)
                (fd / "captions.ass").write_text(doc.text, encoding="utf-8")
                for fp in doc.font_files or []:
                    src = Path(fp)
                    dst = fd / "fonts" / src.name
                    if src.is_file() and not dst.exists():
                        shutil.copy2(src, dst)
                ass_name = "captions.ass"
                caption_events = int(getattr(doc, "events", 0) or 0)
            else:
                ctx.warn("Nenhuma fala transcrita: o vídeo será exportado sem legendas.")

        override = job.headline_text if (job.headline_text and job.headline_text.strip()) else None
        if override and not s.headline.enabled:
            ctx.warn("O título deste vídeo foi ignorado porque o título está desativado nas configurações.")
        ovs = []
        hl = overlays.render_headline(s.headline, canvas, fd / "headline.png", fonts=font_index, text_override=override,
                                      final_duration=tl.final_duration)
        if hl is not None:
            ovs.append(self._rel_overlay(hl, fd))
        elif s.headline.enabled:
            ctx.warn("O título está ativado, mas sem texto; nenhum título foi adicionado.")
        ar = overlays.render_arrow(s.arrow, canvas, fd / "arrow.png", tl.final_duration)
        if ar is not None:
            ovs.append(self._rel_overlay(ar, fd))
            if getattr(ar, "warning", None):
                ctx.warn(ar.warning, log=False)  # render_final logs it when it omits the arrow
        ctx.timings["assemble"] = round(time.monotonic() - t0, 3)

        ctx.stage = "export"
        ctx.token.check()
        self._refresh(ctx, force=True)
        t1 = time.monotonic()
        assert ctx.partial is not None and ctx.out_path is not None
        _unlink(ctx.partial)

        def on_progress(f: float) -> None:
            ctx.frac_export = max(ctx.frac_export, min(0.97, float(f) * 0.97))
            self._refresh(ctx)

        fut = ctx.submit(ctx.ff_pool, render.render_final, [t.clip for t in used], tl, ctx.partial, fmt=s.format,
                         export=s.export, audio=s.audio, ass_name=ass_name, overlays=ovs, work_dir=fd,
                         encoder=ctx.encoder, cancel=ctx.token, on_progress=on_progress, log=ctx.log)
        result = self._wait_future(ctx, fut) or {}
        ctx.token.check()
        validation = render.validate_output(ctx.partial, tl.final_duration, canvas)
        ctx.token.check()
        final = ctx.out_path
        if final.exists():
            final = self._reserve_output(job, final.parent)
        _replace(ctx.partial, final)
        ctx.partial = None
        record_output(final, job)
        ctx.frac_export = 1.0
        ctx.timings["export"] = round(time.monotonic() - t1, 3)
        ctx.timings["total"] = round(time.monotonic() - t_start, 3)

        out_dur = None
        if isinstance(validation, dict):
            out_dur = validation.get("duration")
        if out_dur is None and isinstance(result, dict):
            out_dur = result.get("duration")
        encoder_used = result.get("encoder", ctx.encoder) if isinstance(result, dict) else ctx.encoder
        with job._lock:
            job.stats.update(
                final_duration=round(tl.final_duration, 3),
                output_duration=round(float(out_dur), 3) if out_dur is not None else None,
                encoder_used=encoder_used,
                caption_events=caption_events,
                timings=dict(ctx.timings),
                cache_hits=dict(ctx.hits),
            )

        report_path = fd / "report.json"
        try:
            report = self._build_report(ctx, tl, words_final, result, validation, final, ass_name, caption_events, ovs)
            _write_json(report_path, report)
            with job._lock:
                job.report = str(report_path)
        except Exception as exc:
            ctx.warn(f"Não foi possível gravar o relatório: {exc}")
        else:
            # "Editar na timeline": a montagem DESTE video fica guardada (o cache e reescrito no proximo processamento)
            try:
                timeline_editor.snapshot_bundle(report_path)
            except Exception as exc:  # a timeline e opcional: nunca derruba o video
                ctx.log(f"Não foi possível guardar a montagem para a timeline: {exc}", "debug")

        if not ctx.cfg.keep_cache:
            shutil.rmtree(ctx.work / "takes", ignore_errors=True)
        return final

    @staticmethod
    def _rel_overlay(spec: Any, fd: Path) -> Any:
        p = Path(str(spec.png))
        if not p.is_absolute():
            return spec
        try:
            rel = os.path.relpath(p, fd)
        except ValueError:
            rel = ""
        if not rel or rel.startswith(".."):
            dst = fd / p.name
            if p.resolve() != dst.resolve():
                shutil.copy2(p, dst)
            rel = p.name
        rel = rel.replace("\\", "/")
        try:
            return replace(spec, png=rel)
        except TypeError:
            spec.png = rel
            return spec

    def _build_report(self, ctx: _Ctx, tl: Any, words_final: list[Word], result: Any, validation: Any, final: Path,
                      ass_name: str | None, caption_events: int, ovs: list) -> dict:
        job, s, cfg = ctx.job, ctx.job.settings, ctx.cfg
        with self._lock:
            item = self._items.get(job.id)
        starts = list(getattr(tl, "clip_starts", []))
        used_index = 0
        takes = []
        for t in ctx.takes:
            entry = {
                "index": t.index + 1,
                "file": t.name,
                "path": t.info.path,
                "duration": round(t.info.duration, 3),
                "width": t.info.width,
                "height": t.info.height,
                "fps": t.info.fps,
                "rotation": t.info.rotation,
                "has_audio": t.info.has_audio,
                "fingerprint": t.info.fingerprint(),
                "skipped": t.skipped,
                "transcription": t.provider_id or None,
                "audio": t.audio_info,
                "keep": [seg.to_dict() for seg in t.keep],
                "removed": [seg.to_dict() for seg in t.removed],
                "kept_s": round(sum(seg.duration for seg in t.keep), 3),
                "removed_s": round(sum(seg.duration for seg in t.removed), 3),
                "stats": t.stats,
                "words": [w.to_dict() for w in t.refined_words],
                "preserved": t.preserved,
                "visual_scenes": [sc.to_dict() for sc in t.visual.scenes] if t.visual is not None else None,
                "words_raw": len(t.words or []),
                "alignment": t.align_info,
                "clip_duration": round(t.clip_duration, 3) if not t.skipped else None,
                "timeline_start": None,
            }
            if not t.skipped:
                if used_index < len(starts):
                    entry["timeline_start"] = round(starts[used_index], 3)
                used_index += 1
            takes.append(entry)
        joins = [
            _jsonable(j.to_dict()) if hasattr(j, "to_dict") else
            {"index": j.index, "kind": j.kind, "duration": round(float(j.duration), 4), "offset": round(float(j.offset), 4)}
            for j in getattr(tl, "joins", [])
        ]
        return {
            "app": APP_NAME,
            "version": __version__,
            "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "job": {
                "id": job.id,
                "folder": job.folder,
                "name": job.name,
                "profile": job.profile,
                "headline_text": job.headline_text,
                "language_override": item.language if item else "",
                "overrides": item.overrides if item else {},
                "preserve": item.preserve if item else [],
                "started": job.started,
            },
            "output": str(final),
            "settings": s.to_dict(),
            "transcription": {
                "engine": cfg.engine,
                "provider": getattr(ctx.provider, "id", None),
                "whisper_model": cfg.whisper_model,
                "fallback_to_local": cfg.fallback_to_local,
                "language": s.audio.language,
            },
            "encoder": {
                "requested": s.export.encoder,
                "picked": ctx.encoder,
                "used": result.get("encoder", ctx.encoder) if isinstance(result, dict) else ctx.encoder,
            },
            "takes": takes,
            "timeline": {
                "clip_starts": [round(x, 4) for x in starts],
                "clip_durations": [round(x, 4) for x in getattr(tl, "clip_durations", [])],
                "total": round(float(getattr(tl, "total", 0.0)), 4),
                "speed": getattr(tl, "speed", s.export.speed),
                "final_duration": round(float(getattr(tl, "final_duration", 0.0)), 4),
            },
            "joins": joins,
            "captions": {
                "enabled": s.captions.enabled,
                "style": s.captions.style,
                "file": ass_name,
                "events": caption_events,
                "words": len(words_final),
            },
            "overlays": _jsonable(ovs),
            "render": _jsonable({k: v for k, v in result.items() if k != "validation"}) if isinstance(result, dict) else {},
            "validation": _jsonable(validation),
            "timings": dict(ctx.timings),
            "cache_hits": dict(ctx.hits),
            "warnings": list(job.warnings),
            "capcut": dict(job.capcut) if isinstance(job.capcut, dict) else None,
        }


@contextmanager
def _nullguard():
    yield


__all__ = [
    "Job",
    "ArtifactCache",
    "JobRunner",
    "STAGE_WEIGHTS",
    "folder_work_dir",
    "cached_words",
    "recorded_outputs",
    "is_recorded_output",
    "take_fingerprint",
    "unique_output_path",
    "partial_path_for",
    "resolve_parallel_jobs",
    "resolve_ffmpeg_workers",
]
