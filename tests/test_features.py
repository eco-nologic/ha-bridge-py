"""Unit tests for color handling, rules engine and scene persistence.

Covers URL template substitution, apply_changes colour/URL selection and
clamping, rule parsing/firing/applying against the store, and JSON
persistence of scenes and the Domoticz config.

Functions:
    TestSubstitute: URL placeholder substitution.
        test_all_placeholders: bri/bri_pct/hue/sat/ct all render correctly.
    TestApplyChanges: which URL apply_changes calls for each change kind.
        test_color_wins_and_sets_colormode_hs: hue/sat pick color_url.
        test_ct_sets_colormode_ct: ct-only change sets colormode 'ct'.
        test_dim_when_on_and_bri: on + bri together pick dim_url.
        test_on_off_urls: plain on/off pick on_url/off_url.
        test_color_without_color_url_falls_through: no color_url -> no call.
        test_clamping: hue/sat/ct clamped to valid ranges.
    TestParseRules: rule validation and normalization.
        test_valid_and_invalid: invalid rules dropped, times normalized.
    TestShouldFire: when a rule triggers at a given datetime.
        setUp: fixed Monday 23:00 reference time.
        test_fires_at_exact_time_once: fires once per fired-set.
        test_no_fire_at_other_times: only the exact minute fires.
        test_day_filter: days list restricts firing weekdays.
    TestApplyRule: applying rules to the store.
        setUp: clear shared store state.
        tearDown: clear the store after each test.
        test_rule_with_actions: direct actions update light state.
        test_rule_with_scene: scene states applied, last_activated set.
        test_rule_with_unknown_scene_does_nothing: missing scene ignored.
    TestScenePersistence: scenes.json save/load roundtrip.
        test_roundtrip: saved scenes reload with all fields.
        test_load_missing_returns_empty: missing file yields [].
    TestDomoticzConfigPersistence: domoticz.json save/load roundtrip.
        test_roundtrip: config reloads with alerts default added.
        test_load_missing: missing file yields {}.
"""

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
    """Placeholder substitution in command URLs."""

    def test_all_placeholders(self):
        """{bri}, {bri_pct}, {hue}, {sat} and {ct} all substitute."""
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
    """apply_changes picks the right URL for each kind of change."""

    def _light(self, **kwargs):
        """Build a test Light with the given overrides."""
        return Light(id="1", name="x", **kwargs)

    def test_color_wins_and_sets_colormode_hs(self):
        """Hue/sat changes pick color_url and set colormode 'hs'."""
        light = self._light(
            on_url="http://x/on", off_url="http://x/off", color_url="http://x/c?h={hue}&s={sat}"
        )
        success, url = apply_changes(light, {"on": True, "hue": 100, "sat": 50})
        self.assertEqual(url, "http://x/c?h=100&s=50")
        self.assertEqual(light.state.colormode, "hs")
        self.assertTrue(light.state.on)
        self.assertIn("hue", success)

    def test_ct_sets_colormode_ct(self):
        """A ct change picks color_url and sets colormode 'ct'."""
        light = self._light(color_url="http://x/c?c={ct}")
        _, url = apply_changes(light, {"ct": 370})
        self.assertEqual(url, "http://x/c?c=370")
        self.assertEqual(light.state.colormode, "ct")

    def test_dim_when_on_and_bri(self):
        """on + bri together pick dim_url."""
        light = self._light(on_url="http://x/on", dim_url="http://x/d/{bri}")
        _, url = apply_changes(light, {"on": True, "bri": 100})
        self.assertEqual(url, "http://x/d/100")

    def test_on_off_urls(self):
        """Plain on/off pick on_url / off_url."""
        light = self._light(on_url="http://x/on", off_url="http://x/off")
        _, url_on = apply_changes(light, {"on": True})
        _, url_off = apply_changes(light, {"on": False})
        self.assertEqual(url_on, "http://x/on")
        self.assertEqual(url_off, "http://x/off")

    def test_color_without_color_url_falls_through(self):
        """Colour change without color_url calls nothing."""
        light = self._light(on_url="http://x/on")
        _, url = apply_changes(light, {"hue": 10})
        self.assertIsNone(url)  # nothing to call for a non-color light

    def test_clamping(self):
        """Out-of-range hue/sat/ct are clamped to valid bounds."""
        light = self._light(color_url="http://x/c?h={hue}&s={sat}&c={ct}")
        apply_changes(light, {"hue": 999999, "sat": -5, "ct": 9999})
        self.assertEqual(light.state.hue, 65535)
        self.assertEqual(light.state.sat, 0)
        self.assertEqual(light.state.ct, 500)


class TestParseRules(unittest.TestCase):
    """parse_rules validates and normalizes rule dicts."""

    def test_valid_and_invalid(self):
        """Invalid rules are dropped; times and days normalized."""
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
    """should_fire decides whether a rule triggers at a given time."""

    def setUp(self):
        """Prepare the fired-set and a fixed Monday 23:00 reference."""
        self.fired = set()
        # 2026-12-21 is a Monday -> weekday() == 0
        self.monday_2300 = datetime(2026, 12, 21, 23, 0)

    def test_fires_at_exact_time_once(self):
        """Fires once, then not again in the same minute."""
        rule = Rule(name="r", time="23:00")
        self.assertTrue(should_fire(rule, self.monday_2300, self.fired))
        self.assertFalse(should_fire(rule, self.monday_2300, self.fired))

    def test_no_fire_at_other_times(self):
        """Only the exact HH:MM minute fires."""
        rule = Rule(name="r", time="23:00")
        self.assertFalse(should_fire(rule, datetime(2026, 12, 21, 22, 59), self.fired))
        self.assertFalse(should_fire(rule, datetime(2026, 12, 21, 23, 1), self.fired))

    def test_day_filter(self):
        """Rule fires only on the listed weekdays."""
        rule = Rule(name="r", time="23:00", days=[2])  # Wednesday only
        self.assertFalse(should_fire(rule, self.monday_2300, self.fired))
        wednesday = datetime(2026, 12, 23, 23, 0)
        self.assertTrue(should_fire(rule, wednesday, self.fired))


class TestApplyRule(unittest.TestCase):
    """apply_rule pushes rule actions or scenes into the store."""

    def setUp(self):
        """Start each test with an empty store."""
        store.bridge_store.lights.clear()
        store.bridge_store.groups.clear()
        store.bridge_store.scenes.clear()

    def tearDown(self):
        """Clear the store after each test."""
        store.bridge_store.lights.clear()
        store.bridge_store.scenes.clear()

    def test_rule_with_actions(self):
        """Direct actions update the light's state."""
        light = Light(id="1", name="x", on_url="http://x/on", off_url="http://x/off")
        store.bridge_store.add_light(light)
        rule = Rule(name="off", time="23:00", actions={"1": {"on": False}})
        apply_rule(rule, store.bridge_store)
        self.assertFalse(light.state.on)

    def test_rule_with_scene(self):
        """Scene states are applied and last_activated recorded."""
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
        """A missing scene id is ignored without raising."""
        rule = Rule(name="x", time="23:00", scene="missing")
        apply_rule(rule, store.bridge_store)  # must not raise

    def test_rule_with_domoticz_scene_fires_command(self):
        """A Domoticz-managed scene fires its switchscene command, not light states."""
        import habridge.rules as rules_module

        fired = []
        original = rules_module.fire_url
        rules_module.fire_url = lambda url, headers=None: fired.append(url)
        try:
            store.bridge_store.scenes["d1"] = Scene(
                id="d1",
                name="Cinema",
                command_url="http://domoticz.local:8080/json.htm"
                            "?type=command&param=switchscene&idx=5&switchcmd=On",
            )
            rule = Rule(name="cinema", time="20:00", scene="d1")
            apply_rule(rule, store.bridge_store)
            self.assertEqual(len(fired), 1)
            self.assertIn("switchscene", fired[0])
            self.assertTrue(store.bridge_store.scenes["d1"].last_activated)
        finally:
            rules_module.fire_url = original


class TestScenePersistence(unittest.TestCase):
    """Scenes survive a save/load JSON roundtrip."""

    def test_roundtrip(self):
        """Saved scenes reload with all fields intact."""
        store.bridge_store.scenes.clear()
        store.bridge_store.scenes["s1"] = Scene(
            id="s1", name="Welcome", name_override="Salon",
            states={"1": {"on": True, "bri": 200, "hue": 100, "sat": 50}},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "scenes.json")
            save_scenes(path, store.bridge_store)
            loaded = load_scenes(path)

        store.bridge_store.scenes.clear()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].name, "Welcome")
        self.assertEqual(loaded[0].name_override, "Salon")
        self.assertEqual(loaded[0].alexa_name, "Salon")
        self.assertEqual(loaded[0].states["1"]["hue"], 100)

    def test_roundtrip_exposed(self):
        """The Alexa-exposure flag survives a save/load cycle."""
        store.bridge_store.scenes.clear()
        store.bridge_store.scenes["s1"] = Scene(id="s1", name="Shown")
        store.bridge_store.scenes["s2"] = Scene(id="s2", name="Hidden", exposed=False)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "scenes.json")
            save_scenes(path, store.bridge_store)
            loaded = load_scenes(path)

        store.bridge_store.scenes.clear()
        by_id = {s.id: s for s in loaded}
        self.assertTrue(by_id["s1"].exposed)  # the default keeps scenes visible
        self.assertFalse(by_id["s2"].exposed)

    def test_load_missing_returns_empty(self):
        """A missing file loads as an empty list."""
        self.assertEqual(load_scenes("no/such/file.json"), [])


class TestDomoticzConfigPersistence(unittest.TestCase):
    """The Domoticz config survives a save/load JSON roundtrip."""

    def test_roundtrip(self):
        """Config reloads with the alerts default added."""
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "domoticz.json")
            save_domoticz_config(path, {"url": "http://x:8080", "username": "u", "password": "p"})
            loaded = load_domoticz_config(path)
        self.assertEqual(loaded, {"url": "http://x:8080", "username": "u",
                                  "password": "p", "alerts": True})

    def test_load_missing(self):
        """A missing file loads as an empty dict."""
        self.assertEqual(load_domoticz_config("no/such/file.json"), {})


if __name__ == "__main__":
    unittest.main()