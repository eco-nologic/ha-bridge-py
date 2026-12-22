"""Unit tests for the network-free helpers.

Exercises habridge.ssdp (header parsing, search matching, response
building, discovery events) and habridge.hue (light JSON payloads,
description XML) with no sockets touched.

Functions:
    TestSSDPHelpers: tests for ssdp helper functions and responder.
        test_parse_headers: M-SEARCH headers parse to lowercase keys.
        test_matches_search: ST matching for basic:1 and ssdp:all.
        test_build_response: SSDP response contains status, LOCATION, USN.
        test_discovery_event_emitted_and_throttled: answered probes appear
            in the event feed once per IP.
    TestHuePayloads: tests for hue payload builders.
        test_light_json_defaults: light JSON has expected default state.
        test_alexa_name_override: name_override wins as "name".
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
        """light_json fills in names and a default off/bri state."""
        light = Light(id="1", name="Test", on_url="http://example.invalid/on")
        payload = hue.light_json(light)
        self.assertEqual(payload["name"], "Test")
        self.assertEqual(payload["source_name"], "Test")
        self.assertFalse(payload["state"]["on"])
        self.assertIn("bri", payload["state"])

    def test_alexa_name_override(self):
        """name_override is exposed as "name"; the original stays source_name."""
        light = Light(id="2", name="Domoticz Name", name_override="Bureau Lamp")
        payload = hue.light_json(light)
        self.assertEqual(payload["name"], "Bureau Lamp")
        self.assertEqual(payload["source_name"], "Domoticz Name")

    def test_description_xml_contains_hue_markers(self):
        """description_xml keeps the Philips Bridge markers Alexa checks."""
        xml = hue.description_xml()
        self.assertIn("Royal Philips Electronics", xml)
        self.assertIn("<modelName>Philips hue bridge 2015</modelName>", xml)
        self.assertIn("<deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>", xml)


if __name__ == "__main__":
    unittest.main()