"""Import configuration from the old Java ha-bridge (migration feature).

Reads the old bridge's ``device.db`` (a JSON array of device entries, e.g.
``/home/pi/habridge/data/device.db``) and applies it to this bridge:

* **Alexa names** — each old device name becomes the ``name_override`` of
  the matching Domoticz device (matched via the ``idx`` in its Domoticz
  command URL), so Alexa keeps seeing the familiar names;
* **Exposure parity** — by default only the devices the old bridge exposed
  stay visible to Alexa; other Domoticz devices are hidden from Alexa but
  remain pullable/re-enableable from the web UI ("Expose to Alexa");
* **Scenes** — old ``scene`` entries cannot be imported automatically (the
  new bridge has native scenes); they are reported so you can recreate them.

Used by the CLI (``run.py --import-habridge /path/to/device.db``) and
idempotent: re-running just re-applies the same overrides.

Functions:
    old_device_idx: Domoticz idx of an old device entry ("" when absent).
    load_old_devices: Parse the old device.db JSON (list, [] on any error).
    import_old_bridge: Apply an old device.db to the store; returns a summary.
    import_old_users: Recover the old bridge's Hue API tokens (decrypted
        from habridge.config securityData) into the store's token registry.
"""

import json
import logging
import os
import re

log = logging.getLogger("habridge.migration")

# Domoticz idx inside an old on/off URL; the raw file escapes "=" as
# \u003d inside JSON strings, the parsed value may contain either form.
_IDX_RE = re.compile(r"idx(?:\\u003d|=)(\d+)")


def old_device_idx(entry: dict) -> str:
    """Return the Domoticz idx referenced by an old device entry ("" if none)."""
    match = _IDX_RE.search(str(entry.get("onUrl", "") or ""))
    return match.group(1) if match else ""


def load_old_devices(path: str) -> list:
    """Parse the old ha-bridge ``device.db``; returns ``[]`` on any problem."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def import_old_bridge(bridge_store, path: str, parity: bool = True) -> dict:
    """Apply an old ``device.db`` to ``bridge_store``.

    ``parity=True`` hides every Domoticz device the old bridge did not
    expose. Returns a summary dict: ``imported`` (old name -> light id),
    ``missing`` (old names with no matching device), ``scenes`` (old scene
    names to recreate natively) and ``hidden`` (devices hidden by parity).
    """
    old_devices = load_old_devices(path)
    if not old_devices:
        log.warning("no old-bridge devices found in %s", path)
        return {"imported": {}, "missing": [], "scenes": [], "hidden": 0}

    imported = {}
    missing = []
    scenes = []
    with bridge_store.lock:
        for entry in old_devices:
            if not isinstance(entry, dict) or entry.get("inactive"):
                continue
            name = str(entry.get("name", "") or "?")
            if str(entry.get("deviceType", "") or "") == "scene":
                scenes.append(name)  # recreate natively via the Scenes UI
                continue
            idx = old_device_idx(entry)
            light = bridge_store.lights.get(f"domo-{idx}") if idx else None
            if light is None:
                missing.append(name)
                continue
            light.name_override = name
            light.exposed = True
            imported[name] = light.id

        hidden = 0
        if parity:
            # Alexa parity: only the imported devices stay visible; the rest
            # remain in the UI and can be re-enabled individually.
            imported_ids = set(imported.values())
            for light_id, light in bridge_store.lights.items():
                if light_id.startswith("domo-") and light_id not in imported_ids:
                    if light.exposed:
                        light.exposed = False
                        hidden += 1

    summary = {"imported": imported, "missing": missing, "scenes": scenes, "hidden": hidden}
    log.info(
        "old ha-bridge import: %d imported, %d hidden, %d missing, %d scene(s) to recreate",
        len(imported), hidden, len(missing), len(scenes),
    )
    return summary


def import_old_users(bridge_store, config_path: str, runsh_dir: str = "") -> dict:
    """Recover the old bridge's Hue API tokens into ``bridge_store``.

    The old Java ha-bridge keeps its paired users (the 32-hex tokens the
    Echos hold) encrypted inside ``habridge.config``; decrypting them lets
    already-paired apps keep working without re-pairing. Returns
    ``{token: label}`` (empty when the config is missing or undecryptable).
    """
    from .legacy_security import candidate_keys, extract_tokens

    if not runsh_dir:
        # Default layout: <root>/data/device.db and <root>/config/habridge.config
        # with <root>/run.sh holding any -Dsecurity.key override.
        db_dir = os.path.dirname(os.path.abspath(config_path))
        runsh_dir = os.path.dirname(db_dir)
    tokens = extract_tokens(config_path, candidate_keys(runsh_dir))
    if tokens:
        with bridge_store.lock:
            bridge_store.tokens.update(tokens)
        log.info("recovered %d old ha-bridge API token(s)", len(tokens))
    return tokens