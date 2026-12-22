"""Best-effort error reporting to Domoticz (SD-friendly, in-memory only).

Two channels, both plain ``json.htm`` commands that work on any supported
Domoticz version:

* ``addlogmessage`` (level=4) — the message shows up in Domoticz
  *Setup → Log* as an Error entry;
* ``sendnotification`` — pushed to every notification subsystem configured
  in Domoticz (Pushover, mobile apps, ...; optional — failures here are
  ignored as long as the log entry went through).

Note: this is for errors *other than* "Domoticz is unreachable" — when
Domoticz itself is down there is nowhere to report. Callers should report
backend command failures, unexpected exceptions, save errors, etc.

The target (url/username/password) and the enabled flag come from the
Domoticz connection settings; repeated identical messages are throttled
(one per key per :data:`THROTTLE_SECONDS`) so a flapping device cannot
spam Domoticz or its notifications.

Functions:
    set_target: Store the Domoticz connection settings to report against.
    enabled: True when a URL is set and alerts are not disabled.
    _send: Fire one ``json.htm`` command at Domoticz.
    report: Send a throttled message (log entry + notifications).
"""

import logging
import threading
import time
import urllib.request

from .domoticz import _auth_headers, _describe_exc, _json_url

log = logging.getLogger("habridge.alerts")

# Identical messages are reported at most once per window.
THROTTLE_SECONDS = 600.0
_MAX_KEYS = 64  # cap the throttle table so it cannot grow without bound

_target = {}  # domoticz connection settings (url/username/password/alerts)
_sent_at = {}  # throttle key -> monotonic deadline start
_lock = threading.Lock()


def set_target(cfg) -> None:
    """Point the reporter at a Domoticz connection (dict of settings)."""
    global _target
    _target = dict(cfg or {})


def enabled() -> bool:
    """True when a Domoticz URL is configured and alerts are not disabled."""
    return bool(str(_target.get("url", "") or "")) and bool(_target.get("alerts", True))


def _send(params: dict) -> None:
    """Fire one ``json.htm`` command at the configured Domoticz; raises on failure."""
    headers = _auth_headers(
        str(_target.get("username", "") or ""),
        str(_target.get("password", "") or ""),
    )
    req = urllib.request.Request(_json_url(str(_target["url"]), params), headers=headers)
    with urllib.request.urlopen(req, timeout=5):
        pass


def report(message: str, key: str = None, force: bool = False) -> str:
    """Send ``message`` to Domoticz (log + notification subsystems).

    Returns ``""`` on success or when throttled; otherwise a short reason
    string (never raises — reporting must not break the bridge).
    """
    if not enabled():
        return ""

    key = message if key is None else key
    if not force:
        with _lock:
            now = time.monotonic()
            if now < _sent_at.get(key, 0.0):
                return ""  # throttled
            _sent_at[key] = now + THROTTLE_SECONDS
            if len(_sent_at) > _MAX_KEYS:
                # Table full: drop every entry whose throttle window has passed.
                for old in [k for k, t in _sent_at.items() if now >= t]:
                    _sent_at.pop(old, None)

    try:
        _send({"type": "command", "param": "addlogmessage",
               "message": f"ha-bridge-py: {message}", "level": 4})
    except Exception as exc:  # noqa: BLE001 - reporting must never crash the bridge
        return _describe_exc(exc)
    try:
        _send({"type": "command", "param": "sendnotification",
               "subject": "ha-bridge-py", "body": message})
    except Exception:  # noqa: BLE001 - notification subsystems are optional
        pass
    log.info("alert reported to domoticz: %s", message)
    return ""