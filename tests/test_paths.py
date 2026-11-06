import json
import os
import shutil
from pathlib import Path

import pytest

from takecut import APP_NAME, __version__, paths


def test_branding():
    assert APP_NAME == "AutoClip Studio" and __version__ == "2.0.0"
    assert paths.default_output_dir().name == "AutoClip Studio"


def test_home_overrides(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy"
    new = tmp_path / "new"
    monkeypatch.setenv("TAKECUT_HOME", str(legacy))
    monkeypatch.delenv("AUTOCLIP_HOME", raising=False)
    assert paths.home_dir() == legacy and paths.config_dir() == legacy / "config"
    monkeypatch.setenv("AUTOCLIP_HOME", str(new))
    assert paths.home_dir() == new and new.is_dir()
    monkeypatch.setenv("AUTOCLIP_HOME", "  ")
    assert paths.home_dir() == legacy


def _isolated_default_home(tmp_path, monkeypatch) -> Path:
    # Point the default location at a temp LOCALAPPDATA/XDG dir BEFORE dropping the test overrides.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("AUTOCLIP_HOME", raising=False)
    monkeypatch.delenv("TAKECUT_HOME", raising=False)
    return tmp_path


def test_migrates_legacy_takecut_config_and_profiles_once(tmp_path, monkeypatch):
    root = _isolated_default_home(tmp_path, monkeypatch)
    legacy = root / "TakeCut"
    (legacy / "config").mkdir(parents=True)
    (legacy / "profiles").mkdir()
    (legacy / "cache" / "jobs").mkdir(parents=True)
    (legacy / "models").mkdir()
    (legacy / "config" / "settings.json").write_text(json.dumps({"captions": {"size": 1.7}}), encoding="utf-8")
    (legacy / "profiles" / "Avatar.json").write_text("{}", encoding="utf-8")
    (legacy / "cache" / "jobs" / "big.mkv").write_bytes(b"x" * 10)

    home = paths.home_dir()
    assert home == root / "AutoClip Studio"
    assert json.loads((home / "config" / "settings.json").read_text(encoding="utf-8")) == {"captions": {"size": 1.7}}
    assert (home / "profiles" / "Avatar.json").is_file()
    assert not (home / "cache" / "jobs").exists() and not (home / "models").exists()
    assert not list(home.glob(".*migrating*"))
    assert (legacy / "config" / "settings.json").exists()

    (home / "profiles" / "Avatar.json").unlink()
    paths._migrated.clear()
    paths.home_dir()
    assert not (home / "profiles" / "Avatar.json").exists()  # config/ exists: never migrated again


def test_conftest_isolates_both_home_variables(_isolated_home):
    # paths.home_override() prefers AUTOCLIP_HOME: a user-level AUTOCLIP_HOME must never leak into the tests.
    assert os.environ["AUTOCLIP_HOME"] == os.environ["TAKECUT_HOME"] == str(_isolated_home)
    assert paths.home_dir() == _isolated_home


def test_crash_between_migrated_dirs_does_not_block_the_rest(tmp_path, monkeypatch):
    root = _isolated_default_home(tmp_path, monkeypatch)
    legacy = root / "TakeCut"
    (legacy / "config").mkdir(parents=True)
    (legacy / "profiles").mkdir()
    (legacy / "config" / "settings.json").write_text("{}", encoding="utf-8")
    (legacy / "profiles" / "Avatar.json").write_text("{}", encoding="utf-8")
    new = root / "AutoClip Studio"
    new.mkdir()
    real_copytree, calls = shutil.copytree, []

    def crash_on_second(src, dst, **kw):
        calls.append(Path(src).name)
        if len(calls) == 2:
            raise KeyboardInterrupt("simulated crash")  # the process dies between the two directories
        return real_copytree(src, dst, **kw)

    monkeypatch.setattr(paths.shutil, "copytree", crash_on_second)
    with pytest.raises(KeyboardInterrupt):
        paths.migrate_legacy_home(legacy, new)
    monkeypatch.setattr(paths.shutil, "copytree", real_copytree)
    paths.migrate_legacy_home(legacy, new)  # next start
    assert (new / "config" / "settings.json").is_file() and (new / "profiles" / "Avatar.json").is_file()
    assert not list(new.glob(".*migrating*"))


def test_no_migration_without_legacy_or_with_override(tmp_path, monkeypatch):
    root = _isolated_default_home(tmp_path, monkeypatch)
    home = paths.home_dir()
    assert home == root / "AutoClip Studio" and not (home / "config").exists()
    assert paths.migrate_legacy_home(root / "TakeCut", home) == []
    (root / "TakeCut" / "config").mkdir(parents=True)
    other = tmp_path / "override"
    monkeypatch.setenv("TAKECUT_HOME", str(other))
    assert paths.home_dir() == other and not (other / "config").exists()
