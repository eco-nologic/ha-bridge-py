"""Hue-compatible descriptions and JSON payloads."""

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


def description_xml(urlbase: str = "", name: str = None, uuid: str = None, serial: str = None) -> str:
    bridge = bridge_store.bridge
    name = name or bridge.get("name", "habridge-py")
    uuid = uuid or bridge.get("bridge_id", "221788FFFE000000")
    serial = serial or bridge.get("serial", "C41831FFFE" + str(uuid)[-6:])
    return HUE_DESCRIPTION.format(urlbase=urlbase or advertised_urlbase, name=name, uuid=uuid, serial=serial)


def light_json(light) -> dict:
    st = light.state
    light_type = light.light_type
    if light.supports_color and light_type in ("Dimmable light", "On/Off light"):
        light_type = "Extended color light"
    return {
        "state": {
            "on": st.on,
            "bri": st.bri,
            "hue": st.hue,
            "sat": st.sat,
            "ct": st.ct,
            "effect": st.effect,
            "colormode": st.colormode,
            "alert": st.alert,
            "mode": st.mode,
            "reachable": st.reachable,
        },
        "type": light_type,
        "name": light.alexa_name,
        "source_name": light.name,
        # Management flag: False = hidden from Alexa (web UI still sees it).
        "exposed": light.exposed,
        "modelid": light.model_id,
        "manufacturername": "habridge-py",
        "uniqueid": light.uniqueid,
        "swversion": light.sw_version,
    }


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
        "lights": member_ids,
    }


def scene_json(scene) -> dict:
    """Hue-style scene payload."""
    return {
        "name": scene.alexa_name,
        # Management parity with light_json: the Domoticz/source name.
        "source_name": scene.name,
        "type": "Room",
        "lightstates": {
            lid: {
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
    }