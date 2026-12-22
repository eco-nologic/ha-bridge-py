"""Base HTTP request handler: plumbing, management auth, state helpers.

Shared foundation for the bridge's HTTP surface. Holds everything that is
not endpoint-specific: sending responses, parsing JSON bodies, the Basic
auth checks protecting the management surface, the state-file save helpers
and CORS preflight. Endpoint routing lives in the subclasses:
:class:`habridge.management_handler.ManagementHandler` adds the management
endpoints, :class:`habridge.server.HueRequestHandler` the Hue API and the
``do_GET``/``do_POST``/``do_PUT``/``do_DELETE`` routing.

Functions:
    LINK_TIMEOUT_SECONDS: how long the Alexa link window stays open.
    RequestHandler: base request handler (see module docstring).
"""

import base64
import hmac
import json
import os

from http.server import BaseHTTPRequestHandler

from .persistence import (
    check_password,
    save_devices,
    save_scenes,
    save_tokens,
)
from .store import bridge_store

# How long the "Allow link" window stays open (seconds). Alexa pairs within
# seconds, so 240s is generous; then it auto-closes and pairing is refused,
# like a real bridge whose link button timed out. Kept in memory only: the
# default state is always "link disabled", nothing is written to disk.
LINK_TIMEOUT_SECONDS = 240


class RequestHandler(BaseHTTPRequestHandler):
    """Base HTTP handler: response plumbing, management auth, state helpers.

    No routing here — subclasses implement ``do_GET``/``do_POST``/… and the
    endpoints they dispatch to.
    """

    server_version = "habridge-py/1.0"
    protocol_version = "HTTP/1.1"

    # ---- plumbing ---------------------------------------------------------
    def _send(self, code: int, body, content_type: str = "application/json") -> None:
        """Send an HTTP response; dicts/lists are JSON-encoded automatically."""
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        data = body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # Client hung up mid-response (common with keep-alive probes);
            # closing the connection is the correct, exception-free response.
            self.close_connection = True

    def _read_json_body(self) -> dict:
        """Parse the request body as JSON; anything invalid yields {}."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = 0
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # ---- management authentication ---------------------------------------
    def _admin_auth(self):
        """Return the configured admin credentials, or None when auth is off."""
        auth = getattr(self.server, "admin_auth", None)
        if not isinstance(auth, dict):
            return None
        if not str(auth.get("username", "") or ""):
            return None
        return auth

    def _authorized(self) -> bool:
        """True when the request may use the management surface.

        The stored password is a salted hash (``password_hash``); older files
        may still hold clear text (``password``), which is accepted until the
        password is changed once (then it is re-saved hashed).
        """
        auth = self._admin_auth()
        if auth is None:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        user, _, password = decoded.partition(":")
        if not hmac.compare_digest(user, str(auth.get("username", ""))):
            return False
        stored_hash = str(auth.get("password_hash", "") or "")
        if stored_hash:
            return check_password(stored_hash, password)
        return hmac.compare_digest(password, str(auth.get("password", "")))

    def _require_auth(self) -> bool:
        """True when the request may proceed; otherwise answers 401."""
        if self._authorized():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="ha-bridge-py management", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _require_password_changed(self) -> bool:
        """True unless the first-run default password (admin/admin) is still in use.

        While ``must_change`` is set, management actions are refused (403)
        until the user picks a real password — the web UI shows a banner and
        the change endpoint (PUT /api/<user>/admin) itself stays available.
        The Hue API Alexa uses is never affected.
        """
        auth = self._admin_auth()
        if auth is not None and auth.get("must_change"):
            self._send(
                403,
                {"error": "the default admin password must be changed first "
                          "(Settings → Management login)"},
            )
            return False
        return True

    # ---- state persistence helpers ----------------------------------------
    def _scenes_path(self) -> str:
        """Configured scenes.json path, or "" when persistence is off."""
        return str(getattr(self.server, "scenes_path", "") or "")

    def _save_scenes(self) -> None:
        """Persist scenes to disk when a path is configured (no-op otherwise)."""
        path = self._scenes_path()
        if path:
            save_scenes(path, bridge_store)

    def _save_devices(self) -> None:
        """Persist the light inventory to disk when a path is configured."""
        path = str(getattr(self.server, "devices_path", "") or "")
        if path:
            save_devices(path, bridge_store)

    def _save_tokens(self) -> None:
        """Persist the API-token registry when a path is configured."""
        path = str(getattr(self.server, "tokens_path", "") or "")
        if path:
            save_tokens(path, bridge_store.tokens)

    def _state_paths(self) -> dict:
        """Map every state-file name to its configured on-disk path."""
        return {
            "config.json": str(getattr(self.server, "config_path", "") or ""),
            "tokens.json": str(getattr(self.server, "tokens_path", "") or ""),
            "devices.json": str(getattr(self.server, "devices_path", "") or ""),
            "scenes.json": str(getattr(self.server, "scenes_path", "") or ""),
            "domoticz.json": str(getattr(self.server, "domoticz_config_path", "") or ""),
            "admin.json": str(getattr(self.server, "admin_config_path", "") or ""),
        }

    def _backup_dir(self) -> str:
        """Backups live in backups/ next to the state files (cwd fallback)."""
        anchor = (str(getattr(self.server, "devices_path", "") or "")
                  or str(getattr(self.server, "config_path", "") or ""))
        base = os.path.dirname(os.path.abspath(anchor)) if anchor else os.getcwd()
        return os.path.join(base, "backups")

    # ---- CORS ---------------------------------------------------------------
    def do_OPTIONS(self):
        """Answer CORS preflight requests (browsers check before PUT/POST)."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", "0")
        self.end_headers()