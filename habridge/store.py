"""Shared, thread-safe application state."""

import threading
from typing import Dict


class Store:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.bridge: Dict[str, object] = {}
        self.lights: Dict[str, object] = {}
        self.groups: Dict[str, object] = {}
        self.scenes: Dict[str, object] = {}
        # A fixed username mimics an already-paired Hue bridge so Alexa does
        # not have to run the full user-creation handshake.
        self.username = "habridgepy0123456789"

    def add_light(self, light) -> None:
        with self.lock:
            self.lights[light.id] = light


# Module-level singleton used across the server, SSDP responder and tests.
bridge_store = Store()