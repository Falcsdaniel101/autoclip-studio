import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from takecut import backend
from takecut.backend import BackendHost, BackendRunning
from takecut.paths import config_dir, home_dir

ROOT = Path(__file__).resolve().parent.parent


def get(port, path, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


def wait_for(cond, timeout, step=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


def kill(pid):
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        pass
    wait_for(lambda: not backend.pid_alive(pid), 20)


@pytest.fixture
def host():
    h = BackendHost("headless").start()
    yield h
    h.stop()


def test_host_writes_discovery_and_holds_lock(host):
    info = json.loads((config_dir() / "backend.json").read_text(encoding="utf-8"))
    assert set(info) >= {"pid", "port", "token", "ui_key", "version", "mode", "started", "home", "python"}
    assert info["pid"] == os.getpid() and info["port"] == host.port and info["token"] == host.token
    assert info["mode"] == "headless" and info["version"] == "2.0.0" and info["home"] == str(home_dir())
    assert backend.DISCOVERY == config_dir() / "backend.json" and backend.LOCK == config_dir() / "backend.lock"
    assert backend.read_discovery()["port"] == host.port
    running = backend.find_running()
    assert running["pid"] == os.getpid() and running["status"]["app"] == "AutoClip Studio"
    assert backend.lock_held()
    with pytest.raises(BackendRunning) as exc:
        BackendHost("desktop").start()
    assert exc.value.info["pid"] == os.getpid()
    assert host.url == f"http://127.0.0.1:{host.port}/?k={host.ui_key}"


def test_ui_key_gate_and_token_required(host):
    status, body = get(host.port, "/")
    assert status == 403 and host.token not in body and "Abra o AutoClip Studio pelo aplicativo." in body
    status, body = get(host.port, f"/?k={host.ui_key}&desktop=1")
    assert status == 200 and host.token in body and 'window.TAKECUT_MODE="desktop"' in body
    bad = backend.call_backend({"port": host.port, "token": "x" * 43}, "get_state")
    assert bad["ok"] is False and bad["error"]["code"] == "forbidden_token"
    good = backend.call_backend({"port": host.port, "token": host.token}, "get_app_status")
    assert good["ok"] is True and good["data"]["mode"] == "headless" and good["data"]["port"] == host.port


def test_activity_ui_attached_and_idle_exit(host):
    info = {"port": host.port, "token": host.token}
    assert host.ui_attached() is False
    backend.call_backend(info, "get_state")
    assert host.ui_attached() is False
    backend.call_backend(info, "poll_events", 0)
    assert host.ui_attached() is True
    assert backend.call_backend(info, "get_app_status")["data"]["ui_attached"] is True
    assert host.is_idle(0.0) is False
    host._last_ui = time.monotonic() - backend.UI_ATTACHED_S - 1
    t0 = time.monotonic()
    assert host.wait_until_idle_exit(idle_s=0.5) == "idle"
    assert time.monotonic() - t0 < 5


def test_request_stop_unblocks_wait_and_stop_cleans_up():
    h = BackendHost("headless").start()
    result = []
    t = threading.Thread(target=lambda: result.append(h.wait_until_idle_exit(idle_s=3600)))
    t.start()
    time.sleep(0.3)
    h.request_stop()
    t.join(timeout=5)
    assert result == ["stopped"]
    port = h.port
    h.stop()
    h.stop()
    assert not (config_dir() / "backend.json").exists()
    assert not backend.lock_held()
    assert backend.read_discovery() is None and backend.find_running() is None
    with pytest.raises(OSError):
        get(port, "/")
    again = BackendHost("headless").start()
    try:
        assert backend.find_running()["port"] == again.port
    finally:
        again.stop()


def test_stop_keeps_discovery_of_another_backend():
    h = BackendHost("headless").start()
    other = dict(h.info(), pid=999999)
    (config_dir() / "backend.json").write_text(json.dumps(other), encoding="utf-8")
    h.stop()
    assert json.loads((config_dir() / "backend.json").read_text(encoding="utf-8"))["pid"] == 999999
    assert backend.read_discovery() is None  # its pid is not alive


def test_set_mode_rewrites_discovery(host):
    host.set_mode("headless")
    host.set_mode("desktop")
    assert backend.read_discovery()["mode"] == "desktop"
    with pytest.raises(ValueError):
        host.set_mode("servidor")


def test_busy_explicit_port_fails_loudly_and_releases_lock():
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        with pytest.raises(OSError):
            BackendHost("headless", port=s.getsockname()[1]).start()
        assert not backend.lock_held() and backend.read_discovery() is None
    finally:
        s.close()


def test_corrupt_or_stale_discovery_is_ignored():
    p = config_dir() / "backend.json"
    p.write_text("{nope", encoding="utf-8")
    assert backend.read_discovery() is None
    p.write_text(json.dumps({"pid": os.getpid(), "port": 1, "token": ""}), encoding="utf-8")
    assert backend.read_discovery() is None
    p.write_text(json.dumps({"pid": os.getpid(), "port": 9, "token": "abc"}), encoding="utf-8")
    assert backend.read_discovery() is not None and backend.find_running(timeout=1) is None


@pytest.mark.slow
def test_spawn_headless_real_process_lock_and_kill():
    info = backend.spawn_headless(wait=90)
    pid = info["pid"]
    try:
        assert pid != os.getpid() and backend.pid_alive(pid)
        assert info["home"] == str(home_dir()) and info["mode"] == "headless"
        assert info["status"]["pid"] == pid and info["status"]["mode"] == "headless"
        status, body = get(info["port"], "/")
        assert status == 403 and info["token"] not in body
        status, body = get(info["port"], f"/?k={info['ui_key']}")
        assert status == 200 and info["token"] in body
        assert backend.call_backend({"port": info["port"], "token": "errado"}, "get_state")["ok"] is False
        assert backend.lock_held()

        second = subprocess.run([sys.executable, "-m", "takecut.backend", "--headless"], cwd=str(ROOT),
                                env=dict(os.environ), capture_output=True, timeout=60)
        assert second.returncode == backend.EXIT_ALREADY_RUNNING
        assert backend.read_discovery()["pid"] == pid
        assert backend.ensure_backend()["pid"] == pid
        log_text = (home_dir() / "logs" / "backend.log").read_text(encoding="utf-8")
        assert "iniciado (headless)" in log_text and "em execução" in log_text
    finally:
        kill(pid)
    assert not backend.pid_alive(pid)
    assert backend.read_discovery() is None and backend.find_running() is None
    info2 = backend.ensure_backend(wait=90)
    try:
        assert info2["pid"] != pid and backend.find_running()["pid"] == info2["pid"]
    finally:
        kill(info2["pid"])


@pytest.mark.slow
def test_spawned_backend_exits_when_idle():
    info = backend.spawn_headless(wait=90, idle_minutes=0.05)
    pid = info["pid"]
    try:
        assert wait_for(lambda: not backend.pid_alive(pid), 60), "backend did not exit when idle"
        assert not (config_dir() / "backend.json").exists()
        assert not backend.lock_held()
        assert "inatividade" in (home_dir() / "logs" / "backend.log").read_text(encoding="utf-8")
    finally:
        kill(pid)


@pytest.mark.slow
def test_app_headless_flag_runs_the_backend():
    proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--headless", "--idle-minutes", "5"], cwd=str(ROOT),
                            env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_for(lambda: backend.find_running() is not None, 90)
        info = backend.find_running()
        assert info["mode"] == "headless" and info["status"]["pid"] == info["pid"]
    finally:
        info = backend.read_discovery()
        if info:
            kill(info["pid"])
        proc.kill()
        proc.wait(timeout=10)


# ---------------------------------------------------------------- desktop launcher logic (app.py, no pywebview window)

FIXTURE_VIDEOS = ROOT / "tests" / "fixtures" / "Videos"


def _app():
    import app

    return app


def test_desktop_owns_the_backend_when_none_is_running():
    app = _app()
    host, info = app.connect_backend()
    try:
        assert info is None and host is not None and host.mode == "desktop"
        running = backend.find_running()
        assert running["pid"] == os.getpid() and running["port"] == host.port
    finally:
        host.stop()


def test_desktop_attaches_to_a_running_backend():
    app = _app()
    other = BackendHost("headless").start()
    try:
        host, info = app.connect_backend()
        assert host is None and info["port"] == other.port and info["token"] == other.token
        import socket

        with socket.socket() as s:  # an explicit --port skips discovery, loses the lock race and attaches too
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        host, info = app.connect_backend(port=free, wait=10)
        assert host is None and info["port"] == other.port
        session = app._Session(None, info, False)
        assert session.url() == f"http://127.0.0.1:{other.port}/?k={other.ui_key}&desktop=1"
    finally:
        other.stop()


def test_desktop_reports_a_backend_that_holds_the_lock_but_never_answers():
    app = _app()
    lock = backend._FileLock(backend.lock_path())
    assert lock.acquire()
    try:
        with pytest.raises(backend.BackendError) as ei:
            app.connect_backend(wait=0.5)
        assert ei.value.code == "backend_unresponsive" and "não responde" in ei.value.message
    finally:
        lock.release()


def test_attached_window_takes_over_when_the_backend_exits():
    app = _app()
    other = BackendHost("headless").start()
    session = app._Session(None, backend.find_running(), False)
    other.stop()
    try:
        assert session.watch_once(0) == 1 and session.host is None  # one miss is tolerated
        assert session.watch_once(1) == 0
        assert session.host is not None and session.host.mode == "desktop"
        assert backend.find_running()["port"] == session.host.port
    finally:
        if session.host is not None:
            session.host.stop()


def test_dropped_folders_reach_the_backend_in_both_modes():
    app = _app()
    other = BackendHost("headless").start()
    try:
        attached = app._Session(None, backend.find_running(), False)
        attached.add_folders([str(FIXTURE_VIDEOS / "01.mp4")])  # a dropped video adds its folder
        paths = [f["path"] for f in other.api.get_state()["data"]["folders"]]
        assert [os.path.normcase(p) for p in paths] == [os.path.normcase(str(FIXTURE_VIDEOS))]
        other.api.clear_folders()
        owner = app._Session(other, None, False)
        owner.add_folders([str(FIXTURE_VIDEOS)])
        assert len(other.api.get_state()["data"]["folders"]) == 1
    finally:
        other.stop()


def test_window_close_stops_an_idle_owner():
    app = _app()
    host = BackendHost("desktop").start()
    t0 = time.monotonic()
    assert app._after_window_closed(host, grace_s=0.2) == "stopped"
    assert time.monotonic() - t0 < 5
    assert backend.find_running() is None and not backend.lock_held()


def test_window_close_keeps_serving_another_ui():
    app = _app()
    host = BackendHost("desktop").start()
    info = {"port": host.port, "token": host.token}
    result = []
    t = threading.Thread(target=lambda: result.append(app._after_window_closed(host, grace_s=1.2, idle_s=60)))
    try:
        t.start()
        time.sleep(0.6)
        backend.call_backend(info, "poll_events", 0)  # a browser tab is still open
        assert wait_for(lambda: host.mode == "headless", 10)
        assert t.is_alive() and backend.read_discovery()["mode"] == "headless"
        host.request_stop()
        t.join(timeout=15)
        assert result == ["kept"]
    finally:
        host.stop()


@pytest.mark.slow
def test_window_close_keeps_the_backend_alive_while_busy():
    app = _app()
    host = BackendHost("desktop").start()
    result = []
    t = threading.Thread(target=lambda: result.append(app._after_window_closed(host, grace_s=0.3, idle_s=0.5)))
    try:
        assert host.api.add_folders([str(FIXTURE_VIDEOS)])["ok"]
        assert host.api.start_processing(None, True)["ok"]
        assert host.busy()
        t.start()
        assert wait_for(lambda: host.mode == "headless", 10)
        time.sleep(1.5)
        assert t.is_alive() and host.busy(), "the owner stopped while a job was running"
        assert backend.find_running()["mode"] == "headless"
        assert "Processamento continua em segundo plano." in host.api.event_bus().log_text(50)
        host.api.cancel_all()
        t.join(timeout=60)
        assert result == ["kept"] and not t.is_alive()
        assert backend.find_running() is None and not backend.lock_held()
    finally:
        host.api.cancel_all()
        host.stop()



def test_mode_is_published_only_after_the_discovery_file_says_so(host):
    """Whoever sees host.mode change (app.py's close handler, attached UIs) must find it in backend.json already,
    and reading backend.json while it is being replaced must not report "no backend"."""
    bad = []
    for _ in range(60):
        host.set_mode("desktop")
        t = threading.Thread(target=host.set_mode, args=("headless",))
        t.start()
        while host.mode != "headless":
            pass
        disc = backend.read_discovery()
        if disc is None or disc["mode"] != "headless":
            bad.append(disc and disc["mode"])
        t.join(timeout=10)
    assert not bad, f"{len(bad)}/60 leituras incoerentes: {bad[:5]}"
