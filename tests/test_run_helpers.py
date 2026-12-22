"""Tests for run.py's startup helpers (IP detection).

_detect_ip feeds the SSDP LOCATION — advertising 127.0.0.1 makes Alexa fetch
its own loopback and never see the bridge (the production discovery failure
this guards against). The helpers must degrade gracefully on non-Linux hosts.

Functions:
    DetectIpTest: _detect_ip finds a real address when the network allows;
        gateway/interface scanners never crash and return sane values.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run  # noqa: E402

_IPV4_RE = r"^$|^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$"


class DetectIpTest(unittest.TestCase):
    """IP-detection helpers used for the SSDP advertise address."""

    def test_detect_ip_returns_valid_ipv4(self):
        ip = run._detect_ip()
        self.assertRegex(ip, r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")

    def test_detect_ip_not_loopback_when_reachable(self):
        """With any route (internet or gateway), a real LAN address wins."""
        if not (run._connect_ip("8.8.8.8") or run._gateway_ip()):
            self.skipTest("no route to any probe target on this machine")
        self.assertNotEqual(run._detect_ip(), "127.0.0.1")

    def test_helpers_never_crash(self):
        """Gateway parse and iface scan return "" or a valid IPv4 everywhere."""
        self.assertRegex(run._gateway_ip(), _IPV4_RE)
        self.assertRegex(run._first_iface_ip(), _IPV4_RE)

    def test_connect_ip_invalid_target(self):
        """An unroutable target yields "" instead of raising."""
        self.assertEqual(run._connect_ip("256.256.256.256"), "")


if __name__ == "__main__":
    unittest.main()