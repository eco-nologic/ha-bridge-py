"""Error reporting to Domoticz (alerts): URLs, throttling, opt-out.

Covers the habridge.alerts module: what URLs are built when an error is
reported, throttling of duplicate messages, the opt-out flag, and the
guarantee that reporting never raises.

Functions:
    AlertTests: test suite for the alerts module (mocked urlopen).
        setUp: reset alert target and throttle state between tests.
        _sent_urls: collect the URLs passed to the mocked urlopen.
        _patch: replace urllib.request.urlopen with a mock.
        test_no_target_reports_nothing: no target means no HTTP calls.
        test_disabled_flag_silences: alerts: False suppresses all calls.
        test_report_sends_log_and_notification: report builds both Domoticz
            URLs with the right query params and auth header.
        test_notification_failure_is_tolerated: a failed notification does
            not break report().
        test_unreachable_domoticz_returns_reason_and_never_raises: network
            errors become a reason string, never an exception.
        test_identical_messages_are_throttled: same key is not resent.
        test_force_bypasses_throttle: force=True resends despite throttle.
"""

import unittest
import urllib.parse
import urllib.request
from unittest import mock

from habridge import alerts


class AlertTests(unittest.TestCase):
    """Tests for habridge.alerts with a mocked urlopen."""

    def setUp(self):
        """Reset alert target and throttle state before each test."""
        # Reset module state (target + throttle table) between tests.
        alerts.set_target({})
        with alerts._lock:
            alerts._sent_at.clear()

    def _sent_urls(self):
        """Return the full URLs passed to the mocked urlopen."""
        return [call.args[0].full_url for call in self.urlopen.call_args_list]

    def _patch(self, fail=False):
        """Replace urllib.request.urlopen with a mock; fail=True makes it raise."""
        self.urlopen = mock.MagicMock()
        if fail:
            self.urlopen.side_effect = urllib.error.URLError("no route to host")
        else:
            self.urlopen.return_value.__enter__ = mock.MagicMock()
            self.urlopen.return_value.__exit__ = mock.MagicMock(return_value=False)
        patcher = mock.patch.object(urllib.request, "urlopen", self.urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_target_reports_nothing(self):
        """With no target configured, report is a no-op and alerts stay off."""
        self._patch()
        self.assertEqual(alerts.report("boom"), "")
        self.urlopen.assert_not_called()
        self.assertFalse(alerts.enabled())

    def test_disabled_flag_silences(self):
        """The "alerts": False opt-out suppresses all HTTP calls."""
        self._patch()
        alerts.set_target({"url": "http://dz:8080", "alerts": False})
        self.assertEqual(alerts.report("boom"), "")
        self.urlopen.assert_not_called()

    def test_report_sends_log_and_notification(self):
        """Report issues addlogmessage then sendnotification with auth header."""
        self._patch()
        alerts.set_target({"url": "http://dz:8080", "username": "u", "password": "p"})
        self.assertTrue(alerts.enabled())
        self.assertEqual(alerts.report("device command failed"), "")
        urls = self._sent_urls()
        self.assertEqual(len(urls), 2)
        log_q = urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)
        self.assertEqual(log_q["param"], ["addlogmessage"])
        self.assertEqual(log_q["level"], ["4"])
        self.assertIn("ha-bridge-py: device command failed", log_q["message"][0])
        notif_q = urllib.parse.parse_qs(urllib.parse.urlparse(urls[1]).query)
        self.assertEqual(notif_q["param"], ["sendnotification"])
        self.assertEqual(notif_q["subject"], ["ha-bridge-py"])
        # Basic auth header is attached.
        headers = self.urlopen.call_args_list[0].args[0].headers
        self.assertIn("Authorization", headers)

    def test_notification_failure_is_tolerated(self):
        """A failure on the notification call does not break report()."""
        self._patch()
        alerts.set_target({"url": "http://dz:8080"})
        # Log call succeeds, notification call fails (no subsystems configured).
        self.urlopen.side_effect = [
            mock.MagicMock(__enter__=mock.MagicMock(), __exit__=mock.MagicMock(return_value=False)),
            urllib.error.URLError("boom"),
        ]
        self.assertEqual(alerts.report("boom"), "")

    def test_unreachable_domoticz_returns_reason_and_never_raises(self):
        """Unreachable Domoticz yields a reason string, never an exception."""
        self._patch(fail=True)
        alerts.set_target({"url": "http://dz:8080"})
        reason = alerts.report("boom")
        self.assertIn("cannot reach Domoticz", reason)

    def test_identical_messages_are_throttled(self):
        """Repeated reports with the same key are sent only once."""
        self._patch()
        alerts.set_target({"url": "http://dz:8080"})
        self.assertEqual(alerts.report("same problem", key="x"), "")
        self.assertEqual(self.urlopen.call_count, 2)
        # Same key again: throttled, nothing sent.
        self.assertEqual(alerts.report("same problem", key="x"), "")
        self.assertEqual(self.urlopen.call_count, 2)
        # Different key: goes through.
        alerts.report("other problem", key="y")
        self.assertEqual(self.urlopen.call_count, 4)

    def test_force_bypasses_throttle(self):
        """force=True sends the message again despite throttling."""
        self._patch()
        alerts.set_target({"url": "http://dz:8080"})
        alerts.report("boom", key="x")
        alerts.report("boom", key="x", force=True)
        self.assertEqual(self.urlopen.call_count, 4)


if __name__ == "__main__":
    unittest.main()