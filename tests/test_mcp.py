"""MCP server tests: validation/formatting layers directly, then the real stdio protocol against a real headless
backend (spawned by the MCP server itself) with an isolated AUTOCLIP_HOME/TAKECUT_HOME."""
from __future__ import annotations

import dataclasses
import functools
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import ValidationError

from takecut import models
from takecut.errors import TakeCutError
from takecut.mcp_server import (APP_FORBIDDEN_KEYS, AppPatch, BoxPatch, Service, SettingsPatch, adjustments,
                                allowed_roots, check_path, compact_schema, patch_dict)

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
HORIZONTAL = FIXTURES / "Horizontal"

EXPECTED_TOOLS = {
    "get_app_status", "get_app_settings", "list_profiles", "list_video_folders", "list_jobs", "get_job_status",
    "get_job_logs", "list_outputs", "update_app_settings", "create_or_update_profile", "assign_profile",
    "set_folder_language", "set_folder_settings", "add_video_folder", "remove_video_folder", "preview_video_settings",
    "process_video_folder", "process_all_videos", "cancel_job", "cancel_all_jobs", "retry_job", "open_output_folder",
    "prepare_capcut_project",
}
READ_ONLY = {"get_app_status", "get_app_settings", "list_profiles", "list_video_folders", "list_jobs", "get_job_status",
             "get_job_logs", "list_outputs", "preview_video_settings"}
DESTRUCTIVE = {"cancel_job", "cancel_all_jobs", "remove_video_folder"}


def _code(fn, *a, **kw) -> str:
    with pytest.raises(TakeCutError) as ei:
        fn(*a, **kw)
    return ei.value.code


# ====================================================================== path security (unit)


def test_check_path_accepts_folder_inside_roots(tmp_path):
    d = tmp_path / "Vídeo Aula 1"
    d.mkdir()
    roots = allowed_roots({"mcp_allowed_roots": [str(tmp_path)]})
    assert check_path(str(d), roots) == os.path.realpath(d)
    assert check_path(f'  "{d}"  ', roots) == os.path.realpath(d)
    f = d / "take1.mp4"
    f.write_bytes(b"x")
    assert check_path(str(f), roots, kind="any") == os.path.realpath(f)
    assert _code(check_path, str(f), roots) == "not_a_folder"


def test_check_path_rejects_outside_roots_nonexistent_and_relative(tmp_path):
    roots = allowed_roots({"mcp_allowed_roots": [str(tmp_path / "root")]}) or []
    (tmp_path / "root").mkdir()
    roots = allowed_roots({"mcp_allowed_roots": [str(tmp_path / "root")]})
    assert _code(check_path, str(tmp_path), roots) == "path_not_allowed"
    assert _code(check_path, os.environ.get("SystemRoot", "C:\\Windows"), roots) == "path_not_allowed"
    assert _code(check_path, str(tmp_path / "root" / "nao_existe"), roots) == "not_found"
    assert _code(check_path, "root\\sub", roots) == "path_not_absolute"
    assert _code(check_path, "", roots) == "invalid_path"
    assert _code(check_path, None, roots) == "invalid_path"
    assert _code(check_path, str(tmp_path / "root"), []) == "path_not_allowed"


def test_check_path_rejects_traversal_unc_device_ads_and_reserved_names(tmp_path):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    roots = allowed_roots({"mcp_allowed_roots": [str(root)]})
    assert _code(check_path, str(root / "a" / ".." / ".." / "x"), roots) == "path_traversal"
    assert _code(check_path, str(root / "a" / ".."), roots) == "path_traversal"
    for unc in ("\\\\servidor\\videos\\Aula", "//servidor/videos", "\\\\?\\C:\\Windows", "\\\\.\\PhysicalDrive0",
                "\\??\\C:\\Windows"):
        assert _code(check_path, unc, roots) == "path_unc", unc
    if os.name == "nt":
        assert _code(check_path, str(root / "a") + ":stream", roots) == "invalid_path"
        assert _code(check_path, str(root / "NUL"), roots) == "invalid_path"
        assert _code(check_path, str(root / "com1.txt"), roots) == "invalid_path"
        assert _code(check_path, "C:relative", roots) == "path_not_absolute"


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_check_path_rejects_junction_escaping_roots(tmp_path):
    import _winapi

    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    link = root / "atalho"
    _winapi.CreateJunction(str(outside), str(link))
    roots = allowed_roots({"mcp_allowed_roots": [str(root)]})
    assert _code(check_path, str(link), roots) == "path_not_allowed"


def test_allowed_roots_default_is_home_and_ignores_invalid_entries(tmp_path):
    home = os.path.normcase(os.path.realpath(Path.home()))
    assert allowed_roots({}) == [home]
    assert allowed_roots({"mcp_allowed_roots": []}) == [home]
    assert allowed_roots(None) == [home]
    got = allowed_roots({"mcp_allowed_roots": [str(tmp_path), str(tmp_path / "missing"), "\\\\srv\\share", "relativo",
                                               str(tmp_path).upper()]})
    assert got == [os.path.normcase(os.path.realpath(tmp_path))]
    assert allowed_roots({"mcp_allowed_roots": [str(tmp_path / "missing")]}) == []


# ====================================================================== settings schema (unit)


def _patch_models() -> dict:
    return {name: SettingsPatch.model_fields[name].annotation.__args__[0] for name in models.SECTIONS}


def test_settings_patch_covers_every_model_field():
    assert set(SettingsPatch.model_fields) == set(models.SECTIONS)
    for name, klass in models.SECTIONS.items():
        model = _patch_models()[name]
        assert set(model.model_fields) == {f.name for f in dataclasses.fields(klass)}, name
    assert set(BoxPatch.model_fields) == {f.name for f in dataclasses.fields(models.Box)}


def _bounds(field) -> tuple[float | None, float | None]:
    lo = hi = None
    for m in field.metadata:
        lo = getattr(m, "ge", lo) if getattr(m, "ge", None) is not None else lo
        hi = getattr(m, "le", hi) if getattr(m, "le", None) is not None else hi
    return lo, hi


def test_settings_patch_numeric_bounds_match_model_clamps():
    checked = 0
    for section, model in _patch_models().items():
        for fname, field in model.model_fields.items():
            lo, hi = _bounds(field)
            if lo is None or hi is None:
                continue
            for edge, outside in ((lo, lo - 1), (hi, hi + 1)):
                d = models.Settings.from_dict({section: {fname: edge}}).to_dict()[section][fname]
                assert d == pytest.approx(edge), (section, fname, edge)
                d = models.Settings.from_dict({section: {fname: outside}}).to_dict()[section][fname]
                assert d == pytest.approx(edge), (section, fname, outside)
            checked += 1
    for fname, field in BoxPatch.model_fields.items():
        lo, hi = _bounds(field)
        for edge, outside in ((lo, lo - 1), (hi, hi + 1)):
            got = models.Settings.from_dict({"captions": {"position": {fname: outside}}}).captions.position
            assert getattr(got, fname) == pytest.approx(edge), fname
    assert checked == 18  # + arrow.pulse_speed


def test_settings_patch_validation_and_normalisation():
    p = SettingsPatch.model_validate({"captions": {"style": "karaoke", "position": {"y": 0.7}},
                                      "arrow": {"enabled": True, "mode": "custom", "custom_ranges": "25-30, 5-10"},
                                      "headline": {"bg_color": ""}})
    assert patch_dict(p) == {"captions": {"style": "karaoke", "position": {"y": 0.7}},
                             "arrow": {"enabled": True, "mode": "custom", "custom_ranges": [[5.0, 10.0], [25.0, 30.0]]},
                             "headline": {"bg_color": ""}}
    for bad in ({"captions": {"colour": "#FFFFFF"}}, {"legendas": {}}, {"captions": {"style": "comic"}},
                {"captions": {"text_color": "red"}}, {"export": {"speed": 3}}, {"transitions": {"order": ["fade"]}},
                {"transitions": {"order": []}}, {"audio": {"language": "Português"}},
                {"captions": {"position": {"x": 2}}}):
        with pytest.raises(ValidationError):
            SettingsPatch.model_validate(bad)
    with pytest.raises(ValidationError) as ei:
        SettingsPatch.model_validate({"arrow": {"custom_ranges": "10-5"}})
    assert "O fim precisa ser maior que o início" in str(ei.value)


def test_app_patch_only_allows_safe_keys():
    assert patch_dict(AppPatch.model_validate({"whisper_model": "tiny", "max_parallel_jobs": 1})) == \
        {"whisper_model": "tiny", "max_parallel_jobs": 1}
    for key in APP_FORBIDDEN_KEYS:
        with pytest.raises(ValidationError) as ei:
            AppPatch.model_validate({key: "C:\\evil"})
        assert "não pode(m) ser alterado(s) pelo MCP" in str(ei.value)
    with pytest.raises(ValidationError) as ei:
        AppPatch.model_validate({"play_done_sound": False})
    assert "desconhecida" in str(ei.value)
    with pytest.raises(ValidationError):
        AppPatch.model_validate({"engine": "openai"})


def test_adjustments_report_only_values_changed_by_the_app():
    req = {"export": {"speed": 1.5, "quality": "max"}, "captions": {"text_color": "#ffffff", "position": {"x": 0.5}}}
    applied = {"export": {"speed": 1.5, "quality": "high"}, "captions": {"text_color": "#FFFFFF", "position": {"x": 0.5}}}
    assert adjustments(req, applied) == ['export.quality: pedido "max", aplicado "high"']


def test_compact_schema_drops_titles_and_null_variants_only():
    schema = SettingsPatch.model_json_schema()
    small = compact_schema(schema)

    def walk(node, in_props=False):
        if isinstance(node, list):
            for x in node:
                yield from walk(x)
        elif isinstance(node, dict):
            yield node, in_props
            for k, v in node.items():
                yield from walk(v, k == "properties")

    nodes = list(walk(small))
    assert not [n for n, props in nodes if not props and isinstance(n.get("title"), str)]
    assert not [n for n, _ in nodes if isinstance(n.get("anyOf"), list) and len(n["anyOf"]) == 2
                and {"type": "null"} in n["anyOf"]]
    assert small["$defs"]["HeadlinePatch"]["properties"]["text"]["type"] == "string"
    assert small["$defs"]["CaptionsPatch"]["properties"]["style"]["enum"] == list(
        SettingsPatch.model_fields["captions"].annotation.__args__[0].model_fields["style"].annotation.__args__[0].__args__)
    assert small["$defs"]["CaptionsPatch"]["additionalProperties"] is False
    from jsonschema import Draft202012Validator

    Draft202012Validator.check_schema(small)
    v = Draft202012Validator(small)
    assert not list(v.iter_errors({"captions": {"style": "karaoke"}}))
    assert list(v.iter_errors({"captions": {"style": "nope"}}))


# ====================================================================== folder resolution (unit, pure state)


def _state(tmp_path) -> dict:
    a, b, c = tmp_path / "x" / "Aula", tmp_path / "y" / "Aula", tmp_path / "Única"
    for d in (a, b, c):
        d.mkdir(parents=True)
    return {"app_config": {"mcp_allowed_roots": [str(tmp_path)]},
            "folders": [{"path": str(a), "name": "Aula"}, {"path": str(b), "name": "Aula"},
                        {"path": str(c), "name": "Única"}, {"path": "C:\\Fora\\Externa", "name": "Externa"}]}


def test_resolve_folder_by_name_path_ambiguity_and_roots(tmp_path):
    st, svc = _state(tmp_path), Service(client=None)
    assert svc.resolve_folder("única", st)["name"] == "Única"
    assert svc.resolve_folder(str(tmp_path / "x" / "Aula"), st)["path"] == str(tmp_path / "x" / "Aula")
    assert svc.resolve_folder(str(tmp_path / "x" / "Aula").upper() + "\\", st)["path"] == str(tmp_path / "x" / "Aula")
    assert _code(svc.resolve_folder, "Aula", st) == "folder_ambiguous"
    assert _code(svc.resolve_folder, "Inexistente", st) == "folder_not_listed"
    assert _code(svc.resolve_folder, str(tmp_path / "Única" / ".." / "x"), st) == "path_traversal"
    assert _code(svc.resolve_folder, "Externa", st) == "path_not_allowed"
    assert _code(svc.resolve_folder, "C:\\Fora\\Externa", st) == "path_not_allowed"
    assert svc.resolve_folder("C:\\Fora\\Externa", st, require_roots=False)["name"] == "Externa"
    assert _code(svc.resolve_folder, "\\\\srv\\x", st, require_roots=False) == "invalid_path"


def test_profile_name_description_lists_every_accepted_character():
    import anyio

    from takecut.api import validate_profile_name
    from takecut.mcp_server import build_server

    tools = {t.name: t for t in anyio.run(build_server(Service(client=None)).list_tools)}
    desc = tools["create_or_update_profile"].input_schema["properties"]["name"]["description"]
    for ch in ("–", "—", "'", "(", ")", ".", "_", "-"):
        assert ch in desc, ch
    assert validate_profile_name("Avatar – Ana — (EN) 1.0_x's") == "Avatar – Ana — (EN) 1.0_x's"


def _launcher_env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env.update(AUTOCLIP_HOME=str(home), TAKECUT_HOME=str(home))
    return env


@pytest.mark.parametrize("flag, expected", [("--help", "verifica a instalação"), ("--check", "ferramentas OK")])
def test_root_launcher_prints_utf8_without_pythonutf8(flag, expected, _isolated_home):
    r = subprocess.run([sys.executable, str(ROOT / "mcp_server.py"), flag], cwd=str(ROOT), env=_launcher_env(_isolated_home),
                       capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    out = r.stdout.decode("utf-8")  # strict: mojibake / cp1252 bytes would raise here
    assert expected in out
    if flag == "--check":
        assert "não está em execução" in out
    assert not (_isolated_home / "config" / "backend.json").exists()


def test_token_header_matches_http_server():
    from takecut import backend_client, server

    assert backend_client.TOKEN_HEADER == server.TOKEN_HEADER


def test_backend_client_reports_unavailable_backend_without_spawning(_isolated_home):
    from takecut.backend_client import BackendClient, BackendUnavailable

    client = BackendClient(spawn=False)
    try:
        with pytest.raises(BackendUnavailable) as ei:
            client.call("get_app_status")
    finally:
        client.close()
    assert ei.value.code == "backend_unavailable" and "não está em execução" in ei.value.message
    assert not (_isolated_home / "config" / "backend.json").exists()


def test_backend_client_recovers_when_the_backend_dies_between_calls(_isolated_home, monkeypatch):
    from takecut.backend import pid_alive
    from takecut.backend_client import BackendClient

    monkeypatch.setenv("AUTOCLIP_HOME", str(_isolated_home))
    monkeypatch.setenv("AUTOCLIP_NO_SHELL_OPEN", "1")
    client, pids = BackendClient(), set()
    try:
        first = client.call("get_app_status")
        pids.add(first["pid"])
        assert client.call("get_settings")["captions"]["style"]  # second request on the same client
        _kill(first["pid"])
        assert _wait_dead(first["pid"])
        second = client.call("get_app_status")
        pids.add(second["pid"])
        assert second["pid"] != first["pid"] and pid_alive(second["pid"])
        assert client.info["pid"] == second["pid"]
    finally:
        client.close()
        for pid in pids:
            _kill(pid)


# ====================================================================== registration script / docs (no real config)

REGISTER = ROOT / "tools" / "register_mcp.ps1"
FAKE_CLAUDE_PS1 = """$log = Join-Path $PSScriptRoot "calls.jsonl"
Add-Content -LiteralPath $log -Value (ConvertTo-Json -InputObject @($args) -Compress) -Encoding UTF8
exit 0
"""
FAKE_CLAUDE_CMD = '@echo off\r\necho %*>>"%~dp0calls_cmd.txt"\r\nexit /b 0\r\n'


def _fake_install(base: Path, script: Path, name: str = "Editor de Vídeo") -> tuple[Path, Path, Path]:
    """Copy of the registration script inside a fake install tree (empty python.exe / mcp_server.py) plus a shim
    directory whose `claude` only records its arguments. PATH holds only the shim and Windows, so the real Claude
    Code configuration can never be touched."""
    inst, shim = base / name, base / "shim"
    (inst / "tools").mkdir(parents=True)
    (inst / ".venv" / "Scripts").mkdir(parents=True)
    (inst / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
    (inst / "mcp_server.py").write_text("", encoding="utf-8")
    shutil.copy2(script, inst / "tools" / "register_mcp.ps1")
    shim.mkdir()
    (shim / "claude.ps1").write_text(FAKE_CLAUDE_PS1, encoding="utf-8-sig")
    (shim / "claude.cmd").write_bytes(FAKE_CLAUDE_CMD.encode("ascii"))
    return inst, shim, inst / "tools" / "register_mcp.ps1"


def _run_ps(script: Path, args: list[str], shim: Path, home: Path) -> subprocess.CompletedProcess:
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PATH", "AUTOCLIP_HOME", "TAKECUT_HOME")}
    env.update(PATH=os.pathsep.join([str(shim), rf"{sysroot}\System32", sysroot,
                                     rf"{sysroot}\System32\WindowsPowerShell\v1.0"]),
               AUTOCLIP_HOME=str(home), TAKECUT_HOME=str(home), PYTHONUTF8="1")
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                           str(script), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=env, timeout=180)


def _calls(shim: Path) -> list[list[str]]:
    log = shim / "calls.jsonl"
    if not log.exists():
        return []
    out = []
    for line in log.read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            v = json.loads(line.lstrip("\ufeff"))
            out.append(v if isinstance(v, list) else [v])
    return out


def _expected_add(inst: Path, scope: str = "user", name: str = "autoclip-studio") -> list[str]:
    return ["mcp", "add", "--scope", scope, name, "-e", "PYTHONUTF8=1", "--",
            str(inst / ".venv" / "Scripts" / "python.exe"), str(inst / "mcp_server.py")]


@pytest.mark.skipif(os.name != "nt", reason="PowerShell script for Windows")
def test_register_script_keeps_the_separator_with_an_npm_powershell_shim(tmp_path, _isolated_home):
    """Regression: `-- $python` unquoted is swallowed by PowerShell when `claude` is claude.ps1 (npm install), so the
    variadic `-e` consumed the python/script paths and the registration was broken."""
    inst, shim, script = _fake_install(tmp_path, REGISTER)
    r = _run_ps(script, ["-SkipCheck", "-ClaudeExe", str(shim / "claude.ps1")], shim, _isolated_home)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(shim)
    assert calls == [["mcp", "remove", "autoclip-studio", "--scope", "user"], _expected_add(inst),
                     ["mcp", "get", "autoclip-studio"]], calls
    assert "Reinicie o Claude Code" in r.stdout


@pytest.mark.skipif(os.name != "nt", reason="PowerShell script for Windows")
def test_register_script_with_native_claude_scope_and_name(tmp_path, _isolated_home):
    inst, shim, script = _fake_install(tmp_path, REGISTER, "Editor de Video")  # cmd echoes in the console code page
    r = _run_ps(script, ["-SkipCheck", "-Scope", "local", "-Name", "autoclip-teste", "-ClaudeExe",
                         str(shim / "claude.cmd")], shim, _isolated_home)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = (shim / "calls_cmd.txt").read_text(encoding="ascii").splitlines()
    assert lines[0] == "mcp remove autoclip-teste --scope local"
    py, srv = inst / ".venv" / "Scripts" / "python.exe", inst / "mcp_server.py"
    assert lines[1] == f'mcp add --scope local autoclip-teste -e PYTHONUTF8=1 -- "{py}" "{srv}"'
    assert lines[2] == "mcp get autoclip-teste"
    bad = _run_ps(script, ["-SkipCheck", "-ClaudeExe", str(tmp_path / "nao_existe.exe")], shim, _isolated_home)
    assert bad.returncode == 1 and "nao_existe.exe" in bad.stdout and "ERRO" in bad.stdout
    bad = _run_ps(script, ["-SkipCheck", "-Name", "nome com espaço", "-ClaudeExe", str(shim / "claude.cmd")], shim,
                  _isolated_home)
    assert bad.returncode != 0
    assert len((shim / "calls_cmd.txt").read_text(encoding="ascii").splitlines()) == 3  # nothing else was called


@pytest.mark.skipif(os.name != "nt", reason="PowerShell script for Windows")
def test_register_script_runs_the_real_installation_check_first(tmp_path, _isolated_home):
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "claude.ps1").write_text(FAKE_CLAUDE_PS1, encoding="utf-8-sig")
    r = _run_ps(REGISTER, ["-ClaudeExe", str(shim / "claude.ps1")], shim, _isolated_home)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{len(EXPECTED_TOOLS)} ferramentas OK" in r.stdout
    calls = _calls(shim)
    assert calls[1] == ["mcp", "add", "--scope", "user", "autoclip-studio", "-e", "PYTHONUTF8=1", "--",
                        str(ROOT / ".venv" / "Scripts" / "python.exe"), str(ROOT / "mcp_server.py")]
    assert not (_isolated_home / "config" / "backend.json").exists()  # the check never starts the backend


def test_docs_cover_every_tool_and_the_registration_commands():
    doc = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
    for name in EXPECTED_TOOLS:
        assert f"`{name}" in doc, name
    assert ('claude mcp add --scope user autoclip-studio -e PYTHONUTF8=1 -- '
            '"C:\\Faceless AI Meta\\Editor de Video\\.venv\\Scripts\\python.exe" "C:\\Faceless AI Meta\\Editor de Video\\mcp_server.py"') in doc
    for cmd in ("claude mcp list", "claude mcp get autoclip-studio", "claude mcp remove autoclip-studio",
                "register_mcp.ps1", "mcp_allowed_roots", "--check"):
        assert cmd in doc, cmd
    for topic in ("`/mcp`", "/permissions", "Pending approval", "claude mcp reset-project-choices", "logs\\backend.log",
                  "config\\backend.json", "config\\backend.lock", "backend_idle_minutes", "47821", "sessão nova"):
        assert topic in doc, topic


def _doc_cli_commands() -> list[tuple[str, list[str]]]:
    """Every `claude mcp <sub> ...` written in docs/MCP.md with the options it uses."""
    import re

    doc = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
    out = []
    for m in re.finditer(r"claude mcp ([a-z][a-z-]*)([^`\n|]*)", doc):
        opts = re.findall(r"(?<![\w-])(--?[a-zA-Z][\w-]*)", m.group(2).split(" -- ")[0])
        out.append((m.group(1), opts))
    return out


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_docs_cli_commands_exist_in_the_installed_claude_cli():
    """Only `--help` is run: the user's Claude Code configuration is never read or changed."""
    import re

    cmds = _doc_cli_commands()
    assert {"add", "list", "get", "remove", "reset-project-choices"} <= {c for c, _ in cmds}
    helps: dict[str, str] = {}
    for sub, opts in cmds:
        if sub not in helps:
            r = subprocess.run(["claude", "mcp", sub, "--help"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=120)
            assert r.returncode == 0 and f"claude mcp {sub}" in r.stdout, (sub, r.stdout, r.stderr)
            helps[sub] = r.stdout
        for opt in opts:
            assert re.search(rf"(^|[\s,]){re.escape(opt)}([\s,<]|$)", helps[sub], re.M), (sub, opt)


# ====================================================================== real MCP protocol over stdio


class McpHarness:
    """Synchronous facade over a real stdio MCP session (official SDK client) running in a portal thread."""

    def __init__(self, home: Path, base: Path):
        from anyio.from_thread import start_blocking_portal
        from mcp import StdioServerParameters

        self.home = home
        self.stream_errors: list = []
        self.errlog = open(base / "mcp_server_stderr.log", "w", encoding="utf-8")
        env = {"AUTOCLIP_HOME": str(home), "TAKECUT_HOME": str(home), "HF_HUB_OFFLINE": "1", "PYTHONUTF8": "1",
               "AUTOCLIP_NO_SHELL_OPEN": "1", "AUTOCLIP_CAPCUT_DISABLE": "1"}
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_server.py")], env=env,
                                       cwd=str(base))
        self._portal_cm = start_blocking_portal()
        self.portal = self._portal_cm.__enter__()
        self._session_cm = self.portal.wrap_async_context_manager(self._open(params))
        try:
            self.session = self._session_cm.__enter__()
        except BaseException:
            self._portal_cm.__exit__(None, None, None)
            self.errlog.close()
            raise

    @asynccontextmanager
    async def _open(self, params):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        async with stdio_client(params, errlog=self.errlog) as (read, write):
            async with ClientSession(read, write, message_handler=self._on_message) as session:
                self.init_result = await session.initialize()
                yield session

    async def _on_message(self, message) -> None:
        if isinstance(message, Exception):
            self.stream_errors.append(message)

    def list_tools(self):
        return self.portal.call(self.session.list_tools).tools

    def call(self, name: str, args: dict | None = None, timeout: float = 180.0):
        return self.portal.call(functools.partial(self.session.call_tool, name, args or {}, read_timeout_seconds=timeout))

    def ok(self, name: str, args: dict | None = None, timeout: float = 180.0) -> dict:
        r = self.call(name, args, timeout)
        assert not r.is_error, f"{name} falhou: {r.content[0].text if r.content else r}"
        return r.structured_content

    def err(self, name: str, args: dict | None = None) -> dict:
        r = self.call(name, args)
        assert r.is_error, f"{name} deveria falhar: {r.structured_content}"
        sc = r.structured_content or {}
        return sc.get("error") or {"code": None, "message": r.content[0].text}

    def close(self) -> None:
        try:
            self._session_cm.__exit__(None, None, None)
        finally:
            self._portal_cm.__exit__(None, None, None)
            self.errlog.close()


def _discovery(home: Path) -> dict | None:
    try:
        return json.loads((home / "config" / "backend.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _kill(pid) -> None:
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError, TypeError):
        pass


def _wait_dead(pid, timeout: float = 15.0) -> bool:
    from takecut.backend import pid_alive

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


def _rn(p) -> str:
    return os.path.normcase(os.path.realpath(p))


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    base = tmp_path_factory.mktemp("mcp")
    home, work = base / "home", base / "work"
    (home / "config").mkdir(parents=True)
    work.mkdir()
    out = work / "Saída de Vídeos"
    out.mkdir()
    (home / "config" / "app_config.json").write_text(json.dumps(
        {"mcp_allowed_roots": [str(work), str(FIXTURES)], "backend_idle_minutes": 15}), encoding="utf-8")
    h = McpHarness(home, base)
    ns = type("Env", (), {})()
    ns.h, ns.home, ns.work, ns.out, ns.base, ns.pids, ns.configured = h, home, work, out, base, set(), False
    try:
        yield ns
    finally:
        info = _discovery(home)
        if info:
            ns.pids.add(info.get("pid"))
        try:
            h.close()
        finally:
            for pid in ns.pids:
                _kill(pid)


@pytest.fixture
def h(env):
    """Session with fast processing settings (whisper tiny, 720p, 1 job at a time, output dir in the temp root)."""
    if not env.configured:
        res = env.h.ok("update_app_settings", {
            "settings_patch": {"format": {"resolution": "720p"}, "export": {"quality": "standard"}},
            "app_patch": {"whisper_model": "tiny", "max_parallel_jobs": 1, "output_dir": str(env.out)}})
        assert res["app_config"]["output_dir"] == os.path.realpath(env.out)
        env.configured = True
        env.pids.add(env.h.ok("get_app_status")["pid"])
    return env.h


def _listed(h, path: Path) -> dict:
    res = h.ok("add_video_folder", {"path": str(path)})
    found = res["added"] + res["already_listed"]
    assert len(found) == 1, res
    return found[0]


def test_protocol_initialize_and_tool_schemas(env):
    from jsonschema import Draft202012Validator

    init = env.h.init_result
    assert init.server_info.name == "autoclip-studio" and init.server_info.version == "2.0.0"
    assert "1 vídeo final" in (init.instructions or "")
    tools = env.h.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for t in tools:
        Draft202012Validator.check_schema(t.input_schema)
        if t.output_schema is not None:
            Draft202012Validator.check_schema(t.output_schema)
        assert t.description and t.title and t.annotations is not None
        a = t.annotations
        assert a.read_only_hint is (t.name in READ_ONLY), t.name
        assert a.open_world_hint is False
        if not a.read_only_hint:
            assert a.destructive_hint is (t.name in DESTRUCTIVE), t.name
    by_name = {t.name: t for t in tools}
    v = Draft202012Validator(by_name["update_app_settings"].input_schema)
    assert not list(v.iter_errors({"settings_patch": {"captions": {"style": "box", "position": {"y": 0.7}}},
                                   "app_patch": {"whisper_model": "base"}}))
    assert list(v.iter_errors({"app_patch": {"ffmpeg_path": "C:\\x"}}))
    assert list(v.iter_errors({"settings_patch": {"export": {"speed": 5}}}))
    assert by_name["get_job_status"].input_schema["properties"]["wait_seconds"]["maximum"] == 30
    assert _discovery(env.home) is None  # listing tools never starts the backend


def test_protocol_rejects_invalid_arguments_before_reaching_the_app(env):
    h = env.h
    for name, args in (("list_jobs", {"limit": 0}), ("get_job_status", {"job_id": "../x"}),
                       ("get_job_status", {"job_id": "abc", "wait_seconds": 99}),
                       ("update_app_settings", {"settings_patch": {"captions": {"colour": "#FFFFFF"}}}),
                       ("set_folder_settings", {"folder": "x", "overrides_patch": {"legendas": {}}}),
                       ("add_video_folder", {})):
        r = h.call(name, args)
        assert r.is_error, (name, args)
    r = h.call("update_app_settings", {"app_patch": {"mcp_allowed_roots": ["C:\\"]}})
    assert r.is_error and "não pode(m) ser alterado(s) pelo MCP" in r.content[0].text
    r = h.call("update_app_settings", {"app_patch": {"deepfilter_path": "C:\\evil.exe"}})
    assert r.is_error
    r = h.call("ferramenta_inexistente", {})
    assert r.is_error
    assert _discovery(env.home) is None


def test_get_app_status_spawns_headless_backend(env):
    from takecut.backend import pid_alive

    assert _discovery(env.home) is None
    st = env.h.ok("get_app_status")
    env.pids.add(st["pid"])
    assert st["app"] == "AutoClip Studio" and st["version"] == "2.0.0" and st["mode"] == "headless"
    assert pid_alive(st["pid"]) and st["ffmpeg_ok"] is True
    info = _discovery(env.home)
    assert info and info["pid"] == st["pid"] and st["mcp"]["backend_pid"] == st["pid"]
    assert _rn(st["home"]) == _rn(env.home)
    assert sorted(st["mcp"]["allowed_roots"]) == sorted([_rn(env.work), _rn(FIXTURES)])
    assert info["token"] not in json.dumps(st) and info["ui_key"] not in json.dumps(st)
    assert env.h.ok("get_app_status")["pid"] == st["pid"]  # reused, not respawned


def test_update_app_settings_and_secret_free_settings(h, env):
    res = h.ok("update_app_settings", {"settings_patch": {"captions": {"style": "karaoke", "text_color": "#ffcc00"},
                                                          "arrow": {"mode": "custom", "custom_ranges": "8-9, 1-2"}}})
    assert res["settings"]["captions"]["style"] == "karaoke"
    assert res["settings"]["arrow"]["custom_ranges"] == [[1.0, 2.0], [8.0, 9.0]]
    assert res["adjusted"] == []
    cfg = h.ok("get_app_settings")
    assert cfg["settings"]["captions"]["text_color"] == "#FFCC00"
    assert cfg["app_config"]["whisper_model"] == "tiny" and cfg["app_config"]["max_parallel_jobs"] == 1
    assert cfg["assemblyai_key"] == {"configured": False, "masked": None}
    assert set(cfg["not_settable_via_mcp"]) == set(APP_FORBIDDEN_KEYS)
    info = _discovery(env.home)
    assert info["token"] not in json.dumps(cfg)
    assert h.err("update_app_settings", {"app_patch": {"output_dir": str(Path.home())}})["code"] == "path_not_allowed"
    assert h.err("update_app_settings", {"app_patch": {"output_dir": str(env.work / "nao existe")}})["code"] == "not_found"
    assert h.err("update_app_settings", {"app_patch": {"engine": "assemblyai"}})["code"] == "assemblyai_key_missing"
    assert h.err("update_app_settings", {})["code"] == "empty_patch"
    h.ok("update_app_settings", {"settings_patch": {"captions": {"style": "tiktok", "text_color": "#FFFFFF"},
                                                    "arrow": {"mode": "last", "custom_ranges": []}}})


def test_profiles_create_update_case_insensitive_and_base(h):
    created = h.ok("create_or_update_profile", {"name": "Avatar Ana", "base": "defaults", "settings_patch": {
        "captions": {"text_color": "#00FF00"}, "audio": {"language": "en"}}})
    assert created["created"] is True and created["name"] == "Avatar Ana"
    assert created["settings"]["captions"]["text_color"] == "#00FF00"
    assert created["settings"]["format"]["resolution"] == "1080p"  # from factory defaults, not the global 720p
    upd = h.ok("create_or_update_profile", {"name": "avatar ana", "settings_patch": {"export": {"speed": 1.5}}})
    assert upd["created"] is False and upd["name"] == "Avatar Ana"
    assert upd["settings"]["export"]["speed"] == 1.5 and upd["settings"]["captions"]["text_color"] == "#00FF00"
    from_global = h.ok("create_or_update_profile", {"name": "Avatar Bia", "settings_patch": {"cut": {"preset": "aggressive"}}})
    assert from_global["settings"]["format"]["resolution"] == "720p" and from_global["base"] == "global"
    reset = h.ok("create_or_update_profile", {"name": "AVATAR BIA", "base": "Avatar Ana", "settings_patch": {}})
    assert reset["name"] == "Avatar Bia" and reset["settings"]["audio"]["language"] == "en"
    assert reset["settings"]["cut"]["preset"] == "medium"
    profiles = h.ok("list_profiles")
    names = {p["name"]: p for p in profiles["profiles"]}
    assert set(names) == {"Avatar Ana", "Avatar Bia"}
    assert names["Avatar Ana"]["summary"]["language"] == "en" and names["Avatar Ana"]["summary"]["speed"] == 1.5
    assert profiles["global"]["language"] == "pt"
    assert h.err("create_or_update_profile", {"name": "Nova", "base": "Fantasma"})["code"] == "profile_not_found"
    assert h.err("create_or_update_profile", {"name": "a/b"})["code"] == "invalid_profile_name"
    assert h.ok("get_app_settings")["settings"]["audio"]["language"] == "pt"  # global untouched


def test_folders_profile_language_overrides_and_remove(h, env):
    empty = env.work / "Pasta Vazia"
    empty.mkdir(exist_ok=True)
    first = h.ok("add_video_folder", {"path": str(HORIZONTAL)})
    hz = (first["added"] + first["already_listed"])[0]
    assert hz["name"] == "Horizontal" and hz["takes"] == 2 and hz["processable"] is True
    again = h.ok("add_video_folder", {"path": str(HORIZONTAL / "take1.mp4")})
    assert again["added"] == [] and [f["name"] for f in again["already_listed"]] == ["Horizontal"]
    e = _listed(h, empty)
    assert e["takes"] == 0 and e["processable"] is False and e["status"] == "empty"

    course = env.work / "Curso"
    for sub, take in (("Módulo 1/Aula 1", "take1.mp4"), ("Módulo 2", "take2.mp4")):
        (course / sub).mkdir(parents=True, exist_ok=True)
        dst = course / sub / take
        if not dst.exists():
            try:
                os.link(HORIZONTAL / take, dst)
            except OSError:
                shutil.copy2(HORIZONTAL / take, dst)
    rec = h.ok("add_video_folder", {"path": str(course), "recursive": True})
    assert sorted(f["name"] for f in rec["added"]) == ["Aula 1", "Módulo 2"]

    v = h.ok("assign_profile", {"folder": "horizontal", "profile": "avatar ana"})
    assert v["profile"] == "Avatar Ana" and v["language"] == {"effective": "en", "folder_override": "", "source": "perfil"}
    v = h.ok("set_folder_language", {"folder": str(HORIZONTAL), "language": "pt-br"})
    assert v["language"] == {"effective": "pt-BR", "folder_override": "pt-BR", "source": "pasta"}
    assert h.err("set_folder_language", {"folder": "Horizontal", "language": "Português"})["code"] == "invalid_language"
    v = h.ok("set_folder_settings", {"folder": "Horizontal", "overrides_patch": {"captions": {"size": 1.3}},
                                     "headline_text": "MEU TÍTULO \U0001F3AC"})
    assert v["overrides"] == {"captions": {"size": 1.3}} and v["headline_override"] == "MEU TÍTULO \U0001F3AC"
    assert v["effective_summary"]["headline"] == "off" and v["effective_summary"]["language"] == "pt-BR"
    v = h.ok("set_folder_settings", {"folder": "Horizontal", "overrides_patch": {"export": {"speed": 1.1}}})
    assert v["overrides"] == {"captions": {"size": 1.3}, "export": {"speed": 1.1}}
    v = h.ok("set_folder_settings", {"folder": "Horizontal", "replace": True})
    assert v["overrides"] == {} and v["headline_override"] == "MEU TÍTULO \U0001F3AC"
    v = h.ok("set_folder_settings", {"folder": "Horizontal", "headline_text": ""})
    assert v["headline_override"] is None
    assert h.err("set_folder_settings", {"folder": "Horizontal"})["code"] == "empty_patch"
    assert h.err("assign_profile", {"folder": "Horizontal", "profile": "Inexistente"})["code"] == "profile_not_found"
    v = h.ok("assign_profile", {"folder": "Horizontal", "profile": "Global"})
    assert v["profile"] == "Global" and v["language"]["effective"] == "pt-BR"

    listing = h.ok("list_video_folders")
    names = {f["name"]: f for f in listing["folders"]}
    assert {"Horizontal", "Pasta Vazia", "Aula 1", "Módulo 2"} <= set(names)
    assert names["Pasta Vazia"]["processable"] is False and all(f["inside_allowed_roots"] for f in listing["folders"])
    removed = h.ok("remove_video_folder", {"folder": "Módulo 2"})
    assert "nenhum arquivo foi apagado" in removed["message"]
    assert (course / "Módulo 2" / "take2.mp4").is_file()
    assert "Módulo 2" not in {f["name"] for f in h.ok("list_video_folders")["folders"]}
    h.ok("remove_video_folder", {"folder": str(course / "Módulo 1" / "Aula 1")})


def test_path_security_over_protocol(h, env):
    cases = [
        (str(Path.home()), "path_not_allowed"),
        (os.environ.get("SystemRoot", "C:\\Windows"), "path_not_allowed"),
        (str(env.work) + "\\Curso\\..\\..\\..", "path_traversal"),
        ("\\\\servidor\\videos\\Aula 1", "path_unc"),
        ("\\\\?\\C:\\Windows", "path_unc"),
        ("\\\\.\\PhysicalDrive0", "path_unc"),
        (str(env.work / "nao existe"), "not_found"),
        ("Videos\\Aula 1", "path_not_absolute"),
    ]
    for path, code in cases:
        assert h.err("add_video_folder", {"path": path})["code"] == code, path
    assert h.err("process_video_folder", {"folder": os.environ.get("SystemRoot", "C:\\Windows")})["code"] == "path_not_allowed"
    assert h.err("preview_video_settings", {"folder": "\\\\servidor\\x"})["code"] == "path_unc"
    assert h.err("process_video_folder", {"folder": "Nada Aqui"})["code"] == "folder_not_listed"
    assert h.err("remove_video_folder", {"folder": "Nada Aqui"})["code"] == "folder_not_listed"
    listed = {_rn(f["path"]) for f in h.ok("list_video_folders")["folders"]}
    assert _rn(Path.home()) not in listed


def test_cancel_all_needs_confirm_open_output_and_unknown_jobs(h, env):
    assert h.err("cancel_all_jobs", {})["code"] == "confirm_required"
    assert h.err("cancel_all_jobs", {"confirm": False})["code"] == "confirm_required"
    assert h.ok("cancel_all_jobs", {"confirm": True})["cancelled"] == 0
    out = h.ok("open_output_folder")
    assert _rn(out["path"]) == _rn(env.out) and out["opened"] is False and os.path.isdir(out["path"])
    for name in ("get_job_status", "get_job_logs", "cancel_job", "retry_job"):
        assert h.err(name, {"job_id": "000000000000"})["code"] == "job_not_found", name


@pytest.mark.slow
def test_preview_returns_png_and_saves_nothing(h):
    import base64
    import io

    from PIL import Image

    _listed(h, HORIZONTAL)
    r = h.call("preview_video_settings", {"folder": "Horizontal", "settings_patch": {
        "headline": {"enabled": True, "text": "Prévia \U0001F3AC"}, "arrow": {"enabled": True}}})
    assert not r.is_error, r.content[0].text
    img = next(c for c in r.content if c.type == "image")
    assert img.mime_type == "image/png"
    with Image.open(io.BytesIO(base64.b64decode(img.data))) as im:
        assert im.size[0] <= 540 and im.size[1] > im.size[0]
    info = r.structured_content
    assert info["canvas"] == [720, 1280] and info["background"] == "frame"
    assert info["settings_summary"]["headline"] == "Prévia \U0001F3AC" and isinstance(info["summary"], str)
    assert h.ok("get_app_settings")["settings"]["headline"]["enabled"] is False
    auto = h.call("preview_video_settings", {})
    assert not auto.is_error and _rn(auto.structured_content["folder"]) == _rn(HORIZONTAL)


def _wait_final(h, job_id: str, timeout: float = 900.0) -> dict:
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        st = h.ok("get_job_status", {"job_id": job_id, "wait_seconds": 30}, timeout=90)
        seen.append((st["state"], st["stage"]))
        if st["final"]:
            st["seen"] = seen
            return st
    raise AssertionError(f"tarefa {job_id} não terminou: {seen[-5:]}")


def _ffprobe_duration(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    return float(json.loads(out)["format"]["duration"])


def _copy_folder(src: Path, dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for f in src.glob("*.mp4"):
        target = dst / f.name
        if not target.exists():
            try:
                os.link(f, target)
            except OSError:
                shutil.copy2(f, target)
    return dst


@pytest.mark.slow
def test_processing_end_to_end_queue_cancel_retry_and_failure(h, env):
    empty = env.work / "Pasta Vazia"
    empty.mkdir(exist_ok=True)
    copy = _copy_folder(HORIZONTAL, env.work / "Horizontal Cópia")
    for p in (empty, HORIZONTAL, copy):
        _listed(h, p)
    h.ok("set_folder_language", {"folder": "Horizontal", "language": "pt"})

    bad = h.ok("process_video_folder", {"folder": "Pasta Vazia"})["job"]
    failed = _wait_final(h, bad["id"], timeout=180)
    assert failed["state"] == "failed" and failed["error"]["kind"] == "input" and failed["error"]["message"]

    batch = h.ok("process_all_videos", {"folders": ["Horizontal", str(copy)]})
    a, c = batch["jobs"]
    assert batch["reused_existing"] == [] and c["state"] == "queued"  # max_parallel_jobs = 1
    dup = h.ok("process_video_folder", {"folder": str(HORIZONTAL)})
    assert dup["reused_existing"] is True and dup["job"]["id"] == a["id"]
    active = {j["id"] for j in h.ok("list_jobs", {"state": "active"})["jobs"]}
    assert {a["id"], c["id"]} <= active
    assert h.ok("cancel_job", {"job_id": c["id"]})["job"]["state"] == "cancelled"

    done = _wait_final(h, a["id"])
    assert done["state"] == "done", done
    out_a = done["output"]
    assert out_a and os.path.isfile(out_a) and _rn(os.path.dirname(out_a)) == _rn(env.out)
    dur = _ffprobe_duration(out_a)
    assert dur > 3.0
    logs = h.ok("get_job_logs", {"job_id": a["id"], "tail": 50})
    assert logs["state"] == "done" and 0 < len(logs["lines"]) <= 50
    outputs = h.ok("list_outputs", {"limit": 10})["outputs"]
    mine = next(o for o in outputs if _rn(o["path"]) == _rn(out_a))
    assert mine["job_id"] == a["id"] and abs(mine["duration"] - dur) < 0.5 and mine["size"] > 0

    retried = h.ok("retry_job", {"job_id": c["id"]})
    assert retried["new_job"] is True and retried["job"]["id"] not in (a["id"], c["id"])
    again = h.ok("process_video_folder", {"folder": "Horizontal"})  # A finished: a new job, queued behind the retry
    assert again["reused_existing"] is False and again["job"]["id"] != a["id"]
    done_c = _wait_final(h, retried["job"]["id"], timeout=900)
    done_e = _wait_final(h, again["job"]["id"], timeout=900)
    assert done_c["state"] == "done" and done_e["state"] == "done", (done_c, done_e)
    files = {_rn(out_a), _rn(done_c["output"]), _rn(done_e["output"])}
    assert len(files) == 3 and all(os.path.isfile(f) for f in files)  # the earlier output was not overwritten

    by_state = {s: {j["id"] for j in h.ok("list_jobs", {"state": s, "limit": 100})["jobs"]}
                for s in ("done", "failed", "cancelled")}
    assert {a["id"], retried["job"]["id"], again["job"]["id"]} <= by_state["done"]
    assert bad["id"] in by_state["failed"] and c["id"] in by_state["cancelled"]
    st = h.ok("get_app_status")
    assert st["busy"] is False and st["jobs_active"] == 0 and st["jobs_queued"] == 0


def test_force_queues_a_second_job_for_a_busy_folder(h):
    _listed(h, HORIZONTAL)
    first = h.ok("process_video_folder", {"folder": "Horizontal"})["job"]
    assert h.ok("process_video_folder", {"folder": "Horizontal"})["reused_existing"] is True
    try:
        second = h.ok("process_video_folder", {"folder": "Horizontal", "force": True})
        assert second["reused_existing"] is False and second["job"]["id"] != first["id"]
        assert second["job"]["state"] == "queued"
    finally:
        assert h.ok("cancel_all_jobs", {"confirm": True})["cancelled"] >= 1
    for job_id in {first["id"], second["job"]["id"]}:
        assert _wait_final(h, job_id, timeout=120)["state"] in ("cancelled", "done")


def test_reconnects_after_backend_restart_and_stdout_stays_clean(h, env):
    first = h.ok("get_app_status")["pid"]
    env.pids.add(first)
    _kill(first)
    assert _wait_dead(first)
    st = h.ok("get_app_status")
    env.pids.add(st["pid"])
    assert st["pid"] != first and st["mode"] == "headless" and st["mcp"]["backend_pid"] == st["pid"]
    assert _discovery(env.home)["pid"] == st["pid"]
    assert h.ok("list_video_folders")["total"] >= 1  # session state survived the restart
    assert env.h.stream_errors == []


def test_retry_and_cancel_refuse_jobs_of_folders_outside_allowed_roots(h, env):
    """A folder added from the UI outside mcp_allowed_roots can't be reprocessed or cancelled through MCP."""
    from takecut.backend import call_backend

    outside = env.base / "Fora das Raízes"
    outside.mkdir(exist_ok=True)
    info = _discovery(env.home)
    assert call_backend(info, "add_folders", [str(outside)])["ok"]  # the UI may list any folder
    try:
        job = call_backend(info, "start_processing", [str(outside)])["data"][0]
        deadline = time.monotonic() + 60
        while call_backend(info, "get_job", job["id"])["data"]["state"] not in ("done", "failed", "cancelled"):
            assert time.monotonic() < deadline
            time.sleep(0.2)
        assert h.err("retry_job", {"job_id": job["id"]})["code"] == "path_not_allowed"
        assert h.err("cancel_job", {"job_id": job["id"]})["code"] == "path_not_allowed"
        mine = [j for j in call_backend(info, "list_jobs", None, 1000)["data"] if _rn(j["folder"]) == _rn(outside)]
        assert [j["id"] for j in mine] == [job["id"]]  # no retry job was created
    finally:
        call_backend(info, "remove_folders", [str(outside)])
