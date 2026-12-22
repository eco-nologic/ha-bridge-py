"""Tests for the old ha-bridge migration feature (habridge/migration.py).

Classes:
    MigrationTests: device.db parsing, name overrides, exposure parity.
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import store  # noqa: E402
from habridge.migration import import_old_bridge, load_old_devices, old_device_idx  # noqa: E402
from habridge.models import Light  # noqa: E402


def _old_entry(name: str, idx: int, device_type: str = "switch") -> dict:
    """Build one old-bridge device.db entry (real JSON-escaped URL style)."""
    on = json.dumps([{"item": f"http://192.168.0.20:8080/json.htm?type=command&param=switchlight&idx={idx}&switchcmd=On",
                      "type": "domoticzDevice"}])
    return {
        "id": "1",
        "uniqueid": "00:17:88:5E:D3:01-01",
        "name": name,
        "deviceType": device_type,
        "targetDevice": "domoticz",
        "onUrl": on,
        "offUrl": on.replace("On", "Off"),
        "inactive": False,
    }


class MigrationTests(unittest.TestCase):
    """import_old_bridge against a store pre-loaded with Domoticz devices."""

    def setUp(self):
        """Fresh store with three Domoticz lights, all exposed by default."""
        store.bridge_store.lights.clear()
        for idx, name in [(1, "abat-jour"), (8, "hue-bloom"), (9, "hue-white")]:
            store.bridge_store.lights[f"domo-{idx}"] = Light(
                id=f"domo-{idx}", name=name, light_type="On/Off light",
                on_url=f"http://d/json.htm?idx={idx}&switchcmd=On",
            )
        # A device the old bridge did NOT expose.
        store.bridge_store.lights["domo-77"] = Light(id="domo-77", name="other")

    def _write_db(self, entries) -> str:
        """Write entries to a temp device.db and return its path."""
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
        self.addCleanup(os.unlink, path)
        return path

    def test_old_device_idx_parses_escaped_urls(self):
        """The idx is found in both plain and \\u003d-escaped command URLs."""
        entry = _old_entry("x", 42)
        self.assertEqual(old_device_idx(entry), "42")
        entry["onUrl"] = entry["onUrl"].replace("&idx=", "&idx\\u003d")
        self.assertEqual(old_device_idx(entry), "42")
        self.assertEqual(old_device_idx({"onUrl": "[]"}), "")

    def test_import_sets_names_and_parity(self):
        """Old names become overrides; unlisted devices are hidden."""
        path = self._write_db([
            _old_entry("Abat Jour", 1),
            _old_entry("Hue blanche", 9),
        ])
        summary = import_old_bridge(store.bridge_store, path)
        self.assertEqual(summary["imported"], {"Abat Jour": "domo-1", "Hue blanche": "domo-9"})
        self.assertEqual(store.bridge_store.lights["domo-1"].name_override, "Abat Jour")
        self.assertTrue(store.bridge_store.lights["domo-9"].exposed)
        self.assertEqual(summary["hidden"], 2)  # domo-8 and domo-77 hidden
        self.assertFalse(store.bridge_store.lights["domo-8"].exposed)
        self.assertFalse(store.bridge_store.lights["domo-77"].exposed)

    def test_import_reports_missing_and_scenes(self):
        """Devices absent from Domoticz and old scenes are reported."""
        path = self._write_db([
            _old_entry("halogene", 587),          # not in the store
            _old_entry("ambiance cinema", 5, device_type="scene"),
            {"name": "off one", "inactive": True, "onUrl": "[]"},
        ])
        summary = import_old_bridge(store.bridge_store, path)
        self.assertEqual(summary["missing"], ["halogene"])
        self.assertEqual(summary["scenes"], ["ambiance cinema"])
        self.assertEqual(summary["imported"], {})

    def test_no_parity_keeps_everything_exposed(self):
        """--no-parity imports names without hiding other devices."""
        path = self._write_db([_old_entry("Abat Jour", 1)])
        summary = import_old_bridge(store.bridge_store, path, parity=False)
        self.assertEqual(summary["hidden"], 0)
        self.assertTrue(store.bridge_store.lights["domo-8"].exposed)
        self.assertEqual(store.bridge_store.lights["domo-1"].name_override, "Abat Jour")

    def test_missing_or_broken_file_is_safe(self):
        """A missing or malformed device.db yields an empty summary, no crash."""
        self.assertEqual(load_old_devices("no/such/file.json"), [])
        summary = import_old_bridge(store.bridge_store, "no/such/file.json")
        self.assertEqual(summary, {"imported": {}, "missing": [], "scenes": [], "hidden": 0})


if __name__ == "__main__":
    unittest.main()