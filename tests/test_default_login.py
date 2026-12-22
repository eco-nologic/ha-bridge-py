"""Tests for the first-run default login (admin/admin + forced change).

Flow: no admin.json -> seeded admin/admin with must_change -> management
actions refused (403) until a new password is saved -> then everything works
again. Covers persistence, seeding, server enforcement and the status flag.
"""

import base64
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
from habridge.persistence import load_admin_config, save_admin_config  # noqa: E402
from habridge.models import Light  # noqa: E402


def _basic(user: str, password: str) -> str:
    """Basic auth header value for the given credentials."""
    raw = base64.b64encode(f"{user}:{password}".encode()).decode()
    return f"Basic {raw}"


class DefaultLoginTests(unittest.TestCase):
    """admin.json persistence of must_change + server enforcement."""

    def setUp(self):
        """Fresh bridge store; temp admin.json path."""
        store.bridge_store.lights.clear()
        store.bridge_store.lights["domo-1"] = Light(id="domo-1", name="lamp")
        fd, self.admin_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.unlink(self.admin_path)  # start from "no file"
        self.addCleanup(
            lambda: os.path.exists(self.admin_path) and os.unlink(self.admin_path)
        )

    # -- persistence -------------------------------------------------------

    def test_admin_config_roundtrips_must_change(self):
        """must_change survives a save/load cycle."""
        save_admin_config(self.admin_path, {"username": "admin", "password": "admin", "must_change": True})
        loaded = load_admin_config(self.admin_path)
        self.assertTrue(loaded["must_change"])
        save_admin_config(self.admin_path, {"username": "eric", "password": "s3cret", "must_change": False})
        self.assertFalse(load_admin_config(self.admin_path)["must_change"])

    def test_password_is_stored_hashed_not_clear_text(self):
        """admin.json holds a salted hash; the clear text never hits disk."""
        from habridge.persistence import check_password

        secret = "hunter2-ok"
        save_admin_config(self.admin_path, {"username": "eric", "password": secret})
        with open(self.admin_path, "r", encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn(secret, raw)
        self.assertIn("password_hash", raw)
        loaded = load_admin_config(self.admin_path)
        self.assertTrue(check_password(loaded["password_hash"], secret))
        self.assertFalse(check_password(loaded["password_hash"], "wrong"))

    def test_legacy_clear_text_file_still_loads(self):
        """An old admin.json with a clear-text password keeps working."""
        with open(self.admin_path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "username": "eric", "password": "oldpw"}, fh)
        loaded = load_admin_config(self.admin_path)
        self.assertEqual(loaded.get("password"), "oldpw")
        self.assertNotIn("password_hash", loaded)

    # -- live server -------------------------------------------------------

    def _serve(self, admin_auth):
        """Start the bridge on an ephemeral port; returns (base_url, httpd)."""
        server.bridge_store.lights.clear()
        server.bridge_store.lights["domo-1"] = Light(id="domo-1", name="lamp")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.HueRequestHandler)
        httpd.admin_auth = admin_auth
        httpd.admin_config_path = self.admin_path
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        host, port = httpd.server_address[:2]
        return f"http://{host}:{port}", httpd

    def _request(self, url, method="GET", auth=None, body=None):
        """Perform an HTTP request; returns (status, parsed JSON body)."""
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("Authorization", auth)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            raw = err.read().decode()
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, {"raw": raw}

    def test_must_change_blocks_management_until_password_changed(self):
        """Full first-connection flow against a live server."""
        base, httpd = self._serve({"username": "admin", "password": "admin", "must_change": True})
        locked_auth = _basic("admin", "admin")

        # Status reports the lock.
        status_code, status = self._request(f"{base}/status", auth=locked_auth)
        self.assertEqual(status_code, 200)
        self.assertTrue(status["auth"]["must_change"])

        # Management actions are refused while locked...
        code, body = self._request(f"{base}/api/admin/domoticz", method="PUT", auth=locked_auth,
                                   body={"url": "http://x:8080"})
        self.assertEqual(code, 403)
        self.assertIn("must be changed", body["error"])
        code, _ = self._request(f"{base}/pull", method="POST", auth=locked_auth)
        self.assertEqual(code, 403)

        # ...but the change endpoint itself works.
        code, body = self._request(f"{base}/api/admin/admin", method="PUT", auth=locked_auth,
                                   body={"username": "admin", "password": "s3cret"})
        self.assertEqual(code, 200)
        self.assertFalse(body.get("must_change", False))
        # The lock is cleared in memory and persisted.
        self.assertFalse(httpd.admin_auth.get("must_change"))
        self.assertFalse(load_admin_config(self.admin_path)["must_change"])

        # With the new password, management works again.
        new_auth = _basic("admin", "s3cret")
        code, body = self._request(f"{base}/api/admin/domoticz", method="PUT", auth=new_auth,
                                   body={"url": "http://x:8080"})
        self.assertEqual(code, 200)
        status_code, status = self._request(f"{base}/status", auth=new_auth)
        self.assertFalse(status["auth"]["must_change"])

    def test_saving_default_password_again_keeps_lock(self):
        """Re-saving admin/admin does not lift the lock."""
        base, httpd = self._serve({"username": "admin", "password": "admin", "must_change": True})
        locked_auth = _basic("admin", "admin")
        code, _ = self._request(f"{base}/api/admin/admin", method="PUT", auth=locked_auth,
                                body={"username": "admin", "password": "admin"})
        self.assertEqual(code, 200)
        self.assertTrue(httpd.admin_auth.get("must_change"))
        code, _ = self._request(f"{base}/pull", method="POST", auth=locked_auth)
        self.assertEqual(code, 403)

    def test_disabled_auth_never_locked(self):
        """An existing admin.json with empty username keeps auth off."""
        save_admin_config(self.admin_path, {"username": "", "password": ""})
        base, _ = self._serve(load_admin_config(self.admin_path))
        code, body = self._request(f"{base}/pull", method="POST")
        # Not 401/403: the request proceeds (pull fails on missing URL, which
        # is a 400 here) — auth is simply not enforced.
        self.assertNotIn(code, (401, 403))


if __name__ == "__main__":
    unittest.main()