"""Entry point: python run.py --config config.json

SD-card friendly flow:
  1. Manual devices from config.json are loaded fresh.
  2. Cached devices (devices.json) are read at startup.
  3. One pull from Domoticz, then the result is saved to devices.json.
     Use the web UI "Pull from Domoticz" button (POST /pull) to pull again.

Logs stay in memory (a bounded ring buffer viewable in the web UI) so nothing
is written to the SD card just for logging.

Functions:
    _detect_ip: Local LAN IP (UDP connect trick, then default-gateway
        parse, then interface scan — offline LANs included).
    main: Parse CLI args, load config/cache, pull Domoticz once, serve the bridge.
    _supervised: Crash-restart wrapper around main() with exponential backoff.
"""

import argparse
import json
import logging
import os
import socket
import sys
import time

from habridge import hue, store
from habridge.config import load_config
from habridge.persistence import load_devices, load_scenes, save_devices, save_scenes
from habridge.server import make_server
from habridge.ssdp import SSDPResponder


def _connect_ip(target: str) -> str:
    """Local source IP the OS would use to reach ``target``; "" on failure."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # connect() on a UDP socket sends nothing; it just makes the OS pick
        # the outbound interface so getsockname() reveals the local IP.
        sock.connect((target, 80))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


def _gateway_ip() -> str:
    """Default-gateway IPv4 parsed from /proc/net/route; "" when absent.

    Offline LANs (the usual headless-Pi setup) often still have a default
    route; connecting to the gateway reveals the LAN IP without internet.
    """
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as fh:
            for line in fh.readlines()[1:]:
                fields = line.split()
                if len(fields) >= 3 and fields[1] == "00000000":
                    gateway = int(fields[2], 16)  # little-endian hex IPv4
                    return ".".join(str((gateway >> 8 * i) & 0xFF) for i in range(4))
    except (OSError, ValueError):
        pass
    return ""


def _first_iface_ip() -> str:
    """First non-loopback interface address (Linux SIOCGIFADDR); "" elsewhere."""
    try:
        import fcntl
        import struct

        with open("/proc/net/dev", "r", encoding="utf-8") as fh:
            names = [line.split(":", 1)[0].strip() for line in fh.readlines()[2:]]
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for name in names:
                if name == "lo":
                    continue
                try:
                    packed = fcntl.ioctl(
                        sock.fileno(),
                        0x8915,  # SIOCGIFADDR
                        struct.pack("256s", name.encode("utf-8")[:15]),
                    )
                except OSError:
                    continue
                ip = socket.inet_ntoa(packed[20:24])
                if not ip.startswith("127."):
                    return ip
        finally:
            sock.close()
    except (ImportError, OSError):
        pass  # non-Linux or no /proc: nothing to scan
    return ""


def _detect_ip() -> str:
    """Return the primary local IPv4 address, or 127.0.0.1 as a last resort.

    The UDP connect trick needs a route to the target, which isolated LANs
    lack; fall back to the default gateway, then to the first non-loopback
    interface address. Advertising 127.0.0.1 in SSDP would make Alexa fetch
    its own loopback and never see the bridge, so loopback is only used when
    no real address exists at all.
    """
    targets = ["8.8.8.8"]
    gateway = _gateway_ip()
    if gateway:
        targets.append(gateway)
    for target in targets:
        ip = _connect_ip(target)
        if ip and ip != "127.0.0.1":
            return ip
    return _first_iface_ip() or "127.0.0.1"


def _git_version() -> str:
    """Return the installed version string, or "" when unknown.

    Tarball installs (deploy/update.sh) record the commit hash in
    ``.deploy-version``; git checkouts fall back to ``git rev-parse``.
    Used for the startup banner and /status so an install can be matched
    against the GitHub history.
    """
    repo = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(repo, ".deploy-version"), "r", encoding="utf-8") as fh:
            version = fh.read().strip()
        if version:
            return version[:12]
    except OSError:
        pass
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo, capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def main(argv=None) -> int:
    """Run one full bridge lifetime: load config, sync Domoticz, serve HTTP."""
    parser = argparse.ArgumentParser(description="ha-bridge-py: Hue-emulating Alexa bridge")
    parser.add_argument("--config", default="config.json", help="Path to JSON config")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address for the HTTP server")
    parser.add_argument("--port", type=int, default=80, help="HTTP port (80 recommended for Alexa)")
    parser.add_argument("--advertise-ip", default="", help="IP used in SSDP LOCATION (default: auto-detect)")
    parser.add_argument("--devices", default="devices.json", help="Device cache file (written on pull)")
    parser.add_argument("--scenes", default="scenes.json", help="Scene cache file (written on scene changes)")
    parser.add_argument("--domoticz-config", default="domoticz.json", help="Domoticz connection settings (writable from the web UI)")
    parser.add_argument("--admin-config", default="admin.json", help="Management login settings (writable from the web UI)")
    parser.add_argument("--tokens", default="tokens.json", help="API-token registry (written when apps pair)")
    parser.add_argument("--no-pull", action="store_true", help="Skip the startup Domoticz pull (use cache only)")
    parser.add_argument("--import-habridge", default="", metavar="DEVICE_DB",
                        help="Import the old Java ha-bridge device.db: keeps its Alexa names "
                             "and hides devices it did not expose (migration feature)")
    parser.add_argument("--no-parity", action="store_true",
                        help="With --import-habridge: keep every switchable device exposed")
    parser.add_argument("--old-config", default="", metavar="HABRIDGE_CONFIG",
                        help="With --import-habridge: old ha-bridge.config to recover API "
                             "tokens from (default: auto-detect next to the device.db)")
    parser.add_argument("--no-ssdp", action="store_true", help="Disable SSDP responder (testing)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Keep logs unbuffered when stdout is redirected (systemd, nohup, ...).
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    # In-memory log ring buffer for the web UI log viewer (no disk writes).
    from habridge.logbuffer import install as install_log_buffer

    install_log_buffer("habridge")

    # In-memory event feed shown by the web UI "Activity" section.
    from habridge.events import KIND_DOMOTICZ
    from habridge.events import events as event_feed

    try:
        bridge, lights, domoticz, groups, rules = load_config(args.config)
    except FileNotFoundError:
        print(f"Config file not found: {args.config}", file=sys.stderr)
        return 2

    # Settings saved from the web UI (domoticz.json) override config.json, so
    # a connection configured through the GUI survives restarts.
    from habridge.persistence import load_domoticz_config

    saved_domoticz = load_domoticz_config(args.domoticz_config)
    if saved_domoticz.get("url"):
        domoticz = {**domoticz, **saved_domoticz}

    # Error reporting to Domoticz (Setup → Log / notifications) uses these
    # settings too — keep the reporter pointed at the same connection.
    from habridge import alerts

    alerts.set_target(domoticz)

    # Management login (admin.json); an empty username means auth disabled.
    from habridge.persistence import load_admin_config

    admin_auth = load_admin_config(args.admin_config)
    if not admin_auth:
        # First run (no admin.json yet): default credentials with a forced
        # password change on first connection. Saving an empty username from
        # the UI disables auth for good (admin.json then exists).
        admin_auth = {"username": "admin", "password": "admin", "must_change": True}

    # API tokens (Hue-style authentication): previously paired apps keep
    # working across restarts; the default pre-paired token is always valid.
    from habridge.persistence import load_tokens

    with store.bridge_store.lock:
        store.bridge_store.tokens.update(load_tokens(args.tokens))

    # 1. Manual devices from config are always fresh.
    for light in lights:
        store.bridge_store.add_light(light)
    store.bridge_store.bridge = bridge

    # Groups come from config (stable definitions).
    for group in groups:
        store.bridge_store.groups[group.id] = group

    # 2. Cached devices (previous Domoticz discoveries) are read at startup.
    cached = load_devices(args.devices)
    for light in cached:
        if light.id not in store.bridge_store.lights:
            store.bridge_store.add_light(light)

    # Cached scenes are read at startup too.
    for scene in load_scenes(args.scenes):
        store.bridge_store.scenes[scene.id] = scene

    # 3. Pull once from Domoticz, then persist. Pull again via the web UI.
    domoticz_url = str(domoticz.get("url", "") or "")
    pulled = 0
    scenes_pulled = 0
    pull_error = None
    if domoticz_url and not args.no_pull:
        from habridge.domoticz import sync_devices, sync_scenes

        domoticz_user = str(domoticz.get("username", "") or "")
        domoticz_pass = str(domoticz.get("password", "") or "")
        pulled, pull_error = sync_devices(
            store.bridge_store, domoticz_url, domoticz_user, domoticz_pass
        )
        if pull_error is None:
            # Scenes travel with the device pull: Domoticz keeps the scene
            # plans, the bridge mirrors them (activation fires switchscene).
            scenes_pulled, scenes_error = sync_scenes(
                store.bridge_store, domoticz_url, domoticz_user, domoticz_pass
            )
            if scenes_error:
                print(f"Domoticz scene pull failed: {scenes_error}", file=sys.stderr)
        if pull_error:
            # Never crash on an unreachable server: print *why* and continue
            # from the cache. The reason also lands in the UI activity feed.
            print(f"Domoticz pull failed: {pull_error}", file=sys.stderr)
            event_feed.emit(KIND_DOMOTICZ, f"Startup pull failed: {pull_error}")
        else:
            message = (
                f"Startup pull: {pulled} new device(s), "
                f"{len(store.bridge_store.lights)} total"
            )
            if scenes_pulled:
                message += f", {scenes_pulled} new scene(s)"
            event_feed.emit(KIND_DOMOTICZ, message)

    # Every scene also exists as a virtual switch light, so Alexa's Hue skill
    # (which never imports Hue scenes as devices) can trigger them by name.
    store.sync_scene_lights(store.bridge_store)

    # Migration feature: import the old Java ha-bridge configuration (its
    # device.db keeps the familiar Alexa names and exposure parity).
    imported = False
    if args.import_habridge:
        from habridge.migration import import_old_bridge

        summary = import_old_bridge(
            store.bridge_store, args.import_habridge, parity=not args.no_parity
        )
        imported = True
        print(
            f"Old ha-bridge import: {len(summary['imported'])} device(s) imported, "
            f"{summary['hidden']} hidden for Alexa parity, {len(summary['missing'])} missing, "
            f"{len(summary['scenes'])} scene(s) to recreate",
            file=sys.stderr,
        )
        for name in summary["missing"]:
            print(f"  not found in Domoticz: {name}", file=sys.stderr)
        for name in summary["scenes"]:
            print(f"  recreate as a native scene: {name}", file=sys.stderr)

        # Recover the old bridge's API tokens so already-paired Echos keep
        # working instead of getting 401s until they re-pair.
        old_configs = []
        if args.old_config:
            old_configs = [args.old_config]
        else:
            db_dir = os.path.dirname(os.path.abspath(args.import_habridge))
            root = os.path.dirname(db_dir)
            for candidate in (
                os.path.join(root, "config", "habridge.config"),
                os.path.join(db_dir, "habridge.config"),
            ):
                if os.path.exists(candidate):
                    old_configs.append(candidate)
        if old_configs:
            from habridge.migration import import_old_users
            from habridge.persistence import save_tokens

            total = 0
            for old_config in old_configs:
                recovered = import_old_users(store.bridge_store, old_config)
                if recovered:
                    total += len(recovered)
                    print(
                        f"Recovered {len(recovered)} old API token(s) from {old_config}",
                        file=sys.stderr,
                    )
            if total:
                save_tokens(args.tokens, store.bridge_store.tokens)

    # Only write the cache when something changed or the file is missing,
    # to keep SD card writes minimal on steady-state boots.
    if pulled or imported or not os.path.exists(args.devices):
        save_devices(args.devices, store.bridge_store)
    if scenes_pulled or not os.path.exists(args.scenes):
        save_scenes(args.scenes, store.bridge_store)

    advertise_ip = args.advertise_ip or _detect_ip()

    httpd = make_server((args.host, args.port))
    httpd.config_path = args.config
    httpd.devices_path = args.devices
    httpd.scenes_path = args.scenes
    httpd.tokens_path = args.tokens
    httpd.domoticz_cfg = domoticz
    httpd.domoticz_config_path = args.domoticz_config
    httpd.admin_auth = admin_auth
    httpd.admin_config_path = args.admin_config
    httpd.rules = rules
    httpd.version = _git_version()
    # Optional "update" section in config.json: mirror URLs for the Upgrade
    # button (the Pi LAN often has no internet route to GitHub).
    try:
        with open(args.config, "r", encoding="utf-8") as fh:
            httpd.update_cfg = json.load(fh).get("update", {}) or {}
    except (OSError, ValueError):
        httpd.update_cfg = {}
    actual_port = httpd.server_address[1]
    location = f"http://{advertise_ip}:{actual_port}/description.xml"
    # Hue-style identity: the SSDP USN carries the Philips UDN UUID while
    # the hue-bridgeid header carries the 16-hex bridgeid — a real bridge
    # keeps both consistent with description.xml and /api/config.
    bridge_id = str(bridge.get("bridge_id") or "221788FFFE000000")
    usn = f"uuid:{hue.udn_uuid(bridge)}"
    bridge["ip_address"] = f"{advertise_ip}:{actual_port}"  # /api/config reports ip:port
    # description.xml carries the real bridge address in <URLBase>, like Philips.
    hue.advertised_urlbase = f"http://{advertise_ip}:{actual_port}/"

    ssdp = None
    if not args.no_ssdp:
        ssdp = SSDPResponder(location, usn, bridge_id=bridge_id)
        ssdp.start()

    scheduler = None
    if rules:
        from habridge.rules import RulesScheduler

        scheduler = RulesScheduler(store.bridge_store, rules)
        scheduler.start()

    print(f"ha-bridge-py listening on {args.host}:{actual_port}")
    if httpd.version:
        print(f"Version:        {httpd.version}")
    print(f"Web UI:         http://{advertise_ip}:{actual_port}/")
    print(f"SSDP LOCATION:  {location}")
    print(
        f"Devices: {len(store.bridge_store.lights)} total "
        f"({len(cached)} from cache, {pulled} newly pulled from Domoticz)"
    )
    print(
        f"Groups: {len(store.bridge_store.groups)} | "
        f"Scenes: {len(store.bridge_store.scenes)} | "
        f"Rules: {len(rules)}"
    )
    if admin_auth.get("username"):
        print(f"Management auth: enabled (user: {admin_auth['username']})")
    else:
        print("Management auth: disabled (open on the LAN)")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if scheduler:
            scheduler.stop()
        if ssdp:
            ssdp.stop()
        httpd.shutdown()
    return 0


def _supervised(argv) -> int:
    """Restart main() on unexpected crashes, with an exponential backoff.

    Clean exits (e.g. a missing config file returning a non-zero code) pass
    through untouched. Under systemd, ``Restart=always`` additionally covers
    hard crashes this loop cannot catch (e.g. the interpreter itself dying);
    the two layers coexist because this loop keeps the process alive.
    """
    backoff = 1
    while True:
        try:
            return main(argv)
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            logging.getLogger("habridge").exception(
                "ha-bridge-py crashed; restarting in %ss", backoff
            )
            # Tell Domoticz (Setup → Log / notifications) why we crashed.
            from habridge import alerts

            alerts.report(
                f"bridge crashed: {exc!r} — restarting in {backoff}s", key="crash"
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)


if __name__ == "__main__":
    raise SystemExit(_supervised(sys.argv[1:]))