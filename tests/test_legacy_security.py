"""Tests for the old ha-bridge securityData recovery (legacy_security)."""

import base64
import json
import os
import tempfile
import unittest

from habridge import legacy_security as ls
from habridge.migration import import_old_users


def _pad(data: bytes) -> bytes:
    pad = 8 - (len(data) % 8)
    return data + bytes([pad]) * pad


def _encrypt_cbc(plain: bytes, key: str) -> str:
    """Encrypt like the old bridge: PBES1 key + DES-CBC + Base64."""
    des_key, iv = ls._pbe_key_iv(key.encode("utf-8"), ls.SALT, ls.ITERATIONS)
    out = bytearray()
    previous = iv
    for start in range(0, len(plain), 8):
        block = bytes(a ^ b for a, b in zip(plain[start:start + 8], previous))
        enc = ls._des_block(des_key, block, False)
        out += enc
        previous = enc
    return base64.b64encode(bytes(out)).decode("ascii")


class DesTestVectors(unittest.TestCase):
    def test_fips_vector(self):
        """FIPS PUB 81: key 133457799BBCDFF1 on 0123456789ABCDEF."""
        cipher = ls._des_block(bytes.fromhex("133457799BBCDFF1"),
                               bytes.fromhex("0123456789ABCDEF"), False)
        self.assertEqual(cipher.hex().upper(), "85E813540F0AB405")

    def test_round_trip(self):
        key = bytes.fromhex("0E329232EA6D0D73")
        block = bytes(range(8))
        self.assertEqual(ls._des_block(key, ls._des_block(key, block, False), True), block)


class PbeDerivationTest(unittest.TestCase):
    def test_key_iv_lengths(self):
        key, iv = ls._pbe_key_iv(b"secret", ls.SALT, ls.ITERATIONS)
        self.assertEqual(len(key), 8)
        self.assertEqual(len(iv), 8)

    def test_iterations_matter(self):
        one, _ = ls._pbe_key_iv(b"secret", ls.SALT, 1)
        twenty, _ = ls._pbe_key_iv(b"secret", ls.SALT, 20)
        self.assertNotEqual(one, twenty)


class DecryptSecurityDataTest(unittest.TestCase):
    def test_round_trip(self):
        payload = json.dumps({"users": {"abc123": {"username": "abc123"}}}).encode("utf-8")
        blob = _encrypt_cbc(_pad(payload), ls.DEFAULT_KEY)
        self.assertEqual(json.loads(ls.decrypt_security_data(blob, ls.DEFAULT_KEY)),
                         json.loads(payload.decode("utf-8")))

    def test_wrong_key_raises(self):
        blob = _encrypt_cbc(_pad(b"some plaintext!!"), "key-one")
        with self.assertRaises(ValueError):
            ls.decrypt_security_data(blob, "key-two")

    def test_bad_length_raises(self):
        with self.assertRaises(ValueError):
            ls.decrypt_security_data(base64.b64encode(b"short").decode(), ls.DEFAULT_KEY)


class CandidateKeysTest(unittest.TestCase):
    def test_reads_runsh_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            runsh = os.path.join(tmp, "run.sh")
            with open(runsh, "w", encoding="utf-8") as fh:
                fh.write("java -jar -Dsecurity.key=mySecretKey1 -Dconfig.file=x /ha-bridge.jar\n")
            keys = ls.candidate_keys(tmp)
            self.assertIn(ls.DEFAULT_KEY, keys)
            self.assertIn("mySecretKey1", keys)

    def test_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys = ls.candidate_keys(tmp)
            self.assertEqual(len(keys), len(set(keys)))


class ExtractTokensTest(unittest.TestCase):
    def _write_config(self, tmp, users, key):
        descriptor = {"useLinkButton": True, "whitelist": users}
        blob = _encrypt_cbc(_pad(json.dumps(descriptor).encode("utf-8")), key)
        path = os.path.join(tmp, "habridge.config")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"securityData": blob}, fh)
        return path

    def test_extracts_with_default_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(tmp, {"a" * 32: {"name": "Echo#1.2.3.4"}}, ls.DEFAULT_KEY)
            tokens = ls.extract_tokens(path, [ls.DEFAULT_KEY])
            self.assertEqual(tokens, {"a" * 32: "Echo#1.2.3.4"})

    def test_extracts_with_runsh_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "run.sh"), "w", encoding="utf-8") as fh:
                fh.write("java -Dsecurity.key=customKey9 -jar x\n")
            path = self._write_config(tmp, {"b" * 32: {"name": "A"}, "c" * 32: {}}, "customKey9")
            tokens = ls.extract_tokens(path, ls.candidate_keys(tmp))
            self.assertEqual(sorted(tokens), ["b" * 32, "c" * 32])
            self.assertEqual(tokens["b" * 32], "A")
            self.assertEqual(tokens["c" * 32], "old ha-bridge")

    def test_skips_non_hex_placeholders(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(tmp, {"nouser": {"name": "x"}, "d" * 32: {"name": "y"}}, ls.DEFAULT_KEY)
            tokens = ls.extract_tokens(path, [ls.DEFAULT_KEY])
            self.assertEqual(tokens, {"d" * 32: "y"})

    def test_missing_file_returns_empty(self):
        self.assertEqual(ls.extract_tokens("/nonexistent/habridge.config"), {})

    def test_no_security_data_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "habridge.config")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"serverport": 80}, fh)
            self.assertEqual(ls.extract_tokens(path), {})


class _FakeStore:
    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.tokens = {"pre-paired": "pre-paired"}


class ImportOldUsersTest(unittest.TestCase):
    def test_merges_into_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            descriptor = {"whitelist": {"e" * 32: {"name": "Echo#192.168.0.43"}}}
            blob = _encrypt_cbc(_pad(json.dumps(descriptor).encode("utf-8")), ls.DEFAULT_KEY)
            config = os.path.join(tmp, "habridge.config")
            with open(config, "w", encoding="utf-8") as fh:
                json.dump({"securityData": blob}, fh)
            store = _FakeStore()
            tokens = import_old_users(store, config, runsh_dir=tmp)
            self.assertEqual(tokens, {"e" * 32: "Echo#192.168.0.43"})
            self.assertIn("e" * 32, store.tokens)
            self.assertIn("pre-paired", store.tokens)


if __name__ == "__main__":
    unittest.main()