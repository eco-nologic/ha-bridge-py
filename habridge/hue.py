"""Hue-compatible descriptions and JSON payloads."""

import hashlib

from .store import bridge_store

# Byte-compatible with the Philips hue bridge description.xml — and with the
# old Java ha-bridge template these Echos paired with for years. Alexa
# validates deviceType/modelName, so the markers must match exactly.
HUE_DESCRIPTION = """<?xml version="1.0" encoding="UTF-8" ?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
<specVersion>
<major>1</major>
<minor>0</minor>
</specVersion>
<URLBase>{urlbase}</URLBase>
<device>
<deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>
<friendlyName>Philips hue ({name})</friendlyName>
<manufacturer>Royal Philips Electronics</manufacturer>
<manufacturerURL>http://www.philips.com</manufacturerURL>
<modelDescription>Philips hue Personal Wireless Lighting</modelDescription>
<modelName>Philips hue bridge 2015</modelName>
<modelNumber>BSB002</modelNumber>
<modelURL>http://www.meethue.com</modelURL>
<serialNumber>{serial}</serialNumber>
<UDN>uuid:{uuid}</UDN>
<presentationURL>index.html</presentationURL>
<iconList>
<icon>
<mimetype>image/png</mimetype>
<height>48</height>
<width>48</width>
<depth>24</depth>
<url>hue_logo_0.png</url>
</icon>
<icon>
<mimetype>image/png</mimetype>
<height>120</height>
<width>120</width>
<depth>24</depth>
<url>hue_logo_3.png</url>
</icon>
</iconList>
</device>
</root>
"""

# Set by run.py at startup so <URLBase> carries the real bridge address,
# like the Philips firmware does.
advertised_urlbase = ""


# The standard Philips UDN prefix every Hue bridge UUID starts with.
HUE_UDN_PREFIX = "2f402f80-da50-11e1-9b23-"


def udn_uuid(bridge: dict) -> str:
    """The bridge UDN UUID: Philips prefix + the MAC-derived serial.

    A real Hue bridge builds this from its MAC; the SSDP USN and the
    description.xml <UDN> must carry the same value.
    """
    serial = str(bridge.get("serial") or "").replace(":", "").lower()
    if len(serial) != 12 or not all(c in "0123456789abcdef" for c in serial):
        serial = "001788000000"
    return HUE_UDN_PREFIX + serial


def description_xml(urlbase: str = "", name: str = None, uuid: str = None, serial: str = None) -> str:
    bridge = bridge_store.bridge
    name = name or bridge.get("name", "habridge-py")
    serial = str(serial or bridge.get("serial") or "").replace(":", "").lower() or "001788000000"
    uuid = uuid or udn_uuid(bridge)
    return HUE_DESCRIPTION.format(urlbase=urlbase or advertised_urlbase, name=name, uuid=uuid, serial=serial)


def light_json(light) -> dict:
    """Alexa-facing Hue payload for one light.

    Mirrors the Philips wire format the old Java ha-bridge served (its
    ``DeviceResponse``): real Philips model ids, "Philips" as manufacturer
    and no management extras. Alexa's Hue skill is picky about this shape,
    so match it exactly — non-color lights only carry on/bri/alert/reachable
    (the Java bridge's Gson omitted every null field).
    """
    st = light.state
    if light.supports_color:
        state = {
            "on": st.on,
            "bri": st.bri,
            "hue": st.hue,
            "sat": st.sat,
            "ct": st.ct,
            "effect": "none",
            "xy": [0.3146, 0.3303],
            "colormode": st.colormode,
            "alert": st.alert,
            "reachable": st.reachable,
        }
        meta = {
            "type": "Extended color light",
            "modelid": "LCT015",
            "swversion": "1.46.13_r26312",
            "swconfigid": "52E3234B",
            "productid": "Philips-LCT015-1-A19ECLv5",
            "productname": "Hue color lamp",
        }
    else:
        state = {
            "on": st.on,
            "bri": st.bri,
            "alert": st.alert,
            "reachable": st.reachable,
        }
        meta = {"type": "Dimmable light", "modelid": "LWB007", "swversion": "66012040"}
    return {
        "state": state,
        "name": light.alexa_name,
        # MAC-shaped uniqueid: Alexa's Hue skill rejects plain-integer ids
        # (broke discovery for one emulator author); pointsymbol:{} helped
        # one older implementation when discovery failed.
        "uniqueid": mac_uniqueid(light.id),
        "pointsymbol": {},
        "manufacturername": "Philips",
        **meta,
    }


def admin_light_json(light) -> dict:
    """Management payload for /status and the web UI.

    The Alexa wire format plus the internal light type (the UI needs
    "On/Off light"/"Sensor" to pick widgets) and the management flags.
    """
    payload = light_json(light)
    payload["type"] = "Extended color light" if light.supports_color else light.light_type
    payload["source_name"] = light.name
    payload["exposed"] = light.exposed
    return payload


def mac_uniqueid(light_id: str) -> str:
    """Stable MAC-style uniqueid (aa:bb:cc:dd:ee:ff:00:11-xx) for a light.

    Derived from the light id, so it is unique, collision-resistant and
    never changes — the id-to-device map the spec wants persisted is the
    light store itself.
    """
    digest = hashlib.sha1(light_id.encode("utf-8")).digest()
    head = ":".join(f"{b:02x}" for b in digest[:6])
    return f"{head}:00:11-{digest[6]:02x}"


def public_light_id(internal_id: str) -> str:
    """Hue API id for a store light id.

    Domoticz pulls key lights ``domo-<idx>``; real bridges — and the old
    Java ha-bridge — expose numeric ids, which is what Alexa's Hue skill
    expects, so the prefix is stripped on the wire.
    """
    return internal_id[len("domo-"):] if internal_id.startswith("domo-") else internal_id


def resolve_light_id(requested: str):
    """Map an incoming light id (numeric wire id or internal store id) to
    the store key, or ``None`` when no light matches."""
    if requested in bridge_store.lights:
        return requested
    candidate = "domo-" + requested
    return candidate if candidate in bridge_store.lights else None


def group_json(group) -> dict:
    """Hue group payload with state computed from member lights.

    Members hidden from Alexa (``exposed == False``) are excluded so the
    group matches what Alexa actually sees.
    """
    # Exposed member ids are computed once and reused for both the state
    # computation and the "lights" output (no double filtering).
    member_ids = [
        lid for lid in group.lights
        if lid in bridge_store.lights and bridge_store.lights[lid].exposed
    ]
    members = [bridge_store.lights[lid] for lid in member_ids]
    on_members = [m for m in members if m.state.on]
    on = bool(on_members)
    if on_members:
        bri = round(sum(m.state.bri for m in on_members) / len(on_members))
        hue_val = round(sum(m.state.hue for m in on_members) / len(on_members))
        sat = round(sum(m.state.sat for m in on_members) / len(on_members))
    else:
        bri = members[0].state.bri if members else 254
        hue_val = 0
        sat = 0

    state = {
        "on": on,
        "any_on": on,
        "all_on": bool(members) and len(on_members) == len(members),
        "bri": bri,
        "hue": hue_val,
        "sat": sat,
        "colormode": "hs",
        "reachable": all(m.state.reachable for m in members) if members else False,
    }
    return {
        "state": state,
        "action": dict(state),
        "name": group.name,
        "type": group.group_type,
        "modelid": "HB-Group",
        "class": "RenderingGroup",
        "lights": [public_light_id(lid) for lid in member_ids],
    }


def scene_json(scene) -> dict:
    """Hue-style scene payload."""
    return {
        "name": scene.alexa_name,
        # Management parity with light_json: the Domoticz/source name.
        "source_name": scene.name,
        "type": "Room",
        "lightstates": {
            public_light_id(lid): {
                "on": bool(s.get("on", False)),
                "bri": int(s.get("bri", 254)),
                **({"hue": int(s["hue"]), "sat": int(s.get("sat", 0))} if "hue" in s else {}),
            }
            for lid, s in scene.states.items()
        },
        "laststate": "active" if scene.last_activated else "inactive",
        "partial": False,
        "version": 2,
    }


def config_json(bridge: dict) -> dict:
    return {
        "name": bridge.get("name", "habridge-py"),
        "zigbeechannel": 25,
        "mac": bridge.get("mac", "00:17:88:00:00:00"),
        "dhcp": True,
        "ipaddress": bridge.get("ip_address", "127.0.0.1"),
        "port": bridge.get("port", 80),
        "bridgeid": bridge.get("bridge_id", "221788FFFE000000"),
        "modelid": "BRIDGE",
        "swversion": "01003542",
        "apiversion": "1.38.0",
        "factorynew": False,
        "linkbutton": True,
        "UTC": "2024-01-01T00:00:00Z",
        # Paired apps, like a real bridge reports them.
        "whitelist": {str(t): {"name": str(lab) if lab else "hue"}
                      for t, lab in bridge_store.tokens.items()},
    }