"""Shared, thread-safe application state.

Holds the bridge metadata and the light/group/scene registries in plain
dictionaries guarded by a re-entrant lock, so the HTTP server, the SSDP
responder and tests can all read/write them safely. A module-level singleton
``bridge_store`` is the canonical instance.

Functions:
    Store: Shared application state container.
        __init__: Create empty registries, lock and a fixed Hue username.
        add_light: Register a light under its id (thread-safe).
"""

import threading
from typing import Dict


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

    def add_light(self, light) -> None:
        """Register a light object in the registry, keyed by its id."""
        with self.lock:
            self.lights[light.id] = light


# Module-level singleton used across the server, SSDP responder and tests.
bridge_store = Store()