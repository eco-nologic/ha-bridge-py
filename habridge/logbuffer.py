"""In-memory log ring buffer for the web UI log viewer.

SD-card friendly: log entries live in RAM only (bounded ``deque``) — nothing
is ever written to disk for logging purposes. The web UI polls ``GET /logs``
to display recent activity; console output is unaffected.

Functions:
    LogBuffer: logging.Handler keeping the last ``maxlen`` entries in RAM.
        __init__: Start with an empty bounded deque and its lock.
        emit: Store one formatted LogRecord (never raises).
        entries: Snapshot the current entries as a list.
        clear: Drop all buffered entries.
    install: Attach the shared buffer to a logger tree (idempotent).
"""

import collections
import logging
import threading
from datetime import datetime


class LogBuffer(logging.Handler):
    """A ``logging.Handler`` keeping the last ``maxlen`` entries in memory."""

    def __init__(self, maxlen: int = 500):
        """Start empty, buffering at most ``maxlen`` INFO+ records."""
        super().__init__(level=logging.INFO)
        self._entries = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        """Format a log record into the buffer; swallow all errors."""
        try:
            entry = {
                "time": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            }
            with self._lock:
                self._entries.append(entry)
        except Exception:  # noqa: BLE001 - logging must never break the app
            pass

    def entries(self) -> list:
        """Return a snapshot copy of the buffered entries."""
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        """Remove all buffered entries."""
        with self._lock:
            self._entries.clear()


buffer = LogBuffer()


def install(logger_name: str = "habridge") -> LogBuffer:
    """Attach the shared buffer to a logger tree (idempotent)."""
    target = logging.getLogger(logger_name)
    if not any(isinstance(handler, LogBuffer) for handler in target.handlers):
        target.addHandler(buffer)
    return buffer