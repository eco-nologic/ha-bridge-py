"""Tests for the backup/restore bundle (habridge.backup).

Covers: building a bundle from state files, timestamped filenames, saving
with pruning of old backups, validation of uploaded bundles (unknown /
unsafe names, bad JSON, wrong version) and applying a bundle over the
state files.

Functions:
    BuildBundleTest: build_bundle picks up existing files, skips missing.
    SaveBackupTest: save_backup writes + prunes beyond KEEP_ON_DISK.
    ValidateBundleTest: accepts good bundles, rejects hostile/broken ones.
    ApplyBundleTest: apply_bundle writes the known state files.
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from habridge import backup  # noqa: E402


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class BuildBundleTest(unittest.TestCase):
    def test_picks_up_existing_files_and_skips_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tokens_path = os.path.join(tmp, "tokens.json")
            _write(tokens_path, json.dumps({"version": 1, "tokens": {}}))
            paths = {
                "tokens.json": tokens_path,
                "config.json": os.path.join(tmp, "config.json"),  # missing
            }
            bundle = backup.build_bundle(paths)
            self.assertEqual(bundle["backup_version"], backup.BACKUP_VERSION)
            self.assertIn("tokens.json", bundle["files"])
            self.assertNotIn("config.json", bundle["files"])
            self.assertTrue(bundle["created_at"])


class SaveBackupTest(unittest.TestCase):
    def test_saves_and_prunes_old_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(backup.KEEP_ON_DISK + 3):
                backup.save_backup({"backup_version": 1, "files": {}}, tmp,
                                   filename="habridge-backup-2026010%d-000000.json" % i)
            kept = [n for n in os.listdir(tmp) if n.startswith("habridge-backup-")]
            self.assertEqual(len(kept), backup.KEEP_ON_DISK)
            # the newest ones survive, the oldest are pruned
            self.assertIn("habridge-backup-2026010%d-000000.json" % (backup.KEEP_ON_DISK + 2), kept)
            self.assertNotIn("habridge-backup-20260100-000000.json", kept)

    def test_filename_pattern(self):
        name = backup.bundle_filename()
        self.assertTrue(name.startswith("habridge-backup-"))
        self.assertTrue(name.endswith(".json"))


class ValidateBundleTest(unittest.TestCase):
    def _good(self):
        return {"backup_version": backup.BACKUP_VERSION,
                "files": {"tokens.json": json.dumps({"version": 1})}}

    def test_accepts_good_bundle(self):
        self.assertEqual(backup.validate_bundle(self._good()), [])

    def test_rejects_unknown_file(self):
        bundle = self._good()
        bundle["files"]["secrets.json"] = "{}"
        self.assertTrue(any("unknown" in e for e in backup.validate_bundle(bundle)))

    def test_rejects_path_traversal(self):
        bundle = self._good()
        bundle["files"]["../tokens.json"] = "{}"
        self.assertTrue(any("unsafe" in e for e in backup.validate_bundle(bundle)))

    def test_rejects_bad_json_content(self):
        bundle = self._good()
        bundle["files"]["tokens.json"] = "not json"
        self.assertTrue(any("not valid JSON" in e for e in backup.validate_bundle(bundle)))

    def test_rejects_wrong_version(self):
        bundle = self._good()
        bundle["backup_version"] = 99
        self.assertTrue(any("backup_version" in e for e in backup.validate_bundle(bundle)))

    def test_rejects_empty_and_non_object(self):
        self.assertTrue(backup.validate_bundle({"backup_version": 1, "files": {}}))
        self.assertTrue(backup.validate_bundle(["nope"]))


class ApplyBundleTest(unittest.TestCase):
    def test_writes_known_state_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tokens_path = os.path.join(tmp, "tokens.json")
            scenes_path = os.path.join(tmp, "scenes.json")
            bundle = {"backup_version": backup.BACKUP_VERSION,
                      "files": {"tokens.json": json.dumps({"version": 1, "tokens": {"t": "x"}}),
                                "scenes.json": json.dumps({"scenes": {}})}}
            paths = {"tokens.json": tokens_path, "scenes.json": scenes_path,
                     "config.json": ""}  # no path configured -> skipped
            written = backup.apply_bundle(bundle, paths)
            self.assertEqual(sorted(written), ["scenes.json", "tokens.json"])
            with open(tokens_path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["tokens"], {"t": "x"})


if __name__ == "__main__":
    unittest.main()