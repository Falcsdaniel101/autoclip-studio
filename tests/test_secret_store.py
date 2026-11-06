import base64
import json
import os

import pytest

from takecut import secret_store
from takecut.paths import config_dir

KEY = "sk_live_a1b2c3d4e5f6g7h8i9j0XYZ9"


def _file_bytes() -> bytes:
    return (config_dir() / "secrets.json").read_bytes()


def test_round_trip_and_file_has_no_plaintext():
    assert secret_store.get_secret("assemblyai") is None
    secret_store.set_secret("assemblyai", KEY)
    assert secret_store.get_secret("assemblyai") == KEY
    raw = _file_bytes()
    assert KEY.encode() not in raw
    assert base64.b64encode(KEY.encode()) not in raw
    assert KEY[:8].encode() not in raw
    data = json.loads(raw)
    assert data["scheme"] == ("dpapi" if os.name == "nt" else "b64")
    assert set(data["secrets"]) == {"assemblyai"}


@pytest.mark.skipif(os.name != "nt", reason="DPAPI only on Windows")
def test_dpapi_blob_is_encrypted_for_current_user():
    secret_store.set_secret("assemblyai", KEY)
    blob = base64.b64decode(json.loads(_file_bytes())["secrets"]["assemblyai"])
    assert KEY.encode() not in blob
    assert len(blob) > len(KEY)
    assert secret_store._unprotect(blob).decode() == KEY
    secret_store.set_secret("other", KEY)
    blob2 = base64.b64decode(json.loads(_file_bytes())["secrets"]["other"])
    assert blob2 != blob  # DPAPI salts every encryption


def test_masked_overwrite_and_delete():
    assert secret_store.masked("assemblyai") is None
    secret_store.set_secret("assemblyai", KEY)
    assert secret_store.masked("assemblyai") == "••••" + KEY[-4:]
    secret_store.set_secret("assemblyai", "another-secret-value-1234")
    assert secret_store.get_secret("assemblyai") == "another-secret-value-1234"
    assert secret_store.masked("assemblyai") == "••••1234"
    secret_store.set_secret("short", "abc")
    assert secret_store.masked("short") == "••••"
    secret_store.delete_secret("assemblyai")
    assert secret_store.get_secret("assemblyai") is None
    assert secret_store.masked("assemblyai") is None
    assert secret_store.get_secret("short") == "abc"
    secret_store.delete_secret("never-set")


def test_multiple_names_unicode_and_empty_value_deletes():
    secret_store.set_secret("a", "valor-com-acentuação-ç")
    secret_store.set_secret("b", "x" * 500)
    assert secret_store.get_secret("a") == "valor-com-acentuação-ç"
    assert secret_store.get_secret("b") == "x" * 500
    secret_store.set_secret("a", "")
    assert secret_store.get_secret("a") is None
    assert secret_store.get_secret("b") == "x" * 500


def test_invalid_names_rejected():
    for bad in ["", "../x", "a/b", "a\\b", "x" * 101, None]:
        with pytest.raises(ValueError):
            secret_store.set_secret(bad, "v")


def test_corrupted_or_tampered_file_is_handled():
    path = config_dir() / "secrets.json"
    path.write_text("{not json", encoding="utf-8")
    assert secret_store.get_secret("assemblyai") is None
    secret_store.set_secret("assemblyai", KEY)
    assert secret_store.get_secret("assemblyai") == KEY
    data = json.loads(path.read_text(encoding="utf-8"))
    data["secrets"]["assemblyai"] = base64.b64encode(b"garbage-garbage-garbage").decode()
    path.write_text(json.dumps(data), encoding="utf-8")
    if os.name == "nt":
        assert secret_store.get_secret("assemblyai") is None
    data["secrets"]["assemblyai"] = "%%%not-base64%%%"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert secret_store.get_secret("assemblyai") is None


def test_storage_is_isolated_per_home(tmp_path, monkeypatch):
    secret_store.set_secret("assemblyai", KEY)
    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path / "other_home"))
    monkeypatch.setenv("TAKECUT_HOME", str(tmp_path / "other_home"))
    assert secret_store.get_secret("assemblyai") is None
