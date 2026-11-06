"""Authenticated local HTTP server of the backend: serves the frontend and exposes the Api as POST /api/<method>.

GET / returns the token-injected UI only for `?k=<ui_key>` (the launcher's URL); every POST needs X-TakeCut-Token."""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import socket
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import APP_NAME, __version__
from .api import is_api_method
from .errors import TakeCutError
from .paths import frontend_dir

BOOT_MARKER = "<!--TAKECUT_BOOT-->"
TOKEN_HEADER = "X-TakeCut-Token"
MAX_BODY = 8 * 1024 * 1024
MAX_DRAIN = 64 * 1024 * 1024
_METHOD_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_ACTIVITY_RE = re.compile(r"^/api/projects/([0-9a-f]{16})/activity$")
PAGES = {"/": "index.html", "/index.html": "index.html", "/timeline.html": "timeline.html"}
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}
FORBIDDEN_PAGE = (
    "<!doctype html><html lang=\"pt-BR\"><head><meta charset=\"utf-8\"><title>AutoClip Studio</title></head>"
    "<body style=\"font-family:Segoe UI,system-ui,sans-serif;background:#0B1422;color:#F4F7FC;display:flex;"
    "align-items:center;justify-content:center;height:100vh;margin:0\"><p>Abra o AutoClip Studio pelo aplicativo.</p>"
    "</body></html>"
).encode("utf-8")


def _error(code: str, message: str, kind: str = "config") -> dict:
    return {"ok": False, "error": {"kind": kind, "code": code, "message": message, "detail": "", "retryable": False}}


def allowed_hosts(port: int) -> set[str]:
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:  # browsers omit the default port in Host/Origin (R21)
        hosts |= {"127.0.0.1", "localhost"}
    return hosts


class _HTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False  # a busy --port must fail instead of silently sharing it (R21)
    daemon_threads = True

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class _Handler(BaseHTTPRequestHandler):
    server_version = "AutoClipStudio"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> "BrowserServer":
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.app.debug:
            super().log_message(fmt, *args)

    def _send(self, status: int, body: bytes, ctype: str, *, cache: str = "no-store", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        extra = None
        if status != 200:
            self.close_connection = True
            extra = {"Connection": "close"}
        self._send(status, body, "application/json; charset=utf-8", extra=extra)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self.app.allowed_hosts

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin.strip().lower().rstrip("/") in {f"http://{h}" for h in self.app.allowed_hosts}

    def do_GET(self) -> None:
        if not self._host_ok():
            self._send(403, b"Forbidden", "text/plain; charset=utf-8")
            return
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        if path in PAGES:
            query = parse_qs(parts.query)
            if not self.app.ui_key_ok((query.get("k") or [""])[0]):
                self._send(403, FORBIDDEN_PAGE, "text/html; charset=utf-8")
                return
            desktop = (query.get("desktop") or [""])[0] == "1"
            self._send(200, self.app.page_html(PAGES[path], desktop=desktop), "text/html; charset=utf-8",
                       extra={"Set-Cookie": self.app.media_cookie()})
            return
        if self._timeline_get(path, parts.query):
            return
        f = self.app.static_file(path)
        if f is None:
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        ctype = _TYPES.get(f.suffix.lower()) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        try:
            data = f.read_bytes()
        except OSError:
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        self._send(200, data, ctype, cache="no-cache")

    do_HEAD = do_GET

    # ---- "Editar na timeline": arquivos dos videos, quadros, forma de onda, fontes e andamento da exportacao.
    # <video> e <img> nao mandam cabecalho: a autorizacao e o cookie que a pagina (aberta com ?k=) recebeu.
    def _media_ok(self) -> bool:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except Exception:
            return False
        morsel = jar.get(self.app.media_cookie_name)
        value = morsel.value if morsel is not None else ""
        return bool(value) and hmac.compare_digest(value.encode("utf-8", "replace"), self.app.media_token.encode("utf-8"))

    def _send_file(self, path: Path, ctype: str, *, cache: str = "private, no-cache") -> None:
        try:
            size = path.stat().st_size
        except OSError:
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        start, end, status = 0, size - 1, 200
        m = _RANGE_RE.match((self.headers.get("Range") or "").strip())
        if m and size > 0:
            a, z = m.groups()
            if a == "" and z:
                start = max(0, size - int(z))
            elif a:
                start = int(a)
                end = min(int(z), size - 1) if z else size - 1
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _timeline_get(self, path: str, query: str) -> bool:
        tl = getattr(self.app.api, "timeline", None)
        if tl is None:
            return False
        if path.startswith("/api/editor/fonts/"):
            try:
                f = tl.font_file(path.rsplit("/", 1)[-1])
            except TakeCutError:
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return True
            self._send(200, f.read_bytes(), _TYPES.get(f.suffix.lower(), "font/ttf"), cache="public, max-age=86400")
            return True
        activity = _ACTIVITY_RE.match(path)
        if not (activity or path.startswith(("/media/", "/api/editor/frame/", "/api/editor/waveform/", "/thumb/"))):
            return False
        if not self._media_ok():
            self._send(403, b"Forbidden", "text/plain; charset=utf-8")
            return True
        self.app.note_activity("timeline_media")  # assistir e navegar na timeline conta como uso
        try:
            if activity:
                self._json(200, tl.activity(activity.group(1)))
            elif path.startswith("/media/"):
                f, ctype = tl.asset_file(path[len("/media/"):])
                self._send_file(f, ctype)
            elif path.startswith("/api/editor/frame/"):
                t = (parse_qs(query).get("t") or ["0"])[0]
                self._send(200, tl.frame(path[len("/api/editor/frame/"):], t).read_bytes(), "image/jpeg",
                           cache="private, max-age=86400")
            elif path.startswith("/api/editor/waveform/"):
                self._send(200, tl.waveform(path[len("/api/editor/waveform/"):]), "application/json",
                           cache="private, max-age=3600")
            else:
                self._send(200, tl.thumb(path[len("/thumb/"):]).read_bytes(), "image/jpeg", cache="private, max-age=600")
        except TakeCutError as exc:
            self._send(404 if exc.kind == "input" else 422, exc.message.encode("utf-8"), "text/plain; charset=utf-8")
        except Exception as exc:  # um arquivo que nao abre nunca derruba o servidor
            self._send(500, str(exc).encode("utf-8", "replace"), "text/plain; charset=utf-8")
        return True

    def _drain(self, length: int) -> None:
        remaining = min(max(0, length), MAX_DRAIN)
        while remaining > 0:
            chunk = self.rfile.read(min(1 << 20, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        if length > MAX_DRAIN:
            self.close_connection = True

    def _upload(self) -> None:
        """POST /upload/<chave>?name=<arquivo>: corpo cru (musica e video podem ser grandes demais para o JSON)."""
        parts = urlsplit(self.path)
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        token = self.headers.get(TOKEN_HEADER) or ""
        if not self._host_ok() or not self._origin_ok() or \
                not hmac.compare_digest(token.encode("utf-8", "replace"), self.app.token.encode("utf-8")):
            self.close_connection = True
            self._json(403, _error("forbidden", "Acesso negado."))
            return
        tl = getattr(self.app.api, "timeline", None)
        if tl is None or length < 0:
            self._drain(length)
            self._json(400, _error("bad_request", "Requisição inválida.", "input"))
            return
        self.app.note_activity("timeline_upload")
        name = unquote((parse_qs(parts.query).get("name") or [""])[0])
        try:
            entry = tl.upload(unquote(parts.path[len("/upload/"):]), name, self.rfile, length)
        except TakeCutError as exc:
            self._drain(length)  # o que sobrou do corpo (recusa antes de ler): sem isso o Windows corta a resposta
            self._json(200, {"ok": False, "error": exc.to_dict()})
            return
        self._json(200, {"ok": True, "data": entry})

    def _read_body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY:
            return None
        return self.rfile.read(length) if length else b""

    def do_POST(self) -> None:
        if urlsplit(self.path).path.startswith("/upload/"):
            self._upload()
            return
        # Read the body before any error reply: closing a socket with unread request data makes Windows send a
        # RST, which aborts the client's read of our 4xx response (WinError 10053/10054).
        raw = self._read_body()
        if raw is None:
            self.close_connection = True
            too_big = (self.headers.get("Content-Length") or "").strip().isdigit() and \
                int(self.headers["Content-Length"]) > MAX_BODY
            self._json(413 if too_big else 400, _error("bad_request", "Requisição inválida.", "input"))
            return
        if not self._host_ok():
            self._json(403, _error("forbidden_host", "Acesso negado (host inválido)."))
            return
        if not self._origin_ok():
            self._json(403, _error("forbidden_origin", "Acesso negado (origem inválida)."))
            return
        token = self.headers.get(TOKEN_HEADER) or ""
        if not hmac.compare_digest(token.encode("utf-8", "replace"), self.app.token.encode("utf-8")):
            self._json(403, _error("forbidden_token", "Acesso negado (token inválido). Recarregue a página."))
            return
        parts = urlsplit(self.path).path.split("/")
        if len(parts) != 3 or parts[1] != "api":
            self._json(404, _error("not_found", "Rota desconhecida.", "input"))
            return
        method = parts[2]
        if not _METHOD_RE.match(method) or not is_api_method(method) or not callable(getattr(self.app.api, method, None)):
            self._json(404, _error("unknown_method", f"Função desconhecida: {method}", "input"))
            return
        self.app.note_activity(method)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._json(400, _error("bad_json", "Corpo da requisição não é JSON válido.", "input"))
            return
        args = payload.get("args", []) if isinstance(payload, dict) else None
        if not isinstance(args, list):
            self._json(400, _error("bad_args", "O campo \"args\" deve ser uma lista.", "input"))
            return
        try:
            result = getattr(self.app.api, method)(*args)
        except Exception as exc:  # the Api never raises; this is a last-resort guard
            result = {"ok": False, "error": {"kind": "internal", "code": type(exc).__name__, "message": str(exc),
                                             "detail": "", "retryable": False}}
        try:
            self._json(200, result)
        except ValueError:
            self._json(500, _error("bad_result", "Resposta inválida do servidor.", "internal"))


class BrowserServer:
    def __init__(self, api: Any, host: str = "127.0.0.1", port: int = 0, *, frontend_root: str | os.PathLike | None = None,
                 token: str | None = None, ui_key: str | None = None, debug: bool = False,
                 activity: Callable[[str], None] | None = None):
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("BrowserServer só aceita conexões locais (127.0.0.1).")
        self.api = api
        self.debug = debug
        self.token = token or secrets.token_urlsafe(32)
        self.ui_key = ui_key or secrets.token_urlsafe(24)
        self.activity = activity
        self.root = Path(frontend_root or frontend_dir()).resolve()
        self.httpd = _HTTPServer(("127.0.0.1", int(port)), _Handler)
        self.httpd.app = self  # type: ignore[attr-defined]
        self.port = int(self.httpd.server_address[1])
        self.allowed_hosts = allowed_hosts(self.port)
        self._thread: threading.Thread | None = None
        self._serving = False

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def url(self) -> str:
        return f"{self.base_url}?k={self.ui_key}"

    def ui_key_ok(self, key: str) -> bool:
        return bool(key) and hmac.compare_digest(key.encode("utf-8", "replace"), self.ui_key.encode("utf-8"))

    def note_activity(self, method: str) -> None:
        if self.activity is not None:
            try:
                self.activity(method)
            except Exception:
                pass

    @property
    def media_cookie_name(self) -> str:
        return f"tc_media_{self.port}"

    @property
    def media_token(self) -> str:
        return hmac.new(self.token.encode("utf-8"), b"autoclip-timeline-media", hashlib.sha256).hexdigest()

    def media_cookie(self) -> str:
        return f"{self.media_cookie_name}={self.media_token}; Path=/; HttpOnly; SameSite=Strict"

    def boot_script(self, desktop: bool = False) -> str:
        return (f"<script>window.TAKECUT_TOKEN={json.dumps(self.token)};"
                f"window.TAKECUT_MODE=\"{'desktop' if desktop else 'browser'}\";"
                f"window.AUTOCLIP_APP={json.dumps(APP_NAME)};window.AUTOCLIP_VERSION={json.dumps(__version__)};</script>")

    def index_html(self, desktop: bool = False) -> bytes:
        return self.page_html("index.html", desktop=desktop)

    def page_html(self, page: str, desktop: bool = False) -> bytes:
        try:
            html = (self.root / page).read_text(encoding="utf-8")
        except OSError:
            html = ("<!doctype html><html><head><meta charset=\"utf-8\">" + BOOT_MARKER +
                    f"<title>{APP_NAME}</title></head><body><p>Interface não encontrada (frontend/{page}).</p></body></html>")
        boot = self.boot_script(desktop)
        if BOOT_MARKER in html:
            html = html.replace(BOOT_MARKER, boot, 1)
        else:
            m = re.search(r"<head[^>]*>", html, re.IGNORECASE)
            html = html[:m.end()] + boot + html[m.end():] if m else boot + html
        return html.encode("utf-8")

    def static_file(self, url_path: str) -> Path | None:
        rel = url_path.lstrip("/")
        if not rel or "\x00" in rel:
            return None
        parts = [p for p in re.split(r"[\\/]+", rel) if p]
        if any(p in (".", "..") or ":" in p or p.startswith(".") for p in parts):
            return None
        target = (self.root.joinpath(*parts)).resolve()
        try:
            target.relative_to(self.root)
        except ValueError:
            return None
        return target if target.is_file() else None

    def start(self) -> "BrowserServer":
        if self._thread is None:
            self._serving = True
            self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                            name="takecut-http", daemon=True)
            self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._serving = True
        try:
            self.httpd.serve_forever(poll_interval=0.2)
        finally:
            self._serving = False

    def stop(self) -> None:
        if self._serving:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            self._serving = False
        self.httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "BrowserServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


__all__ = ["BrowserServer", "BOOT_MARKER", "TOKEN_HEADER", "FORBIDDEN_PAGE", "allowed_hosts"]
