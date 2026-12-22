"""Tests for devices.json persistence.

Covers habridge.persistence: a save/load roundtrip for the light store,
graceful handling of a missing or corrupt file, and atomic writes that
leave no temp files behind.

Functions:
    TestPersistence: tests for save_devices / load_devices.
        setUp: clear the shared bridge store between tests.
        test_roundtrip: saved lights reload with all fields intact.
        test_load_missing_file_returns_empty: absent file yields [].
        test_load_corrupt_file_returns_empty: invalid JSON yields [].
        test_save_is_atomic_no_temp_leftovers: no temp files remain after
            a save.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import store  # noqa: E402
from habridge.models import Light  # noqa: E402
from habridge.persistence import load_devices, save_devices  # noqa: E402


class TestPersistence(unittest.TestCase):
    """Tests for devices.json save/load behaviour."""

    def setUp(self):
        """Start each test with an empty bridge store."""
        store.bridge_store.lights.clear()

    def test_roundtrip(self):
        """A saved light reloads with all fields and defaults intact."""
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
        """A missing file is treated as an empty device list."""
        self.assertEqual(load_devices("does/not/exist.json"), [])

    def test_load_corrupt_file_returns_empty(self):
        """Unparseable JSON is tolerated and yields an empty list."""
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "devices.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            self.assertEqual(load_devices(path), [])

    def test_save_is_atomic_no_temp_leftovers(self):
        """After save, the directory holds only devices.json (no temp file)."""
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "devices.json")
            save_devices(path, store.bridge_store)
            self.assertEqual(os.listdir(directory), ["devices.json"])


if __name__ == "__main__":
    unittest.main()