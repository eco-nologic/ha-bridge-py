# ha-bridge-py

A dependency-free Python reimplementation of the core of **ha-bridge**: a local
bridge that lets **Amazon Alexa** discover and control your devices, forwarding
each voice command to a real HTTP backend.

## Why it emulates a Hue bridge

Alexa's local discovery is done via SSDP/UPnP. Rather than imitating ha-bridge's
raw (and fragile) UPnP device protocol, this bridge presents itself as a
**Philips Hue bridge** — the discovery path Alexa supports first-class and that
tools like Home Assistant's Emulated Hue rely on for the same reason. New
devices appear automatically once configured; there is no per-device discovery
handshake to break.

## Features

- SSDP/UPnP responder (multicast `239.255.255.250:1900`) answering M-SEARCH probes
- Hue-compatible HTTP API: `/description.xml`, `/api/<user>`, `/api/<user>/lights`,
  `PUT /api/<user>/lights/<id>/state`, `/api/<user>/groups` (+ `/action`),
  `/api/<user>/scenes` (create/activate/delete), `/api/<user>/config`, user creation via `POST /api`
- ha-bridge-style device backends: `on_url`, `off_url`, `dim_url` (with `{bri}`
  and `{bri_pct}` substitution), custom method/headers/body
- **Domoticz discovery**: pull all lights/switches/dimmers from a Domoticz
  server and control them through its API — once at startup, then on demand
  via the web UI (SD-card friendly: no periodic polling)
- **Device cache**: devices are stored in `devices.json` and read at startup,
  so the bridge works even when Domoticz is offline
- **Web UI** at `/`: toggle devices, adjust dimmers, pick colors, control
  groups, save/activate scenes, re-pull from Domoticz — each device shows both
  the **Domoticz name** and the **Alexa name**, with filter buttons
  (*All / Expose / Not expose*) and a **cards or rows** display toggle
- **Sensors hidden by default**: non-activable Domoticz devices (motion,
  door/window contacts, keypads, selectors…) are imported and visible in the
  UI, but **not exposed to Alexa** unless you enable them
- **Per-device expose toggle**: hide a device from Alexa (it disappears from
  the Hue API) without deleting it; it stays manageable in the UI
- **Log viewer**: a *Logs* button opens the in-memory ring buffer (last 500
  events) — logs are never written to disk, keeping the SD card quiet
- **Activity feed**: the web UI shows noteworthy moments in real time — Alexa
  discovery probes and link events, Domoticz pull results, and the exact
  **reason** when Domoticz cannot be reached (also printed on the console)
- **Link window**: Hue-style pairing control — *Allow link* opens a 240-second
  window that then closes by itself, *Disable link* closes it at once. Default:
  **link disabled**; pairing is refused (Hue error 101) while the window is closed
- **Error reporting to Domoticz**: bridge errors (failing device commands,
  unexpected crashes) are reported back through Domoticz — a *Setup → Log*
  Error entry plus your configured notification subsystems (Pushover, mobile
  apps, ...). Throttled to one alert per problem per 10 minutes; toggle in
  Settings → Domoticz connection
- **Management login**: protect the web UI and management endpoints with a
  user/password (HTTP Basic); first run defaults to **admin/admin** with a
  forced password change on first connection; the Hue API Alexa uses stays open
- Dimmable, on/off and color light types
- **Groups**: bundle lights in `config.json`, control them as one unit (Hue
  group API + web UI)
- **Scenes**: save the current state of all lights, activate/delete later;
  persisted in `scenes.json`
- **Color control**: per-light `color_url` with `{hue}`/`{sat}`/`{ct}`
  substitution, color picker in the web UI
- **Rules**: time-based automations (e.g. *23:00 weekdays → scene "Night"*)
- Standard library only — no pip installs required

## Quick start

```bash
cd ha-bridge-py
copy config.example.json config.json   # then edit devices/URLs
python run.py --config config.json --port 80
```

Notes:

- Port **80** is recommended (some Alexa firmware probes it). On Windows that may
  require admin rights or conflict with IIS; `--port 8080` still works because the
  SSDP LOCATION URL carries the port.
- Run on the **same machine/subnet as your Echos**, with multicast not blocked
  (no AP isolation / guest Wi-Fi / VPN for discovery traffic).
- `--no-ssdp` disables discovery for local testing.

## Configuring devices

Each entry in `config.json` `lights[]` becomes a device in Alexa:

```json
{
  "id": "1",
  "name": "Desk Lamp",
  "type": "Dimmable light",
  "on_url": "http://192.168.0.50/api/lamp/on",
  "off_url": "http://192.168.0.50/api/lamp/off",
  "dim_url": "http://192.168.0.50/api/lamp/brightness/{bri}",
  "method": "GET",
  "headers": { "Authorization": "Bearer ..." },
  "body": ""
}
```

- `type`: `"Dimmable light"` or `"On/Off light"`
- `{bri}` in `dim_url` is replaced with the 1–254 brightness value; `{bri_pct}`
  with the 0–100 equivalent
- Backend errors are logged but never crash the bridge

### Color control

Add a `color_url` to make a light a color light (it then appears to Alexa as an
*Extended color light*):

```json
{
  "id": "4",
  "name": "Ambience Strip",
  "on_url": "http://192.168.0.60/on",
  "off_url": "http://192.168.0.60/off",
  "dim_url": "http://192.168.0.60/bri/{bri}",
  "color_url": "http://192.168.0.60/color?h={hue}&s={sat}&c={ct}",
  "method": "GET"
}
```

Placeholders: `{hue}` 0–65535, `{sat}` 0–254, `{ct}` color temperature in
mireds (~150 cool … ~500 warm), plus `{bri}`/`{bri_pct}`. A color command
(`hue`/`sat`/`ct` in the state PUT) calls `color_url` instead of on/off/dim.

### Groups

Bundle lights and control them as one unit:

```json
{
  "groups": [
    { "id": "g1", "name": "Office", "type": "Room", "lights": ["1", "4"] }
  ]
}
```

Hue-style API: `GET /api/<user>/groups` (state computed from members) and
`PUT /api/<user>/groups/<id>/action` with `{"on": true}`, `{"bri": 120}`, …
Groups also get a card in the web UI.

### Scenes

Set your lights the way you like, then *Save scene* in the web UI (or
`POST /api/<user>/scenes` with `{"name": "..."}`). Scenes are stored in
`scenes.json` (atomic writes, only on scene changes) and reloaded at startup.
Activate with `PUT /api/<user>/scenes/<id>/state`, delete with `DELETE`.

### Rules

Time-based automations in `config.json` — a rule fires once per day at its
time and either activates a scene or applies per-light changes:

```json
{
  "rules": [
    { "name": "Goodnight", "time": "23:00", "days": [0, 1, 2, 3, 4],
      "actions": { "1": { "on": false }, "4": { "on": false } } },
    { "name": "Morning warm-up", "time": "07:00", "scene": "scene-abc123" }
  ]
}
```

- `days`: 0 = Monday … 6 = Sunday; omit for every day
- `scene` references a scene id (see `scenes.json`); `actions` maps light ids
  to state changes
- A background scheduler checks every 20 seconds; rules are time-triggered
  only — there is no state polling, so event-based triggers are not possible

## Domoticz discovery

Add a `domoticz` section to `config.json` and every light-type device in
Domoticz becomes an Alexa device — no manual URL writing:

```json
{
  "domoticz": {
    "url": "http://192.168.0.10:8080",
    "username": "",
    "password": ""
  }
}
```

- Devices are fetched **once at startup** from
  `/json.htm?type=devices&filter=light` and cached in `devices.json`
- **Pull again on demand**: click *Pull from Domoticz* in the web UI, or
  `POST /pull`. New devices added in Domoticz show up after a pull — no
  restart needed
- `--no-pull` skips the startup pull and runs purely from the cache
- On/off commands go through Domoticz `switchlight`; dimmers use
  `Set Level` with the 0–100 scale
- Manual `lights[]` entries and Domoticz devices can be mixed; Domoticz ones
  get IDs like `domo-<idx>`
- If Domoticz is unreachable at startup the bridge still runs from the cache
- **Connection settings from the GUI**: the web UI has a *Domoticz connection*
  form (server URL, user, password). Saving applies it immediately — no
  restart — and persists it to `domoticz.json` (atomic write), which
  overrides the `domoticz` section of `config.json` on subsequent boots.
  The password is never sent back to the browser; leaving it blank keeps the
  saved one

### SD-card friendliness

- `devices.json` is written **only** when a pull adds/changes something or the
  file is missing — steady-state boots write nothing
- Writes are atomic (temp file + rename), so a power cut cannot corrupt it
- Light state changes (toggles from Alexa or the web UI) are never written to
  disk
- **Logs are never written to disk** — they live in an in-memory ring buffer
  (last 500 events) served by the *Logs* button and `GET /logs`
- `admin.json` and `domoticz.json` are written only when you change those
  settings, and atomically

## Web UI

Open `http://<pi-address>/` in a browser:

- Every device as a card with an ON/OFF button (and brightness slider for
  dimmers, color picker for color lights), tagged with its source (Domoticz
  or manual)
- **Groups** section: one card per group with ON/OFF and brightness, applied
  to all members at once
- **Scenes** section: chips with ▶ (activate) and ✕ (delete); *Save scene*
  captures the current state of every light
- **Rename (✎)**: set the name *seen by Alexa* independently from the Domoticz
  name — Domoticz renames never overwrite it, and the override is saved to
  `devices.json`. Each card shows the Alexa name as the title and the
  Domoticz name underneath, so you always see both
- **Expose checkbox**: untick it to hide the device from Alexa (it is removed
  from every Hue listing and group); hidden cards are dimmed and tagged
  *hidden from Alexa*. The choice is saved to `devices.json`
- ***Logs* button**: opens a live view of the in-memory log buffer with a
  *Clear* button; the window auto-refreshes while open
- ***Management login*** form: set the user/password that protect the web UI
- *Pull from Domoticz* button to re-sync and save the device list
- *Domoticz connection* form to set the server URL / user / password live
- ***Backup* button**: downloads a single JSON file holding every state file
  (`config.json`, `tokens.json`, `devices.json`, `scenes.json`,
  `domoticz.json`, `admin.json`); a copy is also kept in `backups/` on the
  bridge (the 10 newest are retained)
- ***Restore* button**: pick a previously downloaded backup file — it
  overwrites the state files and restarts the bridge (under systemd the
  restart is automatic; otherwise restart it yourself)
- JSON status at `/status` (lights, groups, scenes, rules); the Hue-compatible
  API is unchanged

### Alexa name vs Domoticz name

Each device has two names:

- `name` — the Domoticz (or config) name, updated on every pull
- `name_override` — the Alexa-visible name, set via the web UI ✎ button or
  `PUT /api/<user>/lights/<id>` with `{"name": "..."}` (Hue-style rename)

When no override is set, Alexa sees the Domoticz name. After renaming, Alexa
may need a moment or a re-discovery to show the new name.

### Hiding a device from Alexa (expose toggle)

Not every Domoticz device should be voice-controllable. Untick a device's
*Expose* checkbox (or `PUT /api/<user>/lights/<id>` with `{"exposed": false}`)
and it is removed from every Hue listing (`/api/<user>`, `/lights`, groups) and
returns 404 if addressed directly — Alexa will not see or discover it. The
device stays in the bridge and in the web UI (dimmed, tagged *hidden from
Alexa*) so you can re-expose it at any time. The flag is persisted to
`devices.json`; re-pulling from Domoticz never resets it.

### Management login

The web UI and every management endpoint (`/`, `/status`, `/logs`, `/events`,
`/pull`, the Domoticz/admin/scene configuration routes) are protected with HTTP
Basic auth. The Hue API that Alexa uses (`/description.xml`, `/api/<user>/...`)
is **never** gated, so discovery and voice control keep working.

**First run:** the bridge starts with the default login **admin / admin** and
forces a change on first connection — a banner appears in the web UI, the
change-password panel opens by itself, and management actions (pull, Domoticz
settings, scenes, link) are refused with a clear error until you pick a real
password. Re-saving `admin` keeps the lock; saving any other password lifts
it. The Hue API is unaffected throughout.

Set the credentials from the *Management login* form in the web UI, or:

```bash
curl -X PUT http://<pi>/api/<anyuser>/admin -d '{"username": "admin", "password": "***"}'
```

- Credentials are stored in `admin.json` (atomic write) and reloaded at startup
- Leaving the username blank disables the login again (the UI reopens on the LAN)
- Omitting the password in an update keeps the existing one
- The password is **stored hashed** in `admin.json` (salted SHA-256, never
  clear text); old clear-text files keep working until the password is
  changed once
- The password is never returned by any endpoint (`/status` only reports
  whether one is set)
- Deleting `admin.json` resets to the forced admin/admin first-run state

### Log viewer

Click *Logs* in the toolbar to see the bridge's recent events (device updates,
logins, pulls, backend errors). Logs live **only in memory** — a 500-entry ring
buffer, nothing is written to the SD card — and the view auto-refreshes while
open. `GET /logs` returns the same entries as JSON; `POST /logs/clear` empties
the buffer.

## Migrating from the old Java ha-bridge

The bridge can import the configuration of the original Java ha-bridge
(so Alexa keeps seeing the same device names and the same exposed set):

```
python3 run.py --import-habridge /path/to/habridge/data/device.db
```

Usually combined with the first Domoticz pull:

```
python3 run.py --config config.json --import-habridge /home/pi/habridge/data/device.db
```

What it does:

- each old device name becomes the **Alexa name** (`name_override`) of the
  matching Domoticz device (matched through its Domoticz idx in the command
  URL) — familiar names in the Alexa app, no manual renaming
- **exposure parity**: devices the old bridge did not expose are hidden from
  Alexa (still pullable and re-enableable from the web UI); use
  `--no-parity` to keep every switchable device exposed instead
- old **scene** devices are reported (recreate them natively with *Save
  scene*) and devices missing from Domoticz are listed on stderr
- the old bridge's **API tokens are recovered**: its `habridge.config`
  stores the paired-user list encrypted (`PBEWithMD5AndDES`, key from
  `run.sh`'s `-Dsecurity.key=` or the default readme string); the import
  decrypts it (pure stdlib DES) and restores the tokens, so already-paired
  Echos keep working without re-pairing. Point `--old-config` elsewhere if
  your layout differs
- the import is idempotent: keeping the flag on just re-applies the names

`deploy/` contains a complete scripted migration for the Raspberry Pi
(`migrate.sh`: pull + import + systemd service swap for the old
`habridge.service`), plus `pi-config.json` which reuses the old bridge's
UDN/serial so Alexa can keep recognizing the same bridge.

## Alexa setup

1. Start the bridge on the same network as your Echo.
2. In the web UI, press **Allow link** (Alexa link section) — like pressing the
   link button on a real Hue bridge. The window closes automatically after
   240 seconds; the default state is **link disabled** and nothing is saved to
   disk. Pairing requests (`POST /api`) are refused with Hue error 101 while it is closed.
3. In the Alexa app: **Devices → Add → Light → Amazon Echo → discover**, or simply
   say *“Alexa, discover devices.”*
4. The bridge appears as a Hue bridge and pairs during the open window.
5. Your configured lights appear and respond to voice commands.

If you previously ran ha-bridge, **stop it first** — two bridges answering SSDP
with Hue identity on one network confuses discovery.

### API-token authentication

Hue-style API-token auth guards the Hue API: every `/api/<token>/...` call must
carry a token the bridge has issued.

- The bridge ships with one **pre-paired default token** (shown in the web UI,
  Alexa link section) so already-paired Echo devices keep working — including
  after a restart.
- **New apps pair like on a real bridge**: press *Allow link*, and the app's
  `POST /api` request receives a **fresh random token** instead of sharing the
  default. Issued tokens persist in `tokens.json` (written only on pairing),
  so paired apps survive reboots.
- Unknown tokens get a `401` with a Hue-style error body; management routes
  (Domoticz settings, admin login, scenes management) stay on Basic auth and
  are not affected.

## Updating

An install is a git clone of this repository, so updating is one command on
the device:

```bash
sudo bash /home/pi/ha-bridge-py/deploy/update.sh
```

It pulls `main` (fast-forward only), restarts the service when the code
changed, and health-checks `description.xml`. Runtime state — `config.json`,
`devices.json`, `admin.json`, `domoticz.json`, `tokens.json`, `scenes.json` —
is git-ignored and never touched by an update.

The current version is the short git hash: shown in the startup banner, in
`/status` (`version`), and next to the title in the web UI — match it against
the GitHub history to know exactly what is running.

## Automatic restart on crash

Two layers, so the bridge comes back no matter how it runs:

1. **Built-in supervisor** — `run.py` restarts itself on any unexpected
   exception (port busy, transient errors, bugs) with an exponential backoff
   (1s → 30s max). Clean exits, like a missing `config.json`, are not retried.
2. **systemd unit** (`ha-bridge-py.service`) — covers everything the supervisor
   can't, e.g. the Python interpreter dying or the Pi rebooting:

```bash
sudo cp ha-bridge-py.service /etc/systemd/system/
# edit User= and WorkingDirectory= to match your install
sudo systemctl daemon-reload
sudo systemctl enable --now ha-bridge-py
journalctl -u ha-bridge-py -f        # follow logs
```

The unit sets `Restart=always`, `RestartSec=5`, no start-rate limit, waits for
the network before starting, and grants `CAP_NET_BIND_SERVICE` so port 80 works
as a non-root user.

## Tests

```bash
cd ha-bridge-py
python -m unittest discover -s tests -v
```

Tests cover SSDP message parsing/response building, Hue JSON payloads (including
the Alexa-name override), Domoticz device mapping and sync (both the legacy and
the 2025.1+ `getdevices` API formats), `devices.json` / `scenes.json` /
`admin.json` persistence (round-trip, corruption, atomic writes), color/change
priority logic, the rules engine (parsing, fire-once-per-day, scene and action
application), the in-memory log buffer, and an end-to-end run of the HTTP API —
web UI page, `/status`, `POST /pull`, rename, expose toggling (hidden devices
leave the Hue API and groups), management login (401s without credentials, the
Hue API staying open), the log viewer, group actions, scene CRUD, color PUTs and
keep-alive connection hygiene — against a mock backend.

## Limitations (honest ones)

- The web UI manages toggling, groups, scenes and pulling; adding/editing
  manual devices, groups and rules is still done in `config.json`.
- No status polling: state is tracked locally, so a device changed outside
  this bridge will show stale state until toggled. (`status_url` is reserved
  for this.) For the same reason, rules are time-based only — no event
  triggers.
- Domoticz lights are mapped as on/off/dim; color is only available for
  manual lights with a `color_url`.
- Alexa's discovery behavior is undocumented and changes over time; if a future
  firmware change breaks Hue emulation, the fallback is Home Assistant + its
  official Alexa integration.