"""Load a JSON config file into bridge metadata, lights, groups and rules.

Functions:
    load_config: Parse a JSON config file into bridge/lights/domoticz/groups/rules.
"""

import json
from typing import Dict, List, Tuple

from .models import Group, Light, LightState
from .rules import Rule, parse_rules

DEFAULT_BRIDGE: Dict[str, object] = {
    "name": "habridge-py",
    "mac": "00:17:88:00:00:00",
    "bridge_id": "221788FFFE000000",
    "ip_address": "",
    "port": 80,
}


def load_config(path: str) -> Tuple[Dict[str, object], List[Light], Dict[str, object], List[Group], List[Rule]]:
    """Parse ``path`` and return ``(bridge, lights, domoticz, groups, rules)``.

    ``domoticz`` is the optional discovery section (``url``, ``username``,
    ``password``), or an empty dict when absent.
    """
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)

    # Start from built-in defaults, then overlay whatever the file provides.
    bridge = dict(DEFAULT_BRIDGE)
    bridge.update(raw.get("bridge", {}))
    domoticz = raw.get("domoticz", {}) or {}

    lights: List[Light] = []
    for index, entry in enumerate(raw.get("lights", []), start=1):
        # Missing ids fall back to the 1-based position in the list.
        light_id = str(entry.get("id", index))
        state = LightState(
            on=bool(entry.get("on", False)),
            bri=int(entry.get("bri", 254)),
        )
        lights.append(
            Light(
                id=light_id,
                name=entry.get("name", f"Light {light_id}"),
                light_type=entry.get("type", "Dimmable light"),
                model_id=entry.get("model_id", "HB-Light"),
                unique_id=entry.get("unique_id", ""),
                on_url=entry.get("on_url", ""),
                off_url=entry.get("off_url", ""),
                dim_url=entry.get("dim_url", ""),
                color_url=entry.get("color_url", ""),
                status_url=entry.get("status_url", ""),
                method=str(entry.get("method", "GET")).upper(),
                headers=entry.get("headers", {}) or {},
                body=entry.get("body", ""),
                state=state,
            )
        )

    groups: List[Group] = []
    for index, entry in enumerate(raw.get("groups", []), start=1):
        # Group ids fall back to "group-N"; member ids are normalised to str.
        group_id = str(entry.get("id", f"group-{index}"))
        groups.append(
            Group(
                id=group_id,
                name=entry.get("name", f"Group {group_id}"),
                lights=[str(lid) for lid in entry.get("lights", [])],
                group_type=str(entry.get("type", "Room")),
            )
        )

    rules = parse_rules(raw.get("rules"))

    return bridge, lights, domoticz, groups, rules
