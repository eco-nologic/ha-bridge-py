"""Management endpoint handlers (the web UI surface, Basic auth protected).

Implements every endpoint the web UI and the migration tooling use: the
/status snapshot, the Domoticz pull, the backup/restore pair, scene
creation, and the live connection/login/link-window updates. No routing
here — :class:`habridge.server.HueRequestHandler` dispatches to these
methods from its ``do_GET``/``do_POST``/``do_PUT`` after the auth checks.

Functions:
    ManagementHandler: management endpoint implementations (one class,
        inheriting :class:`habridge.request_handler.RequestHandler`).
"""

import json
import logging
import os
import threading
import time
import uuid

from . import backup, hue, update
from .domoticz import sync_device_states, sync_devices, sync_scenes
from .events import KIND_ALEXA, KIND_DOMOTICZ, KIND_INFO, events
from .models import Scene
from .persistence import save_admin_config, save_domoticz_config
from .request_handler import LINK_TIMEOUT_SECONDS, RequestHandler
from .store import bridge_store, scene_for_light, scene_light_id, sync_scene_lights

log = logging.getLogger("habridge.management_handler")


class ManagementHandler(RequestHandler):
    """Handler holding the management endpoint implementations.

    Inherits the HTTP plumbing, the Basic-auth checks and the state-file
    helpers from :class:`RequestHandler`; adds the endpoints themselves.
    """

    def _status_payload(self) -> dict:
        """Build the full management snapshot shown by the web UI (/status)."""
        rules = getattr(self.server, "rules", []) or []
        cfg = getattr(self.server, "domoticz_cfg", None) or {}
        auth = getattr(self.server, "admin_auth", None) or {}
        link_left = max(0, int(getattr(self.server, "link_until", 0.0) - time.monotonic()))
        # Scene mirrors are internal plumbing: the web UI presents scenes in
        # the scenes section, and only the Hue API (Alexa) sees the switch
        # devices they stand for.
        mirrors = {scene_light_id(s.id) for s in bridge_store.scenes.values()}
        return {
            "name": bridge_store.bridge.get("name", "habridge-py"),
            "version": str(getattr(self.server, "version", "") or ""),
            "product_version": update.local_version(),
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
            "lights": {
                lid: hue.admin_light_json(l)
                for lid, l in bridge_store.lights.items()
                if lid not in mirrors
            },
            "groups": {
                gid: {
                    "name": g.name,
                    "type": g.group_type,
                    "lights": list(g.lights),
                    "state": hue.group_json(g)["state"],
                }
                for gid, g in bridge_store.groups.items()
            },
            "scenes": {sid: {"name": s.alexa_name, "source_name": s.name,
                             "exposed": s.exposed}
                       for sid, s in bridge_store.scenes.items()},
            "rules": [
                {"name": r.name, "time": r.time, "days": r.days, "scene": r.scene,
                 "actions": sorted(r.actions)}
                for r in rules
            ],
        }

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

        # Scenes travel with the pull: Domoticz keeps the scene plans and
        # applies them itself; the bridge only mirrors them so they can be
        # activated from the web UI, rules and the Hue API.
        scenes_added, scenes_error = sync_scenes(
            bridge_store,
            url,
            str(cfg.get("username", "") or ""),
            str(cfg.get("password", "") or ""),
        )
        if scenes_error is not None:
            log.warning("Domoticz scene pull failed: %s", scenes_error)
        else:
            self._save_scenes()

        # Every scene also exists as a virtual switch light: Alexa's Hue skill
        # never imports Hue scenes as devices, so the switch is what the Echo
        # actually sees ("Alexa, turn on <scene name>").
        sync_scene_lights(bridge_store)

        scene_total = sum(1 for s in bridge_store.scenes.values() if s.command_url)
        message = f"Domoticz pull: {added} new device(s), {len(bridge_store.lights)} total"
        if scenes_added:
            message += f", {scenes_added} new scene(s)"
        events.emit(KIND_DOMOTICZ, message)
        self._send(
            200,
            {
                "added": added,
                "total": len(bridge_store.lights),
                "scenes": scene_total,
                "scenes_added": scenes_added,
                "saved": bool(getattr(self.server, "devices_path", "")),
                "error": None,
            },
        )

    def _sync_states(self) -> None:
        """Refresh every light's real state from Domoticz (POST /sync-states).

        The web UI fires this once, right after an admin login, so the
        toggles - and the Alexa state mirrored from them - carry the real
        loads instead of the last command the bridge happened to send.
        """
        cfg = getattr(self.server, "domoticz_cfg", None) or {}
        url = str(cfg.get("url", "") or "")
        if not url:
            self._send(200, {"synced": 0, "error": "no domoticz url configured"})
            return
        synced, error = sync_device_states(
            bridge_store,
            url,
            str(cfg.get("username", "") or ""),
            str(cfg.get("password", "") or ""),
        )
        if error is not None:
            log.warning("State sync failed: %s", error)
            self._send(200, {"synced": 0, "error": error})
            return
        events.emit(KIND_DOMOTICZ, f"Login state sync: {synced} device(s) refreshed")
        self._send(200, {"synced": synced})

    def _upgrade(self) -> None:
        """Compare the installed version with the repo; update + restart.

        The report (``ok``/``message``/``local``/``remote``/``updated``) goes
        back to the web UI button; expected failures (the Pi often has no
        internet route) are reported, not raised. On success the service
        restarts a moment after the reply flushes, so the UI polls /status
        until the bridge is back on the new code.
        """
        cfg = getattr(self.server, "update_cfg", None) or {}
        report = update.perform_upgrade(
            version_url=str(cfg.get("version_url") or update.VERSION_URL),
            archive_url=str(cfg.get("archive_url") or update.ARCHIVE_URL),
        )
        events.emit(KIND_INFO, f"Upgrade: {report['message']}")
        log.info("upgrade: %s", report["message"])
        self._send(200, report)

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

        # The new scene gets its virtual switch light right away.
        sync_scene_lights(bridge_store)
        self._save_scenes()
        self._send(200, {"id": scene_id, "name": name, "success": {f"/scenes/{scene_id}/name": {"value": name}}})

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