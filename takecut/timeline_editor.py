"""Editar na timeline: o editor multipista do Content Factory (o MESMO codigo, compilado em frontend/timeline/ e
timeline/engine.cjs) sobre um video que o AutoClip ja exportou.

- Abrir = reconstruir o projeto a partir do report.json DAQUELE video (prova: o id da tarefa e o caminho da saida
  batem), sobre os takes ORIGINAIS: cada trecho mantido vira um clipe, cada junta a transicao dela, cada evento do
  captions.ass uma legenda com as palavras no tempo, e o titulo e o balao "Comment Yes" (pulsando) como imagens.
  Sem prova, o video inteiro como um clipe, com o motivo. A reconstrucao e o motor (Node) que faz.
- Salvar = revisao nova (a anterior fica em revisions/); recusa se outra janela salvou antes.
- Exportar = o motor renderiza a revisao salva, valida (duracao, resolucao, audio, decodificacao completa) e o MP4 vai
  para a MESMA pasta do video original, com nome que nunca sobrescreve.

O video original, os takes, o cache e as configuracoes do AutoClip nunca sao alterados: tudo daqui mora em
<home>/timeline/<chave>/ (chave = sha1 do caminho do video original).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from array import array
from pathlib import Path
from typing import Any, BinaryIO, Callable

from .errors import Cancelled, ConfigError, InputError, ProcessingError, TakeCutError
from .ffmpeg_utils import CREATE_NO_WINDOW, ffmpeg, ffprobe, ffprobe_json
from .paths import app_root, home_dir

KEY_RE = re.compile(r"^[0-9a-f]{16}$")
ASSET_RE = re.compile(r"^([0-9a-f]{16})-([a-z][a-z0-9]{0,40})$")
FONT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,80}\.(ttf|otf)$", re.IGNORECASE)
ENGINE_FILE = "engine.cjs"
MAX_PROJECT_BYTES = 6 * 1024 * 1024
MAX_UPLOAD_BYTES = 4 * 1024 ** 3
TAKE_DURATION_TOLERANCE_S = 0.35
ENGINE_TIMEOUT_S = 180
KEEP_REVISIONS = 300
WAVE_BUCKET_MS = 20
WAVE_RATE = 4000

UPLOAD_KINDS = {
    ".mp4": "video", ".mov": "video", ".m4v": "video", ".webm": "video", ".mkv": "video",
    ".mp3": "audio", ".m4a": "audio", ".wav": "audio", ".aac": "audio", ".ogg": "audio",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
}
MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".aac": "audio/aac",
    ".ogg": "audio/ogg", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}


def key_of(path: str | os.PathLike) -> str:
    return hashlib.sha1(os.path.normcase(os.path.abspath(str(path))).encode("utf-8")).hexdigest()[:16]


def _norm(path: str | os.PathLike) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for i in range(30):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 29:
                raise
            time.sleep(0.1)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_name(name: str, fallback: str = "video") -> str:
    clean = "".join(" " if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in str(name or "")).strip().rstrip(". ")
    return re.sub(r"\s+", " ", clean)[:120] or fallback


def unique_path(folder: Path, stem: str, ext: str = ".mp4") -> Path:
    """O primeiro nome livre: `stem.mp4`, `stem (2).mp4`, `stem (3).mp4`... nunca sobrescreve."""
    candidate = folder / f"{stem}{ext}"
    n = 2
    while candidate.exists():
        candidate = folder / f"{stem} ({n}){ext}"
        n += 1
    return candidate


# ---------------------------------------------------------------- motor (Node)


def find_node() -> str | None:
    """O Node que vem com o AutoClip instalado (<pasta do app>/bin/node.exe) primeiro; senao, o do computador."""
    bundled = app_root() / "bin" / ("node.exe" if os.name == "nt" else "node")
    if bundled.is_file():
        return str(bundled)
    exe = shutil.which("node")
    if exe:
        return exe
    candidates = []
    for var in ("NVM_SYMLINK",):
        if os.environ.get(var):
            candidates.append(Path(os.environ[var]) / "node.exe")
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.environ.get(var):
            candidates.append(Path(os.environ[var]) / "nodejs" / "node.exe")
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def engine_path() -> Path:
    return app_root() / "timeline" / ENGINE_FILE


def engine_status() -> dict:
    if not (app_root() / "frontend" / "timeline" / "editor.js").is_file() or not engine_path().is_file():
        return {"ok": False, "message": "O editor da timeline não está instalado nesta cópia do AutoClip "
                                         "(frontend/timeline e timeline/engine.cjs). Reinstale o AutoClip Studio."}
    if not find_node():
        return {"ok": False, "message": "A timeline usa o Node.js para reconstruir e exportar, e ele não foi encontrado neste "
                                         "computador. Instale o Node.js (nodejs.org) e abra o AutoClip de novo."}
    return {"ok": True, "message": None}


def run_engine(request: dict, *, cwd: Path, on_progress: Callable[[float], None] | None = None,
               cancel: threading.Event | None = None, timeout: float = ENGINE_TIMEOUT_S) -> Any:
    """Executa um pedido no motor e devolve o `data` da resposta. Cancelar (ou passar do prazo) mata o processo."""
    node = find_node()
    if not node:
        raise ConfigError(engine_status()["message"], code="node_missing")
    engine = engine_path()
    if not engine.is_file():
        raise ConfigError(engine_status()["message"], code="engine_missing")
    cwd.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["CF_FFMPEG_PATH"] = ffmpeg()
    env["CF_FFPROBE_PATH"] = ffprobe()
    proc = subprocess.Popen([node, str(engine)], cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, creationflags=CREATE_NO_WINDOW)
    err: list[bytes] = []
    stop = threading.Event()
    killed = {"why": None}

    def drain() -> None:
        assert proc.stderr is not None
        for chunk in iter(lambda: proc.stderr.read(4096), b""):
            if sum(len(c) for c in err) < 64_000:
                err.append(chunk)

    def watch() -> None:
        deadline = time.monotonic() + timeout
        while not stop.wait(0.2):
            why = "cancel" if cancel is not None and cancel.is_set() else "timeout" if time.monotonic() > deadline else None
            if why:
                killed["why"] = why
                try:
                    proc.kill()
                except OSError:
                    pass
                return

    threading.Thread(target=drain, daemon=True, name="timeline-engine-err").start()
    watcher = threading.Thread(target=watch, daemon=True, name="timeline-engine-watch")
    watcher.start()
    result: dict | None = None
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and "progress" in msg and on_progress is not None:
                try:
                    on_progress(float(msg["progress"]))
                except (TypeError, ValueError):
                    pass
            elif isinstance(msg, dict) and "ok" in msg:
                result = msg
        proc.wait(timeout=30)
    finally:
        stop.set()
        watcher.join(timeout=2)
    if killed["why"] == "cancel":
        raise Cancelled("Exportação cancelada.")
    if killed["why"] == "timeout":
        raise ProcessingError("O motor da timeline passou do tempo limite e foi interrompido.", code="engine_timeout",
                              retryable=True)
    if result is None:
        tail = b"".join(err).decode("utf-8", "replace").strip().splitlines()[-3:]
        raise ProcessingError("O motor da timeline parou sem responder.", code="engine_crashed", detail=" | ".join(tail))
    if not result.get("ok"):
        raise ProcessingError(str(result.get("error") or "falha no motor da timeline"), code="engine_error")
    return result.get("data")


# ---------------------------------------------------------------- snapshot do relatorio (chamado pelo pipeline)


def bundle_dir(root: Path, key: str) -> Path:
    return root / key / "bundle"


def snapshot_bundle(report_path: str | os.PathLike, root: Path | None = None) -> Path | None:
    """Guarda o relatorio de UMA exportacao (report.json, captions.ass, imagens e fontes) junto da timeline dela: o
    cache do AutoClip e reescrito quando a mesma pasta e processada de novo, e a timeline deste video precisa dele."""
    src = Path(report_path)
    data = _read_json(src)
    if not isinstance(data, dict) or not isinstance(data.get("output"), str):
        return None
    dest = bundle_dir(root or home_dir() / "timeline", key_of(data["output"]))
    tmp = dest.with_name(f"bundle.{uuid.uuid4().hex[:8]}.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    final = src.parent
    shutil.copy2(src, tmp / "report.json")
    cap = (data.get("captions") or {}).get("file")
    if isinstance(cap, str) and cap and (final / Path(cap).name).is_file():
        shutil.copy2(final / Path(cap).name, tmp / Path(cap).name)
    for ov in data.get("overlays") or []:
        png = ov.get("png") if isinstance(ov, dict) else None
        if isinstance(png, str) and png and (final / Path(png).name).is_file():
            shutil.copy2(final / Path(png).name, tmp / Path(png).name)
    if (final / "fonts").is_dir():
        shutil.copytree(final / "fonts", tmp / "fonts", dirs_exist_ok=True)
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(tmp, dest)
    return dest


# ---------------------------------------------------------------- o gerente


class TimelineManager:
    def __init__(self, *, records: Callable[[], dict[str, dict]], output_dir: Callable[[], Path],
                 log: Callable[..., None] | None = None, root: Path | None = None):
        self._records = records
        self._output_dir = output_dir
        self._log = log or (lambda *a, **k: None)
        self._root = root
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._exports: dict[str, dict] = {}
        self._thumbs: dict[str, str] = {}

    # ---- caminhos
    @property
    def root(self) -> Path:
        base = self._root or home_dir() / "timeline"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _dir(self, key: str) -> Path:
        if not KEY_RE.match(key or ""):
            raise InputError("Timeline inválida.", code="bad_key")
        return self.root / key

    def _key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._key_locks.setdefault(key, threading.Lock())

    def _index(self) -> dict:
        data = _read_json(self.root / "index.json")
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            data = {"version": 1, "files": {}}
        return data

    def _index_put(self, path: str, key: str) -> None:
        with self._lock:
            data = self._index()
            data["files"][_norm(path)] = key
            _write_json(self.root / "index.json", data)

    def _meta(self, key: str) -> dict | None:
        data = _read_json(self._dir(key) / "meta.json")
        return data if isinstance(data, dict) else None

    def _assets(self, key: str) -> dict:
        data = _read_json(self._dir(key) / "assets.json")
        return data if isinstance(data, dict) else {}

    def _project(self, key: str) -> dict | None:
        data = _read_json(self._dir(key) / "project.json")
        return data if isinstance(data, dict) and isinstance(data.get("project"), dict) else None

    def _export_records(self, key: str) -> list[dict]:
        data = _read_json(self._dir(key) / "exports.json")
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    # ---- os videos do AutoClip
    def _outputs(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for rec in sorted(self._records().values(), key=lambda r: float(r.get("created") or 0)):
            path = rec.get("output")
            if rec.get("state") == "done" and isinstance(path, str) and path and os.path.isfile(path):
                out[_norm(path)] = rec
        return out

    def videos(self) -> dict:
        outputs = self._outputs()
        files = self._index()["files"]
        versions = {p for p, k in files.items() if p not in outputs}
        rows = []
        for norm, rec in outputs.items():
            if norm in versions:
                continue
            path = rec["output"]
            try:
                st = os.stat(path)
            except OSError:
                continue
            key = key_of(path)
            meta = self._meta(key)
            project = self._project(key) if meta else None
            exports = [e for e in self._export_records(key) if os.path.isfile(str(e.get("path") or ""))] if meta else []
            stats = rec.get("stats") or {}
            dur = stats.get("output_duration") if isinstance(stats.get("output_duration"), (int, float)) else None
            self._thumbs[key] = path
            rows.append({
                "path": path,
                "name": os.path.basename(path),
                "folder": rec.get("folder"),
                "size": st.st_size,
                "created": float(rec.get("finished") or rec.get("created") or st.st_mtime),
                "duration": dur,
                "key": key,
                "revision": int(project["revision"]) if project else None,
                "rebuild": meta.get("rebuild") if meta else None,
                "exports": [{"path": e["path"], "name": os.path.basename(e["path"]), "created": e.get("created"),
                             "size": e.get("size")} for e in exports],
                "thumb": f"/thumb/{key}",
            })
        rows.sort(key=lambda r: r["created"], reverse=True)
        return {"videos": rows, "engine": engine_status(), "outputDir": str(self._output_dir())}

    def _resolve(self, target: Any) -> tuple[str, dict | None]:
        raw = str(target or "").strip()
        if not raw:
            raise InputError("Escolha um vídeo.", code="bad_arguments")
        if KEY_RE.match(raw):
            if not self._meta(raw):
                raise InputError("Essa timeline não existe.", code="timeline_not_found")
            return raw, None
        norm = _norm(raw)
        key = self._index()["files"].get(norm)
        if key and self._meta(key):
            return key, None  # o original de novo, ou uma versao exportada daqui: a MESMA timeline
        rec = self._outputs().get(norm)
        if rec is None:
            raise InputError("Esse arquivo não é um vídeo exportado pelo AutoClip (ou não existe mais).",
                             code="not_an_output")
        return key_of(rec["output"]), rec

    # ---- abrir
    def open(self, target: Any) -> dict:
        key, rec = self._resolve(target)
        with self._key_lock(key):
            if self._project(key) is None:
                if rec is None:
                    meta = self._meta(key) or {}
                    rec = self._outputs().get(_norm(meta.get("output") or ""))
                    if rec is None:
                        raise InputError("O vídeo original desta timeline não existe mais.", code="output_missing")
                self._build(key, rec)
        return self._payload(key)

    def _probe(self, path: str) -> dict:
        info = ffprobe_json(path)
        streams = info.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        try:
            duration = float((info.get("format") or {}).get("duration") or (video or audio or {}).get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        width = int(video.get("width") or 0) if video else 0
        height = int(video.get("height") or 0) if video else 0
        rot = 0
        if video:
            for side in video.get("side_data_list") or []:
                if isinstance(side, dict) and "rotation" in side:
                    try:
                        rot = int(float(side["rotation"]))
                    except (TypeError, ValueError):
                        rot = 0
        if abs(rot) % 180 == 90:
            width, height = height, width
        return {"duration": duration, "width": width or None, "height": height or None, "hasAudio": audio is not None,
                "hasVideo": video is not None}

    def _source(self, key: str, tag: str, asset: dict) -> dict:
        return {
            "id": f"src-{tag}",
            "kind": asset["kind"],
            "assetId": f"{key}-{tag}",
            "generationId": None,
            "version": None,
            "label": str(asset.get("label") or tag)[:120] or tag,
            "sceneNumber": asset.get("sceneNumber"),
            "durationMs": asset.get("durationMs"),
            "width": asset.get("width"),
            "height": asset.get("height"),
            "hasAudio": bool(asset.get("hasAudio")),
        }

    def _bundle(self, key: str, rec: dict) -> dict | str:
        bdir = bundle_dir(self.root, key)
        if not (bdir / "report.json").is_file():
            from .pipeline import folder_work_dir  # pipeline importa este modulo (snapshot): import tardio

            src = rec.get("report")
            report_path = Path(src) if isinstance(src, str) and src else None
            if (report_path is None or not report_path.is_file()) and rec.get("folder"):
                report_path = folder_work_dir(rec["folder"]) / "final" / "report.json"
            if report_path is None or not report_path.is_file():
                return "o relatório desta edição (report.json) não está mais no cache do AutoClip"
            data = _read_json(report_path)
            if not isinstance(data, dict):
                return "o relatório desta edição não pôde ser lido"
            if (data.get("job") or {}).get("id") != rec.get("id"):
                return "a pasta foi processada de novo depois deste vídeo: o relatório do AutoClip é de outra edição"
            if _norm(str(data.get("output") or "")) != _norm(rec["output"]):
                return "o relatório do AutoClip aponta para outro arquivo de saída"
            snapshot_bundle(report_path, self.root)
        data = _read_json(bdir / "report.json")
        if not isinstance(data, dict) or (data.get("job") or {}).get("id") != rec.get("id") \
                or _norm(str(data.get("output") or "")) != _norm(rec["output"]):
            return "o relatório guardado não é desta edição"
        cap = (data.get("captions") or {}).get("file")
        ass = None
        if isinstance(cap, str) and cap and (bdir / Path(cap).name).is_file():
            ass = (bdir / Path(cap).name).read_text(encoding="utf-8-sig", errors="replace")
        return {"report": data, "ass": ass, "dir": bdir, "sha256": _sha256(bdir / "report.json")}

    def _build(self, key: str, rec: dict) -> None:
        d = self._dir(key)
        d.mkdir(parents=True, exist_ok=True)
        output = os.path.abspath(rec["output"])
        name = os.path.basename(output)
        file_name = safe_name(f"{Path(output).stem} (editado)")
        assets: dict[str, dict] = {}
        final = self._probe(output)
        assets[f"{key}-final"] = {"path": output, "kind": "video", "label": name, "group": "Vídeos do projeto",
                                  "durationMs": max(1, round(final["duration"] * 1000)), "width": final["width"],
                                  "height": final["height"], "hasAudio": final["hasAudio"], "sceneNumber": None}
        project = None
        rebuild = "flat"
        bundle = self._bundle(key, rec)
        reason = bundle if isinstance(bundle, str) else ""
        if isinstance(bundle, dict):
            report = bundle["report"]
            takes, problems = [], []
            listed = [t for t in report.get("takes") or [] if isinstance(t, dict)]
            base = 1 if any(int(t.get("index") or 0) == 0 for t in listed) else 0  # o AutoClip numera a partir de 1
            for t in listed:
                if t.get("skipped"):
                    continue
                tpath, tfile = str(t.get("path") or ""), str(t.get("file") or "")
                if not tpath or not os.path.isfile(tpath):
                    problems.append(f"o take {tfile} não existe mais em {rec.get('folder') or 'sua pasta'}")
                    continue
                try:
                    info = self._probe(tpath)
                except Exception:
                    problems.append(f"o take {tfile} não pôde ser lido")
                    continue
                if abs(info["duration"] - float(t.get("duration") or 0)) > TAKE_DURATION_TOLERANCE_S or not info["hasVideo"]:
                    problems.append(f"o take {tfile} mudou depois da edição (não é o mesmo arquivo)")
                    continue
                index = int(t.get("index") or 0) + base
                tag = f"t{index}"
                assets[f"{key}-{tag}"] = {"path": os.path.abspath(tpath), "kind": "video", "label": tfile, "group": "Cenas",
                                          "durationMs": max(1, round(info["duration"] * 1000)), "width": info["width"],
                                          "height": info["height"], "hasAudio": info["hasAudio"], "sceneNumber": index}
                takes.append({"file": tfile, "source": self._source(key, tag, assets[f"{key}-{tag}"])})
            overlays = []
            for i, ov in enumerate(report.get("overlays") or []):
                png = ov.get("png") if isinstance(ov, dict) else None
                if not isinstance(png, str) or not (bundle["dir"] / Path(png).name).is_file():
                    continue
                from PIL import Image

                with Image.open(bundle["dir"] / Path(png).name) as im:
                    w, h = im.size
                label = "Título" if "headline" in png.lower() else "Balão Comment Yes" if "arrow" in png.lower() else png
                tag = f"o{i + 1}"
                assets[f"{key}-{tag}"] = {"path": str(bundle["dir"] / Path(png).name), "kind": "image", "label": label,
                                          "group": "Enviados", "durationMs": None, "width": w, "height": h,
                                          "hasAudio": False, "sceneNumber": None}
                overlays.append({"png": png, "source": self._source(key, tag, assets[f"{key}-{tag}"])})
            job_id = (report.get("job") or {}).get("id")
            try:
                project = run_engine({
                    "cmd": "reconstruct", "report": report, "ass": bundle["ass"], "takes": takes, "overlays": overlays,
                    "fileName": file_name, "reportSha256": bundle["sha256"], "problems": problems,
                    "proof": f"montagem do AutoClip (tarefa {job_id}): relatório e arquivo de saída conferidos",
                }, cwd=d)
                rebuild = "report"
            except ConfigError:
                raise
            except TakeCutError as exc:
                reason = exc.message
        if project is None:
            project = run_engine({"cmd": "flat", "fileName": file_name, "reason": reason or "sem montagem do AutoClip",
                                  "source": self._source(key, "final", assets[f"{key}-final"])}, cwd=d)
        _write_json(d / "assets.json", assets)
        _write_json(d / "meta.json", {"key": key, "output": output, "jobId": rec.get("id"), "folder": rec.get("folder"),
                                      "created": time.time(), "rebuild": rebuild, "reason": reason or None})
        _write_json(d / "revisions" / "0001.json", project)
        _write_json(d / "project.json", {"revision": 1, "project": project, "saved": time.time()})
        self._index_put(output, key)
        self._log(f"Timeline de {name} criada ({'montagem do AutoClip' if rebuild == 'report' else 'vídeo inteiro'}).",
                  "info")

    def _library(self, key: str, assets: dict) -> list[dict]:
        out = []
        for aid, a in assets.items():
            m = ASSET_RE.match(aid)
            if not m or not os.path.isfile(str(a.get("path") or "")):
                continue
            url = f"/media/{aid}"
            out.append({
                "assetId": aid, "kind": a["kind"], "label": a.get("label") or aid, "group": a.get("group") or "Enviados",
                "url": url,
                "thumbUrl": f"/api/editor/frame/{aid}?t=1000" if a["kind"] == "video" else url if a["kind"] == "image" else None,
                "durationMs": a.get("durationMs"), "sceneNumber": a.get("sceneNumber"), "generationId": None,
                "version": None,
            })
        return out

    def _payload(self, key: str) -> dict:
        meta = self._meta(key) or {}
        proj = self._project(key)
        if proj is None:
            raise InputError("Essa timeline não existe.", code="timeline_not_found")
        assets = self._assets(key)
        output = str(meta.get("output") or "")
        return {
            "key": key,
            "revision": int(proj["revision"]),
            "project": proj["project"],
            "urls": {aid: f"/media/{aid}" for aid in assets if ASSET_RE.match(aid)},
            "library": self._library(key, assets),
            "exportState": self.export_status(key),
            "title": f"{os.path.basename(output)} · timeline",
            "destination": {"folder": os.path.dirname(output)},
            "video": {"path": output, "name": os.path.basename(output)},
        }

    # ---- salvar
    def save(self, key: Any, base_revision: Any, project: Any) -> dict:
        key = str(key or "")
        d = self._dir(key)
        if not isinstance(project, dict):
            raise InputError("Projeto inválido.", code="bad_project")
        try:
            base = int(base_revision)
        except (TypeError, ValueError):
            raise InputError("Revisão inválida.", code="bad_arguments") from None
        raw = json.dumps(project, ensure_ascii=False)
        if len(raw.encode("utf-8")) > MAX_PROJECT_BYTES:
            raise InputError("O projeto ficou grande demais para salvar.", code="project_too_big")
        with self._key_lock(key):
            cur = self._project(key)
            if cur is None:
                raise InputError("Essa timeline não existe.", code="timeline_not_found")
            if int(cur["revision"]) != base:
                raise InputError(f"A timeline foi salva em outra janela (revisão {cur['revision']}). Recarregue a página "
                                 "para continuar de onde ela parou.", code="stale_revision")
            assets = self._assets(key)
            for src in project.get("sources") or []:
                aid = src.get("assetId") if isinstance(src, dict) else None
                if aid not in assets:
                    raise InputError(f"O projeto usa um arquivo que esta timeline não conhece ({aid}).", code="unknown_source")
            rev = base + 1
            _write_json(d / "revisions" / f"{rev:04d}.json", project)
            _write_json(d / "project.json", {"revision": rev, "project": project, "saved": time.time()})
            old = d / "revisions" / f"{rev - KEEP_REVISIONS:04d}.json"
            if rev > KEEP_REVISIONS and rev - KEEP_REVISIONS > 1 and old.is_file():
                old.unlink(missing_ok=True)  # a revisao 1 (a reconstrucao) fica sempre
        return {"revision": rev}

    # ---- biblioteca
    def library_source(self, key: Any, asset_id: Any) -> dict:
        key = str(key or "")
        aid = str(asset_id or "")
        m = ASSET_RE.match(aid)
        if not m or m.group(1) != key:
            raise InputError("Arquivo inválido.", code="bad_asset")
        asset = self._assets(key).get(aid)
        if not asset or not os.path.isfile(str(asset.get("path") or "")):
            raise InputError("Esse arquivo não está mais na biblioteca.", code="asset_missing")
        return self._source(key, m.group(2), asset)

    def upload(self, key: str, name: str, body: BinaryIO, length: int) -> dict:
        d = self._dir(key)
        if self._meta(key) is None:
            raise InputError("Essa timeline não existe.", code="timeline_not_found")
        ext = Path(str(name or "")).suffix.lower()
        kind = UPLOAD_KINDS.get(ext)
        if kind is None:
            raise InputError(f"{name}: tipo de arquivo não aceito (vídeo, áudio ou imagem).", code="bad_upload")
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            raise InputError(f"{name}: tamanho inválido.", code="bad_upload")
        up = d / "uploads"
        up.mkdir(parents=True, exist_ok=True)
        tmp = up / f".{uuid.uuid4().hex}.part"
        h = hashlib.sha256()
        remaining = length
        try:
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = body.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    remaining -= len(chunk)
            if remaining:
                raise InputError(f"{name}: o envio foi interrompido.", code="bad_upload")
            digest = h.hexdigest()[:10]
            dest = up / f"{digest}-{safe_name(Path(name).stem, 'arquivo')}{ext}"
            if dest.exists():
                tmp.unlink(missing_ok=True)
            else:
                os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        tag = f"u{digest}"
        if kind == "image":
            from PIL import Image

            try:
                with Image.open(dest) as im:
                    w, h2 = im.size
            except Exception:
                raise InputError(f"{name}: a imagem não pôde ser lida.", code="bad_upload") from None
            asset = {"path": str(dest), "kind": "image", "label": Path(name).name, "group": "Enviados", "durationMs": None,
                     "width": w, "height": h2, "hasAudio": False, "sceneNumber": None}
        else:
            try:
                info = self._probe(str(dest))
            except Exception:
                raise InputError(f"{name}: o arquivo não pôde ser lido.", code="bad_upload") from None
            if kind == "video" and not info["hasVideo"]:
                kind = "audio"
            if (kind == "audio" and not info["hasAudio"]) or info["duration"] <= 0:
                raise InputError(f"{name}: sem {'áudio' if kind == 'audio' else 'vídeo'} para usar.", code="bad_upload")
            asset = {"path": str(dest), "kind": kind, "label": Path(name).name, "group": "Enviados",
                     "durationMs": max(1, round(info["duration"] * 1000)), "width": info["width"] if kind == "video" else None,
                     "height": info["height"] if kind == "video" else None, "hasAudio": info["hasAudio"], "sceneNumber": None}
        with self._key_lock(key):
            assets = self._assets(key)
            assets[f"{key}-{tag}"] = asset
            _write_json(d / "assets.json", assets)
        return next(e for e in self._library(key, {f"{key}-{tag}": asset}))

    # ---- arquivos para a tela (servidor)
    def asset_file(self, asset_id: str) -> tuple[Path, str]:
        m = ASSET_RE.match(asset_id or "")
        if not m:
            raise InputError("Arquivo inválido.", code="bad_asset")
        asset = self._assets(m.group(1)).get(asset_id)
        path = Path(str((asset or {}).get("path") or ""))
        if not asset or not path.is_file():
            raise InputError("Arquivo não encontrado.", code="asset_missing")
        return path, MIME.get(path.suffix.lower(), "application/octet-stream")

    def frame(self, asset_id: str, t_ms: Any, *, width: int = 96) -> Path:
        path, mime = self.asset_file(asset_id)
        key, tag = ASSET_RE.match(asset_id).groups()  # type: ignore[union-attr]
        if not mime.startswith("video/"):
            raise InputError("Não é um vídeo.", code="not_video")
        try:
            sec = max(0, round(float(t_ms or 0) / 1000))
        except (TypeError, ValueError):
            sec = 0
        cache = self._dir(key) / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        out = cache / f"frame-{tag}-{sec}-{width}.jpg"
        if not out.is_file():
            dur = (self._assets(key).get(asset_id) or {}).get("durationMs") or 1000
            at = min(sec, max(0.0, dur / 1000 - 0.1))
            tmp = cache / f".frame-{uuid.uuid4().hex[:8]}.jpg"
            subprocess.run([ffmpeg(), "-hide_banner", "-v", "error", "-y", "-ss", f"{at:.3f}", "-i", str(path), "-frames:v", "1",
                            "-vf", f"scale={width}:-2", "-q:v", "6", str(tmp)], capture_output=True, timeout=30,
                           creationflags=CREATE_NO_WINDOW)
            if not tmp.is_file():
                raise ProcessingError("Quadro indisponível.", code="frame_failed")
            os.replace(tmp, out)
        return out

    def waveform(self, asset_id: str) -> bytes:
        path, _ = self.asset_file(asset_id)
        key, tag = ASSET_RE.match(asset_id).groups()  # type: ignore[union-attr]
        cache = self._dir(key) / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        out = cache / f"wave-{tag}-{int(path.stat().st_mtime)}.json"
        if out.is_file():
            return out.read_bytes()
        cp = subprocess.run([ffmpeg(), "-hide_banner", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(WAVE_RATE),
                             "-f", "s16le", "-"], capture_output=True, timeout=180, creationflags=CREATE_NO_WINDOW)
        peaks: list[float] = []
        if cp.returncode == 0 and cp.stdout:
            pcm = array("h")
            pcm.frombytes(cp.stdout[: len(cp.stdout) // 2 * 2])
            per = max(1, WAVE_RATE * WAVE_BUCKET_MS // 1000)
            for i in range(0, len(pcm), per):
                block = pcm[i:i + per]
                peaks.append(round(max(abs(min(block)), abs(max(block))) / 32768, 3) if len(block) else 0.0)
        body = json.dumps({"bucketMs": WAVE_BUCKET_MS, "peaks": peaks}).encode("utf-8")
        out.write_bytes(body)
        return body

    def thumb(self, key: str) -> Path:
        if not KEY_RE.match(key or ""):
            raise InputError("Vídeo inválido.", code="bad_key")
        src = self._thumbs.get(key) or (self._meta(key) or {}).get("output")
        if not src or not os.path.isfile(src):
            raise InputError("Vídeo não encontrado.", code="not_found")
        cache = self.root / "thumbs"
        cache.mkdir(parents=True, exist_ok=True)
        out = cache / f"{key}-{int(os.stat(src).st_mtime)}.jpg"
        if not out.is_file():
            tmp = cache / f".{uuid.uuid4().hex[:8]}.jpg"
            subprocess.run([ffmpeg(), "-hide_banner", "-v", "error", "-y", "-ss", "1", "-i", src, "-frames:v", "1",
                            "-vf", "scale=-2:240", "-q:v", "5", str(tmp)], capture_output=True, timeout=30,
                           creationflags=CREATE_NO_WINDOW)
            if not tmp.is_file():
                raise ProcessingError("Miniatura indisponível.", code="thumb_failed")
            os.replace(tmp, out)
        return out

    @staticmethod
    def font_file(name: str) -> Path:
        if not FONT_RE.match(name or ""):
            raise InputError("Fonte inválida.", code="bad_font")
        path = app_root() / "fonts" / name
        if not path.is_file():
            raise InputError("Fonte não encontrada.", code="font_missing")
        return path

    # ---- exportar
    def export(self, key: Any) -> dict:
        key = str(key or "")
        d = self._dir(key)
        with self._lock:
            cur = self._exports.get(key)
            if cur and cur["status"] in ("QUEUED", "RUNNING"):
                return {"jobId": cur["id"], "reused": True, "revision": cur["revision"]}
            proj = self._project(key)
            meta = self._meta(key)
            if proj is None or meta is None:
                raise InputError("Essa timeline não existe.", code="timeline_not_found")
            status = engine_status()
            if not status["ok"]:
                raise ConfigError(status["message"], code="engine_unavailable")
            assets = self._assets(key)
            files = {}
            for src in proj["project"].get("sources") or []:
                aid = src.get("assetId")
                path = str((assets.get(aid) or {}).get("path") or "")
                if not path or not os.path.isfile(path):
                    raise InputError(f"O arquivo de \"{src.get('label') or aid}\" não existe mais: a timeline não pode ser "
                                     "exportada sem ele.", code="asset_missing")
                files[aid] = path
            st = {"id": uuid.uuid4().hex[:12], "status": "QUEUED", "percent": 0, "stage": "Preparando a exportação",
                  "error": None, "revision": int(proj["revision"]), "started": time.time(), "cancel": threading.Event(),
                  "dest": None}
            self._exports[key] = st
        threading.Thread(target=self._run_export, args=(key, st, proj["project"], files, meta), daemon=True,
                         name=f"timeline-export-{key}").start()
        return {"jobId": st["id"], "reused": False, "revision": st["revision"]}

    def _run_export(self, key: str, st: dict, project: dict, files: dict, meta: dict) -> None:
        d = self._dir(key)
        work = d / "work" / st["id"]
        try:
            work.mkdir(parents=True, exist_ok=True)
            fonts = work / "fonts"
            fonts.mkdir(exist_ok=True)
            for src_dir in (app_root() / "fonts", bundle_dir(self.root, key) / "fonts"):
                if src_dir.is_dir():
                    for f in src_dir.iterdir():
                        if f.is_file() and f.suffix.lower() in (".ttf", ".otf", ".ttc"):
                            shutil.copy2(f, fonts / f.name)
            out = work / "out.mp4"
            st.update(status="RUNNING", stage="Exportando")

            def progress(fraction: float) -> None:
                pct = max(0, min(99, round(fraction * 100)))
                st.update(percent=pct, stage="Exportando o vídeo")

            total_s = 0.0
            for item in project.get("items") or []:
                try:
                    total_s = max(total_s, float(item.get("startMs") or 0) / 1000 + 600)
                except (TypeError, ValueError):
                    pass
            run_engine({"cmd": "render", "project": project, "files": files, "fontsDir": str(fonts),
                        "workDir": str(work / "w"), "output": str(out)}, cwd=work, on_progress=progress,
                       cancel=st["cancel"], timeout=max(1800.0, total_s * 40))
            if not out.is_file():
                raise ProcessingError("O motor terminou sem gerar o vídeo.", code="no_output")
            st.update(stage="Salvando na pasta do vídeo", percent=99)
            folder = Path(str(meta.get("output") or "")).parent
            if not str(folder) or str(folder) == ".":
                folder = self._output_dir()
            folder.mkdir(parents=True, exist_ok=True)
            stem = safe_name(str((project.get("export") or {}).get("fileName") or ""), f"{Path(meta['output']).stem} (editado)")
            with self._lock:
                dest = unique_path(folder, stem)
                shutil.move(str(out), str(dest))
            size = dest.stat().st_size
            records = self._export_records(key)
            records.append({"path": str(dest), "created": time.time(), "size": size, "revision": st["revision"],
                            "jobId": st["id"]})
            _write_json(d / "exports.json", records)
            self._index_put(str(dest), key)
            st.update(status="COMPLETED", percent=100, stage=None, dest=str(dest))
            self._log(f"Timeline exportada: {dest.name}", "success")
        except Cancelled:
            st.update(status="CANCELLED", stage=None, error=None)
        except TakeCutError as exc:
            st.update(status="FAILED", stage=None, error=exc.message)
            self._log(f"A exportação da timeline falhou: {exc.message}", "error")
        except Exception as exc:  # nada derruba o servidor; a tela mostra o motivo
            st.update(status="FAILED", stage=None, error=str(exc))
            self._log(f"A exportação da timeline falhou: {exc}", "error")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def export_status(self, key: Any) -> dict:
        key = str(key or "")
        records = self._export_records(key) if KEY_RE.match(key) else []
        st = self._exports.get(key)
        last = records[-1]["path"] if records else None
        if st:
            return {"jobId": st["id"], "status": st["status"], "error": st["error"], "percent": st["percent"],
                    "stage": st["stage"], "lastVersion": len(records) or None, "copiedTo": st["dest"] or last}
        return {"jobId": None, "status": None, "error": None, "percent": None, "stage": None,
                "lastVersion": len(records) or None, "copiedTo": last}

    def export_cancel(self, key: Any, job_id: Any) -> dict:
        st = self._exports.get(str(key or ""))
        if not st or st["id"] != str(job_id or ""):
            return {"cancelled": False, "kept": "Essa exportação não está mais em andamento."}
        if st["status"] not in ("QUEUED", "RUNNING"):
            return {"cancelled": False, "kept": "A exportação já terminou."}
        st["cancel"].set()
        return {"cancelled": True, "kept": None}

    def busy(self) -> bool:
        """Uma exportacao em andamento: o servico nao se desliga por inatividade no meio dela."""
        return any(st["status"] in ("QUEUED", "RUNNING") for st in list(self._exports.values()))

    def activity(self, key: str) -> dict:
        st = self._exports.get(key)
        if st and st["status"] in ("QUEUED", "RUNNING"):
            return {"active": [{"id": st["id"], "percent": st["percent"], "stage": st["stage"]}]}
        return {"active": []}
