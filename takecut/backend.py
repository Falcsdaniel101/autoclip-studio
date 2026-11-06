"""AutoClip Studio backend service.

ONE backend process owns the service layer (Api + JobRunner + EventBus + the authenticated local HTTP server).
Every client (desktop window, browser UI, MCP server) finds it through config_dir()/backend.json and talks HTTP.

    python -m takecut.backend --headless [--port N] [--idle-minutes M]
"""
from __future__ import annotations

import argparse
import http.client
import json
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import APP_NAME, __version__
from .errors import TakeCutError
from .paths import app_root, config_dir, home_dir, logs_dir

DISCOVERY_NAME = "backend.json"
LOCK_NAME = "backend.lock"
MODES = ("desktop", "headless", "browser")
UI_ATTACHED_S = 10.0
EXIT_ALREADY_RUNNING = 3
PREFERRED_PORTS = (47821, 47822, 47823)
TOKEN_HEADER = "X-TakeCut-Token"

log = logging.getLogger("autoclip.backend")


def discovery_path() -> Path:
    return config_dir() / DISCOVERY_NAME


def lock_path() -> Path:
    return config_dir() / LOCK_NAME


def __getattr__(name: str) -> Any:  # DISCOVERY / LOCK follow the current home (AUTOCLIP_HOME / TAKECUT_HOME)
    if name == "DISCOVERY":
        return discovery_path()
    if name == "LOCK":
        return lock_path()
    raise AttributeError(name)


class BackendError(TakeCutError):
    kind = "backend"


class BackendRunning(BackendError):
    def __init__(self, info: dict | None = None):
        super().__init__(f"O {APP_NAME} já está em execução.", code="backend_running")
        self.info = info


# ---------------------------------------------------------------- process / lock helpers


def pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class _FileLock:
    """Exclusive lock on byte 0 of a file, held for the life of the process (released by the OS on exit)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)


def lock_held() -> bool:
    """True when some process (maybe this one) holds the backend lock of the current home."""
    probe = _FileLock(lock_path())
    if probe.acquire():
        probe.release()
        return False
    return True


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for i in range(30):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 29:
                raise
            time.sleep(0.05)


# ---------------------------------------------------------------- discovery / client helpers


def read_discovery() -> dict | None:
    """The running backend's discovery record, or None if missing, corrupt or its process is gone."""
    for attempt in range(20):
        try:
            data = json.loads(discovery_path().read_text(encoding="utf-8-sig"))
            break
        except PermissionError:  # Windows: the file is being replaced by _atomic_write_json right now
            if attempt == 19:
                return None
            time.sleep(0.02)
        except (OSError, ValueError, RecursionError):
            return None
    if not isinstance(data, dict):
        return None
    try:
        port = int(data.get("port"))
    except (TypeError, ValueError):
        return None
    if not (0 < port < 65536) or not isinstance(data.get("token"), str) or not data["token"]:
        return None
    if not pid_alive(data.get("pid")):
        return None
    return data


def call_backend(info: dict, method: str, *args: Any, timeout: float = 30.0) -> dict:
    """POST /api/<method> to a backend described by a discovery record. Returns the {ok, data|error} envelope;
    raises OSError / http.client.HTTPException / ValueError when the backend cannot be reached."""
    port = int(info["port"])
    body = json.dumps({"args": list(args)}, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", f"/api/{method}", body=body,
                     headers={"Content-Type": "application/json", TOKEN_HEADER: str(info["token"])})
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or "ok" not in data:
        raise ValueError("resposta inválida do backend")
    return data


def find_running(timeout: float = 2.0) -> dict | None:
    """Discovery record of a live backend that answers an authenticated get_app_status, else None."""
    info = read_discovery()
    if not info:
        return None
    try:
        env = call_backend(info, "get_app_status", timeout=timeout)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    status = env.get("data") if env.get("ok") else None
    if not isinstance(status, dict) or status.get("pid") != info.get("pid"):
        return None
    return {**info, "status": status}


def _default_python() -> str:
    exe = sys.executable or "python"
    if os.name == "nt" and os.path.basename(exe).lower() == "pythonw.exe":
        alt = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(alt):
            return alt
    return exe


def _log_tail(lines: int = 20) -> str:
    try:
        text = (logs_dir() / "backend.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _popen_detached(cmd: list[str]) -> subprocess.Popen:
    kw: dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              cwd=str(app_root()), env=dict(os.environ), close_fds=True)
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:  # outlive a client running inside a kill-on-close job object (e.g. an MCP host)
            return subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:  # the host's job forbids breakaway: the service then lives as long as that host
            return subprocess.Popen(cmd, creationflags=flags, **kw)
    return subprocess.Popen(cmd, start_new_session=True, **kw)


def spawn_headless(*, python: str | None = None, wait: float = 30.0, port: int | None = None,
                   idle_minutes: float | None = None) -> dict:
    """Start `<python> -m takecut.backend --headless` detached (never sharing the caller's stdio) and wait until it
    answers. Returns its discovery record (or the one of a backend that won the start race)."""
    if python is None and getattr(sys, "frozen", False):
        cmd = [sys.executable, "--headless"]  # o AutoClip instalado: o proprio .exe sobe o servico (app.py --headless)
    else:
        cmd = [python or _default_python(), "-m", "takecut.backend", "--headless"]
    if port:
        cmd += ["--port", str(int(port))]
    if idle_minutes is not None:
        cmd += ["--idle-minutes", str(float(idle_minutes))]
    proc = _popen_detached(cmd)
    respawns = 0
    deadline = time.monotonic() + max(1.0, float(wait))
    while time.monotonic() < deadline:
        info = find_running(timeout=2.0)
        if info:
            return info
        rc = proc.poll()
        if rc is not None:
            if rc != EXIT_ALREADY_RUNNING:
                raise BackendError(f"O serviço do {APP_NAME} não iniciou (código {rc}). Veja {logs_dir() / 'backend.log'}.",
                                   code="backend_start_failed", detail=_log_tail())
            if not lock_held() and respawns < 3:  # the other backend exited meanwhile
                respawns += 1
                proc = _popen_detached(cmd)
        time.sleep(0.15)
    raise BackendError(f"O serviço do {APP_NAME} não respondeu em {wait:.0f} s.", code="backend_timeout",
                       detail=_log_tail())


def ensure_backend(*, python: str | None = None, wait: float = 30.0, timeout: float = 2.0,
                   idle_minutes: float | None = None) -> dict:
    return find_running(timeout=timeout) or spawn_headless(python=python, wait=wait, idle_minutes=idle_minutes)


# ---------------------------------------------------------------- the service host


class BackendHost:
    def __init__(self, mode: str = "headless", port: int = 0, idle_minutes: float | None = None, *, debug: bool = False):
        if mode not in MODES:
            raise ValueError(f"modo inválido: {mode}")
        self.mode = mode
        self.requested_port = int(port or 0)
        self.idle_minutes = idle_minutes
        self.debug = debug
        self.api: Any = None
        self.server: Any = None
        self.token: str | None = None
        self.ui_key: str | None = None
        self.started: float | None = None
        self._lock = _FileLock(lock_path())
        self._discovery = discovery_path()
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._stopped = False
        self._last_activity = time.monotonic()
        self._last_ui = 0.0

    # -- lifecycle

    def start(self) -> "BackendHost":
        if not self._lock.acquire():
            raise BackendRunning(read_discovery())
        try:
            from .api import Api

            self.api = Api(mode=self.mode)
            self.server = self._make_server()
            self.token, self.ui_key = self.server.token, self.server.ui_key
            self.api.attach_host(self)
            self.server.start()
            self.started = time.time()
            self._last_activity = time.monotonic()
            self._write_discovery()
        except BaseException:
            self._cleanup_failed_start()
            raise
        return self

    def _make_server(self) -> Any:
        from .server import BrowserServer

        kw = dict(debug=self.debug, activity=self._on_request)
        if self.requested_port:
            return BrowserServer(self.api, port=self.requested_port, **kw)
        for p in PREFERRED_PORTS:  # stable origin keeps the UI's localStorage between launches
            try:
                return BrowserServer(self.api, port=p, **kw)
            except OSError:
                continue
        return BrowserServer(self.api, port=0, **kw)

    def _cleanup_failed_start(self) -> None:
        if self.server is not None:
            try:
                self.server.stop()
            except Exception:
                pass
        if self.api is not None:
            try:
                self.api.shutdown(timeout=5)
            except Exception:
                pass
        self._lock.release()

    def _write_discovery(self) -> None:
        _atomic_write_json(self._discovery, self.info())

    def info(self) -> dict:
        return {
            "pid": os.getpid(),
            "port": self.server.port,
            "token": self.token,
            "ui_key": self.ui_key,
            "version": __version__,
            "mode": self.mode,
            "started": self.started,
            "home": str(home_dir()),
            "python": sys.executable,
        }

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"modo inválido: {mode}")
        with self._state_lock:  # backend.json first: whoever sees the new mode finds it there; never after stop()
            if self.server is not None and not self._stopped:
                _atomic_write_json(self._discovery, {**self.info(), "mode": mode})
            self.mode = mode

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.port}/?k={self.ui_key}"

    @property
    def port(self) -> int:
        return self.server.port

    # -- activity

    def _on_request(self, method: str) -> None:
        now = time.monotonic()
        self._last_activity = now
        if method == "poll_events":
            self._last_ui = now

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    def ui_attached(self) -> bool:
        return self._last_ui > 0 and time.monotonic() - self._last_ui < UI_ATTACHED_S

    def last_ui_poll(self) -> float:
        return self._last_ui

    def busy(self) -> bool:
        return bool(self.api is not None and self.api.has_work())

    def idle_seconds_limit(self) -> float:
        if self.idle_minutes is not None:
            return max(0.0, float(self.idle_minutes) * 60.0)
        try:
            return float(self.api._get_config().backend_idle_minutes) * 60.0
        except Exception:
            return 30 * 60.0

    def is_idle(self, limit_s: float) -> bool:
        if self.busy():
            self.touch()  # idle time counts from the end of the last job
            return False
        if self.ui_attached():
            return False
        return time.monotonic() - self._last_activity >= limit_s

    def wait_until_idle_exit(self, idle_s: float | None = None) -> str:
        """Block until idle (no jobs, no UI polling, no requests for the idle limit) or stop()/request_stop()."""
        while not self._stop_event.is_set():
            limit = idle_s if idle_s is not None else self.idle_seconds_limit()
            if self.is_idle(limit):
                if self.api is not None:
                    self.api.event_bus().log("Encerrando o serviço por inatividade.", "info")
                return "idle"
            self._stop_event.wait(0.5)
        return "stopped"

    def request_stop(self) -> None:
        self._stop_event.set()

    def stop(self, timeout: float = 10.0) -> None:
        with self._state_lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop_event.set()
        if self.api is not None:
            try:
                self.api.shutdown(timeout=timeout)
            except Exception:
                log.exception("Falha ao encerrar a API")
        if self.server is not None:
            try:
                self.server.stop()
            except Exception:
                pass
        try:
            cur = json.loads(self._discovery.read_text(encoding="utf-8"))
            if isinstance(cur, dict) and cur.get("pid") == os.getpid():
                self._discovery.unlink()
        except (OSError, ValueError):
            pass
        self._lock.release()

    def __enter__(self) -> "BackendHost":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


# ---------------------------------------------------------------- logging / entry point


def setup_logging(name: str = "backend", debug: bool = False) -> logging.Logger:
    root = logging.getLogger("autoclip")
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    path = logs_dir() / f"{name}.log"
    for h in list(root.handlers):
        if getattr(h, "_autoclip_path", None) == str(path):
            return root
    try:
        handler: logging.Handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2,
                                                                         encoding="utf-8", delay=True)
    except OSError:
        handler = logging.NullHandler()
    handler._autoclip_path = str(path)  # type: ignore[attr-defined]
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] pid=%(process)d %(message)s"))
    root.addHandler(handler)
    return root


def echo_bus_to_log(api: Any, logger: logging.Logger, debug: bool = False) -> None:
    levels = {"debug": logging.DEBUG, "info": logging.INFO, "success": logging.INFO, "warn": logging.WARNING,
              "error": logging.ERROR}

    def on_event(ev: dict) -> None:
        if ev.get("type") != "log":
            return
        lvl = levels.get(str(ev.get("level")), logging.INFO)
        if lvl == logging.DEBUG and not debug:
            return
        job = f" [{ev.get('job_name')}]" if ev.get("job_name") else ""
        logger.log(lvl, "%s%s", job.strip() + " " if job else "", ev.get("message", ""))

    api.event_bus().subscribe(on_event)


def _install_signal_handlers(host: BackendHost) -> None:
    def handler(signum: int, _frame: Any) -> None:
        log.info("Sinal %s recebido; encerrando.", signum)
        host.request_stop()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass


def run_host(host: BackendHost, *, debug: bool = False, announce: bool = False) -> int:
    """Run an already-constructed host until it is idle or asked to stop."""
    logger = setup_logging("backend", debug)
    try:
        host.start()
    except BackendRunning as exc:
        info = exc.info or {}
        logger.info("Já existe um serviço do %s em execução (pid %s, porta %s).", APP_NAME, info.get("pid"),
                    info.get("port"))
        if announce:
            _say(f"O {APP_NAME} já está em execução (pid {info.get('pid')}).")
        return EXIT_ALREADY_RUNNING
    except OSError as exc:
        logger.error("Não foi possível iniciar o servidor na porta %s: %s", host.requested_port, exc)
        if announce:
            _say(f"Não foi possível iniciar o servidor na porta {host.requested_port}: {exc}")
        return 1
    except Exception:
        logger.exception("Falha ao iniciar o serviço")
        return 1
    echo_bus_to_log(host.api, logger, debug)
    _install_signal_handlers(host)
    logger.info("Serviço %s %s iniciado (%s) em http://127.0.0.1:%s (pid %s, dados em %s).", APP_NAME, __version__,
                host.mode, host.port, os.getpid(), home_dir())
    if announce:
        _say(f"{APP_NAME} {__version__} (serviço) em {host.url}  (Ctrl+C para encerrar)")
    reason = "stopped"
    try:
        reason = host.wait_until_idle_exit()
    except KeyboardInterrupt:
        reason = "interrupt"
    finally:
        logger.info("Encerrando o serviço (%s).", reason)
        host.stop()
    return 0


def _say(msg: str) -> None:
    if sys.stdout is None:
        return
    try:
        print(msg, flush=True)
    except (UnicodeEncodeError, OSError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m takecut.backend", description=f"Serviço local do {APP_NAME}")
    p.add_argument("--headless", action="store_true", help="roda o serviço sem janela (padrão)")
    p.add_argument("--port", type=int, default=0, help="porta local (padrão: automática)")
    p.add_argument("--idle-minutes", type=float, default=None,
                   help="encerra após este tempo sem uso (padrão: configuração backend_idle_minutes)")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        p.error("porta inválida")
    if args.idle_minutes is not None and args.idle_minutes < 0:
        p.error("--idle-minutes inválido")
    host = BackendHost("headless", port=args.port, idle_minutes=args.idle_minutes, debug=args.debug)
    return run_host(host, debug=args.debug, announce=bool(sys.stdout and sys.stdout.isatty()))


if __name__ == "__main__":
    sys.exit(main())
