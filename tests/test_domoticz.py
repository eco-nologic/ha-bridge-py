"""Tests for Domoticz discovery mapping (no network required).

Covers legacy and Domoticz 2025.1+ device formats mapped to bridge Light
objects, credential handling, URL template substitution, sync_devices
store updates and readable fetch-error reasons; all network access is
monkeypatched away.

Functions:
    TestDeviceMapping: legacy-format devices -> Light mapping and auth.
        test_switch_urls: On/Off device gets switchlight on/off URLs.
        test_dimmer_mapping: dimmer maps to Dimmable with Level -> bri.
        test_auth_credentials_in_basic_header: credentials become a Basic header.
        test_no_credentials_no_header: no auth header without credentials.
    TestSubstitute: backend.substitute placeholder rendering.
        test_bri_and_pct: {bri} and {bri_pct} render correctly.
    TestSync: sync_devices against a fake fetcher.
        setUp: install fake fetcher, clear the store.
        tearDown: restore the real fetch_light_devices.
        test_sync_adds_only_lights: only lights added; re-sync keeps state.
        test_sync_reports_fetch_error: fetch failure reason surfaces.
        test_pull_never_duplicates_by_id_or_name: id/name match -> no duplicate.
        test_pull_keeps_existing_configuration: config kept, URLs refreshed.
    TestSyncStates: sync_device_states refreshes known lights from Domoticz.
        test_sync_refreshes_on_and_bri: Status/Level overwrite stale state.
        test_sync_skips_unknown_devices_and_reports_error: unknowns ignored.
    TestSyncScenes: sync_scenes mirrors Domoticz scenes into the store.
        test_sync_adds_scenes_with_switchscene_command: scenes added with command.
        test_bridge_native_scenes_untouched: re-sync never touches native scenes.
        test_rename_in_domoticz_updates_name: renamed scene keeps its id.
        test_sync_reports_fetch_error: fetch failure reason surfaces.
        test_fetch_scene_legacy_fallback: getscenes 404 -> legacy type=scenes.
        test_scene_command_url_shape: command matches the served endpoint.
    TestFetchErrorReasons: _fetch_raw_devices / _describe_exc error text.
        test_connection_refused_reason: refused connection gets a reason.
        test_describe_http_error: HTTP error mentions its status code.
        test_describe_timeout: timeout says "timed out".
    TestNewApiFormat: Domoticz 2025.1+ records (Status, Light/Switch).
        test_new_format_dimmer_mapping: Status + Level map to on/bri.
        test_new_format_switch_state_off: Status Off maps to off.
        test_filter_keeps_light_family_including_sensors: whole family kept.
        test_sensor_not_exposed_to_alexa_by_default: sensors hidden.
        test_switches_exposed_by_default: switchables exposed.
        test_status_field_wins_over_on_field: Status beats stale On.
        test_legacy_on_field_still_honored: old On field still works.
        test_capitalized_name_field: capitalized "Name" accepted.
"""

import json
import os
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import backend, store  # noqa: E402
from habridge.domoticz import (  # noqa: E402
    device_to_light,
    fetch_scenes,
    scene_command_url,
    sync_device_states,
    sync_devices,
    sync_scenes,
)
from habridge.models import LightState, Scene  # noqa: E402

SWITCH_DEVICE = {
    "idx": 12,
    "name": "Garden Plug",
    "Type": "Light",
    "SwitchType": "On/Off",
    "On": "Off",
}

DIMMER_DEVICE = {
    "idx": 34,
    "name": "Kitchen Dimmer",
    "Type": "Light",
    "SwitchType": "Dimmer",
    "On": "On",
    "Level": "80",
}

NON_LIGHT_DEVICE = {"idx": 99, "name": "Weather", "Type": "Temperature"}


class TestDeviceMapping(unittest.TestCase):
    """Legacy-format Domoticz devices map to bridge Light objects."""

    def test_switch_urls(self):
        """On/Off device gets switchlight on/off URLs."""
        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080")
        self.assertEqual(light.id, "domo-12")
        self.assertEqual(light.name, "Garden Plug")
        self.assertEqual(light.light_type, "On/Off light")
        self.assertFalse(light.state.on)
        self.assertEqual(light.dim_url, "")

        on_query = urllib.parse.parse_qs(urllib.parse.urlparse(light.on_url).query)
        self.assertEqual(on_query["param"], ["switchlight"])
        self.assertEqual(on_query["idx"], ["12"])
        self.assertEqual(on_query["switchcmd"], ["On"])

        off_query = urllib.parse.parse_qs(urllib.parse.urlparse(light.off_url).query)
        self.assertEqual(off_query["switchcmd"], ["Off"])

    def test_dimmer_mapping(self):
        """Dimmer device maps to Dimmable light with Level -> bri."""
        light = device_to_light(DIMMER_DEVICE, "http://domoticz.local:8080")
        self.assertEqual(light.light_type, "Dimmable light")
        self.assertTrue(light.state.on)
        self.assertEqual(light.state.bri, 203)  # 80% of 254

        dim_query = urllib.parse.parse_qs(urllib.parse.urlparse(light.dim_url).query)
        self.assertEqual(dim_query["switchcmd"], ["Set Level"])
        self.assertEqual(dim_query["level"], ["{bri_pct}"])

    def test_auth_credentials_in_basic_header(self):
        """Credentials become a Basic auth header, not URL parameters."""
        import base64

        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080", "user", "secret")
        expected = "Basic " + base64.b64encode(b"user:secret").decode("ascii")
        self.assertEqual(light.headers.get("Authorization"), expected)
        # Credentials must NOT leak into the command URL anymore.
        query = urllib.parse.parse_qs(urllib.parse.urlparse(light.on_url).query)
        self.assertNotIn("username", query)
        self.assertNotIn("password", query)

    def test_no_credentials_no_header(self):
        """No Authorization header when no credentials are given."""
        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080")
        self.assertEqual(light.headers, {})


class TestSubstitute(unittest.TestCase):
    """backend.substitute renders brightness placeholders."""

    def test_bri_and_pct(self):
        """{bri} and {bri_pct} substitute correctly."""
        state = LightState(bri=127)
        url = backend.substitute("http://x/set/{bri}/{bri_pct}", state)
        self.assertEqual(url, "http://x/set/127/50")


class TestSync(unittest.TestCase):
    """sync_devices adds lights to the store via a fake fetcher."""

    def setUp(self):
        """Install the fake fetcher and start from an empty store."""
        store.bridge_store.lights.clear()

        class FakeDomoticz:
            """Monkeypatched fetcher returning canned devices."""

        import habridge.domoticz as domoticz_module

        self._original = domoticz_module.fetch_light_devices
        # The real fetch_light_devices filters by Type; mirror that here.
        devices = [d for d in (SWITCH_DEVICE, DIMMER_DEVICE, NON_LIGHT_DEVICE) if d.get("Type") == "Light"]
        domoticz_module.fetch_light_devices = lambda *a, **k: (devices, None)
        self._module = domoticz_module

    def tearDown(self):
        """Restore the real fetch_light_devices."""
        self._module.fetch_light_devices = self._original

    def test_sync_adds_only_lights(self):
        """Only Light-type devices are added; re-sync preserves state."""
        added, error = sync_devices(store.bridge_store, "http://domoticz.local:8080")
        self.assertIsNone(error)
        self.assertEqual(added, 2)
        self.assertIn("domo-12", store.bridge_store.lights)
        self.assertIn("domo-34", store.bridge_store.lights)
        self.assertNotIn("domo-99", store.bridge_store.lights)

        # Second sync adds nothing but keeps state.
        store.bridge_store.lights["domo-12"].state.on = True
        store.bridge_store.lights["domo-12"].name_override = "Prise Jardin"
        added_again, error_again = sync_devices(store.bridge_store, "http://domoticz.local:8080")
        self.assertIsNone(error_again)
        self.assertEqual(added_again, 0)
        self.assertTrue(store.bridge_store.lights["domo-12"].state.on)
        # The Alexa name override survives a re-sync with the Domoticz name.
        self.assertEqual(store.bridge_store.lights["domo-12"].name_override, "Prise Jardin")
        self.assertEqual(store.bridge_store.lights["domo-12"].name, "Garden Plug")

    def test_sync_reports_fetch_error(self):
        """An unreachable server surfaces its reason instead of failing silently."""
        self._module.fetch_light_devices = lambda *a, **k: ([], "cannot reach Domoticz: refused")
        added, error = sync_devices(store.bridge_store, "http://domoticz.local:8080")
        self.assertEqual(added, 0)
        self.assertEqual(error, "cannot reach Domoticz: refused")
        self.assertEqual(store.bridge_store.lights, {})

    def test_pull_never_duplicates_by_id_or_name(self):
        """Re-pull adds nothing; a same-name device is not duplicated."""
        sync_devices(store.bridge_store, "http://domoticz.local:8080")
        # A manual device sharing the Domoticz name must not be duplicated.
        sync_devices(store.bridge_store, "http://domoticz.local:8080")
        self.assertEqual(len(store.bridge_store.lights), 2)

        # Same name, different idx (e.g. device recreated in Domoticz):
        # the name match skips it instead of adding a second entry.
        moved = dict(SWITCH_DEVICE, idx=999)
        self._module.fetch_light_devices = lambda *a, **k: ([moved], None)
        added, error = sync_devices(store.bridge_store, "http://domoticz.local:8080")
        self.assertIsNone(error)
        self.assertEqual(added, 0)
        self.assertEqual(len(store.bridge_store.lights), 2)
        self.assertNotIn("domo-999", store.bridge_store.lights)

    def test_pull_keeps_existing_configuration(self):
        """Pull refreshes connection URLs but never touches user config."""
        sync_devices(store.bridge_store, "http://domoticz.local:8080")
        light = store.bridge_store.lights["domo-12"]
        light.name_override = "Prise Jardin"
        light.exposed = False  # user hid it from Alexa
        light.state.on = True
        old_url = light.on_url

        # Domoticz moved to a new host and the user renamed the device there.
        renamed = dict(SWITCH_DEVICE, name="Nouvelle")
        self._module.fetch_light_devices = lambda *a, **k: ([renamed], None)
        added, error = sync_devices(store.bridge_store, "http://newhost:8080")

        self.assertIsNone(error)
        self.assertEqual(added, 0)
        self.assertEqual(light.name_override, "Prise Jardin")  # config kept
        self.assertFalse(light.exposed)                        # hidden stays hidden
        self.assertTrue(light.state.on)                        # state kept
        self.assertEqual(light.name, "Garden Plug")            # name kept (override set)
        self.assertNotEqual(light.on_url, old_url)             # URLs follow new host
        self.assertIn("newhost:8080", light.on_url)


class TestFetchErrorReasons(unittest.TestCase):
    """_fetch_raw_devices must explain *why* Domoticz is unreachable."""

    def test_connection_refused_reason(self):
        """URLError('Connection refused') is explained in the error string."""
        import urllib.error

        import habridge.domoticz as dom

        def boom(req, timeout=None):
            # Stand in for urlopen refusing the connection.
            raise urllib.error.URLError("Connection refused")

        original = dom.urllib.request.urlopen
        dom.urllib.request.urlopen = boom
        try:
            devices, error = dom._fetch_raw_devices("http://x:8080", "", "", 1.0)
        finally:
            dom.urllib.request.urlopen = original
        self.assertEqual(devices, [])
        self.assertIn("cannot reach Domoticz", error)
        self.assertIn("Connection refused", error)

    def test_describe_http_error(self):
        """HTTP errors mention their status code."""
        import urllib.error

        from habridge.domoticz import _describe_exc

        exc = urllib.error.HTTPError("http://x", 404, "Not Found", {}, None)
        self.assertIn("404", _describe_exc(exc))

    def test_describe_timeout(self):
        """Timeout exceptions are described as 'timed out'."""
        from habridge.domoticz import _describe_exc

        self.assertIn("timed out", _describe_exc(TimeoutError()))


class TestNewApiFormat(unittest.TestCase):
    """Domoticz 2025.1+ removed type=devices; records use Status + Light/Switch."""

    NEW_DIMMER = {
        "idx": 7,
        "name": "light-salon-hue-bloom-1",
        "Type": "Light/Switch",
        "SubType": "Switch",
        "SwitchType": "Dimmer",
        "Status": "On",
        "Level": 50,
    }
    NEW_SWITCH = {
        "idx": 1,
        "name": "light-salon-abat-jour",
        "Type": "Light/Switch",
        "SwitchType": "On/Off",
        "Status": "Off",
        "Level": 0,
    }
    SELECTOR = {
        "idx": 4,
        "name": "WallSwitchSalon1 operation mode",
        "Type": "Light/Switch",
        "SwitchType": "Selector",
        "Status": "Off",
    }
    DOOR_CONTACT = {
        "idx": 502,
        "name": "motion-sensor-salon-move",
        "Type": "Light/Switch",
        "SwitchType": "Door Contact",
        "Status": "Closed",
    }

    def test_new_format_dimmer_mapping(self):
        """New-format dimmer: Status On, Level 50 -> bri 127."""
        light = device_to_light(self.NEW_DIMMER, "http://domoticz.local:8080")
        self.assertTrue(light.state.on)
        self.assertEqual(light.state.bri, 127)  # 50% of 254
        self.assertEqual(light.light_type, "Dimmable light")

    def test_new_format_switch_state_off(self):
        """New-format switch honours Status Off."""
        light = device_to_light(self.NEW_SWITCH, "http://domoticz.local:8080")
        self.assertFalse(light.state.on)
        self.assertEqual(light.light_type, "On/Off light")

    def test_filter_keeps_light_family_including_sensors(self):
        """Sensors are imported too — they are just hidden from Alexa later."""
        from habridge.domoticz import _filter_lights

        kept = _filter_lights([self.NEW_DIMMER, self.NEW_SWITCH, self.SELECTOR,
                               self.DOOR_CONTACT, NON_LIGHT_DEVICE])
        self.assertEqual([d["idx"] for d in kept], [7, 1, 4, 502])

    def test_sensor_not_exposed_to_alexa_by_default(self):
        """Selector/contact devices map to hidden Sensor type."""
        for sensor in (self.SELECTOR, self.DOOR_CONTACT):
            light = device_to_light(sensor, "http://domoticz.local:8080")
            self.assertEqual(light.light_type, "Sensor")
            self.assertFalse(light.exposed)

    def test_switches_exposed_by_default(self):
        """Switchable devices stay exposed to Alexa."""
        for switchable in (self.NEW_DIMMER, self.NEW_SWITCH):
            light = device_to_light(switchable, "http://domoticz.local:8080")
            self.assertTrue(light.exposed)
            self.assertNotEqual(light.light_type, "Sensor")

    def test_status_field_wins_over_on_field(self):
        """Status beats a stale On field."""
        device = dict(self.NEW_SWITCH)
        device["On"] = "On"  # stale field must not override Status
        light = device_to_light(device, "http://domoticz.local:8080")
        self.assertFalse(light.state.on)

    def test_legacy_on_field_still_honored(self):
        """Old-style records still use the On field."""
        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080")
        self.assertFalse(light.state.on)
        device = dict(SWITCH_DEVICE)
        device["On"] = "On"
        self.assertTrue(device_to_light(device, "http://domoticz.local:8080").state.on)

    def test_capitalized_name_field(self):
        """Capitalized 'Name' key is accepted."""
        # New API returns "Name" (capitalized); old API returned "name".
        device = dict(self.NEW_SWITCH)
        device["Name"] = "light-salon-abat-jour"
        device.pop("name", None)
        light = device_to_light(device, "http://domoticz.local:8080")
        self.assertEqual(light.name, "light-salon-abat-jour")


class _FakeSceneResponse:
    """Minimal context-manager HTTP response for urlopen monkeypatches."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestSyncScenes(unittest.TestCase):
    """sync_scenes mirrors Domoticz scenes into the store via a fake fetcher."""

    SCENES = [
        {"idx": "1", "Name": "group-light-salon-evening", "Type": "Group", "Status": "On"},
        {"idx": "5", "Name": "ambiance cinema", "Type": "Scene", "Status": "Mixed"},
    ]

    def setUp(self):
        store.bridge_store.scenes.clear()
        import habridge.domoticz as domoticz_module

        self._module = domoticz_module
        self._original = domoticz_module.fetch_scenes
        domoticz_module.fetch_scenes = lambda *a, **k: ([dict(s) for s in self.SCENES], None)

    def tearDown(self):
        self._module.fetch_scenes = self._original
        store.bridge_store.scenes.clear()

    def test_sync_adds_scenes_with_switchscene_command(self):
        """Scenes are added with a switchscene activation command."""
        added, error = sync_scenes(store.bridge_store, "http://domoticz.local:8080")
        self.assertIsNone(error)
        self.assertEqual(added, 2)
        scene = store.bridge_store.scenes["domo-scene-5"]
        self.assertEqual(scene.name, "ambiance cinema")
        self.assertIn("param=switchscene", scene.command_url)
        self.assertIn("idx=5", scene.command_url)
        self.assertIn("switchcmd=On", scene.command_url)
        # Re-sync adds nothing.
        added_again, error_again = sync_scenes(store.bridge_store, "http://domoticz.local:8080")
        self.assertIsNone(error_again)
        self.assertEqual(added_again, 0)

    def test_bridge_native_scenes_untouched(self):
        """Re-sync never duplicates or touches bridge-native scenes."""
        store.bridge_store.scenes["native"] = Scene(id="native", name="Mine")
        sync_scenes(store.bridge_store, "http://domoticz.local:8080")
        self.assertIn("native", store.bridge_store.scenes)
        self.assertEqual(store.bridge_store.scenes["native"].name, "Mine")

    def test_rename_in_domoticz_updates_name(self):
        """A scene renamed in Domoticz keeps its id and picks up the new name."""
        sync_scenes(store.bridge_store, "http://domoticz.local:8080")
        self._module.fetch_scenes = lambda *a, **k: (
            [{"idx": "5", "Name": "Ambiance Ciné", "Type": "Scene"}], None
        )
        sync_scenes(store.bridge_store, "http://domoticz.local:8080")
        self.assertEqual(store.bridge_store.scenes["domo-scene-5"].name, "Ambiance Ciné")

    def test_sync_reports_fetch_error(self):
        """An unreachable server surfaces its reason instead of failing silently."""
        self._module.fetch_scenes = lambda *a, **k: ([], "Domoticz returned HTTP 401")
        added, error = sync_scenes(store.bridge_store, "http://domoticz.local:8080")
        self.assertEqual(added, 0)
        self.assertEqual(error, "Domoticz returned HTTP 401")
        self.assertEqual(store.bridge_store.scenes, {})

    def test_fetch_scene_legacy_fallback(self):
        """Old Domoticz: getscenes is gone (404); legacy type=scenes still works."""
        import io
        import urllib.error

        calls = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            calls.append(url)
            if "getscenes" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            return _FakeSceneResponse(json.dumps({"result": self.SCENES}).encode())

        # setUp patched the module attribute; call the real function directly.
        original = self._module.urllib.request.urlopen
        self._module.urllib.request.urlopen = fake_urlopen
        try:
            records, error = fetch_scenes("http://domoticz.local:8080")
        finally:
            self._module.urllib.request.urlopen = original
        self.assertIsNone(error)
        self.assertEqual(len(records), 2)
        self.assertTrue(any("type=scenes" in url for url in calls))

    def test_scene_command_url_shape(self):
        """The activation command matches the endpoint Domoticz serves."""
        url = scene_command_url("http://domoticz.local:8080", "7")
        self.assertEqual(
            url,
            "http://domoticz.local:8080/json.htm?type=command&param=switchscene"
            "&idx=7&switchcmd=On",
        )


class TestSyncStates(unittest.TestCase):
    """sync_device_states refreshes known lights from Domoticz reality."""

    def setUp(self):
        """Start from an empty store and install the fake fetcher."""
        store.bridge_store.lights.clear()
        import habridge.domoticz as domoticz_module

        self._original = domoticz_module.fetch_light_devices
        devices = [d for d in (SWITCH_DEVICE, DIMMER_DEVICE) if d.get("Type") == "Light"]
        domoticz_module.fetch_light_devices = lambda *a, **k: (devices, None)
        self._module = domoticz_module

    def tearDown(self):
        """Restore the real fetch_light_devices."""
        self._module.fetch_light_devices = self._original

    def test_sync_refreshes_on_and_bri(self):
        """Status/Level overwrite whatever state the bridge last assumed."""
        store.bridge_store.add_light(device_to_light(SWITCH_DEVICE, "http://d"))
        store.bridge_store.add_light(device_to_light(DIMMER_DEVICE, "http://d"))
        # Stale states: Domoticz says the plug is Off, the dimmer is On at 80.
        store.bridge_store.lights["domo-12"].state.on = True
        store.bridge_store.lights["domo-34"].state.on = False
        store.bridge_store.lights["domo-34"].state.bri = 10
        synced, error = sync_device_states(store.bridge_store, "http://d")
        self.assertIsNone(error)
        self.assertEqual(synced, 2)
        self.assertFalse(store.bridge_store.lights["domo-12"].state.on)
        self.assertTrue(store.bridge_store.lights["domo-34"].state.on)
        self.assertEqual(store.bridge_store.lights["domo-34"].state.bri, 203)

    def test_sync_skips_unknown_devices_and_reports_error(self):
        """Devices not in the store are ignored; fetch errors surface."""
        synced, error = sync_device_states(store.bridge_store, "http://d")
        self.assertEqual(synced, 0)
        self.assertIsNone(error)
        self._module.fetch_light_devices = lambda *a, **k: ([], "refused")
        synced, error = sync_device_states(store.bridge_store, "http://d")
        self.assertEqual(synced, 0)
        self.assertEqual(error, "refused")


if __name__ == "__main__":
    unittest.main()
