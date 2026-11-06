"""Error taxonomy. Every pipeline failure is classified so the UI can tell the user
which part failed (transcription vs. processing vs. export) and whether retrying helps."""
from __future__ import annotations


class TakeCutError(Exception):
    kind = "internal"

    def __init__(self, message: str, *, code: str = "error", detail: str = "", retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail
        self.retryable = retryable

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
            "retryable": self.retryable,
        }


class ConfigError(TakeCutError):
    kind = "config"


class InputError(TakeCutError):
    kind = "input"


class TranscriptionError(TakeCutError):
    kind = "transcription"


class NetworkError(TranscriptionError):
    """Remote provider unreachable (DNS, timeout, connection reset)."""

    def __init__(self, message: str, **kw):
        kw.setdefault("code", "network")
        kw.setdefault("retryable", True)
        super().__init__(message, **kw)


class ProcessingError(TakeCutError):
    kind = "processing"


class FFmpegError(ProcessingError):
    def __init__(self, message: str, *, returncode: int | None = None, stderr_tail: str = "", **kw):
        kw.setdefault("code", "ffmpeg")
        kw.setdefault("detail", stderr_tail)
        super().__init__(message, **kw)
        self.returncode = returncode
        self.stderr_tail = stderr_tail


class ExportError(TakeCutError):
    kind = "export"


class Cancelled(TakeCutError):
    kind = "cancelled"

    def __init__(self, message: str = "Cancelado pelo usuário", **kw):
        kw.setdefault("code", "cancelled")
        super().__init__(message, **kw)


def error_to_dict(exc: BaseException) -> dict:
    if isinstance(exc, TakeCutError):
        return exc.to_dict()
    return {
        "kind": "internal",
        "code": type(exc).__name__,
        "message": str(exc) or type(exc).__name__,
        "detail": "",
        "retryable": False,
    }
