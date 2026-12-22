"""Migration helper: restrict devices.json exposure to the old ha-bridge set.

The old Java ha-bridge exposed seven Domoticz devices to Alexa (mapping
taken from its live device.db on 2026-12-22). The new bridge exposes every
switchable device by default, so right after the first pull this trims the
list back to Alexa parity; anything else can be re-enabled later from the
web UI ("Expose to Alexa" checkbox).

Usage: python3.9 deploy/restrict_expose.py [devices.json]
"""

import json
import sys

# Devices the old ha-bridge exposed, mapped to their current Domoticz ids:
#   liseuse          -> domo-590  (light-salon-liseuse-3)
#   abat-jour        -> domo-1    (light-salon-abat-jour)
#   color hue        -> domo-9    (light-salon-hue-white-1)
#   color hue tele   -> domo-8    (light-salon-hue-bloom-2)
#   halogene         -> domo-587  (light-salon-halogene-1)
#   lampe tube       -> domo-589  (light-salon-tube-2)
#   lampe dio        -> domo-591  (light-salon-lampe-4)
# ("lampe hue" pointed at the same Domoticz device as "color hue"; the old
# "ambiance cinema" scene is recreated natively in the new bridge.)
KEEP_IDS = {"domo-590", "domo-1", "domo-9", "domo-8", "domo-587", "domo-589", "domo-591"}


def main() -> None:
    """Rewrite devices.json so only KEEP_IDS devices are exposed."""
    path = sys.argv[1] if len(sys.argv) > 1 else "devices.json"
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    lights = data.get("lights", [])
    kept = 0
    for light in lights:
        light["exposed"] = str(light.get("id", "")) in KEEP_IDS
        kept += 1 if light["exposed"] else 0
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    print(f"exposed {kept} device(s) (old-bridge parity) of {len(lights)} total")


if __name__ == "__main__":
    main()