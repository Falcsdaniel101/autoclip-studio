"""Per-user locations. Nothing is hard-coded to a specific machine; every directory can be
overridden with AUTOCLIP_HOME (preferred) or the legacy TAKECUT_HOME environment variable (used by tests)."""
from __future__ import annotations

import os
import shutil
import sys
import threading
from pathlib import Path

from . import APP_NAME, LEGACY_APP_NAME

HOME_ENV = "AUTOCLIP_HOME"
LEGACY_HOME_ENV = "TAKECUT_HOME"
MIGRATED_DIRS = ("profiles", "config")  # config/ last: its presence marks the migration as done

_migrate_lock = threading.Lock()
_migrated: set[str] = set()


def app_root() -> Path:
    """Directory that holds the application code/resources (works when frozen)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def frontend_dir() -> Path:
    return app_root() / "frontend"


def _data_root() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def legacy_home_dir() -> Path:
    return _data_root() / LEGACY_APP_NAME


def home_override() -> str | None:
    for var in (HOME_ENV, LEGACY_HOME_ENV):
        value = (os.environ.get(var) or "").strip()
        if value:
            return value
    return None


def home_dir() -> Path:
    override = home_override()
    base = Path(override) if override else _data_root() / APP_NAME
    base.mkdir(parents=True, exist_ok=True)
    if not override:
        key = os.path.normcase(str(base))
        if key not in _migrated:
            with _migrate_lock:
                if key not in _migrated:
                    try:
                        migrate_legacy_home(legacy_home_dir(), base)
                    except OSError:
                        pass
                    _migrated.add(key)
    return base


def migrate_legacy_home(legacy: Path, new_home: Path) -> list[str]:
    """One-time copy of the old TakeCut config/ and profiles/ (never cache/models) into a new home that has no
    config/ yet. Each directory is copied to a temp name and renamed, so a concurrent start never sees half a copy;
    config/ is copied last, so a crash in between leaves no config/ and the next start finishes the job."""
    legacy, new_home = Path(legacy), Path(new_home)
    if (new_home / "config").exists() or not legacy.is_dir():
        return []
    if os.path.normcase(str(legacy.resolve())) == os.path.normcase(str(new_home.resolve())):
        return []
    copied: list[str] = []
    for name in MIGRATED_DIRS:
        src, dst = legacy / name, new_home / name
        if not src.is_dir() or dst.exists():
            continue
        tmp = new_home / f".{name}.migrating-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("*.lock", "backend.json", "*.tmp"))
            os.rename(tmp, dst)
            copied.append(name)
        except OSError:
            pass
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return copied


def _sub(name: str) -> Path:
    p = home_dir() / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def config_dir() -> Path:
    return _sub("config")


def profiles_dir() -> Path:
    return _sub("profiles")


def cache_dir() -> Path:
    return _sub("cache")


def jobs_cache_dir() -> Path:
    p = cache_dir() / "jobs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def models_dir() -> Path:
    return _sub("models")


def logs_dir() -> Path:
    return _sub("logs")


def default_output_dir() -> Path:
    videos = Path.home() / "Videos"
    base = videos if videos.exists() else Path.home()
    return base / APP_NAME


def dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total
