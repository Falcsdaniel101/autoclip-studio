"""AutoClip Studio launcher.

    python app.py                                    desktop window (attaches to a running backend or starts one)
    python app.py --browser [--port N] [--no-open]   local web UI in the default browser
    python app.py --headless [--port N] [--idle-minutes M]   background service only (= python -m takecut.backend)
    --debug                                          developer tools + verbose logs
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from takecut import APP_NAME, __version__  # noqa: E402
from takecut import backend  # noqa: E402

WINDOW_TITLE = f"{APP_NAME} — Edição automática de vídeos"
APP_USER_MODEL_ID = "AutoClipStudio.App"
ICON_PATH = ROOT / "assets" / "autoclip.ico"
MIN_SIZE = (1100, 720)
START_SIZE = (1440, 900)
KEEPALIVE_IDLE_S = 15.0  # after the owner's window closes: exit this long after the last job/request/other UI
OTHER_UI_GRACE_S = 1.5


def _say(msg: str) -> None:
    if sys.stdout is None:
        return
    try:
        print(msg, flush=True)
    except (UnicodeEncodeError, OSError, ValueError):
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except (OSError, ValueError):
            pass


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="app.py", description=f"{APP_NAME} {__version__} — edição automática de vídeos")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--browser", action="store_true", help="abre a interface no navegador em vez da janela do app")
    mode.add_argument("--headless", action="store_true", help="roda só o serviço em segundo plano (sem interface)")
    p.add_argument("--port", type=int, default=0, help="porta do servidor local (padrão: automática)")
    p.add_argument("--no-open", action="store_true", help="não abre o navegador automaticamente")
    p.add_argument("--idle-minutes", type=float, default=None, help="(--headless) encerra após este tempo sem uso")
    p.add_argument("--debug", action="store_true", help="modo de depuração (DevTools e logs detalhados)")
    args = p.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        p.error("porta inválida")
    return args


def _ui_url(info: dict, desktop: bool = False) -> str:
    url = f"http://127.0.0.1:{int(info['port'])}/?k={info.get('ui_key', '')}"
    return url + "&desktop=1" if desktop else url


def _echo_to_console(api) -> None:
    def on_event(ev: dict) -> None:
        if ev.get("type") == "log":
            job = f" [{ev.get('job_name')}]" if ev.get("job_name") else ""
            _say(f"[{str(ev.get('level', 'info')).upper()}]{job} {ev.get('message', '')}")

    api.event_bus().subscribe(on_event)


def _wait_running(timeout: float) -> dict | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        info = backend.find_running(timeout=3.0)
        if info:
            return info
        time.sleep(0.3)
    return None


def _open_browser(url: str) -> None:
    import webbrowser

    try:
        webbrowser.open(url)
    except Exception:
        _say("Abra o endereço acima no navegador.")


# ---------------------------------------------------------------- headless / browser


def run_headless(args: argparse.Namespace) -> int:
    argv = ["--headless"]
    if args.port:
        argv += ["--port", str(args.port)]
    if args.idle_minutes is not None:
        argv += ["--idle-minutes", str(args.idle_minutes)]
    if args.debug:
        argv.append("--debug")
    return backend.main(argv)


def _serve_owner(host: backend.BackendHost) -> None:
    try:
        host.wait_until_idle_exit()
    except KeyboardInterrupt:
        _say("Encerrando…")
    finally:
        host.stop()


def run_browser(args: argparse.Namespace) -> int:
    logger = backend.setup_logging("backend", args.debug)
    if not args.port:
        info = backend.find_running()
        if info:
            url = _ui_url(info)
            _say(f"O {APP_NAME} já está em execução: {url}")
            if not args.no_open:
                _open_browser(url)
            return 0
    host = backend.BackendHost("browser", port=args.port, debug=args.debug)
    try:
        host.start()
    except backend.BackendRunning:
        info = _wait_running(15)
        if not info:
            _say(f"Outro processo do {APP_NAME} está em execução, mas não responde.")
            return 1
        url = _ui_url(info)
        _say(f"O {APP_NAME} já está em execução: {url}")
        if not args.no_open:
            _open_browser(url)
        return 0
    except OSError as exc:
        _say(f"Não foi possível iniciar o servidor na porta {args.port}: {exc}")
        return 1
    backend.echo_bus_to_log(host.api, logger, args.debug)
    if args.debug:
        _echo_to_console(host.api)
    _say(f"{APP_NAME} {__version__} rodando em {host.url}  (Ctrl+C para encerrar)")
    if not args.no_open:
        _open_browser(host.url)
    _serve_owner(host)
    return 0


# ---------------------------------------------------------------- desktop window


def set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Windows: give this process its own taskbar identity, so the taskbar shows the window icon (the app logo)
    instead of grouping it under pythonw.exe with the Python icon. Must run before any window is created."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        fn = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        fn.argtypes = [ctypes.c_wchar_p]
        fn.restype = ctypes.c_long
        return fn(app_id) == 0  # S_OK
    except Exception:
        return False


def _start_kwargs(webview, debug: bool, storage: Path) -> dict:
    """webview.start() arguments; the window icon (used by WinForms as Form.Icon) when this pywebview accepts it."""
    kwargs = {"debug": debug, "private_mode": False, "storage_path": str(storage)}
    try:
        import inspect

        accepts_icon = "icon" in inspect.signature(webview.start).parameters
    except (TypeError, ValueError):
        accepts_icon = False
    if accepts_icon and ICON_PATH.is_file():
        kwargs["icon"] = str(ICON_PATH)
    return kwargs


class DesktopBridge:
    """The only Python object exposed to the window (window.pywebview.api): native dialogs."""

    def __init__(self) -> None:
        self._window = None

    def _attach(self, window) -> None:
        self._window = window

    def pick_folders(self) -> list:
        import webview

        if self._window is None:
            return []
        res = self._window.create_file_dialog(webview.FileDialog.FOLDER, allow_multiple=True)
        if not res:
            return []
        return [str(r) for r in (res if isinstance(res, (list, tuple)) else [res])]

    def pick_output_folder(self, directory: str = ""):
        import webview

        if self._window is None:
            return None
        start = directory if isinstance(directory, str) and os.path.isdir(directory) else ""
        res = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=start, allow_multiple=False)
        if not res:
            return None
        return str(res[0] if isinstance(res, (list, tuple)) else res)


class _Session:
    """Which backend the window talks to: an in-process owner host, or another process (attached)."""

    def __init__(self, host: backend.BackendHost | None, info: dict | None, debug: bool):
        self.host = host
        self.info = info
        self.debug = debug
        self.window = None
        self.closed = threading.Event()
        self._lock = threading.Lock()

    def url(self) -> str:
        if self.host is not None:
            return self.host.url + "&desktop=1"
        return _ui_url(self.info or {}, desktop=True)

    def add_folders(self, paths: list[str]) -> None:
        with self._lock:
            host, info = self.host, self.info
        if host is not None:
            host.api.add_dropped_paths(paths)
            return
        res = backend.call_backend(info or {}, "add_folders", paths, timeout=60)
        if not res.get("ok"):
            backend.log.warning("Itens arrastados não adicionados: %s", (res.get("error") or {}).get("message"))

    def watch_attached(self) -> None:
        """Attached window: if the backend process disappears, become the owner and reload the page."""
        misses = 0
        while not self.closed.wait(2.0):
            with self._lock:
                if self.host is not None:
                    return
            misses = self.watch_once(misses)

    def watch_once(self, misses: int) -> int:
        """One check of the attached backend; returns the updated count of consecutive misses."""
        cur = backend.read_discovery()
        if cur is not None:
            if cur.get("pid") != (self.info or {}).get("pid") and backend.find_running(timeout=3.0):
                with self._lock:
                    self.info = cur  # a new service replaced the old one: follow it
                self._reload()
            return 0
        if misses + 1 < 2:
            return misses + 1
        try:
            host = backend.BackendHost("desktop", debug=self.debug).start()
            backend.echo_bus_to_log(host.api, backend.setup_logging("backend", self.debug), self.debug)
            host.api.attach_window(self.window)
            with self._lock:
                self.host = host
            backend.log.info("O serviço anterior foi encerrado; esta janela assumiu o serviço.")
        except backend.BackendRunning:
            info = _wait_running(10)
            if not info:
                return misses + 1
            with self._lock:
                self.info = info
        except Exception:
            backend.log.exception("Não foi possível reiniciar o serviço")
            return misses + 1
        self._reload()
        return 0

    def _reload(self) -> None:
        if self.window is None:
            return
        try:
            self.window.load_url(self.url())
        except Exception:
            backend.log.exception("Não foi possível recarregar a janela")


def _window_size(webview) -> tuple[int, int]:
    w, h = START_SIZE
    try:
        screen = webview.screens[0]
        w = max(MIN_SIZE[0], min(w, int(screen.width * 0.92)))
        h = max(MIN_SIZE[1], min(h, int(screen.height * 0.88)))
    except Exception:
        pass
    return w, h


def _install_drop_handler(window, session: _Session) -> None:
    try:
        from webview.dom import DOMEventHandler
    except Exception:
        return

    def on_drop(event: dict) -> None:
        try:
            files = (event.get("dataTransfer") or {}).get("files") or []
            paths = [f.get("pywebviewFullPath") for f in files if isinstance(f, dict) and f.get("pywebviewFullPath")]
            if paths:
                session.add_folders(paths)
        except Exception as exc:
            backend.log.warning("Não foi possível adicionar os itens arrastados: %s", exc)

    def noop(_event: dict) -> None:
        pass

    def on_loaded() -> None:
        try:
            doc = window.dom.document
            doc.events.dragover += DOMEventHandler(noop, True, False, debounce=500)
            doc.events.drop += DOMEventHandler(on_drop, True, False)
        except Exception as exc:
            backend.log.debug("Arrastar e soltar indisponível: %s", exc)

    window.events.loaded += on_loaded


def _after_window_closed(host: backend.BackendHost, *, grace_s: float = OTHER_UI_GRACE_S,
                         idle_s: float = KEEPALIVE_IDLE_S) -> str:
    """Owner window closed: keep the service while jobs run or another UI uses it ("kept"), else stop ("stopped")."""
    closed = time.monotonic()
    host.api.attach_window(None)  # its native dialogs are gone with the window
    time.sleep(grace_s)
    others = host.last_ui_poll() > closed + 0.3  # the closing window's own last poll does not count
    kept = host.busy() or others
    if kept:
        host.set_mode("headless")
        if host.busy():
            host.api.event_bus().log("Processamento continua em segundo plano.", "info")
            _say("Processamento continua em segundo plano.")
        try:
            host.wait_until_idle_exit(idle_s=idle_s)
        except KeyboardInterrupt:
            pass
    host.stop()
    return "kept" if kept else "stopped"


def connect_backend(port: int = 0, debug: bool = False, *, wait: float = 15.0) -> tuple:
    """(owner host, None) when this process starts the service, or (None, discovery) to attach to a running one.
    A fixed port skips discovery; losing the start race to another process attaches to it. Raises BackendError when
    another process holds the service but does not answer, OSError when the port is busy."""
    info = None if port else backend.find_running()
    if info is not None:
        return None, info
    host = backend.BackendHost("desktop", port=port, debug=debug)
    try:
        return host.start(), None
    except backend.BackendRunning:
        info = _wait_running(wait)
        if info is None:
            raise backend.BackendError(f"Outro processo do {APP_NAME} está em execução, mas não responde.",
                                       code="backend_unresponsive") from None
        return None, info


def run_desktop(args: argparse.Namespace) -> int:
    from takecut.paths import frontend_dir, home_dir

    try:
        import webview
    except Exception as exc:
        _say(f"A janela do aplicativo não está disponível ({exc}). Abrindo no navegador…")
        return run_browser(args)
    if not (frontend_dir() / "index.html").exists():
        _say(f"Interface não encontrada: {frontend_dir() / 'index.html'}")
        return 1
    logger = backend.setup_logging("backend", args.debug)
    try:
        host, info = connect_backend(args.port, args.debug)
    except backend.BackendError as exc:
        _say(exc.message)
        return 1
    except OSError as exc:
        _say(f"Não foi possível iniciar o servidor na porta {args.port}: {exc}")
        return 1
    if host is not None:
        backend.echo_bus_to_log(host.api, logger, args.debug)
        if args.debug:
            _echo_to_console(host.api)
        logger.info("Janela do aplicativo (dona do serviço) em http://127.0.0.1:%s", host.port)
    else:
        logger.info("Janela do aplicativo conectada ao serviço existente (pid %s, porta %s)", info.get("pid"),
                    info.get("port"))
    session = _Session(host, info, args.debug)
    set_app_user_model_id()
    bridge = DesktopBridge()
    width, height = _window_size(webview)
    window = webview.create_window(
        WINDOW_TITLE,
        url=session.url(),
        js_api=bridge,
        width=width,
        height=height,
        min_size=MIN_SIZE,
        background_color="#0B1422",
        text_select=True,
    )
    bridge._attach(window)
    session.window = window
    if host is not None:
        host.api.attach_window(window)
    _install_drop_handler(window, session)
    if host is None:
        threading.Thread(target=session.watch_attached, name="autoclip-watch", daemon=True).start()
    storage = home_dir() / "webview"
    storage.mkdir(parents=True, exist_ok=True)
    try:
        webview.start(**_start_kwargs(webview, args.debug, storage))
    except Exception as exc:
        session.closed.set()
        logger.exception("Falha ao abrir a janela")
        _say(f"Não foi possível abrir a janela do aplicativo ({type(exc).__name__}: {exc}).")
        _say("Verifique se o Microsoft Edge WebView2 Runtime está instalado. Abrindo no navegador…")
        owner = session.host
        if owner is None:
            _open_browser(_ui_url(session.info or {}))
            return 0
        owner.set_mode("browser")
        _say(f"{APP_NAME} {__version__} rodando em {owner.url}  (Ctrl+C para encerrar)")
        _open_browser(owner.url)
        _serve_owner(owner)
        return 0
    session.closed.set()
    owner = session.host
    if owner is not None:
        _after_window_closed(owner)
    logger.info("Janela do aplicativo fechada.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    try:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass
    if args.debug:
        os.environ.setdefault("TAKECUT_DEBUG", "1")
    if args.headless:
        return run_headless(args)
    if args.browser:
        return run_browser(args)
    return run_desktop(args)


if __name__ == "__main__":
    sys.exit(main())
