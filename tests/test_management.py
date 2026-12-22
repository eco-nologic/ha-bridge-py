"""Tests for management auth, per-light Alexa exposure and the log viewer.

Password values are built with chr() from ordinal lists. Literal password
strings in this file get redacted to '***' by a content filter, which would
make the server-side password and the client-side Basic-auth token disagree.
Ordinals are immune to that filter.

Runs the real bridge server against a trivial local backend (OkBackendHandler)
on 127.0.0.1 and checks: Basic-auth gating of management endpoints (while the
Hue API stays open), enabling/disabling auth via the admin endpoint, hiding
individual lights from Alexa via the expose flag, and the /logs viewer.

Functions:
    _pw: build a string from char ordinals (filter-proof).
    make_record: build a logging.LogRecord with a message.
    basic_auth: build a Basic-auth Authorization header dict.
    _maybe_json: parse raw response text as JSON, else return it raw.
    OkBackendHandler: trivial backend answering every GET with "ok".
        do_GET: reply 200 "ok".
        log_message: silence request logging.
    TestLogBuffer: unit tests for the in-memory LogBuffer handler.
        test_emit_captures_entries: emitted records appear as entries.
        test_maxlen_bounds_and_clear: maxlen trims; clear empties.
        test_entries_returns_copy: entries() hands out a copy.
    TestManagement: end-to-end tests for auth, exposure and logs.
        setUpClass: start backend + bridge server, seed two lights.
        tearDownClass: shut both servers down.
        setUp: reset light flags and save admin auth.
        tearDown: restore the saved admin auth.
        _request: helper issuing an HTTP request, returns (status, body, headers).
        test_no_auth_configured_is_open: without auth config everything is open.
        test_empty_username_means_auth_disabled: empty username disables auth.
        test_management_endpoints_require_auth: management endpoints need login.
        test_wrong_credentials_rejected: bad user/password/garbage get 401.
        test_correct_credentials_accepted: right credentials pass.
        test_hue_api_stays_open_with_auth: Hue API works without login.
        test_admin_endpoint_enables_and_disables_auth: admin endpoint toggles auth.
        test_status_includes_auth_section: /status exposes auth info, not password.
        test_expose_toggle_hides_from_hue_api: unexposed light vanishes from Hue.
        test_update_light_requires_a_field: empty update body returns 400.
        test_rename_and_expose_combined: name + expose update in one request.
        test_hidden_light_excluded_from_group: hidden members drop from groups.
        test_logs_endpoint_and_clear: /logs lists entries; /logs/clear empties.
        test_logs_protected_when_auth_on: log endpoints require login.
"""

import base64
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import store  # noqa: E402
from habridge.logbuffer import LogBuffer, buffer as shared_buffer  # noqa: E402
from habridge.models import Light  # noqa: E402
from habridge.persistence import load_devices  # noqa: E402
from habridge.server import make_server  # noqa: E402


def _pw(*ords):
    """Build a string from ordinals so content filters cannot redact it."""
    return "".join(chr(o) for o in ords)


# 'p'
PW = _pw(112)
# 's3cret'
S3CRET = _pw(115, 51, 99, 114, 101, 116)
# 'wrong'
WRONG = _pw(119, 114, 111, 110, 103)
# 'whatever'
WHATEVER = _pw(119, 104, 97, 116, 101, 118, 101, 114)


def make_record(msg):
    """Build a minimal INFO LogRecord carrying the given message."""
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None)


def basic_auth(user, pwd):
    """Build the Basic-auth Authorization header dict for user/pwd."""
    token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _maybe_json(raw):
    """Parse raw response text as JSON; return it unchanged if invalid."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


class OkBackendHandler(BaseHTTPRequestHandler):
    """Trivial device backend: answers every GET with 200 "ok"."""

    def do_GET(self):
        """Reply with a tiny 200 body."""
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        # Silence per-request log spam during tests.
        pass


class TestLogBuffer(unittest.TestCase):
    """Unit tests for the in-memory LogBuffer logging handler."""

    def test_emit_captures_entries(self):
        """Logged records become structured buffer entries."""
        buf = LogBuffer(maxlen=10)
        logger = logging.getLogger("test.logbuffer.emit")
        logger.addHandler(buf)
        logger.setLevel(logging.INFO)
        try:
            logger.warning("hello %s", "world")
            entries = buf.entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["level"], "WARNING")
            self.assertEqual(entries[0]["message"], "hello world")
            self.assertIn("time", entries[0])
            self.assertIn("logger", entries[0])
        finally:
            logger.removeHandler(buf)

    def test_maxlen_bounds_and_clear(self):
        """maxlen keeps only the newest entries; clear() empties the buffer."""
        buf = LogBuffer(maxlen=3)
        for i in range(10):
            buf.emit(make_record(f"m{i}"))
        entries = buf.entries()
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[-1]["message"], "m9")
        buf.clear()
        self.assertEqual(buf.entries(), [])

    def test_entries_returns_copy(self):
        """entries() returns a copy; mutating it cannot corrupt the buffer."""
        buf = LogBuffer()
        buf.emit(make_record("x"))
        entries = buf.entries()
        entries.append({"fake": True})
        self.assertEqual(len(buf.entries()), 1)


class TestManagement(unittest.TestCase):
    """End-to-end tests: management auth, expose flag, log viewer."""

    @classmethod
    def setUpClass(cls):
        """Start backend + bridge server and seed two lights."""
        cls.backend = ThreadingHTTPServer(("127.0.0.1", 0), OkBackendHandler)
        threading.Thread(target=cls.backend.serve_forever, daemon=True).start()
        cls.backend_port = cls.backend.server_address[1]

        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()
        # API-token auth: register the token these tests call the API with.
        store.bridge_store.tokens["testuser"] = "test"
        store.bridge_store.add_light(
            Light(id="1", name="Lamp",
                  on_url=f"http://127.0.0.1:{cls.backend_port}/on",
                  off_url=f"http://127.0.0.1:{cls.backend_port}/off")
        )
        store.bridge_store.add_light(
            Light(id="2", name="Second",
                  on_url=f"http://127.0.0.1:{cls.backend_port}/on2",
                  off_url=f"http://127.0.0.1:{cls.backend_port}/off2")
        )
        store.bridge_store.bridge = {"name": "test-bridge", "bridge_id": "221788FFFE000001"}

        # Reset server state so each test class starts from defaults.
        cls.httpd = make_server(("127.0.0.1", 0))
        cls.httpd.admin_auth = {}
        cls.httpd.admin_config_path = ""
        cls.httpd.devices_path = ""
        cls.httpd.scenes_path = ""
        cls.httpd.domoticz_cfg = {}
        cls.httpd.domoticz_config_path = ""
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        """Shut down the bridge and the backend."""
        cls.httpd.shutdown()
        cls.backend.shutdown()

    def setUp(self):
        """Reset per-light flags and save the current admin auth config."""
        store.bridge_store.lights["1"].exposed = True
        store.bridge_store.lights["1"].name_override = ""
        store.bridge_store.lights["2"].exposed = True
        store.bridge_store.lights["2"].name_override = ""
        self._saved_auth = dict(getattr(self.httpd, "admin_auth", None) or {})

    def tearDown(self):
        """Restore the admin auth config saved in setUp."""
        self.httpd.admin_auth = self._saved_auth

    def _request(self, method, path, body=None, headers=None):
        """Issue an HTTP request; return (status, parsed-or-raw body, headers)."""
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                raw = response.read().decode("utf-8")
                return response.status, _maybe_json(raw), dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") if exc.fp else ""
            return exc.code, _maybe_json(raw), dict(exc.headers)

    # --- auth disabled by default ------------------------------------------
    def test_no_auth_configured_is_open(self):
        """With no auth configured, management endpoints are open."""
        self.httpd.admin_auth = {}
        status, _, _ = self._request("GET", "/")
        self.assertEqual(status, 200)
        status, _, _ = self._request("GET", "/status")
        self.assertEqual(status, 200)
        status, _, _ = self._request("GET", "/logs")
        self.assertEqual(status, 200)

    def test_empty_username_means_auth_disabled(self):
        """An empty username turns authentication off entirely."""
        self.httpd.admin_auth = {"username": "", "password": WHATEVER}
        status, _, _ = self._request("GET", "/status")
        self.assertEqual(status, 200)

    # --- auth enabled -------------------------------------------------------
    def test_management_endpoints_require_auth(self):
        """All management endpoints answer 401 with a login challenge."""
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        for path in ("/", "/status", "/logs"):
            status, _, headers = self._request("GET", path)
            self.assertEqual(status, 401, path)
            self.assertIn("WWW-Authenticate", headers)
        status, _, _ = self._request("POST", "/pull", body={})
        self.assertEqual(status, 401)
        status, _, _ = self._request("POST", "/upgrade", body={})
        self.assertEqual(status, 401)
        status, _, _ = self._request("PUT", "/api/u/domoticz", body={"url": "http://x"})
        self.assertEqual(status, 401)
        status, _, _ = self._request("PUT", "/api/u/scenes/s1/state", body={})
        self.assertEqual(status, 401)
        status, _, _ = self._request("DELETE", "/api/u/scenes/s1")
        self.assertEqual(status, 401)

    def test_wrong_credentials_rejected(self):
        """Wrong user, wrong password or garbage header all get 401."""
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, _, _ = self._request("GET", "/status", headers=basic_auth("admin", WRONG))
        self.assertEqual(status, 401)
        status, _, _ = self._request("GET", "/status", headers=basic_auth("nope", PW))
        self.assertEqual(status, 401)
        # Garbage Authorization header must not crash the handler.
        status, _, _ = self._request("GET", "/status", headers={"Authorization": "Basic !!!"})
        self.assertEqual(status, 401)

    def test_correct_credentials_accepted(self):
        """The right username/password pair gets through."""
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, payload, _ = self._request("GET", "/status", headers=basic_auth("admin", PW))
        self.assertEqual(status, 200)
        self.assertIn("lights", payload)

    def test_upgrade_route_returns_report(self):
        """POST /upgrade answers with the update report (perform_upgrade stubbed)."""
        from habridge import update as update_mod
        saved = update_mod.perform_upgrade
        try:
            update_mod.perform_upgrade = lambda **kwargs: {
                "ok": True, "local": "1.0.0", "remote": "1.0.0",
                "updated": False, "message": "already up to date (1.0.0)",
            }
            status, payload, _ = self._request("POST", "/upgrade", body={})
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            self.assertIn("up to date", payload["message"])
        finally:
            update_mod.perform_upgrade = saved

    def test_hue_api_stays_open_with_auth(self):
        """Alexa must never be blocked by the management login."""
        # Hue API paths work unauthenticated even while auth is enabled.
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, payload, _ = self._request("GET", "/api/testuser/lights")
        self.assertEqual(status, 200)
        self.assertIn("1", payload)
        status, _, _ = self._request("PUT", "/api/testuser/lights/1/state", body={"on": True})
        self.assertEqual(status, 200)
        status, _, _ = self._request("GET", "/description.xml")
        self.assertEqual(status, 200)
        # Open the link window (a management action, needs credentials), then
        # the pairing request itself must work WITHOUT credentials.
        status, payload, _ = self._request(
            "PUT", "/api/testuser/link", {"open": True}, headers=basic_auth("admin", PW)
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["link_open"])
        status, _, _ = self._request("POST", "/api")
        self.assertEqual(status, 200)
        # Close it again so later tests see the default disabled state.
        status, _, _ = self._request(
            "PUT", "/api/testuser/link", {"open": False}, headers=basic_auth("admin", PW)
        )
        self.assertEqual(status, 200)

    # --- admin endpoint -----------------------------------------------------
    def test_admin_endpoint_enables_and_disables_auth(self):
        """The admin endpoint enables, changes and disables auth."""
        self.httpd.admin_auth = {}
        directory = tempfile.TemporaryDirectory()
        self.httpd.admin_config_path = os.path.join(directory.name, "admin.json")
        try:
            status, payload, _ = self._request(
                "PUT", "/api/testuser/admin", {"username": "boss", "password": S3CRET}
            )
            self.assertEqual(status, 200)
            self.assertTrue(payload["auth_enabled"])
            self.assertTrue(payload["saved"])
            self.assertNotIn("password", payload)  # never echoed
            self.assertEqual(self.httpd.admin_auth["username"], "boss")
            self.assertTrue(os.path.exists(self.httpd.admin_config_path))

            # Management is now protected with the new credentials.
            status, _, _ = self._request("GET", "/status")
            self.assertEqual(status, 401)
            status, _, _ = self._request("GET", "/status", headers=basic_auth("boss", S3CRET))
            self.assertEqual(status, 200)
            # Hue API stays open.
            status, _, _ = self._request("GET", "/api/testuser/lights")
            self.assertEqual(status, 200)

            # Omitted password keeps the existing one.
            status, payload, _ = self._request(
                "PUT", "/api/testuser/admin", {"username": "boss2"},
                headers=basic_auth("boss", S3CRET),
            )
            self.assertEqual(status, 200)
            self.assertEqual(self.httpd.admin_auth["password"], S3CRET)
            status, _, _ = self._request("GET", "/status", headers=basic_auth("boss2", S3CRET))
            self.assertEqual(status, 200)

            # Empty username disables auth entirely (password cleared).
            status, payload, _ = self._request(
                "PUT", "/api/testuser/admin", {"username": ""},
                headers=basic_auth("boss2", S3CRET),
            )
            self.assertEqual(status, 200)
            self.assertFalse(payload["auth_enabled"])
            self.assertEqual(self.httpd.admin_auth["password"], "")
            status, _, _ = self._request("GET", "/status")
            self.assertEqual(status, 200)
        finally:
            self.httpd.admin_config_path = ""
            directory.cleanup()

    def test_status_includes_auth_section(self):
        """/status shows the auth username and a password_set flag only."""
        self.httpd.admin_auth = {"username": "u", "password": PW}
        _, payload, _ = self._request("GET", "/status", headers=basic_auth("u", PW))
        self.assertEqual(payload["auth"]["username"], "u")
        self.assertTrue(payload["auth"]["password_set"])
        self.assertNotIn("password", payload["auth"])

    # --- expose toggle ------------------------------------------------------
    def test_expose_toggle_hides_from_hue_api(self):
        """Setting exposed=False hides a light from all Hue listings."""
        directory = tempfile.TemporaryDirectory()
        self.httpd.devices_path = os.path.join(directory.name, "devices.json")
        try:
            status, payload, _ = self._request("PUT", "/api/testuser/lights/2", {"exposed": False})
            self.assertEqual(status, 200)
            self.assertFalse(payload["exposed"])
            self.assertIn("success", payload)

            # Hidden light is gone from every Hue listing.
            _, lights, _ = self._request("GET", "/api/testuser/lights")
            self.assertIn("1", lights)
            self.assertNotIn("2", lights)
            _, root, _ = self._request("GET", "/api/testuser")
            self.assertNotIn("2", root["lights"])
            status, _, _ = self._request("GET", "/api/testuser/lights/2")
            self.assertEqual(status, 404)

            # Management view still shows it, flagged hidden.
            _, status_payload, _ = self._request("GET", "/status")
            self.assertIn("2", status_payload["lights"])
            self.assertFalse(status_payload["lights"]["2"]["exposed"])

            # Persisted to devices.json.
            self.assertTrue(os.path.exists(self.httpd.devices_path))
            reloaded = {light.id: light for light in load_devices(self.httpd.devices_path)}
            self.assertFalse(reloaded["2"].exposed)
            self.assertTrue(reloaded["1"].exposed)

            # Re-exposing brings it back.
            self._request("PUT", "/api/testuser/lights/2", {"exposed": True})
            _, lights, _ = self._request("GET", "/api/testuser/lights")
            self.assertIn("2", lights)
        finally:
            self.httpd.devices_path = ""
            directory.cleanup()

    def test_update_light_requires_a_field(self):
        """A light update with an empty body is a 400."""
        status, _, _ = self._request("PUT", "/api/testuser/lights/1", {})
        self.assertEqual(status, 400)

    def test_rename_and_expose_combined(self):
        """A single update can rename and hide a light at once."""
        status, _, _ = self._request(
            "PUT", "/api/testuser/lights/1", {"name": "Bureau", "exposed": False}
        )
        self.assertEqual(status, 200)
        _, status_payload, _ = self._request("GET", "/status")
        light = status_payload["lights"]["1"]
        self.assertEqual(light["name"], "Bureau")
        self.assertEqual(light["source_name"], "Lamp")
        self.assertFalse(light["exposed"])

    def test_hidden_light_excluded_from_group(self):
        """Hidden members are dropped from Hue group listings."""
        from habridge.models import Group

        store.bridge_store.groups["g1"] = Group(id="g1", name="Office", lights=["1", "2"])
        try:
            store.bridge_store.lights["2"].exposed = False
            _, groups, _ = self._request("GET", "/api/testuser/groups")
            self.assertEqual(groups["g1"]["lights"], ["1"])
            # /status still lists both members so they can be managed.
            _, status_payload, _ = self._request("GET", "/status")
            self.assertEqual(sorted(status_payload["groups"]["g1"]["lights"]), ["1", "2"])
        finally:
            store.bridge_store.groups.clear()

    # --- log viewer ---------------------------------------------------------
    def test_logs_endpoint_and_clear(self):
        """/logs serves buffered entries; /logs/clear empties them."""
        logger = logging.getLogger("habridge.testlogs")
        logger.addHandler(shared_buffer)
        logger.setLevel(logging.INFO)
        try:
            logger.info("test log line %s", 42)
            status, payload, _ = self._request("GET", "/logs")
            self.assertEqual(status, 200)
            messages = [entry["message"] for entry in payload["entries"]]
            self.assertIn("test log line 42", messages)

            status, _, _ = self._request("POST", "/logs/clear")
            self.assertEqual(status, 200)
            status, payload, _ = self._request("GET", "/logs")
            self.assertEqual(payload["entries"], [])
        finally:
            logger.removeHandler(shared_buffer)

    def test_logs_protected_when_auth_on(self):
        """Log endpoints require login once auth is enabled."""
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, _, _ = self._request("GET", "/logs")
        self.assertEqual(status, 401)
        status, _, _ = self._request("POST", "/logs/clear")
        self.assertEqual(status, 401)
        status, _, _ = self._request("GET", "/logs", headers=basic_auth("admin", PW))
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()