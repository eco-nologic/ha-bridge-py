"""Error reporting to Domoticz (alerts): URLs, throttling, opt-out."""

import unittest
import urllib.parse
import urllib.request
from unittest import mock

from habridge import alerts


class AlertTests(unittest.TestCase):
    def setUp(self):
        # Reset module state (target + throttle table) between tests.
        alerts.set_target({})
        with alerts._lock:
            alerts._sent_at.clear()

    def _sent_urls(self):
        return [call.args[0].full_url for call in self.urlopen.call_args_list]

    def _patch(self, fail=False):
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
        self._patch()
        self.assertEqual(alerts.report("boom"), "")
        self.urlopen.assert_not_called()
        self.assertFalse(alerts.enabled())

    def test_disabled_flag_silences(self):
        self._patch()
        alerts.set_target({"url": "http://dz:8080", "alerts": False})
        self.assertEqual(alerts.report("boom"), "")
        self.urlopen.assert_not_called()

    def test_report_sends_log_and_notification(self):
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
        self._patch()
        alerts.set_target({"url": "http://dz:8080"})
        # Log call succeeds, notification call fails (no subsystems configured).
        self.urlopen.side_effect = [
            mock.MagicMock(__enter__=mock.MagicMock(), __exit__=mock.MagicMock(return_value=False)),
            urllib.error.URLError("boom"),
        ]
        self.assertEqual(alerts.report("boom"), "")

    def test_unreachable_domoticz_returns_reason_and_never_raises(self):
        self._patch(fail=True)
        alerts.set_target({"url": "http://dz:8080"})
        reason = alerts.report("boom")
        self.assertIn("cannot reach Domoticz", reason)

    def test_identical_messages_are_throttled(self):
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
        self._patch()
        alerts.set_target({"url": "http://dz:8080"})
        alerts.report("boom", key="x")
        alerts.report("boom", key="x", force=True)
        self.assertEqual(self.urlopen.call_count, 4)


if __name__ == "__main__":
    unittest.main()