"""Backup and restore of the bridge state files (web UI Backup/Restore).

A backup is a single JSON document holding every state file the bridge
writes (``config.json``, ``tokens.json``, ``devices.json``, ``scenes.json``,
``domoticz.json``, ``admin.json``) as embedded text. The Backup button
creates one on disk (``backups/`` next to the state files, the oldest ones
pruned) and sends it to the browser as a download; the Restore button
uploads a previously downloaded file and writes its contents back over the
state files (the bridge then needs a restart to pick them up).

Functions:
    STATE_FILES: the state file names a bundle may contain.
    build_bundle: read the existing state files into a bundle dict.
    bundle_filename: timestamped backup file name.
    save_backup: write a bundle into the backups directory (prunes old ones).
    validate_bundle: check an uploaded bundle; returns a list of errors.
    apply_bundle: write a validated bundle over the state files.
"""

import glob
import json
import logging
import os
import re
import tempfile
from datetime import datetime

log = logging.getLogger("habridge.backup")

# The state files a bundle may contain — anything else is rejected, so a
# hostile upload can never write outside the known set of state files.
STATE_FILES = (
    "config.json",
    "tokens.json",
    "devices.json",
    "scenes.json",
    "domoticz.json",
    "admin.json",
)

BACKUP_VERSION = 1
KEEP_ON_DISK = 10          # how many backups to keep in the backups/ directory
MAX_BUNDLE_BYTES = 20 * 1024 * 1024  # sanity cap for uploads
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def build_bundle(paths: dict) -> dict:
    """Read every existing state file into a bundle dict.

    ``paths`` maps state-file name -> on-disk path (missing entries or files
    are simply skipped, so a partial install still produces a valid bundle).
    """
    files = {}
    for name in STATE_FILES:
        path = paths.get(name) or ""
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                files[name] = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("backup: cannot read %s: %s", path, exc)
    return {
        "backup_version": BACKUP_VERSION,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "files": files,
    }


def bundle_filename() -> str:
    """Timestamped backup file name, e.g. habridge-backup-20261222-171500.json."""
    return "habridge-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".json"


def save_backup(bundle: dict, backup_dir: str, filename: str = "") -> str:
    """Write ``bundle`` into ``backup_dir`` and prune old backups; returns path.

    Keeps the newest :data:`KEEP_ON_DISK` ``habridge-backup-*.json`` files.
    """
    os.makedirs(backup_dir, exist_ok=True)
    filename = filename or bundle_filename()
    path = os.path.join(backup_dir, filename)
    fd, tmp_path = tempfile.mkstemp(dir=backup_dir, prefix=".backup-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(bundle, fh, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    _prune_old(backup_dir)
    return path


def _prune_old(backup_dir: str) -> None:
    """Delete the oldest backups beyond :data:`KEEP_ON_DISK` (name = timestamp)."""
    existing = sorted(glob.glob(os.path.join(backup_dir, "habridge-backup-*.json")))
    for stale in existing[: max(0, len(existing) - KEEP_ON_DISK)]:
        try:
            os.unlink(stale)
        except OSError:
            pass


def validate_bundle(data) -> list:
    """Check an uploaded bundle; returns a list of human-readable errors.

    An empty list means the bundle is safe to apply: right version, only
    known state-file names (no path traversal), and every entry is text
    that parses as JSON.
    """
    errors = []
    if not isinstance(data, dict):
        return ["bundle is not a JSON object"]
    if data.get("backup_version") != BACKUP_VERSION:
        errors.append(f"unsupported backup_version {data.get('backup_version')!r} "
                      f"(expected {BACKUP_VERSION})")
    files = data.get("files")
    if not isinstance(files, dict):
        errors.append("missing or invalid 'files' object")
        return errors
    if not files:
        errors.append("bundle contains no files")
        return errors
    for name, content in files.items():
        if not isinstance(name, str) or not _SAFE_NAME_RE.match(name):
            errors.append(f"unsafe file name {name!r}")
            continue
        if name not in STATE_FILES:
            errors.append(f"unknown state file {name!r}")
            continue
        if not isinstance(content, str):
            errors.append(f"{name}: content is not text")
            continue
        try:
            json.loads(content)
        except ValueError:
            errors.append(f"{name}: content is not valid JSON")
    return errors


def _atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` to ``path`` atomically (temp file + os.replace)."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".restore-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def apply_bundle(bundle: dict, paths: dict) -> list:
    """Write a validated bundle over the state files; returns written names.

    ``paths`` maps state-file name -> on-disk path; entries without a path
    are skipped. The bundle must already have passed :func:`validate_bundle`.
    """
    written = []
    for name, content in sorted((bundle.get("files") or {}).items()):
        path = paths.get(name) or ""
        if not path:
            continue
        _atomic_write_text(path, content)
        written.append(name)
    log.info("restored state files: %s", ", ".join(written) or "(none)")
    return written


def under_systemd() -> bool:
    """True when the process runs under systemd (safe to exit for a restart)."""
    if os.environ.get("INVOCATION_ID"):
        return True
    try:
        with open("/proc/1/comm", "r", encoding="utf-8") as fh:
            return fh.read().strip() == "systemd"
    except OSError:
        return False