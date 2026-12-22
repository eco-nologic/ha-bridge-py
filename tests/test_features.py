"""Unit tests for color handling, rules engine and scene persistence."""

import os
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import store  # noqa: E402
from habridge.backend import apply_changes, substitute  # noqa: E402
from habridge.models import Group, Light, Scene  # noqa: E402
from habridge.persistence import (  # noqa: E402
    load_domoticz_config,
    load_scenes,
    save_domoticz_config,
    save_scenes,
)
from habridge.rules import Rule, apply_rule, parse_rules, should_fire  # noqa: E402


class TestSubstitute(unittest.TestCase):
    def test_all_placeholders(self):
        light = Light(id="1", name="x")
        light.state.bri = 127
        light.state.hue = 32768
        light.state.sat = 200
        light.state.ct = 370
        url = substitute(
            "http://x/c?b={bri}&p={bri_pct}&h={hue}&s={sat}&c={ct}", light.state
        )
        self.assertEqual(url, "http://x/c?b=127&p=50&h=32768&s=200&c=370")


class TestApplyChanges(unittest.TestCase):
    def _light(self, **kwargs):
        return Light(id="1", name="x", **kwargs)

    def test_color_wins_and_sets_colormode_hs(self):
        light = self._light(
            on_url="http://x/on", off_url="http://x/off", color_url="http://x/c?h={hue}&s={sat}"
        )
        success, url = apply_changes(light, {"on": True, "hue": 100, "sat": 50})
        self.assertEqual(url, "http://x/c?h=100&s=50")
        self.assertEqual(light.state.colormode, "hs")
        self.assertTrue(light.state.on)
        self.assertIn("hue", success)

    def test_ct_sets_colormode_ct(self):
        light = self._light(color_url="http://x/c?c={ct}")
        _, url = apply_changes(light, {"ct": 370})
        self.assertEqual(url, "http://x/c?c=370")
        self.assertEqual(light.state.colormode, "ct")

    def test_dim_when_on_and_bri(self):
        light = self._light(on_url="http://x/on", dim_url="http://x/d/{bri}")
        _, url = apply_changes(light, {"on": True, "bri": 100})
        self.assertEqual(url, "http://x/d/100")

    def test_on_off_urls(self):
        light = self._light(on_url="http://x/on", off_url="http://x/off")
        _, url_on = apply_changes(light, {"on": True})
        _, url_off = apply_changes(light, {"on": False})
        self.assertEqual(url_on, "http://x/on")
        self.assertEqual(url_off, "http://x/off")

    def test_color_without_color_url_falls_through(self):
        light = self._light(on_url="http://x/on")
        _, url = apply_changes(light, {"hue": 10})
        self.assertIsNone(url)  # nothing to call for a non-color light

    def test_clamping(self):
        light = self._light(color_url="http://x/c?h={hue}&s={sat}&c={ct}")
        apply_changes(light, {"hue": 999999, "sat": -5, "ct": 9999})
        self.assertEqual(light.state.hue, 65535)
        self.assertEqual(light.state.sat, 0)
        self.assertEqual(light.state.ct, 500)


class TestParseRules(unittest.TestCase):
    def test_valid_and_invalid(self):
        rules = parse_rules(
            [
                {"name": "Good", "time": "23:00", "actions": {"1": {"on": False}}},
                {"name": "Days", "time": "7:5", "days": [0, 6], "scene": "s1"},
                {"name": "Bad time", "time": "25:00", "actions": {"1": {"on": True}}},
                {"name": "Bad day", "time": "10:00", "days": [9], "scene": "s1"},
                {"name": "Nothing", "time": "10:00"},
                "not-an-object",
            ]
        )
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0].time, "23:00")
        self.assertEqual(rules[1].time, "07:05")  # normalized
        self.assertEqual(rules[1].days, [0, 6])


class TestShouldFire(unittest.TestCase):
    def setUp(self):
        self.fired = set()
        # 2026-12-21 is a Monday -> weekday() == 0
        self.monday_2300 = datetime(2026, 12, 21, 23, 0)

    def test_fires_at_exact_time_once(self):
        rule = Rule(name="r", time="23:00")
        self.assertTrue(should_fire(rule, self.monday_2300, self.fired))
        self.assertFalse(should_fire(rule, self.monday_2300, self.fired))

    def test_no_fire_at_other_times(self):
        rule = Rule(name="r", time="23:00")
        self.assertFalse(should_fire(rule, datetime(2026, 12, 21, 22, 59), self.fired))
        self.assertFalse(should_fire(rule, datetime(2026, 12, 21, 23, 1), self.fired))

    def test_day_filter(self):
        rule = Rule(name="r", time="23:00", days=[2])  # Wednesday only
        self.assertFalse(should_fire(rule, self.monday_2300, self.fired))
        wednesday = datetime(2026, 12, 23, 23, 0)
        self.assertTrue(should_fire(rule, wednesday, self.fired))


class TestApplyRule(unittest.TestCase):
    def setUp(self):
        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()

    def tearDown(self):
        store.bridge_store.lights.clear()
        store.bridge_store.scenes.clear()

    def test_rule_with_actions(self):
        light = Light(id="1", name="x", on_url="http://x/on", off_url="http://x/off")
        store.bridge_store.add_light(light)
        rule = Rule(name="off", time="23:00", actions={"1": {"on": False}})
        apply_rule(rule, store.bridge_store)
        self.assertFalse(light.state.on)

    def test_rule_with_scene(self):
        light = Light(id="1", name="x", on_url="http://x/on", off_url="http://x/off")
        store.bridge_store.add_light(light)
        store.bridge_store.scenes["s1"] = Scene(
            id="s1", name="Night", states={"1": {"on": False, "bri": 10}}
        )
        light.state.on = True
        rule = Rule(name="night", time="23:00", scene="s1")
        apply_rule(rule, store.bridge_store)
        self.assertFalse(light.state.on)
        self.assertEqual(light.state.bri, 10)
        self.assertTrue(store.bridge_store.scenes["s1"].last_activated)

    def test_rule_with_unknown_scene_does_nothing(self):
        rule = Rule(name="x", time="23:00", scene="missing")
        apply_rule(rule, store.bridge_store)  # must not raise


class TestScenePersistence(unittest.TestCase):
    def test_roundtrip(self):
        store.bridge_store.scenes.clear()
        store.bridge_store.scenes["s1"] = Scene(
            id="s1", name="Welcome", states={"1": {"on": True, "bri": 200, "hue": 100, "sat": 50}}
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "scenes.json")
            save_scenes(path, store.bridge_store)
            loaded = load_scenes(path)

        store.bridge_store.scenes.clear()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].name, "Welcome")
        self.assertEqual(loaded[0].states["1"]["hue"], 100)

    def test_load_missing_returns_empty(self):
        self.assertEqual(load_scenes("no/such/file.json"), [])


class TestDomoticzConfigPersistence(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "domoticz.json")
            save_domoticz_config(path, {"url": "http://x:8080", "username": "u", "password": "p"})
            loaded = load_domoticz_config(path)
        self.assertEqual(loaded, {"url": "http://x:8080", "username": "u",
                                  "password": "p", "alerts": True})

    def test_load_missing(self):
        self.assertEqual(load_domoticz_config("no/such/file.json"), {})


if __name__ == "__main__":
    unittest.main()