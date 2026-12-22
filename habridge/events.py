"""In-memory event feed for the web UI (Alexa discovery/link, Domoticz status).

SD-card friendly: events live in RAM only — a bounded ``deque`` that is never
written to disk. The web UI polls ``GET /events`` to show recent activity such
as "Alexa linked" or "Domoticz unreachable: <reason>". Complements the log
buffer: logs are the full debug trail, events are the few noteworthy moments.

Functions:
    EventBuffer: Bounded, thread-safe ring of recent events.
        __init__: Create the bounded deque and its lock.
        emit: Append one timestamped event (never raises).
        entries: Snapshot the current entries as a list.
        clear: Drop all buffered events.
"""

import collections
import threading
from datetime import datetime

# Event kinds the UI colour-codes.
KIND_ALEXA = "alexalink"      # Alexa paired / pressed the link button
KIND_DISCOVERY = "discovery"  # an SSDP discovery probe was answered
KIND_DOMOTICZ = "domoticz"    # pull succeeded or failed
KIND_INFO = "info"            # anything else worth showing


class EventBuffer:
    """A bounded, thread-safe ring of recent events kept in memory."""

    def __init__(self, maxlen: int = 100):
        """Start with an empty ring holding at most ``maxlen`` events."""
        self._entries = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def emit(self, kind: str, message: str) -> None:
        """Append a timestamped event of the given kind; swallow all errors."""
        try:
            entry = {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "kind": kind,
                "message": message,
            }
            with self._lock:
                self._entries.append(entry)
        except Exception:  # noqa: BLE001 - emitting an event must never break the app
            pass

    def entries(self) -> list:
        """Return a snapshot copy of the buffered events."""
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        """Remove all buffered events."""
        with self._lock:
            self._entries.clear()


# Module-level singleton shared by the server, SSDP responder and run.py.
events = EventBuffer()