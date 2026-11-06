"""Thread-safe event bus. The pipeline publishes; the UI polls with `poll(since)`.
Polling works identically for the pywebview bridge and for the browser/dev server."""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable

LEVELS = ("debug", "info", "warn", "error", "success")


class EventBus:
    def __init__(self, maxlen: int = 5000):
        self._lock = threading.Lock()
        self._events: deque[dict] = deque(maxlen=maxlen)
        self._seq = 0
        self._log_tail: deque[str] = deque(maxlen=3000)
        self._listeners: list[Callable[[dict], None]] = []

    def publish(self, type_: str, **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            ev = {"seq": self._seq, "ts": time.time(), "type": type_, **data}
            self._events.append(ev)
            if type_ == "log":
                stamp = time.strftime("%H:%M:%S", time.localtime(ev["ts"]))
                job = f" [{data.get('job_name')}]" if data.get("job_name") else ""
                self._log_tail.append(f"{stamp} [{str(data.get('level', 'info')).upper()}]{job} {data.get('message', '')}")
            listeners = list(self._listeners)
        for fn in listeners:  # called outside the bus lock; listeners must not block on other components' locks
            try:
                fn(ev)
            except Exception:
                pass
        return ev

    def subscribe(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def unsubscribe(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def log(self, message: str, level: str = "info", **data: Any) -> None:
        self.publish("log", level=level if level in LEVELS else "info", message=message, **data)

    def poll(self, since: int = 0, limit: int = 500) -> dict:
        with self._lock:
            evs = [e for e in self._events if e["seq"] > since][:limit]
            return {"events": evs, "last_seq": evs[-1]["seq"] if evs else max(since, 0) if since <= self._seq else self._seq}

    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def logs_for(self, job_id: str, tail: int = 200) -> list[str]:
        with self._lock:
            evs = [e for e in self._events if e.get("type") == "log" and e.get("job_id") == job_id]
        out = []
        for e in evs[-max(1, int(tail)):]:
            stamp = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
            out.append(f"{stamp} [{str(e.get('level', 'info')).upper()}] {e.get('message', '')}")
        return out

    def log_text(self, last: int = 400) -> str:
        with self._lock:
            return "\n".join(list(self._log_tail)[-last:])


class JobLogger:
    """Logger bound to one job; pipeline modules receive this as `log`."""

    def __init__(self, bus: EventBus, job_id: str = "", job_name: str = "", file_path=None):
        self.bus = bus
        self.job_id = job_id
        self.job_name = job_name
        self._file = None
        self._flock = threading.Lock()
        if file_path is not None:
            self._file = open(file_path, "a", encoding="utf-8")

    def __call__(self, message: str, level: str = "info") -> None:
        self.bus.log(message, level, job_id=self.job_id, job_name=self.job_name)
        if self._file:
            with self._flock:
                self._file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level.upper()}] {message}\n")
                self._file.flush()

    def debug(self, m: str) -> None:
        self(m, "debug")

    def info(self, m: str) -> None:
        self(m, "info")

    def warn(self, m: str) -> None:
        self(m, "warn")

    def error(self, m: str) -> None:
        self(m, "error")

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None


def null_log(message: str, level: str = "info") -> None:  # default logger for library calls/tests
    pass
