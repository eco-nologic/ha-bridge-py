"""End-to-end tests: HTTP server + mock backend, no real network needed.

Boots the real Hue-bridge server against a local mock "device" backend
(MockBackendHandler) on 127.0.0.1, then exercises the full HTTP surface:
light state, groups, scenes, pairing/link window, Domoticz pull, events,
and the web UI. Nothing outside the loopback interface is contacted.

Functions:
    MockBackendHandler: fake device backend that records requested paths.
        do_GET: record path, reply 200 "ok".
        log_message: silence request logging.
    TestHueServer: end-to-end HTTP tests against the running bridge.
        setUpClass: start mock backend + bridge server, seed one light.
        tearDownClass: shut both servers down.
        _request: helper issuing a JSON HTTP request to the bridge.
        test_get_lights: GET /api/.../lights lists the seeded light.
        test_description_xml: /description.xml mimics a Philips bridge.
        test_put_on_triggers_backend: turning on hits the light's on URL.
        test_put_off_triggers_backend: turning off hits the light's off URL.
        test_put_brightness_triggers_dim: brightness sets bri in dim URL.
        test_unknown_light_404: unknown light id returns 404.
        test_root_serves_html_ui: "/" serves the management HTML page.
        test_status_endpoint: /status reports username and lights.
        test_pull_endpoint_syncs_and_saves: /pull imports and persists devices.
        test_pull_reports_domoticz_failure_reason: failed pull reports why.
        test_link_disabled_by_default: pairing refused (Hue error 101) until link opens.
        test_link_window_allows_and_disables: link window opens/closes pairing.
        test_link_window_auto_expires: link window closes at its deadline.
        test_events_endpoint_lists_entries: /events lists recent entries.
        test_events_clear_endpoint: /events/clear empties the event log.
        test_pull_without_config_returns_400: pull without Domoticz config 400s.
        test_rename_updates_alexa_name_and_saves: rename sets override + saves.
        test_group_action_controls_members: group action drives member lights.
        test_scene_create_activate_delete: scene store/activate/delete cycle.
        test_scene_switch_appears_as_light_and_fires_scene: scenes exist as switches.
        test_native_scene_switch_applies_captured_states: native scene switches apply states.
        test_scene_switch_rename_mirrors_scene: renaming a scene switch renames the scene.
        test_scene_switch_hidden_from_ui_status: /status hides mirrors, Hue API shows them.
        test_sync_states_route_answers: POST /sync-states is routed and answers.
        test_color_state_triggers_color_url: hue/sat state calls color URL.
        test_put_body_does_not_desync_keepalive: PUT body doesn't break keep-alive.
        test_domoticz_config_update_and_persist: Domoticz config update + save.
"""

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
    """Fake device backend: records every requested path, replies 200 "ok"."""

    def do_GET(self):
        """Record the requested path and answer with a tiny 200 body."""
        backend_calls.append(self.path)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        # Silence per-request log spam during tests.
        pass


class TestHueServer(unittest.TestCase):
    """End-to-end HTTP tests against a live bridge + mock backend."""

    @classmethod
    def setUpClass(cls):
        """Start mock backend and bridge, seed one light."""
        cls.backend = ThreadingHTTPServer(("127.0.0.1", 0), MockBackendHandler)
        threading.Thread(target=cls.backend.serve_forever, daemon=True).start()
        backend_port = cls.backend.server_address[1]
        cls.backend_port = backend_port

        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()
        # API-token auth: register the token these tests call the API with.
        store.bridge_store.tokens["testuser"] = "test"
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
        """Shut down the bridge and the mock backend."""
        cls.httpd.shutdown()
        cls.backend.shutdown()

    def _request(self, method, path, body=None):
        """Issue a JSON HTTP request; return (status, parsed JSON body)."""
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_get_lights(self):
        """GET /lights lists the seeded light."""
        status, payload = self._request("GET", "/api/testuser/lights")
        self.assertEqual(status, 200)
        self.assertIn("1", payload)
        self.assertEqual(payload["1"]["name"], "Test Lamp")

    def test_numeric_wire_ids_for_domoticz_lights(self):
        """Domoticz ids (domo-<idx>) surface as numeric ids to Alexa."""
        store.bridge_store.add_light(
            Light(id="domo-42", name="Plug",
                  on_url=f"http://127.0.0.1:{self.backend_port}/on")
        )
        try:
            _, lights = self._request("GET", "/api/testuser/lights")
            self.assertIn("42", lights)
            self.assertNotIn("domo-42", lights)
            _, light = self._request("GET", "/api/testuser/lights/42")
            self.assertEqual(light["name"], "Plug")
            self.assertEqual(light["manufacturername"], "Philips")
            status, payload = self._request(
                "PUT", "/api/testuser/lights/42/state", {"on": True}
            )
            self.assertEqual(status, 200)
            self.assertIn("/lights/42/state/on", payload[0]["success"])
        finally:
            store.bridge_store.lights.pop("domo-42", None)

    def test_description_xml(self):
        """/description.xml identifies the bridge like a Philips one."""
        url = f"http://127.0.0.1:{self.port}/description.xml"
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read().decode("utf-8")
        self.assertIn("Royal Philips Electronics", body)
        self.assertIn("Philips hue bridge 2015", body)

    def test_put_on_triggers_backend(self):
        """Turning the light on calls the backend's on URL."""
        backend_calls.clear()
        status, payload = self._request("PUT", "/api/testuser/lights/1/state", {"on": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload[0]["success"]["/lights/1/state/on"])
        self.assertIn("/on", backend_calls)

        _, light = self._request("GET", "/api/testuser/lights/1")
        self.assertTrue(light["state"]["on"])

    def test_put_off_triggers_backend(self):
        """Turning the light off calls the backend's off URL."""
        backend_calls.clear()
        self._request("PUT", "/api/testuser/lights/1/state", {"on": False})
        self.assertIn("/off", backend_calls)

    def test_put_brightness_triggers_dim(self):
        """Brightness update substitutes bri into the dim URL."""
        backend_calls.clear()
        self._request("PUT", "/api/testuser/lights/1/state", {"on": True, "bri": 128})
        self.assertTrue(any("/dim/128" in call for call in backend_calls), backend_calls)

    def test_unknown_light_404(self):
        """State change for an unknown light returns 404."""
        url = f"http://127.0.0.1:{self.port}/api/testuser/lights/99/state"
        data = json.dumps({"on": True}).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="PUT")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 404)

    def test_root_serves_html_ui(self):
        """/ serves the management HTML page."""
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertIn("text/html", response.headers.get("Content-Type", ""))
        self.assertIn("ha-bridge-py", body)
        self.assertIn("Pull from Domoticz", body)

    def test_status_endpoint(self):
        """/status reports the username and light ids."""
        status, payload = self._request("GET", "/status")
        self.assertEqual(status, 200)
        self.assertIn("username", payload)
        self.assertIn("1", payload["lights"])

    def test_pull_endpoint_syncs_and_saves(self):
        """/pull imports devices from Domoticz and persists them."""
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
            # POST /pull returns {"added": n, "saved": bool, "error": ...}.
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
        """Pairing is refused (Hue error 101) until the link window opens."""
        # No credentials needed for pairing requests themselves (Hue API).
        url = f"http://127.0.0.1:{self.port}/api"
        req = urllib.request.Request(url, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload[0]["error"]["type"], 101)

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
            with urllib.request.urlopen(
                urllib.request.Request(url, data=b"", method="POST"), timeout=5
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(payload[0]["error"]["type"], 101)
        finally:
            self._request("PUT", "/api/testuser/link", {"open": False})
            events.clear()

    def test_link_window_auto_expires(self):
        """The window closes by itself once its deadline has passed."""
        import time as _time

        try:
            self._request("PUT", "/api/testuser/link", {"open": True})
            self.httpd.link_until = _time.monotonic() - 1  # simulate the 240s timeout
            with urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{self.port}/api", data=b"", method="POST"),
                timeout=5,
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(payload[0]["error"]["type"], 101)
            _, payload = self._request("GET", "/status")
            self.assertFalse(payload["link"]["open"])
        finally:
            self._request("PUT", "/api/testuser/link", {"open": False})

    def test_events_endpoint_lists_entries(self):
        """/events returns the most recent event entries."""
        from habridge.events import events

        events.clear()
        events.emit("info", "test event")
        try:
            _, payload = self._request("GET", "/events")
            self.assertEqual(payload["entries"][-1]["message"], "test event")
        finally:
            events.clear()

    def test_events_clear_endpoint(self):
        """POST /events/clear empties the event log."""
        from habridge.events import events

        events.emit("info", "to be cleared")
        self._request("POST", "/events/clear", {})
        self.assertEqual(events.entries(), [])

    def test_pull_without_config_returns_400(self):
        """Pulling with no Domoticz configured returns 400."""
        self.httpd.domoticz_cfg = {}
        url = f"http://127.0.0.1:{self.port}/pull"
        request = urllib.request.Request(url, data=b"", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_rename_updates_alexa_name_and_saves(self):
        """Renaming sets a name override (Alexa name) and saves devices."""
        import tempfile

        directory = tempfile.TemporaryDirectory()
        devices_path = os.path.join(directory.name, "devices.json")
        self.httpd.devices_path = devices_path
        try:
            status, _ = self._request("PUT", "/api/testuser/lights/1", {"name": "Bureau"})
            self.assertEqual(status, 200)

            _, light = self._request("GET", "/api/testuser/lights/1")
            self.assertEqual(light["name"], "Bureau")
            self.assertNotIn("source_name", light)  # the wire format stays clean
            _, status_payload = self._request("GET", "/status")
            self.assertEqual(status_payload["lights"]["1"]["source_name"], "Test Lamp")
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
        """A group action drives every member light's backend URL."""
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
        """Create a scene, activate it to restore state, then delete it."""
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

    def test_domoticz_scene_activation_fires_command(self):
        """A pulled (Domoticz) scene activation fires its switchscene command."""
        from habridge.models import Scene

        import habridge.server as server_module

        fired = []
        original = server_module.fire_url
        server_module.fire_url = lambda url, headers=None: fired.append(url)
        store.bridge_store.scenes["domo-scene-5"] = Scene(
            id="domo-scene-5",
            name="ambiance cinema",
            command_url="http://domoticz.local:8080/json.htm"
                        "?type=command&param=switchscene&idx=5&switchcmd=On",
        )
        try:
            status, _payload = self._request("PUT", "/api/testuser/scenes/domo-scene-5/state", {})
            self.assertEqual(status, 200)
            self.assertEqual(len(fired), 1)
            self.assertIn("switchscene", fired[0])
        finally:
            server_module.fire_url = original
            store.bridge_store.scenes.pop("domo-scene-5", None)

    def test_scene_expose_toggles_hue_api_visibility(self):
        """Hidden scenes leave the Hue API listings, like hidden lights."""
        from habridge.models import Scene

        store.bridge_store.scenes["domo-scene-5"] = Scene(
            id="domo-scene-5", name="ambiance cinema",
            command_url="http://domoticz.local:8080/json.htm"
                        "?type=command&param=switchscene&idx=5&switchcmd=On",
        )
        try:
            # Visible by default (listings + root payload).
            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertIn("domo-scene-5", scenes)
            _, root = self._request("GET", "/api/testuser")
            self.assertIn("domo-scene-5", root.get("scenes", {}))

            # Management update flips the flag and persists it.
            status, payload = self._request(
                "PUT", "/api/testuser/scenes/domo-scene-5", {"exposed": False}
            )
            self.assertEqual(status, 200)
            self.assertFalse(payload["exposed"])
            self.assertFalse(store.bridge_store.scenes["domo-scene-5"].exposed)

            # Now hidden everywhere the Hue API lists things.
            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertNotIn("domo-scene-5", scenes)
            _, root = self._request("GET", "/api/testuser")
            self.assertNotIn("domo-scene-5", root.get("scenes", {}))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("GET", "/api/testuser/scenes/domo-scene-5")
            self.assertEqual(ctx.exception.code, 404)

            # Re-exposed: back in the listings.
            status, payload = self._request(
                "PUT", "/api/testuser/scenes/domo-scene-5", {"exposed": True}
            )
            self.assertEqual(status, 200)
            self.assertTrue(payload["exposed"])
            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertIn("domo-scene-5", scenes)
        finally:
            store.bridge_store.scenes.pop("domo-scene-5", None)

    def test_hidden_scene_stays_activatable(self):
        """Exposure hides scenes from listings; activation still works."""
        from habridge.models import Scene

        import habridge.server as server_module

        fired = []
        original = server_module.fire_url
        server_module.fire_url = lambda url, headers=None: fired.append(url)
        store.bridge_store.scenes["domo-scene-5"] = Scene(
            id="domo-scene-5",
            name="ambiance cinema",
            exposed=False,
            command_url="http://domoticz.local:8080/json.htm"
                        "?type=command&param=switchscene&idx=5&switchcmd=On",
        )
        try:
            status, _ = self._request("PUT", "/api/testuser/scenes/domo-scene-5/state", {})
            self.assertEqual(status, 200)
            self.assertEqual(len(fired), 1)
            self.assertIn("switchscene", fired[0])
        finally:
            server_module.fire_url = original
            store.bridge_store.scenes.pop("domo-scene-5", None)

    def test_scene_rename_for_alexa_keeps_domoticz_name(self):
        """A scene gets its own Alexa name; the Domoticz name stays the source."""
        from habridge.models import Scene

        store.bridge_store.scenes["domo-scene-8"] = Scene(
            id="domo-scene-8", name="Ambiance Diner",
            command_url="http://domoticz.local:8080/json.htm"
                        "?type=command&param=switchscene&idx=8&switchcmd=On",
        )
        try:
            # Alexa sees the source name while there is no override.
            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertEqual(scenes["domo-scene-8"]["name"], "Ambiance Diner")

            # Rename for Alexa: the override wins, the source name persists.
            status, payload = self._request(
                "PUT", "/api/testuser/scenes/domo-scene-8", {"name": "Ambiance Diner FR"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload["name"], "Ambiance Diner FR")
            self.assertEqual(payload["source_name"], "Ambiance Diner")
            self.assertEqual(
                store.bridge_store.scenes["domo-scene-8"].name_override,
                "Ambiance Diner FR",
            )

            _, scenes = self._request("GET", "/api/testuser/scenes")
            self.assertEqual(scenes["domo-scene-8"]["name"], "Ambiance Diner FR")
            self.assertEqual(scenes["domo-scene-8"]["source_name"], "Ambiance Diner")

            # Empty names are refused.
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("PUT", "/api/testuser/scenes/domo-scene-8", {"name": "  "})
            self.assertEqual(ctx.exception.code, 400)
        finally:
            store.bridge_store.scenes.pop("domo-scene-8", None)

    def test_scene_switch_appears_as_light_and_fires_scene(self):
        """A scene is exposed to Alexa as a switch light; turning it on fires it."""
        from habridge.models import Scene

        store.bridge_store.scenes["domo-scene-7"] = Scene(
            id="domo-scene-7",
            name="Cosy",
            command_url=f"http://127.0.0.1:{self.backend_port}/scene7",
        )
        store.sync_scene_lights(store.bridge_store)
        try:
            # The switch shows up in the lights listing under the scene name.
            _, lights = self._request("GET", "/api/testuser/lights")
            self.assertIn("scene-7", lights)
            self.assertEqual(lights["scene-7"]["name"], "Cosy")

            # Turning it on fires the scene command and answers in the Philips
            # success-array format.
            backend_calls.clear()
            status, resp = self._request(
                "PUT", "/api/testuser/lights/scene-7/state", {"on": True}
            )
            self.assertEqual(status, 200)
            self.assertEqual(resp, [{"success": {"/lights/scene-7/state/on": True}}])
            self.assertIn("/scene7", backend_calls)
        finally:
            store.bridge_store.scenes.pop("domo-scene-7", None)
            store.sync_scene_lights(store.bridge_store)

    def test_native_scene_switch_applies_captured_states(self):
        """A bridge-native scene switch applies its captured states instead."""
        from habridge.models import Scene

        store.bridge_store.scenes["scene-ab12cd34"] = Scene(
            id="scene-ab12cd34",
            name="Movie",
            states={"1": {"on": True}},
        )
        store.sync_scene_lights(store.bridge_store)
        try:
            backend_calls.clear()
            status, resp = self._request(
                "PUT", "/api/testuser/lights/scene-ab12cd34/state", {"on": True}
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                resp, [{"success": {"/lights/scene-ab12cd34/state/on": True}}]
            )
            # Member light 1 was switched on through its own backend URL.
            self.assertIn("/on", backend_calls)
        finally:
            store.bridge_store.lights["1"].state.on = False
            store.bridge_store.scenes.pop("scene-ab12cd34", None)
            store.sync_scene_lights(store.bridge_store)

    def test_scene_switch_rename_mirrors_scene(self):
        """Renaming a scene switch renames the scene (single source of truth)."""
        from habridge.models import Scene

        store.bridge_store.scenes["domo-scene-9"] = Scene(id="domo-scene-9", name="Party")
        store.sync_scene_lights(store.bridge_store)
        try:
            status, _ = self._request(
                "PUT", "/api/testuser/lights/scene-9", {"name": "Disco"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(store.bridge_store.scenes["domo-scene-9"].name_override, "Disco")
            # The mirrored light follows the scene name.
            _, lights = self._request("GET", "/api/testuser/lights")
            self.assertEqual(lights["scene-9"]["name"], "Disco")
        finally:
            store.bridge_store.scenes.pop("domo-scene-9", None)
            store.sync_scene_lights(store.bridge_store)

    def test_scene_switch_hidden_from_ui_status(self):
        """/status hides scene mirrors from the UI; the Hue API shows them."""
        from habridge.models import Scene

        store.bridge_store.scenes["domo-scene-7"] = Scene(
            id="domo-scene-7", name="Cosy", command_url="http://x/y"
        )
        store.sync_scene_lights(store.bridge_store)
        try:
            _, status = self._request("GET", "/status")
            self.assertNotIn("scene-7", status["lights"])
            self.assertIn("domo-scene-7", status["scenes"])
            _, lights = self._request("GET", "/api/testuser/lights")
            self.assertIn("scene-7", lights)
        finally:
            store.bridge_store.scenes.pop("domo-scene-7", None)
            store.sync_scene_lights(store.bridge_store)

    def test_sync_states_route_answers(self):
        """POST /sync-states is routed (login-time state refresh endpoint)."""
        status, resp = self._request("POST", "/sync-states", {})
        self.assertEqual(status, 200)
        self.assertIn("synced", resp)

    def test_color_state_triggers_color_url(self):
        """Hue/sat updates substitute values into the light's color URL."""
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
        """Updating Domoticz config applies live, masks password, persists."""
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