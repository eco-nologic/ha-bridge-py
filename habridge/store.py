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
"""

import secrets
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