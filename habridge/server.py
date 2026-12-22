"""HTTP server exposing the Hue-compatible API (lights, groups, scenes).

Management endpoints (web UI, /status, /logs, /events, /pull, config changes)
can be protected with HTTP Basic auth (admin.json, set from the web UI). The
Hue API surface Alexa uses stays open, like a real Hue bridge on the LAN.

Handler inheritance (one class per file):
    RequestHandler (habridge.request_handler)
        HTTP plumbing, management Basic auth, state-file helpers, CORS.
    ManagementHandler (habridge.management_handler)
        management endpoints: /status, pull, backup/restore, scenes,
        connection/login/link-window updates.
    HueRequestHandler (this module)
        the Hue API itself plus all ``do_GET``/``do_POST``/``do_PUT``/
        ``do_DELETE`` routing, and ``make_server``.

Functions:
    HueRequestHandler: request handler for the whole HTTP surface.
        - do_GET: routes GET requests (web UI, status, logs, Hue reads).
        - do_POST: routes POST requests (Alexa pairing, pull, clears, scenes).
        - do_PUT: routes PUT requests (light state, management updates).
        - do_DELETE: deletes a scene.
    make_server: build the threaded HTTP server with defaults set.
"""

import logging
import os
import re
import time
from datetime import datetime
from http.server import ThreadingHTTPServer
from urllib.parse import urlparse

from . import hue
from .backend import apply_changes, fire, fire_url
from .events import KIND_ALEXA, events
from .logbuffer import buffer as log_buffer
from .management_handler import ManagementHandler
from .request_handler import LINK_TIMEOUT_SECONDS
from .store import bridge_store, scene_for_light, sync_scene_lights
from .webui import render_page

log = logging.getLogger("habridge.server")

# iconList artwork referenced by description.xml (the same PNGs the old
# Java bridge and real Hue bridges serve; extracted from the Java jar).
_STATIC_FILES = {
    "/hue_logo_0.png": ("hue_logo_0.png", "image/png"),
    "/hue_logo_3.png": ("hue_logo_3.png", "image/png"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
}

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
_SCENE_UPDATE_RE = re.compile(r"^/api/([^/]+)/scenes/([^/]+)$")
_LINK_RE = re.compile(r"^/api/([^/]+)/link$")


class HueRequestHandler(ManagementHandler):
    """The full bridge HTTP surface: Hue API routing + every endpoint.

    Public HTTP verbs route here; the management endpoint implementations
    come from :class:`ManagementHandler`, the plumbing and auth from
    :class:`~habridge.request_handler.RequestHandler`.
    """

    # ---- Hue API helpers ---------------------------------------------------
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

    def _visible_scenes(self) -> dict:
        """Scenes exposed to Alexa; hidden ones stay out of the Hue API."""
        return {sid: s for sid, s in bridge_store.scenes.items() if s.exposed}

    # ---- routing -----------------------------------------------------------
    def do_GET(self):
        """Route GET requests: bridge description, web UI, status, logs, Hue reads."""
        path = urlparse(self.path).path

        # Bridge description XML — like a real Hue bridge, served without auth.
        if path in ("/description.xml", "/desc.xml"):
            self._send(200, hue.description_xml(), "application/xml; charset=utf-8")
            return

        # iconList artwork and favicon — served like on a real bridge.
        if path in _STATIC_FILES:
            fname, ctype = _STATIC_FILES[path]
            asset = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", fname)
            try:
                with open(asset, "rb") as fh:
                    self._send(200, fh.read(), ctype)
            except OSError:
                self._send(404, {"error": "not found"})
            return

        if path in ("/", "/index.html"):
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

    def _api_get(self, sub: str) -> None:
        """Serve a Hue API GET request for the given path suffix under /api."""
        sub = sub.rstrip("/")

        if sub == "":
            self._send(
                200,
                {
                    "lights": {hue.public_light_id(lid): hue.light_json(l) for lid, l in self._visible_lights().items()},
                    "groups": {gid: hue.group_json(g) for gid, g in bridge_store.groups.items()},
                    "scenes": {sid: hue.scene_json(s) for sid, s in self._visible_scenes().items()},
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
            self._send(200, {hue.public_light_id(lid): hue.light_json(l) for lid, l in self._visible_lights().items()})
            return

        match = _LIGHT_RE.match(sub)
        if match:
            key = hue.resolve_light_id(match.group(1))
            light = bridge_store.lights.get(key) if key else None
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
            self._send(200, {sid: hue.scene_json(s) for sid, s in self._visible_scenes().items()})
            return

        match = _SCENE_SUB_RE.match(sub)
        if match:
            scene = bridge_store.scenes.get(match.group(1))
            if scene and scene.exposed:
                self._send(200, hue.scene_json(scene))
            else:
                self._send(404, {"error": f"scene {match.group(1)} not found"})
            return

        if sub == "/capabilities":
            self._send(200, {})
            return

        self._send(404, {"error": "not found"})

    def do_POST(self):
        """Route POST requests: Alexa pairing, Domoticz pull, clears, scenes."""
        path = urlparse(self.path).path
        if path == "/api":
            # Emulates "press the link button": mint a fresh API token for
            # the pairing app, but only while the link window is open (web UI
            # "Allow link", which auto-closes after LINK_TIMEOUT_SECONDS).
            # Like a real bridge, pairing is refused when the button has not
            # been "pressed". The devicetype label is kept for the UI/log.
            if time.monotonic() >= getattr(self.server, "link_until", 0.0):
                # Same shape the real bridge (and the old Java ha-bridge)
                # returns: HTTP 200 carrying Hue error type 101.
                self._send(
                    200,
                    [{"error": {"type": 101, "address": "/",
                                "description": "link button not pressed"}}],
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
        if path == "/sync-states":
            # One-shot refresh of the real device states, fired by the web UI
            # right after an admin login (see _sync_states).
            if not self._require_auth():
                return
            self._sync_states()
            return
        if path == "/upgrade":
            if not self._require_auth():
                return
            if not self._require_password_changed():
                return
            self._upgrade()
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
        # The scene's virtual switch light goes with it.
        sync_scene_lights(bridge_store)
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
        match = _SCENE_UPDATE_RE.match(path)
        if match:
            if not self._require_auth():
                return
            self._update_scene(match.group(2), body)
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

    # ---- Hue API endpoint implementations ----------------------------------
    def _update_light(self, light_id: str, body: dict) -> None:
        """Rename (Alexa-visible name) and/or toggle Alexa exposure.

        Both are management actions persisted to devices.json when a path is
        configured — the only per-light disk writes in the whole app.
        """
        store_key = hue.resolve_light_id(light_id)
        scene = None
        with bridge_store.lock:
            light = bridge_store.lights.get(store_key) if store_key else None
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
            # Scene switches mirror their scene: the scene stays the single
            # source of truth, so the rename/exposure survives restarts and
            # shows up in the scenes list too.
            scene = scene_for_light(bridge_store, store_key) if store_key else None
            if scene is not None:
                if "name" in body:
                    scene.name_override = light.name_override
                if "exposed" in body:
                    scene.exposed = light.exposed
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
        if scene is not None:
            self._save_scenes()
        log.info("light %s updated (%s)", light_id, "exposed" if "exposed" in body else "renamed")
        self._send(200, payload)

    def _update_scene(self, scene_id: str, body: dict) -> None:
        """Rename for Alexa (name override) and/or toggle exposure.

        Both are management actions persisted to scenes.json when a path is
        configured. Hidden scenes stay out of the Hue API listings — like
        hidden lights — but the web UI keeps showing them and activation
        still works.
        """
        with bridge_store.lock:
            scene = bridge_store.scenes.get(scene_id)
            if scene is None:
                self._send(404, {"error": f"scene {scene_id} not found"})
                return
            if "name" in body:
                new_name = str(body.get("name", "") or "").strip()
                if not new_name:
                    self._send(400, {"error": "name must be a non-empty string"})
                    return
                scene.name_override = new_name
            if "exposed" in body:
                scene.exposed = bool(body.get("exposed"))
            if "name" not in body and "exposed" not in body:
                self._send(400, {"error": "nothing to update (send name and/or exposed)"})
                return
            success = {}
            if "name" in body:
                success[f"/scenes/{scene_id}/name"] = {"value": scene.name_override}
            payload = {
                "success": success,
                "id": scene.id,
                "name": scene.alexa_name,
                "source_name": scene.name,
                "exposed": scene.exposed,
            }
        # Keep the mirrored switch light (name, exposure) in sync.
        sync_scene_lights(bridge_store)
        self._save_scenes()
        log.info("scene %s updated (%s)", scene_id,
                 "name+exposed" if ("name" in body and "exposed" in body)
                 else ("exposed" if "exposed" in body else "renamed"))
        self._send(200, payload)

    def _set_state(self, light_id: str, body: dict) -> None:
        """Apply a Hue state update to one light and forward it to the backend."""
        store_key = hue.resolve_light_id(light_id)
        with bridge_store.lock:
            light = bridge_store.lights.get(store_key) if store_key else None
            if light is None:
                self._send(404, {"error": f"light {light_id} not found"})
                return
            # A bridge-native scene switch has no command URL: turning it on
            # applies the scene's captured states light by light, exactly like
            # scene activation. Domoticz scene switches carry their switchscene
            # command in on_url and take the normal path below.
            scene = scene_for_light(bridge_store, store_key) if store_key else None
            member_urls = []
            if scene is not None and not scene.command_url and body.get("on"):
                for lid, changes in scene.states.items():
                    member = bridge_store.lights.get(lid)
                    if member is None:
                        continue
                    _, member_url = apply_changes(member, changes)
                    if member_url:
                        member_urls.append((member, member_url))
                light.state.on = True
                success = {"on": {"value": True}}
                url = None
            else:
                success, url = apply_changes(light, body)
        # Backend calls run outside the lock so a slow device never blocks others.
        for member, member_url in member_urls:
            fire(member, member_url)
        fire(light, url)
        # Real Hue (and the old Java bridge) answer with an array of
        # single-key success objects carrying raw values — one per attribute.
        self._send(
            200,
            [
                {
                    "success": {
                        f"/lights/{light_id}/state/{key}": (
                            value["value"] if isinstance(value, dict) and "value" in value else value
                        )
                    }
                }
                for key, value in success.items()
            ],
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
        """Apply a scene: its Domoticz command, or its stored state per light."""
        urls = []
        command_url = ""
        command_headers = {}
        with bridge_store.lock:
            scene = bridge_store.scenes.get(scene_id)
            if scene is None:
                self._send(404, {"error": f"scene {scene_id} not found"})
                return
            scene.last_activated = datetime.now().isoformat(timespec="seconds")
            command_url = scene.command_url
            command_headers = scene.command_headers
            if not command_url:
                for lid, changes in scene.states.items():
                    light = bridge_store.lights.get(lid)
                    if light is None:
                        continue
                    _, url = apply_changes(light, changes)
                    if url:
                        urls.append((light, url))
        if command_url:
            # Domoticz-managed scene: Domoticz applies its own plan.
            fire_url(command_url, command_headers)
        else:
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