"""Static checks for the web UI in frontend/ (no browser needed)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
JS_DIR = FRONTEND / "js"
LOCALES = {"pt-BR": JS_DIR / "locales" / "pt-BR.js", "en": JS_DIR / "locales" / "en.js"}

SPEC_FILES = [
    "index.html", "css/app.css", "js/api.js", "js/i18n.js", "js/locales/pt-BR.js", "js/locales/en.js",
    "js/preview.js", "js/app.js",
]

SPEC_API_METHODS = {
    "get_state", "get_system_info", "add_folders", "remove_folders", "clear_folders",
    "set_folder_options", "update_settings", "reset_settings", "update_app_config", "list_profiles", "save_profile",
    "load_profile", "delete_profile", "set_output_folder", "open_output_folder", "open_path",
    "set_api_key", "delete_api_key", "api_key_status", "list_models", "download_model", "render_preview",
    "start_processing", "cancel_job", "cancel_all", "retry_job", "poll_events", "get_diagnostic", "clear_cache",
    "cache_size", "rescan_folders", "prepare_capcut", "open_in_capcut", "folder_scenes", "take_frame",
}
# v2 methods that exist for the MCP server; the UI may use them but is not required to.
OPTIONAL_API_METHODS = {
    "add_folders_dialog", "choose_output_folder",  # desktop uses the native bridge (pick_folders) instead
    "get_app_status", "get_settings", "get_profile", "update_profile", "list_jobs", "get_job", "get_job_logs",
    "list_outputs",
}

KEY = r"[a-z][a-z0-9_]*(?:\.[A-Za-z0-9_]+)+"
LITERAL_KEY_PATTERNS = [
    re.compile(r"(?:\bTC\.t|(?<![\w$.])t|(?<![\w$.])tr)\(\s*'(" + KEY + r")'"),
    re.compile(r"(?:\bTC\.t|(?<![\w$.])t)\(\s*[^'()]*?\?\s*'(" + KEY + r")'\s*:\s*'(" + KEY + r")'"),
    re.compile(r"'data-i18n(?:-[a-z]+)?'\s*:\s*'(" + KEY + r")'"),
    re.compile(r"setAttribute\('data-i18n(?:-[a-z]+)?',\s*'(" + KEY + r")'"),
    re.compile(r"\b(?:i18n|hint|suffix|titleKey|aria|title)\s*:\s*'(" + KEY + r")'"),
    re.compile(r"\bfield\(\s*'(" + KEY + r")'"),
    re.compile(r"\bsection\(\s*'[a-z_]+'\s*,\s*'(" + KEY + r")'"),
    re.compile(r"\b(?:switchCtl|cfgSwitch)\(\s*'[^']+'\s*,\s*'(" + KEY + r")'"),
    re.compile(r"\bcfgPath\(\s*'[^']+'\s*,\s*'(" + KEY + r")'\s*,\s*'(" + KEY + r")'"),
    re.compile(r"\[\s*'[^'\]]*'\s*,\s*'(" + KEY + r")'\s*\]"),
]
HTML_KEY_RE = re.compile(r"data-i18n(?:-[a-z]+)?=\"([^\"]+)\"")
API_CALL_RE = re.compile(r"\bTC\.api\.call\(\s*(['\"])([A-Za-z0-9_]+)\1")
LOCALE_ENTRY_RE = re.compile(r"^\s*'((?:[^'\\]|\\.)+)'\s*:\s*'((?:[^'\\]|\\.)*)'\s*,?\s*$")


def _js_files() -> list[Path]:
    return sorted(p for p in JS_DIR.rglob("*.js"))


def _code_files() -> list[Path]:
    return [p for p in _js_files() if p.parent.name != "locales"]


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _load_locale(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in _read(path).splitlines():
        m = LOCALE_ENTRY_RE.match(line)
        if m:
            key = m.group(1)
            assert key not in out, f"{path.name}: chave duplicada {key}"
            out[key] = m.group(2)
    return out


@pytest.fixture(scope="module")
def locales() -> dict[str, dict[str, str]]:
    data = {lang: _load_locale(p) for lang, p in LOCALES.items()}
    for lang, d in data.items():
        assert len(d) > 100, f"locale {lang} parece vazio ({len(d)} chaves)"
    return data


class _AssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[dict] = []
        self.links: list[dict] = []
        self.in_head = False
        self.head_seen = False
        self.events: list[tuple[str, int]] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "head":
            self.in_head = True
            self.head_seen = True
        elif tag == "script":
            self.scripts.append({**a, "_in_head": self.in_head, "_pos": self.getpos()})
        elif tag == "link":
            self.links.append({**a, "_pos": self.getpos()})

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False

    def handle_comment(self, data):
        if data.strip() == "TAKECUT_BOOT":
            self.events.append(("boot", self.in_head))


def _index() -> str:
    return _read(FRONTEND / "index.html")


def _parse_index() -> _AssetParser:
    p = _AssetParser()
    p.feed(_index())
    return p


def test_spec_files_exist():
    for rel in SPEC_FILES:
        assert (FRONTEND / rel).is_file(), f"arquivo ausente: frontend/{rel}"


def test_boot_marker_in_head_before_scripts():
    html = _index()
    assert html.count("<!--TAKECUT_BOOT-->") == 1
    head_end = html.lower().index("</head>")
    marker = html.index("<!--TAKECUT_BOOT-->")
    assert marker < head_end, "o marcador precisa estar dentro do <head>"
    first_script = html.lower().find("<script")
    assert first_script == -1 or marker < first_script, "o marcador precisa vir antes de qualquer <script>"
    parser = _parse_index()
    assert parser.events == [("boot", True)]


def test_referenced_assets_exist_and_are_local():
    parser = _parse_index()
    refs = [s.get("src") for s in parser.scripts if s.get("src")]
    refs += [ln.get("href") for ln in parser.links if ln.get("href")]
    assert any(r.endswith(".css") for r in refs)
    assert len([s for s in parser.scripts if s.get("src")]) >= 6
    for ref in refs:
        assert not re.match(r"^(?:[a-z]+:)?//", ref, re.I), f"recurso externo (CDN) não é permitido: {ref}"
        assert not ref.startswith("/"), f"use caminhos relativos (file:// no modo desktop): {ref}"
        assert (FRONTEND / ref).is_file(), f"recurso referenciado não existe: {ref}"
    for s in parser.scripts:
        assert (s.get("type") or "text/javascript") in ("text/javascript", "application/javascript"), \
            f"somente scripts clássicos: {s}"
        assert "nomodule" not in s
    for js in _js_files():
        src = _read(js).replace("http://www.w3.org/2000/svg", "")
        assert not re.search(r"^\s*(?:import|export)\s", src, re.M), f"{js.name} usa sintaxe de módulo ES"
        assert not re.search(r"https?://", src), f"{js.name} referencia URL externa"


def test_script_order_and_global_namespace():
    parser = _parse_index()
    order = [s["src"] for s in parser.scripts if s.get("src")]
    idx = {Path(s).name: i for i, s in enumerate(order)}
    assert idx["pt-BR.js"] < idx["i18n.js"] and idx["en.js"] < idx["i18n.js"]
    assert idx["api.js"] < idx["app.js"] and idx["preview.js"] < idx["app.js"]
    assert idx["logic.js"] < idx["util.js"], "util.js usa TC.logic ao carregar"
    assert order[-1].endswith("app.js")
    for js in _code_files() + list(LOCALES.values()):
        src = _read(js)
        assert "window.TC = window.TC || {}" in src, f"{js.name} deve usar o namespace global window.TC"


def test_api_calls_are_spec_methods():
    used: dict[str, list[str]] = {}
    for js in _code_files():
        for m in API_CALL_RE.finditer(_read(js)):
            used.setdefault(m.group(2), []).append(js.name)
    assert used, "nenhuma chamada TC.api.call encontrada"
    unknown = sorted(set(used) - SPEC_API_METHODS - OPTIONAL_API_METHODS)
    assert not unknown, f"métodos fora do contrato da API: {unknown}"
    missing = sorted(SPEC_API_METHODS - set(used))
    assert not missing, f"métodos do contrato que a interface não usa: {missing}"


def test_api_calls_exist_in_backend():
    api = pytest.importorskip("takecut.api")
    used = {m.group(2) for js in _code_files() for m in API_CALL_RE.finditer(_read(js))}
    assert used <= set(api.PUBLIC_METHODS), sorted(used - set(api.PUBLIC_METHODS))


def _used_keys() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for m in HTML_KEY_RE.finditer(_index()):
        found.setdefault(m.group(1), set()).add("index.html")
    for js in _code_files():
        src = _read(js)
        for pat in LITERAL_KEY_PATTERNS:
            for m in pat.finditer(src):
                for i, g in enumerate(m.groups(), start=1):
                    if g and not _is_prefix(src, m.end(i)):
                        found.setdefault(g, set()).add(js.name)
    return found


def _is_prefix(src: str, end: int) -> bool:
    return re.match(r"'\s*\+", src[end:end + 8]) is not None


def test_i18n_keys_used_exist_in_both_locales(locales):
    used = _used_keys()
    assert len(used) > 250, f"poucas chaves encontradas ({len(used)}): padrões de extração quebrados?"
    problems = []
    for key, where in sorted(used.items()):
        for lang, d in locales.items():
            if key not in d:
                problems.append(f"{key} ausente em {lang} (usada em {', '.join(sorted(where))})")
    assert not problems, "\n".join(problems)


def test_tc_t_literal_calls_are_all_checked(locales):
    pat = re.compile(r"\bTC\.t\(\s*'([^']+)'")
    for js in _code_files():
        src = _read(js)
        for m in pat.finditer(src):
            if _is_prefix(src, m.end(1)):
                continue
            for lang, d in locales.items():
                assert m.group(1) in d, f"{js.name}: TC.t('{m.group(1)}') ausente em {lang}"


def test_every_ui_text_literal_exists_in_both_locales(locales):
    from takecut.models import SECTIONS

    namespaces = {k.split(".")[0] for k in locales["pt-BR"]} - set(SECTIONS)
    literal = re.compile(r"'(" + KEY + r")'")
    storage = re.compile(r"storage\.(?:get|set)\(\s*'([^']+)'")
    checked = 0
    for js in _code_files():
        src = _read(js)
        skip = {m.start(1) for m in storage.finditer(src)}
        for m in literal.finditer(src):
            key = m.group(1)
            if m.start(1) in skip or _is_prefix(src, m.end(1)) or key.split(".")[0] not in namespaces:
                continue
            checked += 1
            for lang, d in locales.items():
                assert key in d, f"{js.name}: '{key}' ausente em {lang}"
    assert checked > 200


def test_locales_have_same_keys_and_placeholders(locales):
    pt, en = locales["pt-BR"], locales["en"]
    assert set(pt) == set(en), {"só pt-BR": sorted(set(pt) - set(en)), "só en": sorted(set(en) - set(pt))}
    ph = re.compile(r"\{(\w+)\}")
    for k in pt:
        assert sorted(ph.findall(pt[k])) == sorted(ph.findall(en[k])), f"placeholders diferentes em {k}"
        assert pt[k].strip() and en[k].strip(), f"texto vazio em {k}"


def test_dynamic_key_families_exist(locales):
    from takecut import models

    families = []
    families += [f"stage.{s}" for s in ("queued", "prepare", "audio", "transcribe", "cut", "assemble", "export", "done")]
    families += [f"kind.{k}" for k in ("config", "input", "transcription", "processing", "export", "cancelled", "internal")]
    families += [f"trans.{t}" for t in models.TRANSITIONS]
    families += [f"enc.{e}" for e in models.ENCODERS if e != "auto"]
    families += [f"format.fit_hint_{f}" for f in models.FIT_MODES]
    families += [f"hl.{m}" for m in models.HIGHLIGHT_MODES if m]
    families += ["hl.default", "panel.saving", "panel.saved", "panel.save_error"]
    families += [f"help.step{n}" for n in range(1, 7)] + [f"help.step{n}_title" for n in range(1, 7)]
    families += [f"help.tip{n}" for n in range(1, 5)]
    families += ["settings.tab_transcription", "settings.tab_performance", "settings.tab_general", "settings.tab_about"]
    try:
        from takecut import safezones

        ids = {re.sub(r"^title_safe.*", "title_safe", z["id"]) for o in safezones.SAFE_ZONES.values()
               for zs in o.values() for z in zs if z.get("id")}
        families += [f"zone.id.{i}" for i in sorted(ids)]
    except ImportError:
        pass
    for lang, d in locales.items():
        missing = [k for k in families if k not in d]
        assert not missing, f"{lang}: {missing}"


def test_html_has_no_inline_handlers_or_external_fonts():
    html = _index()
    assert not re.search(r"\son[a-z]+\s*=", html, re.I), "use addEventListener em vez de handlers inline"
    css = _read(FRONTEND / "css" / "app.css")
    assert "@import" not in css and "url(http" not in css.replace(" ", "")


def test_css_defines_states():
    css = _read(FRONTEND / "css" / "app.css")
    for sel in (":hover", ":focus-visible", ":disabled", ".is-loading", ".is-error", ".empty-state", ".spinner",
                ".has-conflict", ".pv-zone"):
        assert sel in css, f"estilo ausente: {sel}"


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node não está instalado")
def test_js_syntax_with_node():
    for js in _js_files():
        res = subprocess.run([NODE, "--check", str(js)], capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, f"{js.name}: {res.stderr}"


NODE_I18N_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const files = JSON.parse(process.argv[2]);
const attrs = {};
const documentStub = {
  documentElement: { setAttribute: (k, v) => { attrs[k] = v; } },
  querySelectorAll: () => [],
  nodeType: 9,
};
const ctx = { window: {}, document: documentStub, console };
ctx.window.document = documentStub;
vm.createContext(ctx);
for (const f of files) vm.runInContext(fs.readFileSync(f, 'utf8'), ctx, { filename: f });
const TC = ctx.window.TC;
const out = {};
out.langs = TC.i18n.languages().sort();
TC.i18n.setLang('pt-BR');
out.pt = TC.t('folders.count_other', { n: 7 });
out.ptMissing = TC.t('nao.existe.chave');
let changed = null;
TC.i18n.onChange(l => { changed = l; });
TC.i18n.setLang('en');
out.en = TC.t('folders.count_other', { n: 7 });
out.changed = changed;
out.htmlLang = attrs.lang;
out.locale = TC.i18n.locale();
TC.i18n.setLang('xx');
out.fallback = TC.i18n.lang;
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node não está instalado")
def test_i18n_runtime_with_node(tmp_path):
    script = tmp_path / "i18n_check.js"
    script.write_text(NODE_I18N_SCRIPT, encoding="utf-8")
    files = [str(LOCALES["pt-BR"]), str(LOCALES["en"]), str(JS_DIR / "i18n.js")]
    res = subprocess.run([NODE, str(script), json.dumps(files)], capture_output=True, text=True, timeout=60,
                         encoding="utf-8")
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["langs"] == ["en", "pt-BR"]
    assert "7" in out["pt"] and "7" in out["en"] and out["pt"] != out["en"]
    assert out["ptMissing"] == "nao.existe.chave"
    assert out["changed"] == "en"
    assert out["htmlLang"] == "en"
    assert out["locale"] == "en-US"
    assert out["fallback"] == "pt-BR"


def test_v2_ui_wiring():
    """The v2 behaviours are wired to the shared, node-tested logic (tests/test_frontend_logic.py)."""
    app, api, util, preview = (_read(JS_DIR / n) for n in ("app.js", "api.js", "util.js", "preview.js"))
    # S6: native dialogs only through the desktop bridge, output picker opens at the current folder
    assert "TC.native = {" in api and "pick_folders" in api and "pick_output_folder" in api
    assert re.search(r"pickOutputFolder\(state\.appConfig\.output_dir", app)
    assert "TC.native.pickFolders()" in app
    # S6: {type: "state"} events trigger a get_state refresh of the parts that changed
    assert "case 'state':" in app and "TC.logic.refreshWhat(" in app and "TC.logic.refreshParts(" in app
    # R3: polling starts at get_state's last_seq
    assert "TC.logic.bootPlan(st)" in app and "TC.logic.afterPoll(" in app
    # U6 / U1: arrow ranges and profile names use the parsers that mirror the backend
    assert "TC.logic.parseTimeRanges(" in util and "TC.logic.isValidProfileName(" in app
    # R6: preview boxes use the backend geometry; the preview request carries the stage width
    for fn in ("L.captionRect(", "L.headlineLayout(", "L.arrowRect", "L.previewImageWidth("):
        assert fn in preview, fn

def test_tool_path_warnings_are_shown():
    """R19: get_system_info's ffmpeg.warning / deepfilter.warning (invalid custom path) reach the user."""
    app, settings = (_read(JS_DIR / n) for n in ("app.js", "settings-modal.js"))
    assert "ff.warning" in settings and "df.warning" in settings and "sys.deepfilter" in settings
    assert "info.ffmpeg.warning" in app


def test_capcut_button_states_are_wired(locales):
    """Editar no CapCut on done rows: every backend state has its UI (takecut/capcut.py STATES)."""
    from takecut import capcut

    app, modal = _read(JS_DIR / "app.js"), _read(JS_DIR / "settings-modal.js")
    for st in capcut.STATES:
        assert f"case '{st}':" in app, st
    assert "renderCapcut(r, job)" in app and "TC.api.call('prepare_capcut'" in app and "TC.api.call('open_in_capcut'" in app
    assert "class: 'spinner'" in app and "capcutInfo()" in app
    for key in ("capcut_auto", "capcut_mcp_path", "capcut_template"):
        assert f"'{key}'" in modal, key
    pt = locales["pt-BR"]
    assert pt["capcut.preparing"] == "Preparando projeto do CapCut…"
    assert pt["capcut.edit"] == "Editar no CapCut"
    assert pt["capcut.close_to_prepare"] == "Feche o CapCut para preparar o projeto"
    assert pt["capcut.failed"] == "Não foi possível preparar o projeto"
    assert "{name}" in pt["capcut.open_toast"]
