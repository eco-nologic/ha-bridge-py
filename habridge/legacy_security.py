"""Recover Hue API tokens from the old Java ha-bridge (migration feature).

The old ha-bridge stores its paired users (the 32-hex-digit "usernames"
the Echos hold) in ``habridge.config`` under the ``securityData`` key: a
Base64 blob encrypted with Java's ``PBEWithMD5AndDES`` — PKCS#5 PBES1 with
MD5, a hardcoded salt, 20 iterations, and a key that defaults to the
readme string but is usually overridden with ``-Dsecurity.key=...`` in
``run.sh``. This module decrypts that blob with the standard library only
(pure-Python DES), so the migration can restore the old tokens and the
paired Echos keep working without re-pairing.

Functions:
    _permute: Apply a 1-based bit-permutation table.
    _des_block: Encrypt or decrypt one 8-byte DES block.
    _cbc_decrypt / _cbc_encrypt: CBC mode with PKCS#5 padding.
    _pbe_key_iv: PBES1 key/IV derivation (MD5 chain, like OpenSSL
        EVP_BytesToKey with MD5).
    decrypt_security_data: Base64 blob + key -> decrypted JSON string.
    candidate_keys: Default readme key plus every -Dsecurity.key= found in
        the shell scripts next to the old config.
    extract_tokens: Config path -> {token: label} of the old users.
"""

import base64
import glob
import hashlib
import json
import logging
import os
import re

log = logging.getLogger("habridge.legacy_security")

# From BridgeSecurity.java: hardcoded salt and iteration count.
SALT = bytes([0xde, 0x33, 0x10, 0x12, 0xde, 0x33, 0x10, 0x12])
ITERATIONS = 20
# From BridgeSettings.java: default key when -Dsecurity.key is not given.
DEFAULT_KEY = "IWantMyPasswordsToBeAbleToBeDecodedPleaseSeeTheReadme"

# --- DES tables (1-based bit positions, FIPS PUB 46) ---

_IP = [58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4,
       62, 54, 46, 38, 30, 22, 14, 6, 64, 56, 48, 40, 32, 24, 16, 8,
       57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
       61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7]
_FP = [40, 8, 48, 16, 56, 24, 64, 32, 39, 7, 47, 15, 55, 23, 63, 31,
       38, 6, 46, 14, 54, 22, 62, 30, 37, 5, 45, 13, 53, 21, 61, 29,
       36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27,
       34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25]
_E = [32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11,
      12, 13, 12, 13, 14, 15, 16, 17, 16, 17, 18, 19, 20, 21, 20, 21,
      22, 23, 24, 25, 24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1]
_PC1 = [57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18,
        10, 2, 59, 51, 43, 35, 27, 19, 11, 3, 60, 52, 44, 36,
        63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22,
        14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 28, 20, 12, 4]
_PC2 = [14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4,
        26, 8, 16, 7, 27, 20, 13, 2, 41, 52, 31, 37, 47, 55, 30, 40,
        51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32]
_P = [16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10,
      2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25]
_SHIFTS = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
_S = [
    [[14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7],
     [0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8],
     [4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0],
     [15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13]],
    [[15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10],
     [3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5],
     [0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15],
     [13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9]],
    [[10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8],
     [13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1],
     [13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7],
     [1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12]],
    [[7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15],
     [13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9],
     [10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4],
     [3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14]],
    [[2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9],
     [14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6],
     [4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14],
     [11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3]],
    [[12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11],
     [10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8],
     [9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6],
     [4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13]],
    [[4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1],
     [13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6],
     [1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2],
     [6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12]],
    [[13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7],
     [1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2],
     [7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8],
     [2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11]],
]


def _permute(value: int, table: list, in_bits: int) -> int:
    """Apply a 1-based bit-permutation table to an integer."""
    result = 0
    for position in table:
        result = (result << 1) | ((value >> (in_bits - position)) & 1)
    return result


def _subkeys(key: bytes) -> list:
    """The 16 48-bit round subkeys of a 64-bit DES key."""
    bits = _permute(int.from_bytes(key, "big"), _PC1, 64)
    left, right = bits >> 28, bits & 0x0FFFFFFF
    keys = []
    for shift in _SHIFTS:
        left = ((left << shift) | (left >> (28 - shift))) & 0x0FFFFFFF
        right = ((right << shift) | (right >> (28 - shift))) & 0x0FFFFFFF
        keys.append(_permute((left << 28) | right, _PC2, 56))
    return keys


def _des_block(key: bytes, block: bytes, decrypt: bool) -> bytes:
    """Encrypt (decrypt=False) or decrypt (decrypt=True) one DES block."""
    keys = _subkeys(key)
    if decrypt:
        keys = keys[::-1]
    block = _permute(int.from_bytes(block, "big"), _IP, 64)
    left, right = block >> 32, block & 0xFFFFFFFF
    for subkey in keys:
        expanded = _permute(right, _E, 32)
        x = expanded ^ subkey
        out = 0
        for i in range(8):
            six = (x >> (42 - 6 * i)) & 0x3F
            row = (((six >> 5) & 1) << 1) | (six & 1)
            col = (six >> 1) & 0x0F
            out = (out << 4) | _S[i][row][col]
        f = _permute(out, _P, 32)
        left, right = right, left ^ f
    result = _permute((right << 32) | left, _FP, 64)
    return result.to_bytes(8, "big")


def _pbe_key_iv(password: bytes, salt: bytes, iterations: int):
    """Key/IV derivation of Java's PBEWithMD5AndDES.

    The JDK scheme (not standard PKCS#5 PBES1): A = MD5(password || salt),
    then A = MD5(A) repeated until ``iterations`` hashes have been applied;
    key = A[:8], IV = A[8:16].
    """
    digest = hashlib.md5(password + salt).digest()
    for _ in range(iterations - 1):
        digest = hashlib.md5(digest).digest()
    return digest[:8], digest[8:16]


def _pkcs5_unpad(data: bytes) -> bytes:
    if not data:
        raise ValueError("empty plaintext")
    pad = data[-1]
    if pad < 1 or pad > 8 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("bad padding")
    return data[:-pad]


def decrypt_security_data(blob: str, key: str) -> str:
    """Decrypt an old ha-bridge ``securityData`` blob to its JSON text."""
    raw = base64.b64decode(blob)
    if len(raw) % 8 or not raw:
        raise ValueError("securityData is not a multiple of the DES block size")
    password = key.encode("utf-8")
    des_key, iv = _pbe_key_iv(password, SALT, ITERATIONS)
    plain = bytearray()
    previous = iv
    for start in range(0, len(raw), 8):
        block = raw[start:start + 8]
        # CBC decrypt: P_i = D_k(C_i) XOR C_{i-1}
        decrypted = _des_block(des_key, block, True)
        plain += bytes(a ^ b for a, b in zip(decrypted, previous))
        previous = block
    try:
        return _pkcs5_unpad(bytes(plain)).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("wrong key (plaintext is not UTF-8)") from exc


def candidate_keys(runsh_dir: str) -> list:
    """Decryption keys to try: the readme default plus run.sh overrides."""
    keys = [DEFAULT_KEY]
    for script in glob.glob(os.path.join(runsh_dir, "*.sh")):
        try:
            with open(script, "r", encoding="utf-8", errors="replace") as fh:
                keys.extend(re.findall(r"-Dsecurity\.key=(\S+)", fh.read()))
        except OSError:
            continue
    seen = set()
    unique = []
    for key in keys:
        key = key.strip()
        if key and key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def extract_tokens(config_path: str, keys=None) -> dict:
    """Return {token: label} for every user in an old ``habridge.config``."""
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, ValueError) as exc:
        log.warning("cannot read old config %s: %s", config_path, exc)
        return {}
    blob = config.get("securityData")
    if not blob:
        return {}
    for key in keys or candidate_keys(os.path.dirname(os.path.dirname(config_path))):
        try:
            descriptor = json.loads(decrypt_security_data(blob, key))
        except (ValueError, TypeError):
            continue
        whitelist = descriptor.get("whitelist") or {}
        if whitelist:
            tokens = {}
            for token, info in whitelist.items():
                if not re.fullmatch(r"[0-9a-f]{32}", str(token)):
                    continue  # placeholders like "nouser" are not API tokens
                label = info.get("name") if isinstance(info, dict) else None
                tokens[str(token)] = label or "old ha-bridge"
            if tokens:
                return tokens
        return {}
    log.warning("could not decrypt securityData in %s with any known key", config_path)
    return {}