"""The CapCut draft store: discovery, registry, template cloning, mirrored content copies, backups (stdlib only).

Ported from the user's tested FALCS store (C:\\FALCS-CONTENT-OS\\video-editor\\vedit\\capcut\\store.py + _util.py),
keeping its safety rules, so AutoClip does not import code from another repository.

CapCut 9.5+ keeps FOUR identical copies of a project's content, written together:
    <draft>/draft_content.json            <draft>/template-2.tmp
    <draft>/Timelines/<main_timeline_id>/draft_content.json   .../template-2.tmp
The CapCut MCP writes only the first, so every save here mirrors the same bytes to all of them.

Safety rules:
- Writes are refused while CapCut runs (it flushes its in-memory copy on exit and would discard ours), except for a
  SANDBOX store (a copy CapCut never opened, used by tests) or a folder we just created.
- The registry (root_meta_info.json) gets a timestamped .falcs-bak copy before every write (40 kept).
- Content saves back up the previous draft_content.json into .mcp_backups (the MCP's folder + naming).
- A clone never reuses an existing project name/folder. Nothing here reads cookies, tokens or account data.
"""
from __future__ import annotations

import configparser
import hashlib
import json
import os
import shutil
import string
import subprocess
import time
import uuid
from pathlib import Path

DRAFT_DIR_NAME = "com.lveditor.draft"
ENV_ROOT = "CAPCUT_MCP_DRAFT_ROOT"  # shared with the CapCut MCP so both look at the same store
META_FILE = "root_meta_info.json"
CONTENT = "draft_content.json"
BACKUP_DIR = ".mcp_backups"
MAX_BACKUPS = 40
US = 1_000_000
_APP_NAMES = ("CapCut", "Capcut")
_REL = Path("User Data") / "Projects" / DRAFT_DIR_NAME


class CapCutRunning(RuntimeError):
    pass


class StoreError(RuntimeError):
    pass


# ------------------------------------------------------------------ small helpers (ex _util.py)

def read_json(p: Path) -> dict:
    with open(_lp(p), encoding="utf-8") as fh:
        return json.loads(fh.read())


def write_json(p: Path, data, *, compact: bool = False) -> None:
    p = _L(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact else \
        json.dumps(data, indent=2, ensure_ascii=False)
    tmp = p.with_name(p.name + ".falcs-tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, p)


def guid() -> str:
    """CapCut's own GUID spelling (upper case, last three hex digits of the third group lower case)."""
    g = str(uuid.uuid4()).upper().split("-")
    g[2] = g[2][0] + g[2][1:].lower()
    return "-".join(g)


def posix(p: str | Path) -> str:
    return plain(p).replace("\\", "/")


def now_us() -> int:
    return int(time.time() * US)


def _lp(p: str | Path) -> str:
    """Extended-length path on Windows: CapCut drafts nest deep (Timelines/<guid>/common_attachment/...), and a long
    draft root + project name can pass MAX_PATH (260)."""
    s = os.path.abspath(str(p))
    prefix = "\\\\?\\"
    if os.name != "nt" or s.startswith(prefix):
        return s
    s = s.replace("/", "\\")
    return prefix + "UNC\\" + s[2:] if s.startswith("\\\\") else prefix + s


def _L(p: str | Path) -> Path:
    return Path(_lp(p))


def plain(p: str | Path) -> str:
    """The path without the extended-length prefix (what CapCut's registry and the user see)."""
    s = str(p)
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    return s[4:] if s.startswith("\\\\?\\") else s


def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:  # stale NTFS junctions raise instead of returning False
        return False


# ------------------------------------------------------------------ discovery

def candidate_roots(explicit: str | Path | None = None) -> list[Path]:
    """An explicit root or CAPCUT_MCP_DRAFT_ROOT is the ONLY candidate (a sandbox must never fall back to the real
    store); otherwise the standard install locations."""
    if explicit:
        return [Path(explicit)]
    env = (os.environ.get(ENV_ROOT) or "").strip()
    if env:
        return [Path(env)]
    out: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out += [Path(local) / name / _REL for name in _APP_NAMES]
    for letter in string.ascii_uppercase:
        out += [Path(f"{letter}:/") / name / _REL for name in _APP_NAMES]
    return out


def draft_root(explicit: str | Path | None = None) -> Path:
    for c in candidate_roots(explicit):
        if _is_file(c / META_FILE):
            return c
    raise StoreError(f"Pasta de projetos do CapCut não encontrada (defina {ENV_ROOT} com a pasta que contém {META_FILE}).")


def capcut_pids() -> list[int]:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq CapCut.exe", "/FO", "CSV", "/NH"], capture_output=True,
                             text=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in out.splitlines():
        parts = [c.strip('" ') for c in line.split('","')]
        if len(parts) >= 2 and parts[0].lower().startswith("capcut"):
            try:
                pids.append(int(parts[1]))
            except ValueError:
                pass
    return pids


def require_closed(action: str) -> None:
    pids = capcut_pids()
    if pids:
        raise CapCutRunning(f"CLOSE CAPCUT TO {action.upper()}: CapCut is running (PIDs {pids}); "
                            "it would discard this write on exit.")


def find_capcut_exe() -> str | None:
    """CapCut's launcher: the uninstall entry's folder (HKCU/HKLM), then the default per-user install, then the newest
    Apps/<version>/CapCut.exe (same places the CapCut MCP's paths module searches)."""
    cands: list[Path] = []
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\CapCut",):
                try:
                    with winreg.OpenKey(hive, sub) as k:
                        for name in ("InstallLocation", "UninstallString", "DisplayIcon"):
                            try:
                                v = str(winreg.QueryValueEx(k, name)[0]).strip().strip('"')
                            except OSError:
                                continue
                            if v:
                                p = Path(v)
                                cands.append((p if not p.suffix else p.parent) / "CapCut.exe")
                except OSError:
                    continue
    except ImportError:
        pass
    roots: list[Path] = []
    if os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "CapCut" / "Apps")
    for letter in "CDEFG":
        roots.append(Path(f"{letter}:/") / "CapCut" / "Apps")
    for r in roots:
        cands.append(r / "CapCut.exe")
        try:
            vers = sorted((p for p in r.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        except OSError:
            vers = []
        cands += [v / "CapCut.exe" for v in vers]
    for c in cands:
        if _is_file(c):
            return str(c)
    return None


# ------------------------------------------------------------------ registry

def read_registry(root: Path) -> dict:
    return read_json(Path(root) / META_FILE)


def write_registry(root: Path, meta: dict) -> Path:
    target = Path(root) / META_FILE
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = target.with_name(f"{META_FILE}.falcs-bak-{stamp}")
    n = 0
    while bak.exists():
        n += 1
        bak = target.with_name(f"{META_FILE}.falcs-bak-{stamp}.{n:02d}")
    shutil.copy2(target, bak)
    write_json(target, meta, compact=True)
    for old in sorted(target.parent.glob(f"{META_FILE}.falcs-bak-*"), key=lambda p: p.name, reverse=True)[MAX_BACKUPS:]:
        old.unlink(missing_ok=True)
    return bak


def registry_entry(root: Path, name: str) -> dict | None:
    for e in read_registry(root).get("all_draft_store", []):
        if e.get("draft_name") == name and not e.get("tm_draft_removed"):
            return e
    return None


def project_folder(root: Path, name: str) -> Path:
    e = registry_entry(root, name)
    if e and Path(e.get("draft_fold_path") or "").is_dir():
        return Path(e["draft_fold_path"])
    direct = Path(root) / name
    if (direct / CONTENT).is_file():
        return direct
    raise StoreError(f"Projeto do CapCut {name!r} não encontrado em {root}")


def list_projects(root: Path) -> list[dict]:
    out = []
    for e in read_registry(root).get("all_draft_store", []):
        if e.get("tm_draft_removed"):
            continue
        out.append({"name": e.get("draft_name"), "path": e.get("draft_fold_path"), "draft_id": e.get("draft_id"),
                    "modified_us": e.get("tm_draft_modified") or 0,
                    "duration_s": round((e.get("tm_duration") or 0) / US, 3)})
    return sorted(out, key=lambda p: p["modified_us"], reverse=True)


def name_taken(root: Path, name: str) -> bool:
    root = Path(root)
    if (root / name).exists():
        return True
    try:
        return any(e.get("draft_name") == name for e in read_registry(root).get("all_draft_store", []))
    except (OSError, ValueError):
        return False


# ------------------------------------------------------------------ content copies

def main_timeline_id(folder: Path) -> str | None:
    folder = _L(folder)
    pj = Path(folder) / "Timelines" / "project.json"
    if pj.is_file():
        try:
            return read_json(pj).get("main_timeline_id")
        except (OSError, ValueError):
            pass
    try:
        return read_json(Path(folder) / CONTENT).get("id")
    except (OSError, ValueError):
        return None


def content_copies(folder: Path) -> list[Path]:
    """Every file CapCut 9.5+ keeps identical to draft_content.json (existing ones only)."""
    folder = _L(folder)
    copies = [folder / CONTENT, folder / "template-2.tmp"]
    mid = main_timeline_id(folder)
    if mid and (folder / "Timelines" / mid).is_dir():
        copies += [folder / "Timelines" / mid / CONTENT, folder / "Timelines" / mid / "template-2.tmp"]
    return [c for c in copies if c.is_file() or c == folder / CONTENT]


def load_content(folder: Path) -> dict:
    return read_json(_L(folder) / CONTENT)


def sha256_of(p: Path) -> str:
    with open(_lp(p), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def copies_identical(folder: Path) -> dict:
    folder = _L(folder)
    hashes = {posix(c.relative_to(folder)): sha256_of(c) for c in content_copies(folder) if c.is_file()}
    return {"identical": len(set(hashes.values())) <= 1, "copies": hashes}


def _backup_files(folder: Path) -> list[Path]:
    folder = _L(folder)
    d = Path(folder) / BACKUP_DIR
    return sorted(d.glob("draft_content.*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if d.is_dir() else []


def backup(folder: Path) -> Path | None:
    folder = _L(folder)
    src = Path(folder) / CONTENT
    if not src.is_file():
        return None
    d = Path(folder) / BACKUP_DIR
    d.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = d / f"draft_content.{stamp}.json"
    n = 0
    while dest.exists():
        n += 1
        dest = d / f"draft_content.{stamp}.{n:02d}.json"
    shutil.copyfile(src, dest)  # copyfile: the backup's mtime is when it was taken, which orders them
    for old in _backup_files(folder)[MAX_BACKUPS:]:
        old.unlink(missing_ok=True)
    return dest


def backups(folder: Path) -> list[str]:
    return [p.name for p in _backup_files(folder)]


def write_content(folder: Path, data: dict, *, sandbox: bool = False, make_backup: bool = True) -> dict:
    """Mirror `data` to every content copy. Refuses while CapCut runs unless `sandbox`."""
    if not sandbox:
        require_closed("save")
    folder = _L(folder)
    bak = backup(folder) if make_backup else None
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    written = []
    for c in content_copies(folder):
        c.parent.mkdir(parents=True, exist_ok=True)
        tmp = c.with_name(c.name + ".falcs-tmp")
        with open(_lp(tmp), "w", encoding="utf-8", newline="") as fh:
            fh.write(payload)
        os.replace(_lp(tmp), _lp(c))
        written.append(posix(c))
    return {"written": written, "bytes": len(payload.encode("utf-8")), "backup": posix(bak) if bak else None}


def mirror_copies(folder: Path, *, sandbox: bool = False) -> dict:
    """After an MCP save (which writes only draft_content.json): copy its exact bytes to the other copies."""
    if not sandbox:
        require_closed("save")
    folder = _L(folder)
    raw = (folder / CONTENT).read_bytes()
    json.loads(raw.decode("utf-8"))  # never mirror a broken file
    written = []
    for c in content_copies(folder):
        if c == folder / CONTENT:
            continue
        tmp = c.with_name(c.name + ".falcs-tmp")
        with open(_lp(tmp), "wb") as fh:
            fh.write(raw)
        os.replace(_lp(tmp), _lp(c))
        written.append(posix(c))
    return {"written": written, "bytes": len(raw)}


def touch_meta(root: Path, folder: Path, duration_us: int, *, sandbox: bool = False) -> None:
    """Keep draft_meta_info.json and the registry consistent with a saved content (duration, modified time)."""
    if not sandbox:
        require_closed("save")
    folder = _L(folder)
    t = now_us()
    mp = folder / "draft_meta_info.json"
    if mp.is_file():
        meta = read_json(mp)
        meta["tm_draft_modified"] = t
        meta["tm_duration"] = int(duration_us)
        write_json(mp, meta, compact=True)
    reg = read_registry(root)
    changed = False
    for e in reg.get("all_draft_store", []):
        if posix(e.get("draft_fold_path", "")).lower() == posix(folder).lower():
            e["tm_draft_modified"], e["tm_duration"], changed = t, int(duration_us), True
    if changed:
        write_registry(root, reg)


def fingerprint(folder: Path) -> dict:
    """What we compare to know whether CapCut (the user) touched the project after our save."""
    folder = _L(folder)
    c = folder / CONTENT
    meta = read_json(folder / "draft_meta_info.json") if (folder / "draft_meta_info.json").is_file() else {}
    return {"sha256": sha256_of(c), "size": c.stat().st_size, "tm_draft_modified": meta.get("tm_draft_modified")}


# ------------------------------------------------------------------ cloning

def _write_settings(folder: Path) -> None:
    folder = _L(folder)
    p = Path(folder) / "draft_settings"
    cp = configparser.ConfigParser()
    cp.optionxform = str  # keep key case
    if p.is_file():
        try:
            cp.read(p, encoding="utf-8")
        except configparser.Error:
            cp = configparser.ConfigParser()
            cp.optionxform = str
    if "General" not in cp:
        cp["General"] = {}
    now = str(int(time.time()))
    cp["General"]["draft_create_time"] = now
    cp["General"]["draft_last_edit_time"] = now
    cp["General"]["real_edit_seconds"] = "0"
    cp["General"]["real_edit_keys"] = "0"
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        cp.write(fh, space_around_delimiters=False)


def blank_templates(root: Path, exclude_prefix: str = "AutoClip - ") -> list[dict]:
    """Projects with duration 0 and no clips (blank drafts CapCut itself created), newest first. Projects made by
    AutoClip are never templates (one being built is still empty)."""
    out = []
    for p in list_projects(root):
        if p["duration_s"] or not p.get("path") or str(p.get("name") or "").startswith(exclude_prefix):
            continue
        try:
            content = load_content(p["path"])
        except (OSError, ValueError):
            continue
        if any((t.get("segments") or []) for t in content.get("tracks") or []):
            continue
        out.append(p)
    return out


def clone_template(root: Path, template: str, new_name: str, *, empty: bool = True, sandbox: bool = False,
                   customize=None) -> dict:
    """Copy a template project into a NEW project folder with fresh ids and register it.

    Only ids, names, paths and times change; every other byte of the template is kept (a real CapCut draft is the
    best guarantee CapCut opens the result). `empty` drops the template's clips and materials. `customize(content)`
    may edit the content (canvas, empty tracks) before it is written. Refused if the name already exists.
    """
    root = Path(root)
    if not sandbox:
        require_closed("create a project")  # the registry is written too
    src = _L(project_folder(root, template))
    dst = _L(root / new_name)
    if name_taken(root, new_name):
        raise StoreError(f"Já existe um projeto do CapCut chamado {new_name!r}.")
    old_mid = main_timeline_id(src)
    try:
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(BACKUP_DIR, "*.falcs-tmp", "*.falcs-bak-*"))
        new_mid, new_draft_id, new_project_id, t = guid(), guid(), guid(), now_us()
        if old_mid and (dst / "Timelines" / old_mid).is_dir():
            os.rename(_lp(dst / "Timelines" / old_mid), _lp(dst / "Timelines" / new_mid))
        pj = dst / "Timelines" / "project.json"
        if pj.is_file():
            proj = read_json(pj)
            proj["id"], proj["main_timeline_id"] = new_project_id, new_mid
            proj["create_time"] = proj["update_time"] = t
            for tl in proj.get("timelines", []):
                if tl.get("id") == old_mid or len(proj.get("timelines", [])) == 1:
                    tl["id"] = new_mid
                    tl["create_time"] = tl["update_time"] = t
            write_json(pj, proj, compact=True)
            if pj.with_suffix(".json.bak").is_file():
                shutil.copy2(pj, pj.with_suffix(".json.bak"))

        content = read_json(dst / CONTENT)
        content["id"] = new_mid
        content["name"] = ""
        if empty:
            for k, v in list((content.get("materials") or {}).items()):
                if isinstance(v, list):
                    content["materials"][k] = []
            content["tracks"] = []
            content["duration"] = 0
        if customize is not None:
            customize(content)
        duration_us = int(content.get("duration") or 0)
        write_content(dst, content, sandbox=True, make_backup=False)  # the folder is new: CapCut cannot hold it open
        for c in content_copies(dst):
            b = c.with_name(c.name + ".bak") if c.name == CONTENT else None
            if b and b.exists():
                shutil.copy2(c, b)

        mp = dst / "draft_meta_info.json"
        meta = read_json(mp) if mp.is_file() else {}
        meta.update({"draft_id": new_draft_id, "draft_name": new_name, "draft_fold_path": posix(dst),
                     "draft_root_path": str(root), "tm_draft_create": t, "tm_draft_modified": t,
                     "tm_duration": duration_us,
                     "draft_timeline_materials_size_": 0 if empty else meta.get("draft_timeline_materials_size_", 0),
                     "draft_need_rename_folder": False, "draft_new_version": ""})
        if empty:
            for bucket in meta.get("draft_materials", []):
                if isinstance(bucket, dict):
                    bucket["value"] = []
        write_json(mp, meta, compact=True)
        _write_settings(dst)

        reg = read_registry(root)
        tmpl_entry = next((e for e in reg.get("all_draft_store", []) if e.get("draft_name") == template), None) or {}
        entry = json.loads(json.dumps(tmpl_entry))
        entry.update({"draft_cover": posix(dst) + "\\draft_cover.jpg", "draft_fold_path": posix(dst),
                      "draft_id": new_draft_id, "draft_json_file": posix(dst) + "\\" + CONTENT, "draft_name": new_name,
                      "draft_root_path": str(root),
                      "draft_timeline_materials_size": 0 if empty else entry.get("draft_timeline_materials_size", 0),
                      "tm_draft_create": t, "tm_draft_modified": t, "tm_draft_removed": 0, "tm_duration": duration_us,
                      "tm_draft_cloud_modified": 0, "cloud_draft_sync": False, "cloud_draft_cover": False})
        reg.setdefault("all_draft_store", []).append(entry)
        write_registry(root, reg)
    except Exception:
        shutil.rmtree(_lp(dst), ignore_errors=True)  # never leave a half-made, unregistered folder behind
        raise
    return {"name": new_name, "folder": posix(dst), "draft_id": new_draft_id, "main_timeline_id": new_mid,
            "template": template, "template_folder": posix(src), "empty": empty, "registered": True}


def remove_project(root: Path, name: str, *, draft_id: str | None = None, sandbox: bool = False) -> dict:
    """Delete a project WE created (rollback of a failed build). Never used on a user project: when `draft_id` is
    given, the registry entry must carry it."""
    if not sandbox:
        require_closed("remove a project")
    root = Path(root)
    folder = _L(root / name)
    reg = read_registry(root)
    entries = reg.get("all_draft_store", [])
    mine = [e for e in entries if e.get("draft_name") == name and (draft_id is None or e.get("draft_id") == draft_id)]
    if draft_id is not None and not mine and folder.is_dir():
        raise StoreError(f"O projeto {name!r} não foi criado por esta tarefa; nada foi removido.")
    if mine:
        reg["all_draft_store"] = [e for e in entries if e not in mine]
        write_registry(root, reg)
    removed = False
    if folder.is_dir():
        shutil.rmtree(_lp(folder))
        removed = True
    return {"name": name, "folder_removed": removed, "unregistered": bool(mine)}


__all__ = [
    "CapCutRunning", "StoreError", "draft_root", "candidate_roots", "capcut_pids", "require_closed", "find_capcut_exe",
    "read_registry", "write_registry", "registry_entry", "project_folder", "list_projects", "name_taken",
    "main_timeline_id", "content_copies", "load_content", "copies_identical", "backup", "backups", "write_content",
    "mirror_copies", "touch_meta", "fingerprint", "blank_templates", "clone_template", "remove_project", "guid",
]
