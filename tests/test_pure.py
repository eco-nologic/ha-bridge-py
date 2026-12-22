"""Unit tests for the network-free helpers.

Exercises habridge.ssdp (header parsing, search matching, response
building, discovery events) and habridge.hue (light JSON payloads,
description XML) with no sockets touched.

Functions:
    TestSSDPHelpers: tests for ssdp helper functions and responder.
        test_parse_headers: M-SEARCH headers parse to lowercase keys.
        test_matches_search: ST matching for basic:1 and ssdp:all.
        test_build_response: SSDP response contains status, LOCATION, USN.
        test_ssdp_basic_search_full_usn: basic:1 searches get the capital-B
            ST + full USN suffix (what current Echos accept).
        test_discovery_event_emitted_and_throttled: answered probes appear
            in the event feed once per IP.
    TestHuePayloads: tests for hue payload builders.
        test_light_json_defaults: light JSON mirrors the Philips wire format.
        test_normalize_identity: one MAC-derived identity (config.py).
        test_udn_uuid_from_serial: the UDN UUID = Philips prefix + serial.
        test_light_uniqueid_mac_format: uniqueids are MAC-shaped + stable.
        test_light_json_color: color lights carry the LCT015 color shape.
        test_alexa_name_override: name_override wins as "name"; the admin
            payload keeps source_name/exposed for the web UI.
        test_public_light_id_and_resolve: domo- ids lose the prefix on the
            wire and resolve back to the store key.
        test_description_xml_contains_hue_markers: description XML keeps
            the Philips/Hue markers Alexa expects.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import hue, ssdp  # noqa: E402
from habridge.models import Light  # noqa: E402


class TestSSDPHelpers(unittest.TestCase):
    """Tests for ssdp header parsing, matching, responses and events."""

    def test_parse_headers(self):
        """parse_headers lowercases keys and extracts known fields."""
        message = (
            "M-SEARCH * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:1900\r\n"
            "ST: urn:schemas-upnp-org:device:basic:1\r\n"
            "\r\n"
        )
        headers = ssdp.parse_headers(message)
        self.assertEqual(headers["st"], "urn:schemas-upnp-org:device:basic:1")
        self.assertEqual(headers["host"], "239.255.255.250:1900")

    def test_matches_search(self):
        """matches_search accepts basic:1 (case-insensitive) and ssdp:all."""
        self.assertTrue(ssdp.matches_search("urn:schemas-upnp-org:device:basic:1"))
        self.assertTrue(ssdp.matches_search("ssdp:all"))
        self.assertTrue(ssdp.matches_search('"urn:schemas-upnp-org:device:Basic:1"'))
        self.assertFalse(ssdp.matches_search("some:other:target"))

    def test_build_response(self):
        """build_response emits the Philips-format 200 OK (LOCATION, USN, ids)."""
        response = ssdp.build_response("http://1.2.3.4:80/description.xml", "uuid:ABC",
                                       bridge_id="BRIDGE1")
        self.assertIn(b"HTTP/1.1 200 OK", response)
        self.assertIn(b"LOCATION: http://1.2.3.4:80/description.xml", response)
        self.assertIn(b"USN: uuid:ABC\r\n", response)
        self.assertIn(b"hue-bridgeid: BRIDGE1\r\n", response)
        self.assertIn(b"SERVER: FreeRTOS/6.0.5, UPnP/1.0, IpBridge/1.17.0", response)

    def test_ssdp_basic_search_full_usn(self):
        """basic:1 searches get the capital-B ST + full USN suffix."""
        responder = ssdp.SSDPResponder(
            "http://1.2.3.4/description.xml",
            "uuid:2f402f80-da50-11e1-9b23-aabbccddeeff",
            bridge_id="AABBCCFFFEAABBCCDDEEFF",
        )
        sent = []

        class FakeSock:
            def sendto(self, data, addr):
                sent.append(data)

        responder._sock = FakeSock()
        probe = (b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
                 b"ST: urn:schemas-upnp-org:device:basic:1\r\n\r\n")
        responder._handle(probe, ("192.168.1.50", 51234))
        self.assertEqual(len(sent), 1)
        self.assertIn(b"ST: urn:schemas-upnp-org:device:Basic:1\r\n", sent[0])
        self.assertIn(
            b"USN: uuid:2f402f80-da50-11e1-9b23-aabbccddeeff"
            b"::urn:schemas-upnp-org:device:Basic:1\r\n",
            sent[0],
        )

    def test_discovery_event_emitted_and_throttled(self):
        """An answered M-SEARCH surfaces in the event feed, once per IP."""
        from habridge.events import events

        responder = ssdp.SSDPResponder("http://1.2.3.4/description.xml", "uuid:ABC")
        sent = []

        class FakeSock:
            def sendto(self, data, addr):
                sent.append((data, addr))

        responder._sock = FakeSock()
        probe = b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nST: ssdp:all\r\n\r\n"
        events.clear()
        try:
            responder._handle(probe, ("192.168.1.50", 51234))
            responder._handle(probe, ("192.168.1.50", 51234))  # same IP: throttled
            responder._handle(probe, ("192.168.1.51", 51234))  # other IP: reported
            self.assertEqual(len(sent), 3)  # every probe is still answered
            entries = events.entries()
            self.assertEqual(len(entries), 2)
            self.assertTrue(all(e["kind"] == "discovery" for e in entries))
            self.assertIn("192.168.1.50", entries[0]["message"])
        finally:
            events.clear()


class TestHuePayloads(unittest.TestCase):
    """Tests for the hue JSON and description XML builders."""

    def test_light_json_defaults(self):
        """light_json mirrors the Philips wire format, no management extras."""
        light = Light(id="1", name="Test", on_url="http://example.invalid/on")
        payload = hue.light_json(light)
        self.assertEqual(payload["name"], "Test")
        self.assertEqual(payload["manufacturername"], "Philips")
        self.assertEqual(payload["type"], "Dimmable light")
        self.assertEqual(payload["modelid"], "LWB007")
        self.assertFalse(payload["state"]["on"])
        self.assertIn("bri", payload["state"])
        self.assertNotIn("source_name", payload)
        self.assertNotIn("exposed", payload)
        self.assertNotIn("mode", payload["state"])

    def test_light_json_color(self):
        """Color lights carry the LCT015 shape with color state fields."""
        light = Light(id="domo-2", name="Color", color_url="http://example.invalid/c")
        payload = hue.light_json(light)
        self.assertEqual(payload["type"], "Extended color light")
        self.assertEqual(payload["modelid"], "LCT015")
        self.assertIn("hue", payload["state"])
        self.assertIn("xy", payload["state"])

    def test_alexa_name_override(self):
        """name_override is exposed as "name"; the admin payload keeps the
        Domoticz source name and the exposed flag for the web UI."""
        light = Light(id="2", name="Domoticz Name", name_override="Bureau Lamp")
        payload = hue.light_json(light)
        self.assertEqual(payload["name"], "Bureau Lamp")
        admin = hue.admin_light_json(light)
        self.assertEqual(admin["source_name"], "Domoticz Name")
        self.assertTrue(admin["exposed"])
        self.assertEqual(admin["name"], "Bureau Lamp")

    def test_public_light_id_and_resolve(self):
        """domo- ids lose the prefix on the wire and resolve back."""
        from habridge import store as store_mod
        self.assertEqual(hue.public_light_id("domo-8"), "8")
        self.assertEqual(hue.public_light_id("manual-1"), "manual-1")
        saved = dict(store_mod.bridge_store.lights)
        try:
            store_mod.bridge_store.lights.clear()
            store_mod.bridge_store.lights["domo-8"] = Light(id="domo-8", name="x")
            self.assertEqual(hue.resolve_light_id("8"), "domo-8")
            self.assertEqual(hue.resolve_light_id("domo-8"), "domo-8")
            self.assertIsNone(hue.resolve_light_id("99"))
        finally:
            store_mod.bridge_store.lights.clear()
            store_mod.bridge_store.lights.update(saved)

    def test_normalize_identity(self):
        """One MAC-derived identity; the placeholder MAC yields to a serial."""
        from habridge.config import normalize_identity

        bridge = {"mac": "00:17:88:00:00:00", "serial": "b827ebb1512e",
                  "bridge_id": "2f402f80-da50-11e1-9b23-b827ebb1512e"}
        normalize_identity(bridge)
        self.assertEqual(bridge["mac"], "b8:27:eb:b1:51:2e")
        self.assertEqual(bridge["serial"], "b827ebb1512e")
        self.assertEqual(bridge["bridge_id"], "B827EBFFFEB1512E")

        fresh = {"mac": "00:17:88:00:00:00"}
        normalize_identity(fresh)
        self.assertEqual(fresh["bridge_id"], "001788FFFE000000")
        self.assertEqual(fresh["serial"], "001788000000")

    def test_udn_uuid_from_serial(self):
        """The UDN UUID is the Philips prefix + the MAC-derived serial."""
        self.assertEqual(
            hue.udn_uuid({"serial": "b827ebb1512e"}),
            "2f402f80-da50-11e1-9b23-b827ebb1512e",
        )
        self.assertEqual(
            hue.udn_uuid({}),
            "2f402f80-da50-11e1-9b23-001788000000",
        )

    def test_light_uniqueid_mac_format(self):
        """uniqueids are MAC-shaped, stable per light id, distinct per light."""
        import re

        first = hue.light_json(Light(id="domo-587", name="x"))["uniqueid"]
        again = hue.light_json(Light(id="domo-587", name="y"))["uniqueid"]
        other = hue.light_json(Light(id="domo-8", name="x"))["uniqueid"]
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        self.assertRegex(first, r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}:00:11-[0-9a-f]{2}$")

    def test_description_xml_contains_hue_markers(self):
        """description_xml keeps the Philips Bridge markers Alexa checks."""
        xml = hue.description_xml()
        self.assertIn("Royal Philips Electronics", xml)
        self.assertIn("<modelName>Philips hue bridge 2015</modelName>", xml)
        self.assertIn("<deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>", xml)


if __name__ == "__main__":
    unittest.main()