"""Self-update: compare the installed version with the repo, apply, restart.

The Pi install is a tarball — no .git directory and no git binary — so an
upgrade means: fetch ``version.txt`` from the repository, compare it with
the installed one, and when the remote is newer download the branch
tarball and extract it over the install directory. Runtime state files
(config.json, tokens.json, devices.json, scenes.json, admin.json) are not
tracked, so they survive the overwrite. The service is then restarted and
systemd (Restart=always) brings it back on the new code.

The Pi usually sits on an isolated LAN without internet, so both URLs can
be overridden through the config file's ``update`` section — any mirror
serving the same two files works.

Functions:
    VERSION_URL: default raw version.txt URL (GitHub, main branch).
    ARCHIVE_URL: default branch-tarball URL (GitHub, main branch).
    SERVICE: the systemd unit restarted after applying an update.
    install_dir: directory holding run.py and habridge/ (package parent).
    local_version: read version.txt from an install dir ("" when absent).
    parse_version: "1.2.3" -> (1, 2, 3); missing parts default to 0.
    compare_versions: compare two version strings; -1, 0 or 1.
    remote_version: GET a version URL and return its stripped body text.
    download_archive: download a URL to a local path; returns byte count.
    apply_update: extract a branch tarball over an install dir.
    restart_service: schedule a detached systemd restart (reply flushes first).
    perform_upgrade: check + download + apply + restart; returns a report.
"""

import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

log = logging.getLogger("habridge.update")

VERSION_URL = "https://raw.githubusercontent.com/eco-nologic/ha-bridge-py/main/version.txt"
ARCHIVE_URL = "https://github.com/eco-nologic/ha-bridge-py/archive/refs/heads/main.tar.gz"
SERVICE = "habridge-py"


def install_dir() -> str:
    """The directory holding run.py and habridge/ (this package's parent)."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def local_version(path: str = "") -> str:
    """Read version.txt from an install dir; "" when absent or unreadable."""
    try:
        with open(os.path.join(path or install_dir(), "version.txt"), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def parse_version(text: str):
    """Parse "1.2.3" (or "v1.2.3") into (1, 2, 3); missing parts default to 0.

    Returns () when the string has no parseable numeric component.
    """
    text = str(text).strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    parts = []
    for chunk in text.split("."):
        digits = ""
        for ch in chunk.strip():
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            return ()
        parts.append(int(digits))
    return tuple(parts) or ()


def compare_versions(left: str, right: str) -> int:
    """Compare two version strings: -1 left<right, 0 equal, 1 left>right."""
    lp, rp = parse_version(left), parse_version(right)
    if not lp or not rp:
        # Unparseable versions fall back to a plain text comparison.
        ls, rs = str(left).strip(), str(right).strip()
        return (ls > rs) - (ls < rs)
    length = max(len(lp), len(rp))
    lp = lp + (0,) * (length - len(lp))
    rp = rp + (0,) * (length - len(rp))
    return (lp > rp) - (lp < rp)


def remote_version(url: str, timeout: int = 30) -> str:
    """GET a version URL and return its stripped body text."""
    req = urllib.request.Request(url, headers={"User-Agent": "ha-bridge-py"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def download_archive(url: str, dest: str, timeout: int = 120) -> int:
    """Download a URL to ``dest``; returns the number of bytes written."""
    req = urllib.request.Request(url, headers={"User-Agent": "ha-bridge-py"})
    size = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            fh.write(chunk)
            size += len(chunk)
    return size


def apply_update(archive_path: str, target_dir: str) -> int:
    """Extract a GitHub branch tarball over ``target_dir``; returns file count.

    Branch tarballs wrap everything in a ``<repo>-<branch>/`` directory,
    which is stripped so files land directly in the install. Members that
    would escape the target (``..`` or absolute) are skipped.
    """
    count = 0
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            parts = member.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue  # the wrapper directory itself
            name = parts[1]
            if name.startswith(("/", "\\")) or name == ".." or name.startswith("../"):
                log.warning("skipping suspicious tar member %r", member.name)
                continue
            member.name = name
            tf.extract(member, target_dir)
            if member.isfile():
                count += 1
    return count


def restart_service(service: str = SERVICE) -> None:
    """Schedule a detached service restart so the HTTP reply flushes first."""
    subprocess.Popen(
        ["sh", "-c", f"sleep 2 && systemctl restart {service}"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def perform_upgrade(local: str = "", version_url: str = VERSION_URL,
                    archive_url: str = ARCHIVE_URL, target: str = "",
                    service: str = SERVICE, restart: bool = True) -> dict:
    """Check, download, apply and restart; returns a report dict.

    Expected failures (offline, 404, bad tarball) never raise — the report
    carries ``ok``/``message`` so the web UI can show the reason. The report
    also holds ``local``/``remote``/``updated`` (and ``files`` on success).
    """
    target = target or install_dir()
    local = local or local_version(target)
    try:
        remote = remote_version(version_url)
    except Exception as exc:
        log.warning("upgrade check failed: %s", exc)
        return {"ok": False, "local": local, "remote": "",
                "message": f"cannot reach {version_url}: {exc}"}
    if not remote:
        return {"ok": False, "local": local, "remote": "",
                "message": "the version file on the server is empty"}
    if compare_versions(remote, local) <= 0:
        return {"ok": True, "local": local, "remote": remote, "updated": False,
                "message": f"already up to date ({local or 'unknown'})"}

    tmp = tempfile.mkdtemp(prefix="habridge-update-")
    archive = os.path.join(tmp, "update.tar.gz")
    try:
        size = download_archive(archive_url, archive)
        files = apply_update(archive, target)
    except Exception as exc:
        log.warning("upgrade apply failed: %s", exc)
        return {"ok": False, "local": local, "remote": remote,
                "message": f"update failed: {exc}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    log.info("applied update %s -> %s (%d bytes, %d files)", local, remote, size, files)
    if restart:
        restart_service(service)
        message = f"updated {local or '?'} -> {remote}; restarting..."
    else:
        message = f"updated {local or '?'} -> {remote}"
    return {"ok": True, "local": local, "remote": remote, "updated": True,
            "files": files, "message": message}