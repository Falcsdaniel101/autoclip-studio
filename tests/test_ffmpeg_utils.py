"""ffmpeg_utils.find_ffmpeg: a configured ffmpeg is used as given or refused, never silently replaced (R16/R19)."""
from __future__ import annotations

import os

import pytest

from takecut import ffmpeg_utils
from takecut.errors import ConfigError

EXE = ".exe" if os.name == "nt" else ""


@pytest.fixture(autouse=True)
def _clean_cache():
    ffmpeg_utils.reset_cache()
    ffmpeg_utils.configure(None)
    yield
    ffmpeg_utils.configure(None)
    ffmpeg_utils.reset_cache()


def _fake_tools(folder, name=f"ffmpeg{EXE}"):
    folder.mkdir(parents=True, exist_ok=True)
    ff = folder / name
    ff.write_bytes(b"")
    (folder / f"ffprobe{EXE}").write_bytes(b"")
    return ff


def test_valid_custom_ffmpeg_file_and_folder_are_used(tmp_path):
    ff = _fake_tools(tmp_path / "tools")
    assert ffmpeg_utils.find_ffmpeg(str(ff)) == (str(ff), str(ff.with_name(f"ffprobe{EXE}")))
    assert ffmpeg_utils.find_ffmpeg(str(ff.parent))[0] == str(ff)


def test_missing_custom_ffmpeg_raises_instead_of_falling_back(tmp_path):
    with pytest.raises(ConfigError) as ei:
        ffmpeg_utils.find_ffmpeg(str(tmp_path / f"nope{os.sep}ffmpeg{EXE}"))
    assert ei.value.code == "ffmpeg_path_invalid"
    ffmpeg_utils.configure(str(tmp_path / "vazio"))
    with pytest.raises(ConfigError):
        ffmpeg_utils.ffmpeg()


def test_custom_path_must_be_named_exactly_ffmpeg(tmp_path):
    evil = _fake_tools(tmp_path / "evil", f"ffmpeg-evil{EXE}")
    with pytest.raises(ConfigError) as ei:
        ffmpeg_utils.find_ffmpeg(str(evil))
    assert ei.value.code == "ffmpeg_path_invalid"


def test_custom_without_ffprobe_is_refused(tmp_path):
    d = tmp_path / "solo"
    d.mkdir()
    (d / f"ffmpeg{EXE}").write_bytes(b"")
    with pytest.raises(ConfigError):
        ffmpeg_utils.find_ffmpeg(str(d / f"ffmpeg{EXE}"))


def test_cached_custom_path_is_rechecked(tmp_path):
    ff = _fake_tools(tmp_path / "tools")
    assert ffmpeg_utils.find_ffmpeg(str(ff))[0] == str(ff)
    ff.unlink()
    with pytest.raises(ConfigError) as ei:
        ffmpeg_utils.find_ffmpeg(str(ff))
    assert ei.value.code == "ffmpeg_path_invalid"
