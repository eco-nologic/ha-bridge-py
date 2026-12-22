"""Tests for Domoticz discovery mapping (no network required)."""

import os
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import backend, store  # noqa: E402
from habridge.domoticz import device_to_light, sync_devices  # noqa: E402
from habridge.models import LightState  # noqa: E402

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
    def test_switch_urls(self):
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
        light = device_to_light(DIMMER_DEVICE, "http://domoticz.local:8080")
        self.assertEqual(light.light_type, "Dimmable light")
        self.assertTrue(light.state.on)
        self.assertEqual(light.state.bri, 203)  # 80% of 254

        dim_query = urllib.parse.parse_qs(urllib.parse.urlparse(light.dim_url).query)
        self.assertEqual(dim_query["switchcmd"], ["Set Level"])
        self.assertEqual(dim_query["level"], ["{bri_pct}"])

    def test_auth_credentials_in_basic_header(self):
        import base64

        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080", "user", "secret")
        expected = "Basic " + base64.b64encode(b"user:secret").decode("ascii")
        self.assertEqual(light.headers.get("Authorization"), expected)
        # Credentials must NOT leak into the command URL anymore.
        query = urllib.parse.parse_qs(urllib.parse.urlparse(light.on_url).query)
        self.assertNotIn("username", query)
        self.assertNotIn("password", query)

    def test_no_credentials_no_header(self):
        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080")
        self.assertEqual(light.headers, {})


class TestSubstitute(unittest.TestCase):
    def test_bri_and_pct(self):
        state = LightState(bri=127)
        url = backend.substitute("http://x/set/{bri}/{bri_pct}", state)
        self.assertEqual(url, "http://x/set/127/50")


class TestSync(unittest.TestCase):
    def setUp(self):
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
        self._module.fetch_light_devices = self._original

    def test_sync_adds_only_lights(self):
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


class TestFetchErrorReasons(unittest.TestCase):
    """_fetch_raw_devices must explain *why* Domoticz is unreachable."""

    def test_connection_refused_reason(self):
        import urllib.error

        import habridge.domoticz as dom

        def boom(req, timeout=None):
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
        import urllib.error

        from habridge.domoticz import _describe_exc

        exc = urllib.error.HTTPError("http://x", 404, "Not Found", {}, None)
        self.assertIn("404", _describe_exc(exc))

    def test_describe_timeout(self):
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
        light = device_to_light(self.NEW_DIMMER, "http://domoticz.local:8080")
        self.assertTrue(light.state.on)
        self.assertEqual(light.state.bri, 127)  # 50% of 254
        self.assertEqual(light.light_type, "Dimmable light")

    def test_new_format_switch_state_off(self):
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
        for sensor in (self.SELECTOR, self.DOOR_CONTACT):
            light = device_to_light(sensor, "http://domoticz.local:8080")
            self.assertEqual(light.light_type, "Sensor")
            self.assertFalse(light.exposed)

    def test_switches_exposed_by_default(self):
        for switchable in (self.NEW_DIMMER, self.NEW_SWITCH):
            light = device_to_light(switchable, "http://domoticz.local:8080")
            self.assertTrue(light.exposed)
            self.assertNotEqual(light.light_type, "Sensor")

    def test_status_field_wins_over_on_field(self):
        device = dict(self.NEW_SWITCH)
        device["On"] = "On"  # stale field must not override Status
        light = device_to_light(device, "http://domoticz.local:8080")
        self.assertFalse(light.state.on)

    def test_legacy_on_field_still_honored(self):
        light = device_to_light(SWITCH_DEVICE, "http://domoticz.local:8080")
        self.assertFalse(light.state.on)
        device = dict(SWITCH_DEVICE)
        device["On"] = "On"
        self.assertTrue(device_to_light(device, "http://domoticz.local:8080").state.on)

    def test_capitalized_name_field(self):
        # New API returns "Name" (capitalized); old API returned "name".
        device = dict(self.NEW_SWITCH)
        device["Name"] = "light-salon-abat-jour"
        device.pop("name", None)
        light = device_to_light(device, "http://domoticz.local:8080")
        self.assertEqual(light.name, "light-salon-abat-jour")


if __name__ == "__main__":
    unittest.main()