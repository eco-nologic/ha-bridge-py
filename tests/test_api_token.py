"""Tests for API-token authentication on the Hue API.

Hue-style: every /api/<token>/... call must carry a known API token — the
pre-paired default or one minted when an app pairs through the link window.
Management routes stay on Basic auth; the pairing endpoint is open by design.

Classes:
    ApiTokenTests: token validation, pairing issuance and persistence.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import server, store  # noqa: E402
from habridge.models import Light  # noqa: E402
from habridge.persistence import load_tokens, save_tokens  # noqa: E402


class ApiTokenTests(unittest.TestCase):
    """Live-server tests for the token registry and its enforcement."""

    def setUp(self):
        """Fresh store (default token only) and a live bridge on an ephemeral port."""
        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()
        store.bridge_store.tokens.clear()
        store.bridge_store.tokens[store.bridge_store.username] = "pre-paired"
        store.bridge_store.lights["1"] = Light(id="1", name="Lamp")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.HueRequestHandler)
        self.httpd.admin_auth = {}
        self.httpd.admin_config_path = ""
        self.httpd.devices_path = ""
        self.httpd.scenes_path = ""
        self.httpd.link_until = 0.0
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _stop(self):
        """Shut the server down."""
        self.httpd.shutdown()
        self.httpd.server_close()

    def _request(self, method, path, body=None):
        """Perform a JSON HTTP request; returns (status, parsed body)."""
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            raw = err.read().decode()
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, {"raw": raw}

    # -- enforcement -------------------------------------------------------

    def test_unknown_token_rejected(self):
        """Hue reads and state changes with an unknown token get 401."""
        status, body = self._request("GET", "/api/eviltoken/lights")
        self.assertEqual(status, 401)
        self.assertIn("unauthorized", str(body).lower())
        status, _ = self._request("PUT", "/api/eviltoken/lights/1/state", {"on": True})
        self.assertEqual(status, 401)

    def test_default_token_works(self):
        """The pre-paired default token keeps Alexa-style calls working."""
        status, body = self._request("GET", f"/api/{store.bridge_store.username}/lights")
        self.assertEqual(status, 200)
        self.assertIn("1", body)

    def test_management_routes_need_no_token(self):
        """Management routes use Basic auth, not the Hue API token."""
        status, _ = self._request("GET", "/api/anything/domoticz")
        self.assertEqual(status, 200)  # auth disabled in this fixture
        status, _ = self._request("GET", "/status")
        self.assertEqual(status, 200)

    # -- pairing -----------------------------------------------------------

    def test_pairing_issues_a_working_token(self):
        """While the link window is open, POST /api mints a usable token."""
        status, body = self._request("POST", "/api", [{"devicetype": "myapp#phone"}])
        self.assertEqual(status, 200)
        self.assertEqual(body[0]["error"]["type"], 101)  # link disabled

        import time
        self.httpd.link_until = time.monotonic() + 60
        status, body = self._request("POST", "/api", [{"devicetype": "myapp#phone"}])
        self.assertEqual(status, 200)
        token = body[0]["success"]["username"]
        self.assertNotEqual(token, store.bridge_store.username)
        self.assertEqual(store.bridge_store.tokens[token], "myapp#phone")
        # The fresh token works immediately.
        status, _ = self._request("GET", f"/api/{token}/lights")
        self.assertEqual(status, 200)

    # -- persistence -------------------------------------------------------

    def test_token_registry_roundtrip(self):
        """save/load keeps paired tokens so apps survive restarts."""
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.unlink(path)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        token = store.bridge_store.issue_token("echo#dot")
        save_tokens(path, store.bridge_store.tokens)
        loaded = load_tokens(path)
        self.assertIn(token, loaded)
        self.assertEqual(loaded[token], "echo#dot")
        # A restart-like merge keeps the paired token valid.
        store.bridge_store.tokens.clear()
        store.bridge_store.tokens[store.bridge_store.username] = "pre-paired"
        store.bridge_store.tokens.update(loaded)
        self.assertTrue(store.bridge_store.token_ok(token))


if __name__ == "__main__":
    unittest.main()