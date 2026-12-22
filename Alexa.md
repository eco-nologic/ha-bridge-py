# Alexa ↔ Domoticz through Hue bridge emulation

Everything learned getting an Amazon Echo to discover and control Domoticz
devices through **ha-bridge-py** — the protocol, the identity rules, every
issue hit on the way, and the verification checklist. Compiled 2026-12-22
after the first fully working end-to-end run.

## 1. What this is

```
Echo ──LAN──> ha-bridge-py (Raspberry Pi, port 80) ──HTTP──> Domoticz (:8080)
        emulated Philips Hue bridge              switchlight / switchscene
```

Alexa's Hue skill only talks to **Philips Hue bridges** — it discovers them
on the LAN via SSDP, pairs with a link-button flow, then reads/controls
lights through the local Hue API. ha-bridge-py impersonates a Hue bridge so
Alexa controls Domoticz switches, with no cloud and no real Hue hardware.
The old Java ha-bridge (bwssytems/ha-bridge) proved the approach; this is a
from-scratch Python port for a Pi 1 (ARMv6, Python 3.9, no internet route).

## 2. The discovery protocol, step by step

This is exactly what an Echo does while "Discovering devices" (observed in
the bridge logs, IPs .43/.57/.123/.149):

1. **SSDP M-SEARCH** — the Echo multicasts to `239.255.255.250:1900` with
   several `ST:` targets (observed: `ssdp:all`, `upnp:rootdevice`,
   `urn:schemas-upnp-org:device:basic:1`, and `uuid:...`). Match
   case-insensitively. The Echo **repeats the whole cycle for ~30-60 s**
   while discovery runs — this retry loop is normal, but it never ending
   means something downstream failed (see §3 and §6).
2. **Our reply** (unicast to the Echo) must look like real firmware:

   ```
   HTTP/1.1 200 OK
   HOST: 239.255.255.250:1900
   CACHE-CONTROL: max-age=100
   EXT:
   SERVER: FreeRTOS/6.0.5, UPnP/1.0, IpBridge/1.17.0
   hue-bridgeid: B827EBFFFEB1512E
   ST: urn:schemas-upnp-org:device:Basic:1
   USN: uuid:2f402f80-da50-11e1-9b23-b827ebb1512e::urn:schemas-upnp-org:device:Basic:1
   LOCATION: http://192.168.0.24:80/description.xml
   ```

   - `ST` uses a **capital-B** `Basic:1` and the `USN` carries the **full
     `::ST` suffix** for basic:1 and rootdevice probes (real firmware
     behaviour; Home Assistant PR #166156 says current Echos need exactly
     this shape). For `uuid:` probes, echo the ST with a bare USN.
   - `hue-bridgeid` is the **16-hex** bridgeid (§3), never a UUID.
3. **GET /description.xml** — must contain the Philips markers:
   `Royal Philips Electronics`, `<modelName>Philips hue bridge 2015`,
   `serialNumber` = MAC hex, `UDN` = `uuid:2f402f80-da50-11e1-9b23-<mac>`,
   and a `URLBase` pointing at the bridge's real LAN address.
4. **POST /api** with `[{"devicetype": "Echo#<ip>"}]` — the pairing
   ("press the link button") request:
   - link window open → `200 [{"success": {"username": "<token>"}}]`
   - link window closed → `200 [{"error": {"type": 101, "address": "/",
     "description": "link button not pressed"}}]` — **HTTP 200, never 403**;
     real bridges (and the Java bridge) signal refusal in the body.
5. **GET /api/<token>** (full state) and **GET /api/<token>/lights** —
   the device list. The Echo then decides whether the bridge is acceptable.
6. If everything is consistent, the bridge and its lights appear in the
   Alexa app. If not, the Echo silently retries and finally says
   **"No devices discovered"** — even though every request returned 200.

## 3. Identity: one MAC, everywhere (the decisive rule)

A real bridge derives its whole identity from **one MAC address** and
repeats the *same* values on every surface. Ours (the Pi's eth0 MAC
`b8:27:eb:b1:51:2e`):

| Field | Value | Where it appears |
|---|---|---|
| MAC | `b8:27:eb:b1:51:2e` | `/api/config` `mac` |
| serialNumber | `b827ebb1512e` (MAC, no separators) | description.xml, `/api/config` |
| bridgeid | `B827EBFFFEB1512E` (MAC + `FFFE` mid-insert, uppercase, 16 hex) | SSDP `hue-bridgeid`, `/api/config` `bridgeid` |
| UDN UUID | `uuid:2f402f80-da50-11e1-9b23-b827ebb1512e` (Philips prefix + serial) | description.xml `UDN`, SSDP `USN` |
| ipaddress | `192.168.0.24:80` (ip **with port**) | `/api/config` `ipaddress` |

`config.normalize_identity()` derives all of it at startup; a UUID-shaped or
missing `bridge_id` in config.json is replaced. **When these disagreed** (a
dashed UUID leaked into `hue-bridgeid`/`bridgeid`, placeholder MAC, empty
ipaddress), the Echo completed SSDP → description → pairing → lights with
200s, looped for ~37 s, and reported **no devices** — repeatedly. Making
the identity MAC-consistent (commit `65fe845`) is what finally fixed
discovery. Keep every surface telling the same story.

## 4. Light wire format (what the Hue skill accepts)

- **Ids are numeric strings** on the wire (`"1"`, `"587"`). Internal keys
  (`domo-<idx>`) are stripped by `hue.public_light_id()`; group members and
  scene `lightstates` keys use the same public ids. Ids must be stable —
  never reassign them (Domoticz `idx` is the anchor).
- **Light object** (dimmable; on/off Domoticz switches are exposed as
  dimmable with `bri: 254`):

  ```json
  {"state": {"on": false, "bri": 254, "alert": "none", "reachable": true},
   "name": "lampe table",
   "uniqueid": "bc:4f:9e:2b:11:e2:00:11-2f",
   "pointsymbol": {},
   "manufacturername": "Philips",
   "type": "Dimmable light", "modelid": "LWB007", "swversion": "66012040"}
  ```

  - `uniqueid` must be **MAC-shaped** (`aa:bb:cc:dd:ee:ff:00:11-xx`), unique
    and persistent — a plain integer id broke discovery for at least one
    emulator author. Ours is a SHA1 of the light id (`hue.mac_uniqueid`).
    `pointsymbol: {}` was added because the compiled spec says it helped one
    older implementation when discovery failed.
  - Color lights: `type: "Extended color light"`, `modelid: "LCT015"`,
    state adds `hue/sat/ct/xy/colormode/effect`.
  - No `source_name`/`exposed`/`mode` on the wire (management extras live
    only in `/status` via `admin_light_json`).
- **State changes**: `PUT /api/<token>/lights/<id>/state` replies with an
  array of single-key success objects with raw values:
  `[{"success": {"/lights/1/state/on": false}}]`. Apply optimistically and
  serve the new value immediately — a stale GET can read as a failure.
- **Errors** are always `200` + array: type `1` (unauthorized token),
  type `101` (link button not pressed).
- `/api/config` also carries `whitelist` (paired apps) like real firmware.

## 5. Issues hit and how they were fixed

| # | Symptom | Cause | Fix |
|---|---|---|---|
| 1 | Echo never saw the bridge | Isolated LAN: no default route → multicast `NOTIFY alive` send fails `ENETUNREACH` | Answer M-SEARCH only — the Echo initiates; receiving multicast works fine |
| 2 | Pairing refused | Returned HTTP 403 when link window closed | Real shape: HTTP 200 + error type 101 |
| 3 | Lights listed, nothing added | Non-numeric ids (`domo-N`) + non-Philips fields | Numeric wire ids + Philips/LWB007 format (Java-bridge parity) |
| 4 | **Still "no devices found" with all 200s** | Identity mismatch: dashed UUID as `hue-bridgeid`/`bridgeid`, placeholder MAC, empty `ipaddress`; plain `domoticz-N` uniqueids | MAC-consistent identity everywhere (§3), MAC-shaped uniqueids + `pointsymbol`, capital-B `Basic:1` ST + full USN suffix (§2) — commit `65fe845` |
| 5 | Old identity lingering | Echo caches SSDP responses aggressively | Delete the stale bridge in the Alexa app **and reboot the Echo** before re-testing |

Also learned: the Echo's ~5 s re-pairing loop (POST /api → GET /lights →
repeat) is the fingerprint of a bridge it can't accept — don't chase the
HTTP layer, check identity and wire format first.

## 6. Domoticz mapping

- Lights: Domoticz `idx` → wire id `<idx>` (internal key `domo-<idx>`);
  commands via `GET /json.htm?type=command&param=switchlight&idx=<N>&switchcmd=On|Off`.
- Scenes: `param=switchscene` with the scene idx. Alexa's Hue skill never
  imports Hue scenes as devices, so every exposed scene is also exposed as
  a virtual switch light (wire id `scene-<idx>`, name = scene name):
  "Alexa, turn on <scene>" fires the scene command (bridge-native scenes
  apply their captured states instead). Renaming or hiding the switch
  mirrors back to the scene — the scene registry stays the single source
  of truth; mirrors are rebuilt at startup, after pulls, and on scene
  create/rename/delete.
- Sensors are pulled but hidden from Alexa by default (`exposed` flag per
  device in the web UI).
- "Pull from Domoticz" re-syncs devices/scenes; results persist to
  `devices.json`/`scenes.json`.

## 7. Operational notes

- **Login state refresh**: right after an admin login the web UI fires
  `POST /sync-states` once, so the lights the UI (and the Alexa state
  mirrored from it) carry the real Domoticz state instead of the last
  command the bridge sent.
- **Deployment**: `git archive HEAD` → `pscp` → `sudo tar -xf` into
  `/home/pi/ha-bridge-py` → `sudo systemctl restart habridge-py`. The unit
  runs as **root** (port 80) with `Restart=always`.
- **Runtime state** (`config.json`, `tokens.json`, `devices.json`,
  `scenes.json`, `admin.json`) is untracked — it survives upgrades.
- **Tokens**: every Echo pairing mints a token; they accumulate in
  `tokens.json` (harmless, shown in `/api/config` `whitelist`).
- **Link window**: web UI "Allow link" (240 s) must be open when the Echo
  pairs, otherwise type-101.
- **Upgrade button** (web UI) + `version.txt`: compares the installed
  version with `version.txt` on the repo (GitHub `main`), downloads the
  branch tarball, extracts over the install and restarts the service.
  **The Pi has no internet** — either give it a route, or point the config
  file's `update` section at a LAN mirror:

  ```json
  "update": {
    "version_url": "http://192.168.0.137:8000/version.txt",
    "archive_url": "http://192.168.0.137:8000/ha-bridge-py-main.tar.gz"
  }
  ```

  Bump `version.txt` (semver) whenever a release should be offered.

## 8. Verification checklist

```bash
# identity consistency
curl http://192.168.0.24/description.xml | grep -E "serialNumber|UDN"
curl http://192.168.0.24/api/habridgepy0123456789/config   # bridgeid/mac/ipaddress
curl http://192.168.0.24/api/habridgepy0123456789/lights   # numeric ids, MAC uniqueids

# SSDP answer (from any LAN box, or unicast on the Pi itself)
python3 - <<'EOF'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
msg = "M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nST: urn:schemas-upnp-org:device:basic:1\r\n\r\n"
s.sendto(msg.encode(), ("192.168.0.24", 1900))
print(s.recvfrom(2048)[0].decode())
EOF
```

Alexa app: remove any stale Hue bridge → reboot the Echo → Hue skill →
Allow link in the web UI → "Alexa, discover my devices".

## 9. References

- Java original: https://github.com/bwssytems/ha-bridge (`HueMulator`,
  `DeviceResponse`, `UpnpListener` — the wire format we mirror)
- `hue-bridge-emulator-spec.md` — community-compiled emulator spec
  (§2 identity, §3.2 SSDP, §5.3 lights are the load-bearing parts)
- Home Assistant `emulated_hue` + PR #166156 (capital-B ST / full USN)
- Philips Hue API local specification (errors as 200 arrays, link button)