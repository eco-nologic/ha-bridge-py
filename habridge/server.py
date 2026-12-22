"""HTTP server exposing the Hue-compatible API (lights, groups, scenes).

Management endpoints (web UI, /status, /logs, /events, /pull, config changes)
can be protected with HTTP Basic auth (admin.json, set from the web UI). The
Hue API surface Alexa uses stays open, exactly like a real Hue bridge on the
LAN. Noteworthy moments (Alexa linking, Domoticz reachability) are pushed to
an in-memory event feed the web UI polls — never written to disk.

Functions:
    HueRequestHandler: request handler for the whole HTTP surface.
        - do_OPTIONS: CORS preflight answers.
        - do_GET: routes GET requests (web UI, status, logs, Hue reads).
        - do_POST: routes POST requests (Alexa pairing, pull, clears, scenes).
        - do_PUT: routes PUT requests (light state, management updates).
        - do_DELETE: deletes a scene.
    make_server: build the threaded HTTP server with defaults set.
"""

import base64
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import backup, hue
from .backend import apply_changes, fire
from .domoticz import sync_devices
from .events import KIND_ALEXA, KIND_DOMOTICZ, KIND_INFO, events
from .logbuffer import buffer as log_buffer
from .models import Scene
from .persistence import (
    check_password,
    save_admin_config,
    save_devices,
    save_domoticz_config,
    save_scenes,
    save_tokens,
)
from .store import bridge_store
from .webui import render_page

log = logging.getLogger("habridge.server")

_API_RE = re.compile(r"^/api/([^/]+)(/.*)?$")
_LIGHT_RE = re.compile(r"^/lights/([^/]+)$")
_STATE_RE = re.compile(r"^/api/([^/]+)/lights/([^/]+)/state$")
_LIGHT_UPDATE_RE = re.compile(r"^/api/([^/]+)/lights/([^/]+)$")
_GROUP_SUB_RE = re.compile(r"^/groups/([^/]+)$")
_SCENE_SUB_RE = re.compile(r"^/scenes/([^/]+)$")
_SCENE_STATE_RE = re.compile(r"^/api/([^/]+)/scenes/([^/]+)/state$")
_GROUP_ACTION_RE = re.compile(r"^/api/([^/]+)/groups/([^/]+)/action$")
_DOMOTICZ_RE = re.compile(r"^/api/([^/]+)/domoticz$")
_ADMIN_RE = re.compile(r"^/api/([^/]+)/admin$")
_SCENE_CREATE_RE = re.compile(r"^/api/([^/]+)/scenes$")
_SCENE_DELETE_RE = re.compile(r"^/api/([^/]+)/scenes/([^/]+)$")
_LINK_RE = re.compile(r"^/api/([^/]+)/link$")

# How long the "Allow link" window stays open (seconds). Alexa pairs within
# seconds, so 240s is generous — then it auto-closes and pairing is refused
# again, like a real bridge whose link button timed out. Kept in memory only:
# the default state is always "link disabled", nothing is written to disk.
LINK_TIMEOUT_SECONDS = 240


class HueRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for the whole bridge surface: Hue API, web UI, management.

    Public HTTP verbs (do_GET/do_POST/do_PUT/do_DELETE/do_OPTIONS) do the
    routing; helpers below them implement each endpoint family.
    """

    server_version = "habridge-py/1.0"
    protocol_version = "HTTP/1.1"

    # ---- helpers ---------------------------------------------------------
    def _send(self, code: int, body, content_type: str = "application/json") -> None:
        """Send an HTTP response; dicts/lists are JSON-encoded automatically."""
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body.encode("utf-8")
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
        """Check the Basic auth header against the configured admin login.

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

    def _require_api_token(self, user: str) -> bool:
        """True when the /api/<token> segment is a known API token.

        API-token authentication (Hue-style): every Hue API call must carry
        a token issued by the bridge — the pre-paired default token or one
        minted when an app pairs through the link window. Management routes
        are exempt (they use Basic auth) and the pairing endpoint itself
        (POST /api) is open by design.
        """
        if bridge_store.token_ok(user):
            return True
        log.warning("rejected Hue API call: unknown token %.8s...", user)
        self._send(
            401,
            [{"error": {"type": 1, "address": user,
                        "description": "unauthorized user, use the bridge API token "
                                       "(press \"Allow link\" in the web UI to pair)"}}],
        )
        return False

    def _visible_lights(self) -> dict:
        """Lights exposed to Alexa; hidden ones stay out of the Hue API."""
        return {lid: l for lid, l in bridge_store.lights.items() if l.exposed}

    # ---- routing ---------------------------------------------------------
    def do_OPTIONS(self):
        """Answer CORS preflight requests (browsers check before PUT/POST)."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        """Route GET requests: bridge description, web UI, status, logs, Hue reads."""
        path = urlparse(self.path).path

        # Bridge description XML — like a real Hue bridge, served without auth.
        if path in ("/description.xml", "/desc.xml"):
            self._send(200, hue.description_xml(), "application/xml")
            return

        if path == "/":
            if not self._require_auth():
                return
            self._send(200, render_page(), "text/html; charset=utf-8")
            return

        if path == "/status":
            if not self._require_auth():
                return
            self._send(200, self._status_payload())
            return

        if path == "/logs":
            if not self._require_auth():
                return
            self._send(200, {"entries": log_buffer.entries()})
            return

        if path == "/events":
            if not self._require_auth():
                return
            self._send(200, {"entries": events.entries()})
            return

        match = _API_RE.match(path)
        if match:
            # API-token auth for Hue reads; the Domoticz-settings read is a
            # management route (Basic auth inside _api_get).
            sub = (match.group(2) or "").rstrip("/")
            if sub != "/domoticz" and not self._require_api_token(match.group(1)):
                return
            self._api_get(match.group(2) or "")
            return

        self._send(404, {"error": "not found"})

    def _status_payload(self) -> dict:
        """Build the full management snapshot shown by the web UI (/status)."""
        rules = getattr(self.server, "rules", []) or []
        cfg = getattr(self.server, "domoticz_cfg", None) or {}
        auth = getattr(self.server, "admin_auth", None) or {}
        link_left = max(0, int(getattr(self.server, "link_until", 0.0) - time.monotonic()))
        return {
            "name": bridge_store.bridge.get("name", "habridge-py"),
            "version": str(getattr(self.server, "version", "") or ""),
            "username": bridge_store.username,
            "link": {
                "open": link_left > 0,
                "seconds_left": link_left,
                "timeout": LINK_TIMEOUT_SECONDS,
            },
            "domoticz": {
                "url": str(cfg.get("url", "") or ""),
                "username": str(cfg.get("username", "") or ""),
                "password_set": bool(cfg.get("password")),
                "alerts": bool(cfg.get("alerts", True)),
            },
            "auth": {
                "username": str(auth.get("username", "") or ""),
                "password_set": bool(auth.get("password")),
                "must_change": bool(auth.get("must_change")),
            },
            "lights": {lid: hue.light_json(l) for lid, l in bridge_store.lights.items()},
            "groups": {
                gid: {
                    "name": g.name,
                    "type": g.group_type,
                    "lights": list(g.lights),
                    "state": hue.group_json(g)["state"],
                }
                for gid, g in bridge_store.groups.items()
            },
            "scenes": {sid: {"name": s.name} for sid, s in bridge_store.scenes.items()},
            "rules": [
                {"name": r.name, "time": r.time, "days": r.days, "scene": r.scene,
                 "actions": sorted(r.actions)}
                for r in rules
            ],
        }

    def _api_get(self, sub: str) -> None:
        """Serve a Hue API GET request for the given path suffix under /api."""
        sub = sub.rstrip("/")

        if sub == "":
            self._send(
                200,
                {
                    "lights": {lid: hue.light_json(l) for lid, l in self._visible_lights().items()},
                    "groups": {gid: hue.group_json(g) for gid, g in bridge_store.groups.items()},
                    "scenes": {sid: hue.scene_json(s) for sid, s in bridge_store.scenes.items()},
                    "config": hue.config_json(bridge_store.bridge),
                },
            )
            return

        if sub == "/config":
            self._send(200, hue.config_json(bridge_store.bridge))
            return

        if sub == "/domoticz":
            if not self._require_auth():
                return
            cfg = getattr(self.server, "domoticz_cfg", None) or {}
            self._send(
                200,
                {
                    "url": str(cfg.get("url", "") or ""),
                    "username": str(cfg.get("username", "") or ""),
                    "password_set": bool(cfg.get("password")),
                    "alerts": bool(cfg.get("alerts", True)),
                },
            )
            return

        if sub == "/lights":
            self._send(200, {lid: hue.light_json(l) for lid, l in self._visible_lights().items()})
            return

        match = _LIGHT_RE.match(sub)
        if match:
            light = bridge_store.lights.get(match.group(1))
            if light and light.exposed:
                self._send(200, hue.light_json(light))
            else:
                self._send(404, {"error": f"light {match.group(1)} not found"})
            return

        if sub == "/groups":
            self._send(200, {gid: hue.group_json(g) for gid, g in bridge_store.groups.items()})
            return

        match = _GROUP_SUB_RE.match(sub)
        if match:
            group = bridge_store.groups.get(match.group(1))
            if group:
                self._send(200, hue.group_json(group))
            else:
                self._send(404, {"error": f"group {match.group(1)} not found"})
            return

        if sub == "/scenes":
            self._send(200, {sid: hue.scene_json(s) for sid, s in bridge_store.scenes.items()})
            return

        match = _SCENE_SUB_RE.match(sub)
        if match:
            scene = bridge_store.scenes.get(match.group(1))
            if scene:
                self._send(200, hue.scene_json(scene))
            else:
                self._send(404, {"error": f"scene {match.group(1)} not found"})
            return

        if sub == "/capabilities":
            self._send(200, {})
            return

        self._send(404, {"error": "not found"})

    def do_POST(self):
        """Route POST requests: Alexa pairing, Domoticz pull, clears, scene create."""
        path = urlparse(self.path).path
        if path == "/api":
            # Emulates "press the link button": mint a fresh API token for
            # the pairing app, but only while the link window is open (web UI
            # "Allow link", which auto-closes after LINK_TIMEOUT_SECONDS).
            # Like a real bridge, pairing is refused when the button has not
            # been "pressed". The devicetype label is kept for the UI/log.
            if time.monotonic() >= getattr(self.server, "link_until", 0.0):
                self._send(
                    403,
                    {"error": 'link disabled — press "Allow link" in the web UI first'},
                )
                return
            body = self._read_json_body()
            label = ""
            if isinstance(body, list) and body and isinstance(body[0], dict):
                label = str(body[0].get("devicetype", "") or "")
            token = bridge_store.issue_token(label)
            self._save_tokens()
            events.emit(KIND_ALEXA, f"App paired ({label or 'unknown'}), new API token issued")
            log.info("issued API token for %s", label or "unknown app")
            self._send(200, [{"success": {"username": token}}])
            return
        if path == "/pull":
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._pull()
            return
        if path == "/logs/clear":
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            log_buffer.clear()
            self._send(200, {"success": "log buffer cleared"})
            return
        if path == "/events/clear":
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            events.clear()
            self._send(200, {"success": "event feed cleared"})
            return
        if path == "/admin/backup":
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._backup()
            return
        if path == "/admin/restore":
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._restore()
            return
        match = _SCENE_CREATE_RE.match(path)
        if match:
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._create_scene(self._read_json_body())
            return
        self._send(404, {"error": "not found"})

    def _pull(self) -> None:
        """Re-sync devices from Domoticz and persist them (web UI button).

        A failure to reach Domoticz is reported in the response (``error``) and
        pushed to the event feed so the UI can show *why* — the bridge keeps
        running from its cache either way.
        """
        cfg = getattr(self.server, "domoticz_cfg", None) or {}
        url = str(cfg.get("url", "") or "")
        if not url:
            self._send(400, {"error": "no domoticz url configured"})
            return

        added, error = sync_devices(
            bridge_store,
            url,
            str(cfg.get("username", "") or ""),
            str(cfg.get("password", "") or ""),
        )
        if error is not None:
            log.warning("Domoticz pull failed: %s", error)
            events.emit(KIND_DOMOTICZ, f"Domoticz unreachable: {error}")
            self._send(200, {"added": 0, "total": len(bridge_store.lights),
                             "saved": False, "error": error})
            return

        self._save_devices()
        events.emit(
            KIND_DOMOTICZ,
            f"Domoticz pull: {added} new device(s), {len(bridge_store.lights)} total",
        )
        self._send(
            200,
            {
                "added": added,
                "total": len(bridge_store.lights),
                "saved": bool(getattr(self.server, "devices_path", "")),
                "error": None,
            },
        )

    def _backup(self) -> None:
        """Create a state backup on disk and send it to the browser.

        The bundle holds every existing state file as embedded text; it is
        also kept in backups/ (oldest pruned) so the file survives the
        download. Management auth applies like for every other route here.
        """
        try:
            bundle = backup.build_bundle(self._state_paths())
            path = backup.save_backup(bundle, self._backup_dir())
        except OSError as exc:
            log.warning("backup failed: %s", exc)
            self._send(500, {"error": f"backup failed: {exc}"})
            return
        filename = os.path.basename(path)
        log.info("backup created: %s (%d file(s))", path, len(bundle["files"]))
        events.emit(KIND_INFO, f"Backup created ({filename})")
        data = json.dumps(bundle, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _restore(self) -> None:
        """Apply an uploaded backup bundle over the state files.

        The raw request body is the backup JSON. After the files are written
        the bridge must restart to pick them up: under systemd the process
        exits shortly after answering (systemd restarts it), otherwise the
        response tells the user to restart manually.
        """
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send(400, {"error": "empty request body (post the backup file)"})
            return
        if length > backup.MAX_BUNDLE_BYTES:
            self._send(413, {"error": "backup file too large"})
            return
        raw = self.rfile.read(length)
        try:
            bundle = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"error": "not a valid JSON backup file"})
            return
        errors = backup.validate_bundle(bundle)
        if errors:
            self._send(400, {"error": "invalid backup: " + "; ".join(errors)})
            return
        try:
            written = backup.apply_bundle(bundle, self._state_paths())
        except OSError as exc:
            log.warning("restore failed: %s", exc)
            self._send(500, {"error": f"restore failed: {exc}"})
            return
        log.info("restore applied: %s", ", ".join(written))
        events.emit(KIND_INFO, f"Backup restored ({len(written)} file(s)) - restarting")
        auto_restart = backup.under_systemd()
        self._send(200, {
            "success": "backup restored",
            "written": written,
            "restart_required": True,
            "restarting": auto_restart,
        })
        if auto_restart:
            # Let the response reach the browser, then exit; systemd
            # (Restart=always) brings the bridge back with the new state.
            threading.Timer(2.0, lambda: os._exit(0)).start()

    def _create_scene(self, body: dict) -> None:
        """Create a scene capturing the current state of all lights."""
        name = str(body.get("name", "") or "").strip()
        if not name:
            self._send(400, {"error": "scene needs a non-empty name"})
            return

        scene_id = "scene-" + uuid.uuid4().hex[:8]
        states = {}
        with bridge_store.lock:
            for lid, light in bridge_store.lights.items():
                entry = {"on": light.state.on, "bri": light.state.bri}
                if light.supports_color:
                    entry.update({"hue": light.state.hue, "sat": light.state.sat, "ct": light.state.ct})
                states[lid] = entry
            scene = Scene(id=scene_id, name=name, states=states)
            bridge_store.scenes[scene_id] = scene

        self._save_scenes()
        self._send(200, {"id": scene_id, "name": name, "success": {f"/scenes/{scene_id}/name": {"value": name}}})

    def do_DELETE(self):
        """Handle scene deletion: DELETE /api/<user>/scenes/<id> (auth required)."""
        path = urlparse(self.path).path
        match = _SCENE_DELETE_RE.match(path)
        if not match:
            self._send(404, {"error": "not found"})
            return
        if not self._require_auth():
            return
        if not self._require_password_changed():
            return
        scene_id = match.group(2)
        with bridge_store.lock:
            if scene_id not in bridge_store.scenes:
                self._send(404, {"error": f"scene {scene_id} not found"})
                return
            del bridge_store.scenes[scene_id]
        self._save_scenes()
        self._send(200, {"success": f"/scenes/{scene_id} was deleted"})

    def do_PUT(self):
        """Route PUT requests: light/group/scene state plus management updates."""
        path = urlparse(self.path).path
        # Always consume the request body so keep-alive connections stay in
        # sync even for routes that ignore it (e.g. scene activation).
        body = self._read_json_body()
        match = _STATE_RE.match(path)
        if match:
            if not self._require_api_token(match.group(1)):
                return
            self._set_state(match.group(2), body)
            return
        match = _LIGHT_UPDATE_RE.match(path)
        if match:
            if not self._require_auth():
                return
            self._update_light(match.group(2), body)
            return
        match = _GROUP_ACTION_RE.match(path)
        if match:
            if not self._require_api_token(match.group(1)):
                return
            self._group_action(match.group(2), body)
            return
        match = _SCENE_STATE_RE.match(path)
        if match:
            if not self._require_auth():
                return
            if not self._require_api_token(match.group(1)):
                return
            self._activate_scene(match.group(2))
            return
        if _DOMOTICZ_RE.match(path):
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._set_domoticz(body)
            return
        if _ADMIN_RE.match(path):
            if not self._require_auth():
                return
            self._set_admin(body)
            return
        if _LINK_RE.match(path):
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._set_link(body)
            return
        self._send(404, {"error": "not found"})

    def _set_domoticz(self, body: dict) -> None:
        """Update Domoticz connection settings live (no restart needed).

        Persisted atomically to ``domoticz.json`` when a path is configured,
        so the values survive restarts. An empty/omitted password keeps the
        current one; the password is never echoed back to clients.
        """
        url = str(body.get("url", "") or "").strip()
        if not url:
            self._send(400, {"error": "url must not be empty"})
            return
        if not url.startswith(("http://", "https://")):
            url = "http://" + url

        cfg = getattr(self.server, "domoticz_cfg", None)
        if not isinstance(cfg, dict):
            cfg = {}
            self.server.domoticz_cfg = cfg
        cfg["url"] = url
        cfg["username"] = str(body.get("username", "") or "")
        password = body.get("password")
        if password:
            cfg["password"] = str(password)
        if "alerts" in body:
            cfg["alerts"] = bool(body.get("alerts"))

        path = str(getattr(self.server, "domoticz_config_path", "") or "")
        saved = False
        if path:
            save_domoticz_config(path, cfg)
            saved = True

        # Keep the error reporter pointed at the (possibly new) connection.
        from . import alerts

        alerts.set_target(cfg)

        events.emit(KIND_DOMOTICZ, f"Domoticz settings updated for {url}")
        self._send(
            200,
            {
                "success": "domoticz settings updated",
                "saved": saved,
                "url": url,
                "username": cfg["username"],
                "password_set": bool(cfg.get("password")),
                "alerts": bool(cfg.get("alerts", True)),
            },
        )

    def _set_admin(self, body: dict) -> None:
        """Set the management-interface login (web UI).

        Empty username disables auth. An omitted password keeps the current
        one. The password is never echoed back to clients.
        """
        username = str(body.get("username", "") or "").strip()
        password = body.get("password")

        auth = getattr(self.server, "admin_auth", None)
        if not isinstance(auth, dict):
            auth = {}
            self.server.admin_auth = auth
        auth["username"] = username
        if not username:
            auth["password"] = ""
            auth.pop("password_hash", None)
        elif password:
            auth["password"] = str(password)
            # Store the new password hashed; save_admin_config writes only
            # the hash to disk (the clear text lives in memory for this
            # session only, e.g. for the first-run default check).
            from .persistence import hash_password

            auth["password_hash"] = hash_password(str(password))
        # Saving any password other than the first-run default clears the
        # "change me" lock (keeping the default password does not — the
        # user must actually pick something else).
        if username and auth.get("must_change") and str(auth.get("password", "")) != "admin":
            auth["must_change"] = False

        path = str(getattr(self.server, "admin_config_path", "") or "")
        saved = False
        if path:
            save_admin_config(path, auth)
            saved = True

        log.info("management login %s", "enabled" if username else "disabled")
        self._send(
            200,
            {
                "success": "management login updated",
                "saved": saved,
                "username": username,
                "password_set": bool(auth.get("password") or auth.get("password_hash")),
                "auth_enabled": bool(username),
            },
        )

    def _set_link(self, body: dict) -> None:
        """Open/close the Alexa link window (web UI Allow/Disable link).

        In memory only: the window always starts closed ("link disabled") and
        auto-expires LINK_TIMEOUT_SECONDS after being allowed. Opening it
        again while open refreshes the countdown. No disk writes.
        """
        if bool(body.get("open")):
            self.server.link_until = time.monotonic() + LINK_TIMEOUT_SECONDS
            left = LINK_TIMEOUT_SECONDS
            events.emit(KIND_ALEXA, f"Link window opened ({LINK_TIMEOUT_SECONDS}s)")
        else:
            self.server.link_until = 0.0
            left = 0
            events.emit(KIND_ALEXA, "Link window disabled")
        log.info("link window %s", "opened" if left else "disabled")
        self._send(
            200,
            {"success": "link updated", "link_open": bool(left), "seconds_left": left},
        )

    def _update_light(self, light_id: str, body: dict) -> None:
        """Rename (Alexa-visible name) and/or toggle Alexa exposure.

        Both are management actions persisted to devices.json when a path is
        configured — the only per-light disk writes in the whole app.
        """
        with bridge_store.lock:
            light = bridge_store.lights.get(light_id)
            if light is None:
                self._send(404, {"error": f"light {light_id} not found"})
                return
            if "name" in body:
                new_name = str(body.get("name", "") or "").strip()
                if not new_name:
                    self._send(400, {"error": "name must be a non-empty string"})
                    return
                light.name_override = new_name
            if "exposed" in body:
                light.exposed = bool(body.get("exposed"))
            if "name" not in body and "exposed" not in body:
                self._send(400, {"error": "nothing to update (send name and/or exposed)"})
                return
            success = {}
            if "name" in body:
                success[f"/lights/{light_id}/name"] = {"value": light.name_override}
            payload = {
                "success": success,
                "name": light.name_override or light.name,
                "source_name": light.name,
                "exposed": light.exposed,
            }

        self._save_devices()
        log.info("light %s updated (%s)", light_id, "exposed" if "exposed" in body else "renamed")
        self._send(200, payload)

    def _set_state(self, light_id: str, body: dict) -> None:
        """Apply a Hue state update to one light and forward it to the backend."""
        with bridge_store.lock:
            light = bridge_store.lights.get(light_id)
            if light is None:
                self._send(404, {"error": f"light {light_id} not found"})
                return
            success, url = apply_changes(light, body)
        # Backend call runs outside the lock so a slow device never blocks others.
        fire(light, url)
        self._send(
            200,
            {"success": {f"/lights/{light_id}/state/{key}": value for key, value in success.items()}},
        )

    def _group_action(self, group_id: str, body: dict) -> None:
        """Apply the same state change to every light in a group."""
        urls = []
        with bridge_store.lock:
            group = bridge_store.groups.get(group_id)
            if group is None:
                self._send(404, {"error": f"group {group_id} not found"})
                return
            for lid in group.lights:
                light = bridge_store.lights.get(lid)
                if light is None:
                    continue
                _, url = apply_changes(light, body)
                if url:
                    urls.append((light, url))
        for light, url in urls:
            fire(light, url)
        self._send(200, {"success": {f"/groups/{group_id}/action": {"action": "ExecutedAction"}}})

    def _activate_scene(self, scene_id: str) -> None:
        """Apply a scene's stored state."""
        urls = []
        with bridge_store.lock:
            scene = bridge_store.scenes.get(scene_id)
            if scene is None:
                self._send(404, {"error": f"scene {scene_id} not found"})
                return
            scene.last_activated = datetime.now().isoformat(timespec="seconds")
            for lid, changes in scene.states.items():
                light = bridge_store.lights.get(lid)
                if light is None:
                    continue
                _, url = apply_changes(light, changes)
                if url:
                    urls.append((light, url))
        for light, url in urls:
            fire(light, url)
        self._send(
            200,
            {"success": {f"/scenes/{scene_id}/state": {"scene": "stored state was applied"}}},
        )


def make_server(address, handler=HueRequestHandler) -> ThreadingHTTPServer:
    """Create the threaded HTTP server with the link window closed by default."""
    httpd = ThreadingHTTPServer(address, handler)
    httpd.daemon_threads = True
    httpd.link_until = 0.0  # Alexa link window closed by default
    return httpd