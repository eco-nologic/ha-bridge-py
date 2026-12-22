"""Unit tests for the scene-as-switch mirrors (store-level, no HTTP).

Alexa's Hue skill never imports Hue scenes as devices, so every scene also
gets a virtual switch light (id "scene-...") whose on-command is the scene
activation. These tests cover the id mapping and the mirror sync in
isolation, on fresh Store instances.

Functions:
    TestSceneLightIds: scene_light_id / scene_for_light mappings.
    TestSyncSceneLights: mirror creation, refresh, pruning and exposure.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge.models import Light, Scene  # noqa: E402
from habridge.store import (  # noqa: E402
    Store,
    scene_for_light,
    scene_light_id,
    sync_scene_lights,
)


class TestSceneLightIds(unittest.TestCase):
    """scene_light_id / scene_for_light keep both scene naming schemes apart."""

    def test_domo_scene_maps_to_scene_prefix(self):
        self.assertEqual(scene_light_id("domo-scene-5"), "scene-5")

    def test_native_scene_id_unchanged(self):
        self.assertEqual(scene_light_id("scene-ab12cd34"), "scene-ab12cd34")

    def test_scene_for_light_resolves_both_schemes(self):
        store = Store()
        store.scenes["domo-scene-5"] = Scene(id="domo-scene-5", name="Cosy")
        store.scenes["scene-ab12cd34"] = Scene(id="scene-ab12cd34", name="Movie")
        self.assertIs(scene_for_light(store, "scene-5"), store.scenes["domo-scene-5"])
        self.assertIs(scene_for_light(store, "scene-ab12cd34"), store.scenes["scene-ab12cd34"])
        self.assertIsNone(scene_for_light(store, "scene-gone"))


class TestSyncSceneLights(unittest.TestCase):
    """sync_scene_lights rebuilds the mirrors from the scene registry."""

    def setUp(self):
        self.store = Store()

    def test_mirror_carries_name_command_and_exposure(self):
        self.store.scenes["domo-scene-5"] = Scene(
            id="domo-scene-5", name="Cosy", name_override="Chic", exposed=False,
            command_url="http://d/json.htm?param=switchscene",
            command_headers={"Authorization": "Basic x"},
        )
        count = sync_scene_lights(self.store)
        self.assertEqual(count, 1)
        light = self.store.lights["scene-5"]
        self.assertEqual(light.name, "Cosy")
        self.assertEqual(light.name_override, "Chic")
        self.assertEqual(light.alexa_name, "Chic")
        self.assertFalse(light.exposed)
        self.assertEqual(light.on_url, "http://d/json.htm?param=switchscene")
        self.assertEqual(light.headers, {"Authorization": "Basic x"})
        self.assertEqual(light.off_url, "")
        self.assertFalse(light.state.on)

    def test_resync_refreshes_and_prunes(self):
        self.store.scenes["domo-scene-5"] = Scene(id="domo-scene-5", name="Cosy")
        sync_scene_lights(self.store)
        # A renamed/hidden scene refreshes its mirror on the next sync.
        scene = self.store.scenes["domo-scene-5"]
        scene.name = "Chic"
        scene.exposed = False
        # A stale mirror (its scene is gone) must disappear.
        self.store.lights["scene-gone"] = Light(id="scene-gone", name="Old")
        # Plain device lights are never touched.
        self.store.lights["domo-1"] = Light(id="domo-1", name="Lamp")
        sync_scene_lights(self.store)
        self.assertEqual(self.store.lights["scene-5"].name, "Chic")
        self.assertFalse(self.store.lights["scene-5"].exposed)
        self.assertNotIn("scene-gone", self.store.lights)
        self.assertIn("domo-1", self.store.lights)

    def test_native_scene_gets_mirror_without_command(self):
        self.store.scenes["scene-ab12cd34"] = Scene(id="scene-ab12cd34", name="Movie")
        sync_scene_lights(self.store)
        light = self.store.lights["scene-ab12cd34"]
        self.assertEqual(light.name, "Movie")
        self.assertEqual(light.on_url, "")

    def test_deleted_scene_removes_mirror(self):
        self.store.scenes["domo-scene-5"] = Scene(
            id="domo-scene-5", name="Cosy", command_url="http://d/x"
        )
        sync_scene_lights(self.store)
        del self.store.scenes["domo-scene-5"]
        sync_scene_lights(self.store)
        self.assertNotIn("scene-5", self.store.lights)


if __name__ == "__main__":
    unittest.main()