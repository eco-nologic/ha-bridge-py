"""Tests for the self-update module (no network, no real restart).

Functions:
    TestVersionParsing: parse_version and compare_versions edge cases.
    TestLocalVersion: version.txt reading.
    TestPerformUpgrade: unreachable server, up-to-date, older remote and a
        full update against a real (locally built) branch tarball.
"""

import os
import tarfile
import tempfile
import unittest

from habridge import update


class TestVersionParsing(unittest.TestCase):
    """parse_version and compare_versions behave for sane and junk input."""

    def test_parse_version(self):
        self.assertEqual(update.parse_version("1.2.3"), (1, 2, 3))
        self.assertEqual(update.parse_version("1.2"), (1, 2))
        self.assertEqual(update.parse_version("v2.0"), (2, 0))
        self.assertEqual(update.parse_version("1.2.3-rc1"), (1, 2, 3))
        self.assertEqual(update.parse_version("junk"), ())
        self.assertEqual(update.parse_version(""), ())

    def test_compare_versions(self):
        self.assertEqual(update.compare_versions("1.0.1", "1.0.0"), 1)
        self.assertEqual(update.compare_versions("1.0.0", "1.0.1"), -1)
        self.assertEqual(update.compare_versions("1.2", "1.2.0"), 0)
        self.assertEqual(update.compare_versions("1.10.0", "1.9.9"), 1)
        self.assertEqual(update.compare_versions("2.0", "10.0"), -1)


class TestLocalVersion(unittest.TestCase):
    """local_version reads version.txt from an install dir."""

    def test_local_version_reads_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(update.local_version(tmp), "")
            with open(os.path.join(tmp, "version.txt"), "w", encoding="utf-8") as fh:
                fh.write("3.1.4\n")
            self.assertEqual(update.local_version(tmp), "3.1.4")


def _make_archive(path, root="ha-bridge-py-main"):
    """Build a GitHub-style branch tarball: <root>/<file...>."""
    with tempfile.TemporaryDirectory() as stage:
        os.makedirs(os.path.join(stage, root))
        with open(os.path.join(stage, root, "version.txt"), "w", encoding="utf-8") as fh:
            fh.write("9.9.9\n")
        with open(os.path.join(stage, root, "newfile.py"), "w", encoding="utf-8") as fh:
            fh.write("# new\n")
        with tarfile.open(path, "w:gz") as tf:
            tf.add(os.path.join(stage, root), arcname=root)


class TestPerformUpgrade(unittest.TestCase):
    """perform_upgrade paths: offline, no-op, and a real extraction."""

    def test_unreachable_server_reports_failure(self):
        """No route to the version URL is reported, never raised."""
        report = update.perform_upgrade(
            local="1.0.0",
            version_url="http://127.0.0.1:1/v.txt",
            archive_url="http://127.0.0.1:1/a.tgz",
            restart=False,
        )
        self.assertFalse(report["ok"])
        self.assertIn("cannot reach", report["message"])

    def test_older_remote_is_a_noop(self):
        """A remote older than local changes nothing."""
        saved = update.remote_version
        try:
            update.remote_version = lambda url, timeout=30: "0.9.0"
            report = update.perform_upgrade(
                local="1.0.0", restart=False,
                archive_url="http://127.0.0.1:1/a.tgz",
            )
            self.assertTrue(report["ok"])
            self.assertFalse(report["updated"])
            self.assertIn("already up to date", report["message"])
        finally:
            update.remote_version = saved

    def test_newer_remote_extracts_tarball(self):
        """A newer remote downloads, extracts (top dir stripped) and reports."""
        saved_remote, saved_download = update.remote_version, update.download_archive
        try:
            update.remote_version = lambda url, timeout=30: "2.0.0"

            def fake_download(url, dest, timeout=120):
                _make_archive(dest)
                return os.path.getsize(dest)

            update.download_archive = fake_download
            with tempfile.TemporaryDirectory() as target:
                report = update.perform_upgrade(local="1.0.0", target=target, restart=False)
                self.assertTrue(report["ok"])
                self.assertTrue(report["updated"])
                self.assertEqual(report["local"], "1.0.0")
                self.assertEqual(report["remote"], "2.0.0")
                self.assertEqual(report["files"], 2)
                with open(os.path.join(target, "version.txt"), encoding="utf-8") as fh:
                    self.assertEqual(fh.read().strip(), "9.9.9")
                self.assertTrue(os.path.exists(os.path.join(target, "newfile.py")))
                # The wrapper directory itself must not be extracted.
                self.assertFalse(os.path.exists(os.path.join(target, "ha-bridge-py-main")))
        finally:
            update.remote_version, update.download_archive = saved_remote, saved_download


if __name__ == "__main__":
    unittest.main()