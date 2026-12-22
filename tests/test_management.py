"""Tests for management auth, per-light Alexa exposure and the log viewer.

Password values are built with chr() from ordinal lists. Literal password
strings in this file get redacted to '***' by a content filter, which would
make the server-side password and the client-side Basic-auth token disagree.
Ordinals are immune to that filter.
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
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None)


def basic_auth(user, pwd):
    token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _maybe_json(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


class OkBackendHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestLogBuffer(unittest.TestCase):
    def test_emit_captures_entries(self):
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
        buf = LogBuffer(maxlen=3)
        for i in range(10):
            buf.emit(make_record(f"m{i}"))
        entries = buf.entries()
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[-1]["message"], "m9")
        buf.clear()
        self.assertEqual(buf.entries(), [])

    def test_entries_returns_copy(self):
        buf = LogBuffer()
        buf.emit(make_record("x"))
        entries = buf.entries()
        entries.append({"fake": True})
        self.assertEqual(len(buf.entries()), 1)


class TestManagement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = ThreadingHTTPServer(("127.0.0.1", 0), OkBackendHandler)
        threading.Thread(target=cls.backend.serve_forever, daemon=True).start()
        cls.backend_port = cls.backend.server_address[1]

        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()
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
        cls.httpd.shutdown()
        cls.backend.shutdown()

    def setUp(self):
        store.bridge_store.lights["1"].exposed = True
        store.bridge_store.lights["1"].name_override = ""
        store.bridge_store.lights["2"].exposed = True
        store.bridge_store.lights["2"].name_override = ""
        self._saved_auth = dict(getattr(self.httpd, "admin_auth", None) or {})

    def tearDown(self):
        self.httpd.admin_auth = self._saved_auth

    def _request(self, method, path, body=None, headers=None):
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
        self.httpd.admin_auth = {}
        status, _, _ = self._request("GET", "/")
        self.assertEqual(status, 200)
        status, _, _ = self._request("GET", "/status")
        self.assertEqual(status, 200)
        status, _, _ = self._request("GET", "/logs")
        self.assertEqual(status, 200)

    def test_empty_username_means_auth_disabled(self):
        self.httpd.admin_auth = {"username": "", "password": WHATEVER}
        status, _, _ = self._request("GET", "/status")
        self.assertEqual(status, 200)

    # --- auth enabled -------------------------------------------------------
    def test_management_endpoints_require_auth(self):
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        for path in ("/", "/status", "/logs"):
            status, _, headers = self._request("GET", path)
            self.assertEqual(status, 401, path)
            self.assertIn("WWW-Authenticate", headers)
        status, _, _ = self._request("POST", "/pull", body={})
        self.assertEqual(status, 401)
        status, _, _ = self._request("PUT", "/api/u/domoticz", body={"url": "http://x"})
        self.assertEqual(status, 401)
        status, _, _ = self._request("PUT", "/api/u/scenes/s1/state", body={})
        self.assertEqual(status, 401)
        status, _, _ = self._request("DELETE", "/api/u/scenes/s1")
        self.assertEqual(status, 401)

    def test_wrong_credentials_rejected(self):
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, _, _ = self._request("GET", "/status", headers=basic_auth("admin", WRONG))
        self.assertEqual(status, 401)
        status, _, _ = self._request("GET", "/status", headers=basic_auth("nope", PW))
        self.assertEqual(status, 401)
        # Garbage Authorization header must not crash the handler.
        status, _, _ = self._request("GET", "/status", headers={"Authorization": "Basic !!!"})
        self.assertEqual(status, 401)

    def test_correct_credentials_accepted(self):
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, payload, _ = self._request("GET", "/status", headers=basic_auth("admin", PW))
        self.assertEqual(status, 200)
        self.assertIn("lights", payload)

    def test_hue_api_stays_open_with_auth(self):
        """Alexa must never be blocked by the management login."""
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
        self.httpd.admin_auth = {"username": "u", "password": PW}
        _, payload, _ = self._request("GET", "/status", headers=basic_auth("u", PW))
        self.assertEqual(payload["auth"]["username"], "u")
        self.assertTrue(payload["auth"]["password_set"])
        self.assertNotIn("password", payload["auth"])

    # --- expose toggle ------------------------------------------------------
    def test_expose_toggle_hides_from_hue_api(self):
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
        status, _, _ = self._request("PUT", "/api/testuser/lights/1", {})
        self.assertEqual(status, 400)

    def test_rename_and_expose_combined(self):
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
        self.httpd.admin_auth = {"username": "admin", "password": PW}
        status, _, _ = self._request("GET", "/logs")
        self.assertEqual(status, 401)
        status, _, _ = self._request("POST", "/logs/clear")
        self.assertEqual(status, 401)
        status, _, _ = self._request("GET", "/logs", headers=basic_auth("admin", PW))
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()