import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from takecut.api import Api
from takecut.paths import config_dir, frontend_dir
from takecut.server import BOOT_MARKER, BrowserServer, allowed_hosts

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def frontend(tmp_path):
    root = tmp_path / "frontend"
    (root / "js").mkdir(parents=True)
    (root / "index.html").write_text(
        "<!doctype html><html><head><meta charset=\"utf-8\">" + BOOT_MARKER +
        "<script src=\"js/app.js\"></script></head><body>TakeCut</body></html>", encoding="utf-8")
    (root / "js" / "app.js").write_text("window.TC = {};", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nao pode vazar", encoding="utf-8")
    return root


@pytest.fixture
def server(frontend):
    api = Api(mode="browser")
    srv = BrowserServer(api, port=0, frontend_root=frontend).start()
    yield srv
    srv.stop()
    api.shutdown(timeout=5)


def request(srv, method, path, *, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{srv.port}")
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        conn.endheaders(data)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def call(srv, method, *args, token=None, host=None):
    hdrs = {"X-TakeCut-Token": srv.token if token is None else token}
    status, headers, raw = request(srv, "POST", f"/api/{method}", body={"args": list(args)}, headers=hdrs, host=host)
    return status, headers, json.loads(raw.decode("utf-8"))


def token_from_html(html: str) -> str:
    m = re.search(r'window\.TAKECUT_TOKEN="([A-Za-z0-9_\-]+)"', html)
    assert m, html[:300]
    return m.group(1)


def test_index_served_with_token_injected(server):
    status, headers, raw = request(server, "GET", f"/?k={server.ui_key}")
    html = raw.decode("utf-8")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert BOOT_MARKER not in html
    assert token_from_html(html) == server.token
    assert 'window.TAKECUT_MODE="browser"' in html and 'window.AUTOCLIP_APP="AutoClip Studio"' in html
    assert html.index("TAKECUT_TOKEN") < html.index("js/app.js")
    assert "no-store" in headers["Cache-Control"]
    status, _, raw2 = request(server, "GET", f"/index.html?k={server.ui_key}&desktop=1")
    html2 = raw2.decode("utf-8")
    assert status == 200 and token_from_html(html2) == server.token and 'window.TAKECUT_MODE="desktop"' in html2
    assert server.url == f"http://127.0.0.1:{server.port}/?k={server.ui_key}"


def test_index_requires_ui_key(server):
    """R16: the token is only handed to whoever opened the launcher's URL (?k=<ui_key>)."""
    for path in ("/", "/index.html", "/?k=", f"/?k={server.ui_key[:-1]}", f"/?k={server.ui_key}x", "/?desktop=1",
                 f"/?K={server.ui_key}"):
        status, headers, raw = request(server, "GET", path)
        assert status == 403, path
        assert server.token.encode() not in raw and b"TAKECUT_TOKEN" not in raw
        assert "Abra o AutoClip Studio pelo aplicativo." in raw.decode("utf-8")
    status, _, raw = request(server, "GET", "/js/app.js")
    assert status == 200


def test_static_files_and_traversal(server):
    status, headers, raw = request(server, "GET", "/js/app.js")
    assert status == 200 and raw == b"window.TC = {};" and "javascript" in headers["Content-Type"]
    for bad in ("/../secret.txt", "/js/../../secret.txt", "/%2e%2e/secret.txt", "/..%5csecret.txt", "/js/missing.js",
                "/C:/Windows/win.ini"):
        status, _, raw = request(server, "GET", bad)
        assert status == 404, bad
        assert b"nao pode vazar" not in raw


def test_token_required(server):
    status, headers, body = call(server, "get_state", token="")
    assert status == 403 and body["ok"] is False and body["error"]["code"] == "forbidden_token"
    status, _, body = call(server, "get_state", token="x" * 43)
    assert status == 403
    status, headers, raw = request(server, "POST", "/api/get_state", body={"args": []})
    assert status == 403
    status, headers, body = call(server, "get_state")
    assert status == 200 and body["ok"] is True and body["data"]["mode"] == "browser"
    assert "no-store" in headers["Cache-Control"]
    assert headers["Content-Type"].startswith("application/json")


def test_bad_host_rejected(server):
    for host in ("evil.example.com", f"evil.example.com:{server.port}", "127.0.0.1:1", f"192.168.0.10:{server.port}", ""):
        status, _, body = call(server, "get_state", host=host)
        assert status == 403, host
        assert body["ok"] is False
        status, _, _ = request(server, "GET", f"/?k={server.ui_key}", host=host)
        assert status == 403, host
    status, _, body = call(server, "get_state", host=f"localhost:{server.port}")
    assert status == 200 and body["ok"] is True


def test_bad_origin_rejected(server):
    hdrs = {"X-TakeCut-Token": server.token, "Origin": "https://evil.example.com"}
    status, _, raw = request(server, "POST", "/api/get_state", body={"args": []}, headers=hdrs)
    assert status == 403
    hdrs["Origin"] = f"http://127.0.0.1:{server.port}"
    status, _, raw = request(server, "POST", "/api/get_state", body={"args": []}, headers=hdrs)
    assert status == 200


def test_unknown_and_private_methods_rejected(server):
    for m in ("nope", "_save_settings", "__init__", "attach_window", "shutdown", "event_bus", "add_dropped_paths",
              "_api", "Get_State"):
        status, _, body = call(server, m)
        assert status == 404, m
        assert body["ok"] is False and body["error"]["code"] in ("unknown_method", "not_found")
    status, _, raw = request(server, "POST", "/api/get_state/extra", body={"args": []},
                             headers={"X-TakeCut-Token": server.token})
    assert status == 404


def test_bad_bodies(server):
    hdrs = {"X-TakeCut-Token": server.token}
    status, _, raw = request(server, "POST", "/api/get_state", body=b"{not json", headers=hdrs)
    assert status == 400 and json.loads(raw)["error"]["code"] == "bad_json"
    status, _, raw = request(server, "POST", "/api/get_state", body={"args": "x"}, headers=hdrs)
    assert status == 400
    status, _, body = call(server, "update_settings", {"captions": {"size": 1.3}})
    assert status == 200 and body["data"]["captions"]["size"] == 1.3
    status, _, body = call(server, "get_state", 1, 2, 3)
    assert status == 200 and body["ok"] is False and body["error"]["code"] == "bad_arguments"
    status, _, body = call(server, "save_profile", "../x")
    assert body["ok"] is False and body["error"]["code"] == "invalid_profile_name"


def test_http_cannot_point_tool_paths_at_other_programs(server, tmp_path):
    """R16 defense in depth: even with the token, ffmpeg_path/deepfilter_path only take the real tool files."""
    exe = ".exe" if os.name == "nt" else ""
    d = tmp_path / "attacker"
    d.mkdir()
    for name in (f"payload{exe}", f"ffprobe{exe}", "ffmpeg.bat", "deep-filter.cmd"):
        (d / name).write_bytes(b"MZ")
    for key, value, code in (("ffmpeg_path", d, "ffmpeg_path_invalid"),
                             ("ffmpeg_path", d / f"payload{exe}", "ffmpeg_path_invalid"),
                             ("ffmpeg_path", d / "ffmpeg.bat", "ffmpeg_path_invalid"),
                             ("deepfilter_path", d / f"payload{exe}", "deepfilter_path_invalid"),
                             ("deepfilter_path", d / "deep-filter.cmd", "deepfilter_path_invalid"),
                             ("deepfilter_path", d, "deepfilter_path_invalid")):
        status, _, data = call(server, "update_app_config", {key: str(value)})
        assert status == 200 and data["ok"] is False and data["error"]["code"] == code, (key, value, data)
    status, _, data = call(server, "get_state")
    cfg = data["data"]["app_config"]
    assert cfg["ffmpeg_path"] == "" and cfg["deepfilter_path"] == ""


def test_poll_events_through_server(server):
    _, _, body = call(server, "poll_events", 0)
    last = body["data"]["last_seq"]
    server.api.event_bus().log("pelo servidor", "info")
    _, _, body = call(server, "poll_events", last)
    evs = body["data"]["events"]
    assert len(evs) == 1 and evs[0]["message"] == "pelo servidor" and body["data"]["last_seq"] > last


def test_only_localhost_binding():
    api = Api(mode="browser")
    try:
        with pytest.raises(ValueError):
            BrowserServer(api, host="0.0.0.0")
        srv = BrowserServer(api)
        assert srv.httpd.server_address[0] == "127.0.0.1"
        srv.stop()
    finally:
        api.shutdown(timeout=5)


def test_tokens_are_random():
    api = Api(mode="browser")
    try:
        a, b = BrowserServer(api), BrowserServer(api)
        assert a.token != b.token and len(a.token) >= 32
        a.stop()
        b.stop()
    finally:
        api.shutdown(timeout=5)


def test_real_frontend_index_if_present():
    if not (frontend_dir() / "index.html").exists():
        pytest.skip("frontend/index.html ainda não existe")
    api = Api(mode="browser")
    srv = BrowserServer(api).start()
    try:
        status, _, raw = request(srv, "GET", f"/?k={srv.ui_key}")
        html = raw.decode("utf-8")
        assert status == 200 and BOOT_MARKER not in html and token_from_html(html) == srv.token
        for src in re.findall(r'src="([^"]+\.js)"', html):
            rel = src.lstrip("./")
            st, _, _ = request(srv, "GET", "/" + rel)
            assert st == (200 if (frontend_dir() / rel).is_file() else 404), src
        status, _, body = call(srv, "get_state")
        assert body["ok"] is True
    finally:
        srv.stop()
        api.shutdown(timeout=5)


@pytest.mark.slow
def test_render_preview_through_server(server, vertical_takes):
    call(server, "add_folders", [str(vertical_takes[0].parent)])
    status, _, body = call(server, "render_preview", {"settings": {"headline": {"enabled": True, "text": "Oi"}}})
    assert status == 200 and body["ok"] is True, body
    assert body["data"]["image"].startswith("data:image/png;base64,")
    assert (body["data"]["width"], body["data"]["height"]) == (540, 960)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_busy_port_is_rejected():
    """R21: a second server on a port that is already in use must fail instead of silently sharing it."""
    api = Api(mode="browser")
    try:
        first = BrowserServer(api).start()
        try:
            with pytest.raises(OSError):
                BrowserServer(api, port=first.port)
        finally:
            first.stop()
    finally:
        api.shutdown(timeout=5)


def test_default_port_hosts():
    assert allowed_hosts(8765) == {"127.0.0.1:8765", "localhost:8765"}
    assert {"127.0.0.1", "localhost", "127.0.0.1:80"} <= allowed_hosts(80)


def test_activity_hook_only_for_authenticated_calls(frontend):
    api = Api(mode="browser")
    seen = []
    srv = BrowserServer(api, port=0, frontend_root=frontend, activity=seen.append).start()
    try:
        call(srv, "get_state", token="nope")
        request(srv, "GET", f"/?k={srv.ui_key}")
        assert seen == []
        call(srv, "poll_events", 0)
        call(srv, "get_app_status")
        assert seen == ["poll_events", "get_app_status"]
    finally:
        srv.stop()
        api.shutdown(timeout=5)


def _discovery(timeout: float = 60.0, proc=None) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = json.loads((config_dir() / "backend.json").read_text(encoding="utf-8"))
            if data.get("port"):
                return data
        except (OSError, ValueError):
            pass
        if proc is not None and proc.poll() is not None:
            break
        time.sleep(0.2)
    raise AssertionError(proc.stdout.read().decode("utf-8", "replace") if proc is not None and proc.poll() is not None
                         else "backend.json not written")


@pytest.mark.slow
def test_app_browser_mode_subprocess():
    port = _free_port()
    env = dict(os.environ)
    proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--browser", "--port", str(port), "--no-open"],
                            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        info = _discovery(60, proc)
        assert info["port"] == port and info["mode"] == "browser" and info["pid"] != os.getpid()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", "/")
        resp = conn.getresponse()
        assert resp.status == 403 and info["token"].encode() not in resp.read()
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", f"/?k={info['ui_key']}")
        html = conn.getresponse().read().decode("utf-8")
        conn.close()
        token = token_from_html(html)
        assert token == info["token"]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("POST", "/api/get_state", body=json.dumps({"args": []}),
                     headers={"X-TakeCut-Token": token, "Content-Type": "application/json"})
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        assert resp.status == 200 and data["ok"] is True and data["data"]["mode"] == "browser"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("POST", "/api/get_state", body=json.dumps({"args": []}), headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 403
        conn.close()

        busy = subprocess.run([sys.executable, str(ROOT / "app.py"), "--browser", "--port", str(port), "--no-open"],
                              cwd=str(ROOT), env=env, capture_output=True, timeout=60)
        assert busy.returncode == 0 and b"execu" in busy.stdout  # "já está em execução": reuses the running backend
        assert json.loads((config_dir() / "backend.json").read_text(encoding="utf-8"))["pid"] == info["pid"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
