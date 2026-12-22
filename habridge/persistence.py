"""Device and scene persistence for SD-card friendly operation.

``devices.json`` and ``scenes.json`` are written only on management actions
(pull, rename, expose toggle, scene create/delete) — never on every state
change — to keep SD card writes minimal. Writes are atomic (temp file +
``os.replace``) so a power cut cannot corrupt the cache.

Functions:
    _atomic_write: Write JSON via temp file + os.replace (crash-safe).
    light_to_dict: Serialize a Light into a JSON-friendly dict.
    light_from_dict: Rebuild a Light from a dict, filling safe defaults.
    save_devices: Atomically persist all known devices to a file.
    load_devices: Read cached devices; [] when missing or unreadable.
    save_scenes: Atomically persist all scenes to a file.
    load_scenes: Read cached scenes; [] when missing or unreadable.
    save_domoticz_config: Atomically persist Domoticz settings to a file.
    load_domoticz_config: Read Domoticz settings; {} when missing.
    save_admin_config: Atomically persist admin login settings to a file.
    load_admin_config: Read admin login settings; {} when missing.
    save_tokens: Atomically persist the API-token registry.
    load_tokens: Read the API-token registry; {} when missing.
"""

import hashlib
import hmac
import json
import os
import secrets
import tempfile

from .models import Light, LightState, Scene


def _atomic_write(path: str, payload: dict, prefix: str) -> None:
    """Write ``payload`` as JSON to ``path`` atomically.

    Writes to a temp file in the same directory first, then renames it into
    place, so a crash mid-write never leaves a half-written cache file.
    """
    # Temp file must share the target directory so os.replace stays on one
    # filesystem (atomic rename); prefix keeps concurrent writers apart.
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        # Best-effort cleanup of the temp file, then re-raise the original
        # error so callers still see the real failure.
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def light_to_dict(light) -> dict:
    """Serialize a Light (including its state) to a JSON-friendly dict."""
    st = light.state
    return {
        "id": light.id,
        "name": light.name,
        "name_override": light.name_override,
        "exposed": light.exposed,
        "type": light.light_type,
        "model_id": light.model_id,
        "unique_id": light.unique_id,
        "sw_version": light.sw_version,
        "on_url": light.on_url,
        "off_url": light.off_url,
        "dim_url": light.dim_url,
        "color_url": light.color_url,
        "status_url": light.status_url,
        "method": light.method,
        "headers": light.headers,
        "body": light.body,
        "state": {"on": st.on, "bri": st.bri},
    }


def light_from_dict(data: dict) -> Light:
    """Rebuild a Light from a cached dict, using safe defaults for missing keys."""
    st = data.get("state", {}) or {}
    return Light(
        id=str(data.get("id")),
        name=data.get("name", f"Light {data.get('id')}"),
        name_override=data.get("name_override", "") or "",
        exposed=bool(data.get("exposed", True)),
        light_type=data.get("type", "Dimmable light"),
        model_id=data.get("model_id", "HB-Light"),
        unique_id=data.get("unique_id", ""),
        sw_version=data.get("sw_version", "1.0.0"),
        on_url=data.get("on_url", ""),
        off_url=data.get("off_url", ""),
        dim_url=data.get("dim_url", ""),
        color_url=data.get("color_url", ""),
        status_url=data.get("status_url", ""),
        method=str(data.get("method", "GET")).upper(),
        headers=data.get("headers", {}) or {},
        body=data.get("body", ""),
        state=LightState(on=bool(st.get("on", False)), bri=int(st.get("bri", 254))),
    )


def save_devices(path: str, bridge_store) -> None:
    """Atomically write all known devices to ``path``."""
    payload = {
        "version": 1,
        "lights": [light_to_dict(light) for light in bridge_store.lights.values()],
    }
    _atomic_write(path, payload, ".devices-")


def load_devices(path: str) -> list:
    """Read cached devices; returns an empty list if missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return []

    lights = []
    # Skip malformed entries individually so one bad record can't wipe the cache.
    for entry in data.get("lights", []):
        try:
            lights.append(light_from_dict(entry))
        except (KeyError, TypeError, ValueError):
            continue
    return lights


def save_scenes(path: str, bridge_store) -> None:
    """Atomically write all scenes to ``path``."""
    payload = {
        "version": 1,
        "scenes": [
            {
                "id": scene.id,
                "name": scene.name,
                "name_override": scene.name_override,
                "states": scene.states,
                "last_activated": scene.last_activated,
                "command_url": scene.command_url,
                "command_headers": scene.command_headers,
                "exposed": scene.exposed,
            }
            for scene in bridge_store.scenes.values()
        ],
    }
    _atomic_write(path, payload, ".scenes-")


def load_scenes(path: str) -> list:
    """Read cached scenes; returns an empty list if missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return []

    scenes = []
    # Skip malformed entries individually so one bad record can't wipe the cache.
    for entry in data.get("scenes", []):
        try:
            scenes.append(
                Scene(
                    id=str(entry.get("id")),
                    name=entry.get("name", "Scene"),
                    name_override=entry.get("name_override", "") or "",
                    states=entry.get("states", {}) or {},
                    last_activated=entry.get("last_activated", "") or "",
                    command_url=entry.get("command_url", "") or "",
                    command_headers=entry.get("command_headers", {}) or {},
                    exposed=bool(entry.get("exposed", True)),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return scenes


def save_domoticz_config(path: str, cfg: dict) -> None:
    """Atomically write the Domoticz connection settings to ``path``."""
    payload = {
        "version": 1,
        "url": str(cfg.get("url", "") or ""),
        "username": str(cfg.get("username", "") or ""),
        "password": str(cfg.get("password", "") or ""),
        "alerts": bool(cfg.get("alerts", True)),
    }
    _atomic_write(path, payload, ".domoticz-")


def load_domoticz_config(path: str) -> dict:
    """Read saved Domoticz settings; returns an empty dict if missing."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "url": str(data.get("url", "") or ""),
        "username": str(data.get("username", "") or ""),
        "password": str(data.get("password", "") or ""),
        "alerts": bool(data.get("alerts", True)),
    }


def hash_password(password: str) -> str:
    """Return ``salt$sha256(salt+password)`` — never stores the clear text."""
    salt = secrets.token_hex(8)
    digest = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def check_password(stored: str, password: str) -> bool:
    """Verify ``password`` against a stored ``salt$hash`` (constant-time)."""
    salt, _, digest = str(stored).partition("$")
    if not salt or not digest:
        return False
    expected = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, expected)


def save_admin_config(path: str, cfg: dict) -> None:
    """Atomically write the management login settings to ``path``.

    The password is stored **hashed** (``password_hash``), never in clear
    text: an incoming ``password`` value is hashed before writing, and an
    already-hashed ``password_hash`` is written as-is.
    """
    payload = {
        "version": 1,
        "username": str(cfg.get("username", "") or ""),
        "must_change": bool(cfg.get("must_change", False)),
    }
    password_hash = str(cfg.get("password_hash", "") or "")
    if not password_hash:
        password = str(cfg.get("password", "") or "")
        if password:
            password_hash = hash_password(password)
    if password_hash:
        payload["password_hash"] = password_hash
    _atomic_write(path, payload, ".admin-")


def load_admin_config(path: str) -> dict:
    """Read saved management login settings; empty dict if missing.

    Returns ``password_hash`` when present; legacy files with a clear-text
    ``password`` still load (the server accepts them until the password is
    changed once, at which point they are re-saved hashed).
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {
        "username": str(data.get("username", "") or ""),
        "must_change": bool(data.get("must_change", False)),
    }
    password_hash = str(data.get("password_hash", "") or "")
    if password_hash:
        result["password_hash"] = password_hash
    else:
        result["password"] = str(data.get("password", "") or "")
    return result


def save_tokens(path: str, tokens: dict) -> None:
    """Atomically persist the API-token registry (token -> app label)."""
    payload = {"version": 1, "tokens": {str(t): str(lbl) for t, lbl in tokens.items()}}
    _atomic_write(path, payload, ".tokens-")


def load_tokens(path: str) -> dict:
    """Read the saved API-token registry; {} when missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return {}
    return {str(t): str(lbl) for t, lbl in tokens.items()}