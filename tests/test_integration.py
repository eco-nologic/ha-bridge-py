"""End-to-end tests: HTTP server + mock backend, no real network needed."""

import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import store  # noqa: E402
from habridge.models import Light  # noqa: E402
from habridge.server import make_server  # noqa: E402

backend_calls = []


class MockBackendHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        backend_calls.append(self.path)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestHueServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = ThreadingHTTPServer(("127.0.0.1", 0), MockBackendHandler)
        threading.Thread(target=cls.backend.serve_forever, daemon=True).start()
        backend_port = cls.backend.server_address[1]
        cls.backend_port = backend_port

        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()
        store.bridge_store.add_light(
            Light(
                id="1",
                name="Test Lamp",
                on_url=f"http://127.0.0.1:{backend_port}/on",
                off_url=f"http://127.0.0.1:{backend_port}/off",
                dim_url=f"http://127.0.0.1:{backend_port}/dim/{{bri}}",
            )
        )
        store.bridge_store.bridge = {"name": "test-bridge", "bridge_id": "221788FFFE000001"}

        cls.httpd = make_server(("127.0.0.1", 0))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.backend.shutdown()

    def _request(self, method, path, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_get_lights(self):
        status, payload = self._request("GET", "/api/testuser/lights")
        self.assertEqual(status, 200)
        self.assertIn("1", payload)
        self.assertEqual(payload["1"]["name"], "Test Lamp")

    def test_description_xml(self):
        url = f"http://127.0.0.1:{self.port}/description.xml"
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read().decode("utf-8")
        self.assertIn("Royal Philips Electronics", body)

    def test_put_on_triggers_backend(self):
        backend_calls.clear()
        status, payload = self._request("PUT", "/api/testuser/lights/1/state", {"on": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["success"]["/lights/1/state/on"]["value"])
        self.assertIn("/on", backend_calls)

        _, light = self._request("GET", "/api/testuser/lights/1")
        self.assertTrue(light["state"]["on"])

    def test_put_off_triggers_backend(self):
        backend_calls.clear()
        self._request("PUT", "/api/testuser/lights/1/state", {"on": False})
        self.assertIn("/off", backend_calls)

    def test_put_brightness_triggers_dim(self):
        backend_calls.clear()
        self._request("PUT", "/api/testuser/lights/1/state", {"on": True, "bri": 128})
        self.assertTrue(any("/dim/128" in call for call in backend_calls), backend_calls)

    def test_unknown_light_404(self):
        url = f"http://127.0.0.1:{self.port}/api/testuser/lights/99/state"
        data = json.dumps({"on": True}).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="PUT")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 404)

    def test_root_serves_html_ui(self):
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertIn("text/html", response.headers.get("Content-Type", ""))
        self.assertIn("ha-bridge-py", body)
        self.assertIn("Pull from Domoticz", body)

    def test_status_endpoint(self):
        status, payload = self._request("GET", "/status")
        self.assertEqual(status, 200)
        self.assertIn("username", payload)
        self.assertIn("1", payload["lights"])

    def test_pull_endpoint_syncs_and_saves(self):
        import tempfile

        import habridge.domoticz as domoticz_module

        original = domoticz_module.fetch_light_devices
        domoticz_module.fetch_light_devices = lambda *a, **k: (
            [{"idx": 77, "name": "Pulled Plug", "Type": "Light", "SwitchType": "On/Off", "On": "Off"}],
            None,
        )

        directory = tempfile.TemporaryDirectory()
        devices_path = os.path.join(directory.name, "devices.json")
        self.httpd.devices_path = devices_path
        self.httpd.domoticz_cfg = {"url": "http://domoticz.local:8080"}

        try:
            url = f"http://127.0.0.1:{self.port}/pull"
            request = urllib.request.Request(url, data=b"", method="POST")
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))

            self.assertEqual(payload["added"], 1)
            self.assertIsNone(payload["error"])
            self.assertIn("domo-77", store.bridge_store.lights)
            self.assertTrue(os.path.exists(devices_path))

            # Second pull adds nothing but still saves.
            request = urllib.request.Request(url, data=b"", method="POST")
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(payload["added"], 0)
            self.assertTrue(payload["saved"])
        finally:
            domoticz_module.fetch_light_devices = original
            store.bridge_store.lights.pop("domo-77", None)
            directory.cleanup()

    def test_pull_reports_domoticz_failure_reason(self):
        """When Domoticz is unreachable, /pull explains why (and logs an event)."""
        import habridge.domoticz as domoticz_module
        from habridge.events import events

        original = domoticz_module.fetch_light_devices
        domoticz_module.fetch_light_devices = lambda *a, **k: (
            [], "cannot reach Domoticz: Connection refused",
        )
        self.httpd.domoticz_cfg = {"url": "http://domoticz.local:8080"}
        events.clear()
        try:
            url = f"http://127.0.0.1:{self.port}/pull"
            request = urllib.request.Request(url, data=b"", method="POST")
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(payload["added"], 0)
            self.assertIn("Connection refused", payload["error"])
            self.assertIn("domoticz", [e["kind"] for e in events.entries()])
        finally:
            domoticz_module.fetch_light_devices = original
            events.clear()

    def test_link_disabled_by_default(self):
        """Pairing is refused (403) until the link window is opened."""
        url = f"http://127.0.0.1:{self.port}/api"
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(urllib.request.Request(url, data=b"", method="POST"), timeout=5)
        self.assertEqual(ctx.exception.code, 403)

    def test_link_window_allows_and_disables(self):
        """Allow link opens a window (pairing works, event emitted);
        Disable link closes it (pairing refused again)."""
        from habridge.events import events

        events.clear()
        url = f"http://127.0.0.1:{self.port}/api"
        try:
            status, payload = self._request("PUT", "/api/testuser/link", {"open": True})
            self.assertEqual(status, 200)
            self.assertTrue(payload["link_open"])
            self.assertGreater(payload["seconds_left"], 0)

            with urllib.request.urlopen(
                urllib.request.Request(url, data=b"", method="POST"), timeout=5
            ) as response:
                self.assertEqual(response.status, 200)
            self.assertIn("alexalink", [e["kind"] for e in events.entries()])

            status, payload = self._request("PUT", "/api/testuser/link", {"open": False})
            self.assertEqual(status, 200)
            self.assertFalse(payload["link_open"])
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(urllib.request.Request(url, data=b"", method="POST"), timeout=5)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            self._request("PUT", "/api/testuser/link", {"open": False})
            events.clear()

    def test_link_window_auto_expires(self):
        """The window closes by itself once its deadline has passed."""
        import time as _time

        try:
            self._request("PUT", "/api/testuser/link", {"open": True})
            self.httpd.link_until = _time.monotonic() - 1  # simulate the 240s timeout
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{self.port}/api", data=b"", method="POST"),
                    timeout=5,
                )
            self.assertEqual(ctx.exception.code, 403)
            _, payload = self._request("GET", "/status")
            self.assertFalse(payload["link"]["open"])
        finally:
            self._request("PUT", "/api/testuser/link", {"open": False})

    def test_events_endpoint_lists_entries(self):
        from habridge.events import events

        events.clear()
        events.emit("info", "test event")
        try:
            _, payload = self._request("GET", "/events")
            self.assertEqual(payload["entries"][-1]["message"], "test event")
        finally:
            events.clear()

    def test_events_clear_endpoint(self):
        from habridge.events import events

        events.emit("info", "to be cleared")
        self._request("POST", "/events/clear", {})
        self.assertEqual(events.entries(), [])

    def test_pull_without_config_returns_400(self):
        self.httpd.domoticz_cfg = {}
        url = f"http://127.0.0.1:{self.port}/pull"
        request = urllib.request.Request(url, data=b"", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_rename_updates_alexa_name_and_saves(self):
        import tempfile

        directory = tempfile.TemporaryDirectory()
        devices_path = os.path.join(directory.name, "devices.json")
        self.httpd.devices_path = devices_path
        try:
            status, _ = self._request("PUT", "/api/testuser/lights/1", {"name": "Bureau"})
            self.assertEqual(status, 200)

            _, light = self._request("GET", "/api/testuser/lights/1")
            self.assertEqual(light["name"], "Bureau")
            self.assertEqual(light["source_name"], "Test Lamp")
            self.assertTrue(os.path.exists(devices_path))

            # Empty name is rejected.
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("PUT", "/api/testuser/lights/1", {"name": "   "})
            self.assertEqual(ctx.exception.code, 400)
        finally:
            store.bridge_store.lights["1"].name_override = ""
            self.httpd.devices_path = ""
            directory.cleanup()

    def test_group_action_controls_members(self):
        from habridge.models import Group

        store.bridge_store.add_light(
            Light(id="2", name="Second Lamp", on_url=f"http://127.0.0.1:{self.backend_port}/on2",
                  off_url=f"http://127.0.0.1:{self.backend_port}/off2")
        )
        store.bridge_store.groups["g1"] = Group(id="g1", name="Office", lights=["1", "2"])
        try:
            backend_calls.clear()
            status, _ = self._request("PUT", "/api/testuser/groups/g1/action", {"on": True})
            self.assertEqual(status, 200)
            self.assertIn("/on", backend_calls)
            self.assertIn("/on2", backend_calls)

            _, light = self._request("GET", "/api/testuser/lights/1")
            self.assertTrue(light["state"]["on"])

            _, groups = self._request("GET", "/api/testuser/groups")
            self.assertTrue(groups["g1"]["state"]["on"])
            self.assertTrue(groups["g1"]["state"]["all_on"])

            # Unknown group -> 404
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("PUT", "/api/testuser/groups/nope/action", {"on": True})
            self.assertEqual(ctx.exception.code, 404)
        finally:
            store.bridge_store.groups.clear()
            store.bridge_store.lights.pop("2", None)

    def test_scene_create_activate_delete(self):
        import tempfile

        directory = tempfile.TemporaryDirectory()
        scenes_path = os.path.join(directory.name, "scenes.json")
        self.httpd.scenes_path = scenes_path
        try:
            # Capture the current state (the scene stores whatever it is).
            _, before = self._request("GET", "/api/testuser/lights/1")
            expected_on = before["state"]["on"]

            status, payload = self._request(
                "POST", "/api/testuser/scenes", {"name": "Welcome", "storelightstate": True}
            )
            self.assertEqual(status, 200)
            scene_id = payload["id"]
            self.assertTrue(os.path.exists(scenes_path))

            # Flip the light, then activate the scene: state must come back.
            self._request("PUT", "/api/testuser/lights/1/state", {"on": not expected_on})
            status, _ = self._request("PUT", f"/api/testuser/scenes/{scene_id}/state", {})
            self.assertEqual(status, 200)
            _, after = self._request("GET", "/api/testuser/lights/1")
            self.assertEqual(after["state"]["on"], expected_on)

            # Scenes list contains it; delete removes it.
            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertIn(scene_id, scenes)
            status, _ = self._request("DELETE", f"/api/testuser/scenes/{scene_id}")
            self.assertEqual(status, 200)
            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertNotIn(scene_id, scenes)

            # Scene without a name -> 400
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("POST", "/api/testuser/scenes", {"name": "  "})
            self.assertEqual(ctx.exception.code, 400)
        finally:
            store.bridge_store.scenes.clear()
            self.httpd.scenes_path = ""
            directory.cleanup()

    def test_color_state_triggers_color_url(self):
        light = store.bridge_store.lights["1"]
        original_color_url = light.color_url
        light.color_url = f"http://127.0.0.1:{self.backend_port}/color?h={{hue}}&s={{sat}}&c={{ct}}"
        try:
            backend_calls.clear()
            status, _ = self._request(
                "PUT", "/api/testuser/lights/1/state", {"on": True, "hue": 32768, "sat": 200}
            )
            self.assertEqual(status, 200)
            self.assertTrue(any("/color" in call for call in backend_calls), backend_calls)
            self.assertTrue(any("h=32768" in call for call in backend_calls), backend_calls)

            _, updated = self._request("GET", "/api/testuser/lights/1")
            self.assertEqual(updated["type"], "Extended color light")
            self.assertEqual(updated["state"]["hue"], 32768)
            self.assertEqual(updated["state"]["colormode"], "hs")
        finally:
            light.color_url = original_color_url

    def test_put_body_does_not_desync_keepalive(self):
        """A PUT with a body must consume it so the next request on the same
        connection parses cleanly (regression for scene-activate ignoring body)."""
        import http.client

        # Create a scene to activate.
        status, payload = self._request(
            "POST", "/api/testuser/scenes", {"name": "KeepAlive"}
        )
        self.assertEqual(status, 200)
        scene_id = payload["id"]

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            # Activate with an empty JSON body on a keep-alive connection.
            body = b"{}"
            conn.request(
                "PUT",
                f"/api/testuser/scenes/{scene_id}/state",
                body=body,
                headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read()

            # Second request on the SAME connection must parse correctly.
            conn.request("GET", "/status")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            status_payload = json.loads(resp.read().decode("utf-8"))
            self.assertIn("lights", status_payload)
        finally:
            conn.close()
            store.bridge_store.scenes.pop(scene_id, None)

    def test_domoticz_config_update_and_persist(self):
        import tempfile

        directory = tempfile.TemporaryDirectory()
        config_path = os.path.join(directory.name, "domoticz.json")
        had_cfg = hasattr(self.httpd, "domoticz_cfg")
        original_cfg = getattr(self.httpd, "domoticz_cfg", None)
        self.httpd.domoticz_cfg = {}
        self.httpd.domoticz_config_path = config_path
        try:
            status, payload = self._request(
                "PUT", "/api/testuser/domoticz",
                {"url": "http://domo.local:8080", "username": "u1", "password": "secret"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(payload["saved"])
            self.assertNotIn("password", payload)  # never echo the password

            # Applied live and readable (masked).
            _, domo = self._request("GET", "/api/testuser/domoticz")
            self.assertEqual(domo["url"], "http://domo.local:8080")
            self.assertTrue(domo["password_set"])
            self.assertNotIn("password", domo)
            self.assertTrue(os.path.exists(config_path))

            # Omitted password keeps the existing one.
            self._request("PUT", "/api/testuser/domoticz", {"url": "http://domo2:8080"})
            _, domo = self._request("GET", "/api/testuser/domoticz")
            self.assertEqual(domo["url"], "http://domo2:8080")
            self.assertTrue(domo["password_set"])

            # Empty url -> 400.
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("PUT", "/api/testuser/domoticz", {"url": ""})
            self.assertEqual(ctx.exception.code, 400)
        finally:
            if had_cfg:
                self.httpd.domoticz_cfg = original_cfg
            else:
                del self.httpd.domoticz_cfg
            self.httpd.domoticz_config_path = ""
            directory.cleanup()


if __name__ == "__main__":
    unittest.main()