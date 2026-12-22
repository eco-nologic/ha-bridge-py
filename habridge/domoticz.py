"""Discover and control lights via the Domoticz JSON API.

Devices are pulled with the command-style API (``type=command&param=getdevices``)
that Domoticz 2025.1+ requires — the old ``type=devices`` calls were removed
there and return 404 — with a fallback to the legacy format for older servers.
Each device becomes a Light whose on/off/dim commands are Domoticz
``switchlight`` calls (already the new command style).

Discovery never crashes the bridge: the fetch helpers return
``(result, error)`` where ``error`` is a human-readable reason when Domoticz
could not be reached, so the caller can show *why* (console, web UI, events).

SD-card friendly: the pull happens once at startup (or on demand via the web
UI / POST /pull) and results are cached in devices.json — no periodic polling.

Functions:
    _auth_headers: Basic auth headers for Domoticz HTTP calls.
    _json_url: Build a ``/json.htm`` URL from a query dict.
    _describe_exc: Human-readable reason for a connection failure.
    _fetch_raw_devices: Fetch raw device list (new API, legacy fallback).
    is_switchable: True for devices Alexa can toggle (on/off, dimmer).
    _filter_lights: Keep light-family device records.
    fetch_light_devices: Fetch and filter lights; returns ``(lights, error)``.
    device_to_light: Map one Domoticz device record to a Light.
    sync_devices: Fetch lights and add only new ones (matched by Domoticz id
                  or name); existing devices keep their configuration.
    scene_command_url: Domoticz ``switchscene`` command URL for a scene.
    fetch_scenes: Fetch scene records (new API, legacy fallback).
    sync_scenes: Mirror Domoticz scenes into the store; activation fires the
                 Domoticz command (Domoticz keeps the scene plan).
"""

import base64
import json
import logging
import socket
import urllib.error
import urllib.parse
import urllib.request

from .models import Light, LightState, Scene

log = logging.getLogger("habridge.domoticz")

# Device Type values across Domoticz versions (old API: "Light"; new API:
# "Light/Switch", "Lighting 2", "Color Switch" for RGB(W) lights; "Lighting 1"
# and "Lighting 3" are plain/secondary light families seen on real servers).
SUPPORTED_TYPES = {"Light", "Light/Switch", "Lighting 1", "Lighting 2", "Lighting 3", "Color Switch"}
# SwitchTypes Alexa can actually toggle (real loads). Everything else —
# sensors, selectors, push buttons, door contacts — is still imported so it
# is visible in the web UI, but hidden from Alexa by default (exposed=False).
SWITCHABLE_SWITCH_TYPES = {"on/off", "dimmer"}

# Both API formats we try, newest first.
_FETCH_ATTEMPTS = (
    {"type": "command", "param": "getdevices", "filter": "light", "used": "true"},
    {"type": "devices", "filter": "light", "used": "true"},
)

# Scene-list formats we try, newest first: Domoticz 2025.1 removed the old
# type=scenes endpoint (404); the command style is the current one.
_SCENE_FETCH_ATTEMPTS = (
    {"type": "command", "param": "getscenes"},
    {"type": "scenes"},
)


def _auth_headers(username: str, password: str) -> dict:
    """HTTP Basic auth headers for Domoticz (works on all versions; newer
    ones reject the old username/password query-parameter style)."""
    if not username and not password:
        return {}
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _json_url(base_url: str, query: dict) -> str:
    """Build a Domoticz ``/json.htm`` URL from a query dict (shared helper)."""
    return base_url.rstrip("/") + "/json.htm?" + urllib.parse.urlencode(query)


def _describe_exc(exc: BaseException) -> str:
    """Human-readable reason for a Domoticz connection failure."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"Domoticz returned HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"cannot reach Domoticz: {exc.reason}"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "connection to Domoticz timed out"
    if isinstance(exc, (ValueError, UnicodeDecodeError)):
        return "Domoticz returned a non-JSON response"
    return str(exc) or exc.__class__.__name__


def _fetch_raw_devices(base_url: str, username: str, password: str, timeout: float):
    """Fetch the raw device list; new command-style API first, legacy fallback.

    Returns ``(devices, error)``: ``error`` is a human-readable reason when
    neither API format produced a device list, otherwise ``None``.
    """
    last_error = "Domoticz returned no devices"
    headers = _auth_headers(username, password)
    for query in _FETCH_ATTEMPTS:
        url = _json_url(base_url, query)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("result"), list):
                return data["result"], None
            last_error = "Domoticz returned an unexpected response (no device list)"
        except Exception as exc:  # noqa: BLE001 - discovery must never crash the bridge
            last_error = _describe_exc(exc)
            log.warning("Domoticz fetch failed (%s): %s", url, last_error)
    return [], last_error


def is_switchable(device: dict) -> bool:
    """True for devices Alexa can actually toggle (on/off loads, dimmers)."""
    return str(device.get("SwitchType", "")).lower() in SWITCHABLE_SWITCH_TYPES


def _filter_lights(devices: list) -> list:
    """Keep light-family devices; sensors pass through too but are imported
    with ``exposed=False`` (see :func:`device_to_light`)."""
    return [
        d for d in devices
        if isinstance(d, dict) and d.get("Type") in SUPPORTED_TYPES
    ]


def fetch_light_devices(base_url: str, username: str = "", password: str = "", timeout: float = 10.0):
    """Return ``(lights, error)``; ``error`` is a reason string when unreachable."""
    devices, error = _fetch_raw_devices(base_url, username, password, timeout)
    return _filter_lights(devices), error


def device_to_light(device: dict, base_url: str, username: str = "", password: str = "") -> Light:
    """Map one Domoticz device record to a Light with Domoticz command URLs.

    Non-switchable devices (sensors, selectors, contacts) are kept but typed
    ``"Sensor"`` and **not exposed to Alexa** unless the user enables them.
    """
    idx = str(device.get("idx"))
    # New API capitalizes field names ("Name"); old API used lowercase "name".
    name = device.get("Name") or device.get("name") or f"Domoticz {idx}"
    switchable = is_switchable(device)
    dimmer = (device.get("SwitchType") or "").lower() == "dimmer"

    def command(switchcmd: str, extra: dict = None) -> str:
        # Build one Domoticz ``switchlight`` command URL (On/Off/Set Level).
        query = {"type": "command", "param": "switchlight", "idx": idx, "switchcmd": switchcmd}
        if extra:
            query.update(extra)
        return _json_url(base_url, query)

    try:
        level = int(float(device.get("Level", 100) or 100))
    except (TypeError, ValueError):
        level = 100
    level = max(0, min(100, level))

    # New API reports state in "Status" ("On"/"Off"); old API used "On".
    status = str(device.get("Status") or device.get("On") or "Off").strip().lower()

    state = LightState(
        on=status == "on",
        # Convert Domoticz percent (0-100) to Hue brightness (1-254).
        bri=max(1, min(254, level * 254 // 100)),
    )

    if not switchable:
        light_type = "Sensor"
    elif dimmer:
        light_type = "Dimmable light"
    else:
        light_type = "On/Off light"

    return Light(
        id=f"domo-{idx}",
        name=name,
        light_type=light_type,
        exposed=switchable,  # sensors stay hidden from Alexa by default
        model_id="Domoticz",
        unique_id=f"domoticz-{idx}",
        on_url=command("On"),
        off_url=command("Off"),
        dim_url=command("Set Level", {"level": "{bri_pct}"}) if dimmer else "",
        headers=_auth_headers(username, password),
        state=state,
    )


def sync_devices(bridge_store, base_url: str, username: str = "", password: str = ""):
    """Fetch Domoticz lights and add only NEW ones to the store.

    Identity is checked two ways, so a pull never duplicates and never
    overwrites the configuration of devices already known:

    * by Domoticz id (``domo-<idx>`` / ``domoticz-<idx>``) — the device is
      already there;
    * by name (case-insensitive) — e.g. a manually configured device or one
      whose idx changed: the incoming record is skipped entirely.

    An existing device keeps its name, Alexa-name override, ``exposed`` flag
    and live state untouched; only its connection details (command URLs and
    auth headers, which depend on the Domoticz URL/credentials) are refreshed
    so it keeps working if those change.

    Returns ``(added, error)`` where ``error`` is a human-readable reason when
    Domoticz could not be reached (``None`` on success), so the caller can
    report *why* a pull failed.
    """
    devices, error = fetch_light_devices(base_url, username, password)
    added = 0
    with bridge_store.lock:
        # Names of already-known devices, for the name-based duplicate check.
        known_names = {light.name.casefold() for light in bridge_store.lights.values()}
        for device in devices:
            light = device_to_light(device, base_url, username, password)
            existing = bridge_store.lights.get(light.id)
            if existing is None:
                if light.name.casefold() in known_names:
                    continue  # same name already present: skip, never duplicate
                bridge_store.lights[light.id] = light
                known_names.add(light.name.casefold())
                added += 1
            else:
                # Refresh connection details only — configuration (name
                # override, exposed flag, state) is never touched.
                existing.on_url = light.on_url
                existing.off_url = light.off_url
                existing.dim_url = light.dim_url
                existing.headers = light.headers
                if not existing.name_override:
                    existing.name = light.name
    return added, error


def sync_device_states(bridge_store, base_url: str, username: str = "", password: str = ""):
    """Refresh the on/bri of every known light from Domoticz; ``(synced, error)``.

    The bridge never polls devices, so its state drifts whenever something
    else flips a load (the Domoticz UI, a wall switch, a scene). The web UI
    fires this once right after an admin login, so the toggles - and the
    Alexa state mirrored from them - show the real thing. Only lights already
    in the store are touched, and nothing is written to disk: state is
    runtime-only by design.
    """
    devices, error = fetch_light_devices(base_url, username, password)
    if error is not None:
        return 0, error
    synced = 0
    with bridge_store.lock:
        for device in devices:
            light = bridge_store.lights.get("domo-" + str(device.get("idx")))
            if light is None:
                continue
            fresh = device_to_light(device, base_url, username, password)
            light.state.on = fresh.state.on
            light.state.bri = fresh.state.bri
            synced += 1
    return synced, None


def scene_command_url(base_url: str, idx, switchcmd: str = "On") -> str:
    """Domoticz command URL that activates (switches On) a scene.

    ``param=switchscene`` with the scene's idx is the endpoint the legacy
    Java ha-bridge used and current Domoticz still serves (verified against
    2025.x: unknown idx -> HTTP 400 "SwitchScene", valid idx -> 200 OK).
    """
    query = {
        "type": "command",
        "param": "switchscene",
        "idx": str(idx),
        "switchcmd": switchcmd,
    }
    return _json_url(base_url, query)


def fetch_scenes(base_url: str, username: str = "", password: str = "", timeout: float = 10.0):
    """Return ``(scenes, error)``; ``error`` is a reason string when unreachable."""
    last_error = "Domoticz returned no scenes"
    headers = _auth_headers(username, password)
    for query in _SCENE_FETCH_ATTEMPTS:
        url = _json_url(base_url, query)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("result"), list):
                return data["result"], None
            last_error = "Domoticz returned an unexpected response (no scene list)"
        except Exception as exc:  # noqa: BLE001 - discovery must never crash the bridge
            last_error = _describe_exc(exc)
            log.warning("Domoticz scene fetch failed (%s): %s", url, last_error)
    return [], last_error


def sync_scenes(bridge_store, base_url: str, username: str = "", password: str = ""):
    """Fetch Domoticz scenes and mirror them into the store; ``(added, error)``.

    Each scene becomes a bridge Scene (id ``domo-scene-<idx>``) whose
    activation fires the Domoticz ``switchscene`` command — Domoticz keeps
    the scene plan (which lights, which levels) and applies it itself, so
    the bridge never needs to know the contents. Bridge-native scenes (the
    ones "Save scene" creates) are never touched; a scene renamed in
    Domoticz picks up its new name on the next pull.

    Returns ``(added, error)`` like :func:`sync_devices` so the caller can
    report *why* a scene pull failed.
    """
    records, error = fetch_scenes(base_url, username, password)
    if error is not None:
        return 0, error

    added = 0
    with bridge_store.lock:
        for record in records:
            if not isinstance(record, dict):
                continue
            idx = record.get("idx")
            if idx is None:
                idx = record.get("ID") or record.get("Id")
            # New API capitalizes field names ("Name"); old API used "name".
            name = str(record.get("Name") or record.get("name") or "").strip()
            if idx is None or not name:
                continue
            scene_id = f"domo-scene-{idx}"
            existing = bridge_store.scenes.get(scene_id)
            if existing is None:
                bridge_store.scenes[scene_id] = Scene(
                    id=scene_id,
                    name=name,
                    command_url=scene_command_url(base_url, idx),
                    command_headers=_auth_headers(username, password),
                )
                added += 1
            else:
                # Renamed or reconfigured in Domoticz: refresh name and command.
                existing.name = name
                existing.command_url = scene_command_url(base_url, idx)
                existing.command_headers = _auth_headers(username, password)
    return added, None