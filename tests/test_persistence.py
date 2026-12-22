"""Tests for devices.json persistence."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import store  # noqa: E402
from habridge.models import Light  # noqa: E402
from habridge.persistence import load_devices, save_devices  # noqa: E402


class TestPersistence(unittest.TestCase):
    def setUp(self):
        store.bridge_store.lights.clear()

    def test_roundtrip(self):
        store.bridge_store.add_light(
            Light(
                id="domo-5",
                name="Garden Plug",
                name_override="Prise Jardin",
                light_type="On/Off light",
                model_id="Domoticz",
                on_url="http://domo/on",
                off_url="http://domo/off",
                dim_url="http://domo/set/{bri_pct}",
                method="GET",
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "devices.json")
            save_devices(path, store.bridge_store)
            loaded = load_devices(path)

        self.assertEqual(len(loaded), 1)
        light = loaded[0]
        self.assertEqual(light.id, "domo-5")
        self.assertEqual(light.name, "Garden Plug")
        self.assertEqual(light.name_override, "Prise Jardin")
        self.assertEqual(light.alexa_name, "Prise Jardin")
        self.assertEqual(light.model_id, "Domoticz")
        self.assertEqual(light.dim_url, "http://domo/set/{bri_pct}")
        self.assertFalse(light.state.on)

    def test_load_missing_file_returns_empty(self):
        self.assertEqual(load_devices("does/not/exist.json"), [])

    def test_load_corrupt_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "devices.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            self.assertEqual(load_devices(path), [])

    def test_save_is_atomic_no_temp_leftovers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "devices.json")
            save_devices(path, store.bridge_store)
            self.assertEqual(os.listdir(directory), ["devices.json"])


if __name__ == "__main__":
    unittest.main()