"""Data model for virtual lights, groups, scenes and their HTTP backends.

Classes:
    LightState: Hue-compatible on/bri/color state of a light.
    Light: Virtual Alexa/Hue light with backend URLs; properties
        ``uniqueid``, ``alexa_name`` and ``supports_color``.
    Group: Named bundle of light ids controllable as one unit.
    Scene: Saved snapshot of light states, activatable on demand.
"""

from dataclasses import dataclass, field
from typing import Dict, List


@dataclass
class LightState:
    """Hue-compatible light state."""

    on: bool = False
    bri: int = 254
    hue: int = 0
    sat: int = 0
    ct: int = 368  # color temperature in mireds (~2700K)
    effect: str = "none"
    colormode: str = "hs"
    alert: str = "none"
    mode: str = "homepattern"
    reachable: bool = True


@dataclass
class Light:
    """A virtual Alexa/Hue light backed by one or more HTTP URLs."""

    id: str
    name: str
    # Optional name shown to Alexa; when empty, `name` is used. Kept separate
    # from `name` so Domoticz renames never clobber the Alexa name.
    name_override: str = ""
    # When False the light is hidden from the Hue API (not exposed to Alexa);
    # it stays fully manageable from the web UI. Toggled per device.
    exposed: bool = True
    light_type: str = "Dimmable light"  # or "On/Off light"
    model_id: str = "HB-Light"
    unique_id: str = ""
    sw_version: str = "1.0.0"

    # Backend endpoints (ha-bridge style). Any may be empty to disable.
    on_url: str = ""
    off_url: str = ""
    dim_url: str = ""
    color_url: str = ""
    status_url: str = ""
    method: str = "GET"
    headers: Dict[str, str] = field(default_factory=dict)
    body: str = ""

    state: LightState = field(default_factory=LightState)

    @property
    def uniqueid(self) -> str:
        """Stable Hue-style unique id, derived from the light id if unset."""
        return self.unique_id or f"habridge-{self.id}"

    @property
    def alexa_name(self) -> str:
        """Name shown to Alexa: the override if set, else the raw name."""
        return self.name_override or self.name

    @property
    def supports_color(self) -> bool:
        """True when a color endpoint is configured."""
        return bool(self.color_url)


@dataclass
class Group:
    """A named bundle of lights controllable as one unit."""

    id: str
    name: str
    lights: List[str] = field(default_factory=list)  # light ids
    group_type: str = "Room"  # Hue group type ("Room" or "Zone")


@dataclass
class Scene:
    """A saved snapshot of light states, activatable on demand."""

    id: str
    name: str
    # Alexa-visible alias; empty falls back to the Domoticz/source name.
    name_override: str = ""
    # light_id -> {"on": bool, "bri": int, "hue"?: int, "sat"?: int, "ct"?: int}
    states: Dict[str, dict] = field(default_factory=dict)
    last_activated: str = ""
    # Domoticz-managed scenes carry the Domoticz command (param=switchscene)
    # that activates the scene; Domoticz keeps the scene plan (which lights,
    # which levels) and applies it itself. Empty for bridge-native scenes,
    # which apply their captured states light-by-light instead.
    command_url: str = ""
    command_headers: dict = field(default_factory=dict)
    # Alexa visibility, like Light.exposed: False keeps the scene out of the
    # Hue API listings; the web UI still sees it and activation still works.
    exposed: bool = True

    @property
    def alexa_name(self) -> str:
        """The name Alexa/Hue clients see (override wins, like Light)."""
        return self.name_override or self.name