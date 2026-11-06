import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FIXTURES = ROOT / "tests" / "fixtures"

os.environ.setdefault("HF_HUB_OFFLINE", "1")
# The optional CapCut integration never runs in tests unless a test opts in with a SANDBOX store (test_capcut.py).
# Set at import time so module/session-scoped fixtures (backends started by test_mcp) inherit it too.
os.environ["AUTOCLIP_CAPCUT_DISABLE"] = "1"
os.environ.pop("CAPCUT_MCP_DRAFT_ROOT", None)
# Word-alignment model shared read-only from the real install (never downloaded by tests; missing -> Whisper timing).
os.environ.setdefault("AUTOCLIP_ALIGNER_DIR",
                      str(Path(os.environ.get("LOCALAPPDATA", "")) / "AutoClip Studio" / "models" / "aligner"))


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    # Both variables: paths.home_override() prefers AUTOCLIP_HOME, so a user-level value would otherwise win.
    home = tmp_path_factory.mktemp("takecut_home")
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("TAKECUT_HOME", str(home))
    # The optional CapCut integration must NEVER touch the user's real CapCut store from a test: it is unavailable
    # unless a test removes this variable AND points CAPCUT_MCP_DRAFT_ROOT at a sandbox copy (tests/test_capcut.py).
    monkeypatch.setenv("AUTOCLIP_CAPCUT_DISABLE", "1")
    monkeypatch.delenv("CAPCUT_MCP_DRAFT_ROOT", raising=False)
    yield home


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def vertical_takes() -> list[Path]:
    return sorted((FIXTURES / "Videos").glob("*.mp4"))


@pytest.fixture
def horizontal_takes() -> list[Path]:
    return sorted((FIXTURES / "Horizontal").glob("*.mp4"))


@pytest.fixture(autouse=True, scope="session")
def _real_capcut_store_untouched():
    """Safety net: no test may create or remove a project in the user's real CapCut store."""
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft"

    def snap():
        try:
            return sorted(p.name for p in root.iterdir() if p.is_dir())
        except OSError:
            return None

    before = snap()
    yield
    assert snap() == before, "um teste alterou a pasta de projetos REAL do CapCut"
