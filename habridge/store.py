"""Shared, thread-safe application state.

Holds the bridge metadata and the light/group/scene registries in plain
dictionaries guarded by a re-entrant lock, so the HTTP server, the SSDP
responder and tests can all read/write them safely. A module-level singleton
``bridge_store`` is the canonical instance.

Functions:
    Store: Shared application state container.
        __init__: Create empty registries, lock, Hue username and token store.
        add_light: Register a light under its id (thread-safe).
        issue_token: Mint a fresh API token for a newly paired app.
        token_ok: True when ``token`` is a known (paired) API token.
    scene_light_id: Virtual switch light id mirroring a scene id.
    scene_for_light: Scene object mirrored by a ``scene-*`` light id.
    sync_scene_lights: Rebuild every scene's virtual switch light.
"""

import secrets
import threading
from typing import Dict

from .models import Light


class Store:
    def __init__(self) -> None:
        """Initialise empty registries plus the re-entrant lock."""
        # RLock: allow re-acquisition from methods that call each other.
        self.lock = threading.RLock()
        self.bridge: Dict[str, object] = {}
        self.lights: Dict[str, object] = {}
        self.groups: Dict[str, object] = {}
        self.scenes: Dict[str, object] = {}
        # A fixed username mimics an already-paired Hue bridge so Alexa does
        # not have to run the full user-creation handshake.
        self.username = "habridgepy0123456789"
        # API-token authentication (Hue-style "username"): every Hue API call
        # must carry a token from this registry. The default token is
        # pre-paired so existing Echo devices keep working; new apps get a
        # fresh token when they pair through the link window. Tokens map to
        # their app label ("" when unknown) and persist in tokens.json.
        self.tokens: Dict[str, str] = {self.username: "pre-paired"}

    def add_light(self, light) -> None:
        """Register a light object in the registry, keyed by its id."""
        with self.lock:
            self.lights[light.id] = light

    def issue_token(self, label: str = "") -> str:
        """Mint and register a fresh 32-char API token; returns the token."""
        with self.lock:
            token = secrets.token_hex(16)
            self.tokens[token] = label
            return token

    def token_ok(self, token: str) -> bool:
        """True when ``token`` belongs to a known (paired) app."""
        with self.lock:
            return token in self.tokens


# Module-level singleton used across the server, SSDP responder and tests.
bridge_store = Store()


def scene_light_id(scene_id: str) -> str:
    """The virtual switch light id mirroring a scene.

    Domoticz scenes carry ids like ``domo-scene-5``; their switch light is
    ``scene-5``. Bridge-native scenes are already ``scene-<hex>`` and keep
    their id. The ``scene-`` prefix keeps the mirrors apart from device
    lights (``domo-<idx>``) in the shared registry.
    """
    return scene_id[5:] if scene_id.startswith("domo-") else scene_id


def scene_for_light(bridge_store, light_id: str):
    """The scene object mirrored by a ``scene-*`` light id, else ``None``.

    Resolves both naming schemes: bridge-native ids match directly, Domoticz
    mirrors get ``domo-`` prepended back (``scene-5`` -> ``domo-scene-5``).
    """
    with bridge_store.lock:
        scene = bridge_store.scenes.get(light_id)
        if scene is not None:
            return scene
        return bridge_store.scenes.get("domo-" + light_id)


def sync_scene_lights(bridge_store) -> int:
    """Rebuild the virtual switch light of every scene; returns the count.

    Alexa's Hue skill never imports Hue scenes as devices, so each scene
    also gets a switch light (id :func:`scene_light_id`) whose on-command
    is the scene activation: Domoticz scenes fire their ``switchscene``
    command URL, bridge-native scenes are applied state-by-state by the
    server. The lights are pure mirrors - name, Alexa name, exposure and
    command all come from the scene - so they are rebuilt from scratch on
    every call and stale entries (scene deleted) disappear.
    """
    with bridge_store.lock:
        wanted = {}
        for scene in bridge_store.scenes.values():
            light_id = scene_light_id(scene.id)
            wanted[light_id] = Light(
                id=light_id,
                name=scene.name,
                name_override=scene.name_override,
                exposed=scene.exposed,
                on_url=scene.command_url,
                headers=dict(scene.command_headers or {}),
            )
        # Replace every existing scene-* light: they are derived, never
        # configured, and the ones whose scene is gone must disappear.
        for key in [k for k in bridge_store.lights if k.startswith("scene-")]:
            del bridge_store.lights[key]
        bridge_store.lights.update(wanted)
    return len(wanted)
