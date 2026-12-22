"""Single-page web UI for managing the bridge (served at /).

The UI is a static HTML/JS document with no build step or external assets;
it talks to the bridge's HTTP API for all state. Instead of one giant string,
the page is assembled from named chunks — one per sub-display, each with a
description comment — concatenated in :func:`render_page`:

    PAGE_HEAD / CSS / BODY_START   document head and stylesheet
    TOOLBAR / SETTINGS             top buttons, Settings menu + panels
    ACTIVITY / LINK                activity feed, Alexa link window + API token
    SCENES / GROUPS / DEVICES      scene chips, group cards, device grid
    RULES / LOGMODAL               rules list, in-memory log viewer modal
    JS_HELPERS / JS_LINK / JS_SETTINGS_MENU / JS_DEVICES / JS_REFRESH /
    JS_ACTIONS / JS_EVENTS / JS_LOGS / JS_BOOT   the front-end script,
                                     one chunk per feature
    PAGE_TAIL                      closing tags

Functions:
    render_page: Return the full HTML document for the UI (all chunks joined).
"""

# Document head: doctype, html/head opening tags, meta, title, <style> open.
PAGE_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ha-bridge-py</title>
<style>
"""

# The whole stylesheet: layout, cards, rows view, settings panels, modal,
# activity feed colours.
CSS = """  body{font-family:system-ui,sans-serif;background:#111827;color:#e5e7eb;margin:0;padding:24px}
  h1{font-size:1.3rem;margin:0 0 16px}
  h2{font-size:1rem;margin:24px 0 10px;color:#9ca3af;text-transform:uppercase;letter-spacing:.05em}
  .toolbar{display:flex;gap:12px;align-items:center;margin-bottom:20px;flex-wrap:wrap}
  button{background:#2563eb;border:0;color:#fff;padding:8px 14px;border-radius:8px;cursor:pointer;font-size:.9rem}
  button.on{background:#16a34a}
  button.off{background:#6b7280}
  button.small{padding:6px 10px;font-size:.8rem}
  button.small.active{background:#0ea5e9;box-shadow:0 0 0 2px #7dd3fc inset}
  button.rename{background:#374151;padding:8px 12px}
  button.danger{background:#7f1d1d}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:14px}
  .grid.rows{grid-template-columns:1fr}
  .grid.rows .card{display:flex;align-items:center;gap:16px;padding:10px 16px;flex-wrap:wrap}
  .grid.rows .card h3{margin:0;flex:0 0 230px;width:230px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .grid.rows .card > .meta{margin:0;flex:0 0 190px;width:190px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .grid.rows .card > .srcname{margin:0;flex:0 0 220px;width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .grid.rows .card .row{margin-top:0}
  .grid.rows .card .row.state{flex:0 0 90px}
  .grid.rows .card .row.dim{flex:0 0 170px}
  .grid.rows .card .row.color{flex:0 0 120px}
  .grid.rows .card .row.controls{flex:0 0 105px}
  .grid.rows .card .row.expose{flex:0 0 180px}
  .grid:not(.rows) .ph{display:none}
  .grid.rows .card input[type=range]{width:150px}
  .card{background:#1f2937;border-radius:12px;padding:16px}
  .card[hidden]{display:none}
  .card h3{margin:0 0 4px;font-size:1rem}
  .card.hidden-light,.chip.hidden-light{opacity:.45}
  .meta{color:#9ca3af;font-size:.8rem;margin-bottom:10px}
  .srcname{margin-bottom:6px;word-break:break-all}
  .row{display:flex;gap:8px;align-items:center;margin-top:10px}
  input[type=range]{width:100%}
  input[type=color]{width:44px;height:30px;padding:0;border:0;background:none;cursor:pointer}
  #msg{color:#9ca3af;font-size:.85rem}
  .chips{display:flex;gap:8px;flex-wrap:wrap}
  .chip{background:#1f2937;border-radius:999px;padding:6px 8px 6px 14px;display:flex;gap:6px;align-items:center;font-size:.85rem}
  .chip button{border-radius:999px}
  .rules{color:#9ca3af;font-size:.85rem;line-height:1.7}
  input[type=text],input[type=password]{flex:1;padding:8px;border-radius:8px;border:1px solid #374151;background:#111827;color:#e5e7eb;min-width:0}
  label{color:#9ca3af;font-size:.85rem;min-width:90px}
  label.expose{min-width:0;display:flex;gap:6px;align-items:center;cursor:pointer}
  .modal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;align-items:center;justify-content:center;z-index:50;padding:20px}
  .modal[hidden]{display:none}
  .modal-inner{background:#1f2937;border-radius:12px;padding:16px;width:min(900px,94vw);max-height:82vh;display:flex;flex-direction:column}
  .modal-head{display:flex;gap:8px;align-items:center}
  .modal-head>span{flex:1}
  #logbody{overflow:auto;background:#0b1220;padding:12px;border-radius:8px;font-size:.78rem;flex:1;margin:12px 0 0;white-space:pre-wrap;word-break:break-word}
  .events{display:flex;flex-direction:column;gap:6px}
  .event{display:flex;gap:10px;align-items:baseline;font-size:.82rem;background:#1f2937;border-radius:8px;padding:6px 10px}
  .event .t{color:#6b7280;white-space:nowrap;font-variant-numeric:tabular-nums}
  .event .k{font-weight:600;white-space:nowrap}
  .event.alexalink .k{color:#f59e0b}
  .event.discovery .k{color:#38bdf8}
  .event.domoticz .k{color:#34d399}
  .event.info .k{color:#9ca3af}
"""

# Closes the stylesheet and opens head/body.
BODY_START = """</style>
</head>
<body>
"""

# Page title and the main toolbar (Pull from Domoticz / Save scene / Logs)
# with the status message span.
TOOLBAR = """<h1>ha-bridge-py <span id="ver" class="meta" style="font-size:0.5em;font-weight:400"></span></h1>
<div id="mustchange" hidden style="background:#8a1f1f;color:#fff;padding:10px 14px;border-radius:8px;margin:0 0 12px;font-weight:600">&#9888; Default login in use (admin / admin) — change the password now: Settings &rarr; Management login.</div>
<div class="toolbar">
  <button id="pull">Pull from Domoticz</button>
  <button id="savesScene">Save scene</button>
  <button id="logs">Logs</button>
  <button id="backup" title="Download a backup of all configuration">Backup</button>
  <button id="restore" title="Restore configuration from a backup file">Restore</button>
  <button id="upgrade" title="Compare version.txt with the repo, update and restart if newer">Upgrade</button>
  <span id="msg"></span>
</div>
<input id="restore-file" type="file" accept=".json,application/json" hidden>
"""

# Settings section: menu buttons plus the two hidden panels — Domoticz
# connection (URL/user/password/alerts) and management login.
SETTINGS = """
<h2>Settings</h2>
<div class="toolbar" style="margin-bottom:12px">
  <button class="small" data-panel="domo">Domoticz connection</button>
  <button class="small" data-panel="admin">Management login</button>
</div>
<div id="panel-domo" class="card" style="max-width:440px" hidden>
  <div class="row" style="margin-top:0"><label>Server URL</label><input id="domo-url" type="text" placeholder="http://192.168.0.10:8080"></div>
  <div class="row"><label>User</label><input id="domo-user" type="text" autocomplete="off"></div>
  <div class="row"><label>Password</label><input id="domo-pass" type="password" autocomplete="new-password"></div>
  <div class="row"><label class="expose"><input id="domo-alerts" type="checkbox" checked> Report bridge errors to Domoticz (Setup → Log + notifications)</label></div>
  <div class="row"><button id="domo-save">Save</button><span id="domo-status" class="meta"></span></div>
  <div class="meta" style="margin-top:8px">Saved to domoticz.json and applied immediately — no restart needed.</div>
</div>
<div id="panel-admin" class="card" style="max-width:440px" hidden>
  <div class="row" style="margin-top:0"><label>User</label><input id="admin-user" type="text" autocomplete="off"></div>
  <div class="row"><label>Password</label><input id="admin-pass" type="password" autocomplete="new-password"></div>
  <div class="row"><button id="admin-save">Save</button><span id="admin-status" class="meta"></span></div>
  <div class="meta" style="margin-top:8px">Protects this page, /status, /logs and management actions with HTTP Basic auth.
  The Hue API used by Alexa stays open. Leave the user empty to disable. Saved to admin.json —
  if you ever forget it, delete that file and restart.</div>
</div>
"""

# Activity feed container (filled by JS_EVENTS polling /events).
ACTIVITY = """
<h2>Activity</h2>
<div id="events" class="events"><span class="meta">Waiting for events…</span></div>
"""

# Alexa link window card: Allow/Disable button, API-token display and status
# (driven by JS_LINK).
LINK = """
<h2>Alexa link</h2>
<div class="card" style="max-width:440px">
  <div class="row" style="margin-top:0">
    <button id="linkToggle">Allow link</button>
    <span id="link-status" class="meta" style="margin:0">Link disabled</span>
  </div>
  <div class="row"><label>API token</label><input id="api-token" type="text" readonly style="font-family:monospace"></div>
  <div class="meta" style="margin-top:8px">Alexa can only pair while the link window is open.
  It closes automatically after 240 seconds. Default: disabled — the state is
  never saved to disk. Each app that pairs gets its own API token (stored in
  tokens.json); the token above is the bridge's default, pre-paired one.</div>
</div>
"""

# Scenes section: chips container (run/delete buttons added by JS_REFRESH).
SCENES = """
<h2>Scenes</h2>
<div id="scenes" class="chips"></div>
"""

# Groups section: grid container for group cards (built by JS_REFRESH).
GROUPS = """
<h2>Groups</h2>
<div id="groups" class="grid"></div>
"""

# Devices section: expose filter, name/domoticz search and widgets/rows
# display buttons, plus the grid container.
DEVICES = """
<h2>Devices</h2>
<div class="toolbar" style="margin-bottom:12px">
  <button class="small" data-filter="all">All</button>
  <button class="small active" data-filter="exposed">Expose</button>
  <button class="small" data-filter="hidden">Not expose</button>
  <input id="dev-search" type="search" placeholder="name, Domoticz name or index…" style="margin-left:10px;max-width:230px" title="Matches the Alexa name, the Domoticz name or the Domoticz index (OR)">
  <span class="meta" style="margin:0 0 0 10px">Display:</span>
  <button class="small active" data-view="cards" title="Display lights as widgets">Widgets</button>
  <button class="small" data-view="rows" title="Display lights as rows">Rows</button>
</div>
<div id="grid" class="grid"></div>
"""

# Rules section: list container (rendered by JS_REFRESH from config.json rules).
RULES = """
<h2>Rules</h2>
<div id="rules" class="rules"></div>
"""

# Log viewer modal: hidden until the Logs button opens it (driven by JS_LOGS).
LOGMODAL = """
<div id="logmodal" class="modal" hidden>
  <div class="modal-inner">
    <div class="modal-head">
      <span><b>Logs</b> <span class="meta">(kept in memory — nothing written to disk)</span></span>
      <button id="logclear" class="small">Clear</button>
      <button id="logclose" class="small">Close</button>
    </div>
    <pre id="logbody">Loading…</pre>
  </div>
</div>
"""

# --- front-end script, one chunk per feature ---

# Shared helpers and state: $(), api()/put()/setState() fetch wrappers,
# hexToHueSat color conversion, and the module-level JS state variables.
JS_HELPERS = """
<script>
const $ = (s) => document.querySelector(s);
let USER = "";
let domoFilled = false;
let authFilled = false;
let logTimer = null;
let lastStatus = null;      // last /status payload (re-render lights without refetching)
let stateSynced = false;    // one-shot Domoticz state sync, right after login
let exposeFilter = "exposed"; // default view: only devices exposed to Alexa
let devSearch = "";          // search: Alexa name OR Domoticz name OR Domoticz idx
let viewRows = false;       // false = widgets, true = rows
let linkOpen = false;       // Alexa link window state (server-enforced)
let linkSecondsLeft = 0;    // countdown, purely cosmetic
const EVENT_LABELS = { alexalink: "Alexa", discovery: "Discovery", domoticz: "Domoticz", info: "Info" };

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.text()).slice(0, 200));
  return r.json();
}

function put(path, body) {
  return api(path, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

function setState(id, body) { return put(`/api/${USER}/lights/${id}/state`, body); }

function hexToHueSat(hex) {
  const r = parseInt(hex.slice(1, 3), 16) / 255;
  const g = parseInt(hex.slice(3, 5), 16) / 255;
  const b = parseInt(hex.slice(5, 7), 16) / 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
  let h = 0;
  if (d) {
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
    if (h < 0) h += 360;
  }
  const s = max ? d / max : 0;
  return { hue: Math.round(h / 360 * 65535), sat: Math.round(s * 254) };
}
"""

# Alexa link window: Allow/Disable button, status text and the cosmetic
# countdown (the server enforces the real 240s expiry).
JS_LINK = """
// --- Alexa link window (Allow link / Disable link) ---
function updateLinkUi() {
  const btn = $("#linkToggle");
  if (linkOpen && linkSecondsLeft > 0) {
    btn.textContent = "Disable link";
    btn.classList.add("danger");
    $("#link-status").textContent = `Link open — ${linkSecondsLeft}s left`;
  } else {
    linkOpen = false;
    btn.textContent = "Allow link";
    btn.classList.remove("danger");
    $("#link-status").textContent = "Link disabled";
  }
}

$("#linkToggle").addEventListener("click", async () => {
  try {
    const u = USER || (await api("/status")).username;
    const r = await put(`/api/${u}/link`, { open: !linkOpen });
    linkOpen = !!r.link_open;
    linkSecondsLeft = r.seconds_left || 0;
    updateLinkUi();
  } catch (e) { $("#link-status").textContent = "Link action failed: " + e.message; }
});

// Cosmetic countdown; the server enforces the real expiry.
setInterval(() => {
  if (linkOpen && linkSecondsLeft > 0) {
    linkSecondsLeft--;
    updateLinkUi();
  }
}, 1000);
"""

# Settings menu: open/close the Domoticz-connection and admin-login panels
# (one panel visible at a time).
JS_SETTINGS_MENU = """
// --- Settings menu (Domoticz connection / Management login) ---
document.querySelectorAll("[data-panel]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = `panel-${btn.dataset.panel}`;
    const wasOpen = !$("#" + target).hidden;
    // Menu behaviour: one panel at a time; clicking the open one closes it.
    $("#panel-domo").hidden = true;
    $("#panel-admin").hidden = true;
    document.querySelectorAll("[data-panel]").forEach((b) => b.classList.remove("active"));
    if (!wasOpen) {
      $("#" + target).hidden = false;
      btn.classList.add("active");
    }
  });
});
"""

# Devices grid: renderLights() (cards or aligned rows, expose filter),
# plus the filter and widgets/rows display buttons.
JS_DEVICES = """
// --- lights grid (expose filter + widgets/rows display) ---
function renderLights() {
  if (!lastStatus) return;
  const status = lastStatus;
  const grid = $("#grid");
  grid.innerHTML = "";
  let shown = 0;
  // Alphabetical by name (numeric-aware: "light 2" before "light 10").
  const entries = Object.entries(status.lights).sort((a, b) =>
    a[1].name.localeCompare(b[1].name, undefined, { numeric: true, sensitivity: "base" }));
  for (const [id, light] of entries) {
    const hidden = light.exposed === false;
    if (exposeFilter === "exposed" && hidden) continue;
    if (exposeFilter === "hidden" && !hidden) continue;
    // Search: one query matched against Alexa name OR Domoticz name OR
    // Domoticz index OR device id — any hit keeps the row (OR semantics).
    if (devSearch) {
      const q = devSearch.toLowerCase();
      const domoIdx = id.startsWith("domo-") ? id.slice(5) : "";
      const haystack = [light.name, light.source_name || "", domoIdx, id]
        .join(" ").toLowerCase();
      if (!haystack.includes(q)) continue;
    }
    shown++;
    const sensor = light.type === "Sensor";
    const controls = !hidden;  // not-exposed devices show no widget, only rename/expose
    const dimmable = controls && !sensor && light.type !== "On/Off light";
    const color = controls && light.type === "Extended color light";
    const isDomo = light.modelid === "Domoticz";
    // Domoticz index (from the domo-<idx> id), displayed next to the name.
    const domoIdx = id.startsWith("domo-") ? id.slice(5) : "";
    const idxTag = isDomo && domoIdx ? ` <span class="meta" title="Domoticz index">#${domoIdx}</span>` : "";
    const card = document.createElement("div");
    card.className = "card" + (hidden ? " hidden-light" : "");
    card.innerHTML =
      `<h3 title="${light.name}">${light.name}${idxTag}</h3>` +
      `<div class="meta" title="${light.type}">${light.type} &middot; ${isDomo ? "Domoticz" : "manual"}${hidden ? " &middot; hidden from Alexa" : ""}</div>` +
      // Row view keeps every column aligned: missing fields render as
      // empty placeholders (hidden in widget view via the .ph rule).
      `<div class="meta srcname${isDomo && light.source_name ? "" : " ph"}">${isDomo && light.source_name ? "Domoticz: " + light.source_name : ""}</div>` +
      `<div class="row state${sensor ? "" : " ph"}">${sensor ? `<span class="meta" style="margin:0">State: ${light.state.on ? "ON" : "OFF"}</span>` : ""}</div>` +
      `<div class="row dim${dimmable ? "" : " ph"}">${dimmable ? `<input type="range" min="1" max="254" value="${light.state.bri}" data-id="${id}" class="bri">` : ""}</div>` +
      `<div class="row color${color ? "" : " ph"}">${color ? `<label>Color</label><input type="color" data-id="${id}" class="color">` : ""}</div>` +
      `<div class="row controls">` +
      (controls && !sensor ?
        `<button data-id="${id}" class="${light.state.on ? "on" : "off"} toggle">` +
        `${light.state.on ? "ON" : "OFF"}</button>` : "") +
      `<button data-id="${id}" class="rename" title="Rename for Alexa">&#9998;</button>` +
      `</div>` +
      `<div class="row expose"><label class="expose"><input type="checkbox" data-id="${id}" class="expose" ${hidden ? "" : "checked"}> Expose to Alexa</label></div>`;
    grid.appendChild(card);
  }
  if (!shown) {
    grid.innerHTML = '<span class="meta">No devices match this filter.</span>';
    return;
  }
  grid.querySelectorAll("button.toggle").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.id;
      try {
        await setState(id, { on: !status.lights[id].state.on });
      } catch (e) { $("#msg").textContent = "Command failed: " + e.message; }
      refresh();
    });
  });
  grid.querySelectorAll("button.rename").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.id;
      const current = status.lights[id].name;
      const next = prompt("Name seen by Alexa:", current);
      if (next === null) return;
      const trimmed = next.trim();
      if (!trimmed || trimmed === current) return;
      try {
        await put(`/api/${USER}/lights/${id}`, { name: trimmed });
      } catch (e) { $("#msg").textContent = "Rename failed: " + e.message; }
      refresh();
    });
  });
  grid.querySelectorAll("input.expose").forEach((chk) => {
    chk.addEventListener("change", async () => {
      try {
        await put(`/api/${USER}/lights/${chk.dataset.id}`, { exposed: chk.checked });
      } catch (e) { $("#msg").textContent = "Expose change failed: " + e.message; }
      refresh();
    });
  });
  grid.querySelectorAll("input.bri").forEach((slider) => {
    slider.addEventListener("change", async () => {
      try {
        await setState(slider.dataset.id, { bri: parseInt(slider.value, 10) });
      } catch (e) { $("#msg").textContent = "Command failed: " + e.message; }
    });
  });
  grid.querySelectorAll("input.color").forEach((picker) => {
    picker.addEventListener("change", async () => {
      try {
        await setState(picker.dataset.id, hexToHueSat(picker.value));
      } catch (e) { $("#msg").textContent = "Color failed: " + e.message; }
    });
  });
}

document.querySelectorAll("[data-filter]").forEach((btn) => {
  btn.addEventListener("click", () => {
    exposeFilter = btn.dataset.filter;
    document.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("active", b === btn));
    renderLights();
  });
});

document.querySelectorAll("[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => {
    viewRows = btn.dataset.view === "rows";
    $("#grid").classList.toggle("rows", viewRows);
    document.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("active", b === btn));
  });
});

// Search box: filters live as you type (name OR Domoticz name OR idx).
$("#dev-search").addEventListener("input", () => {
  devSearch = $("#dev-search").value.trim();
  renderLights();
});
"""

# Main refresh: fetch /status and re-render scenes, groups, devices, rules,
# the link window and the settings panels (filled once, never clobbered).
JS_REFRESH = """
async function refresh() {
  let status = await api("/status");
  USER = status.username;
  // Right after login - the first authenticated render of the page - ask the
  // bridge to refresh every light's real state from Domoticz once, then
  // re-read /status so this render already shows the truth. Later polls
  // never trigger it again.
  if (!stateSynced) {
    stateSynced = true;
    try {
      await api("/sync-states", { method: "POST" });
      status = await api("/status");
    } catch (e) {
      // Domoticz unreachable: keep the states we already have.
    }
  }
  lastStatus = status;
  const ver = [];
  if (status.product_version) ver.push("v" + status.product_version);
  if (status.version) ver.push("@" + status.version);
  $("#ver").textContent = ver.join(" ");

  // --- scenes ---
  const scenes = $("#scenes");
  scenes.innerHTML = "";
  const sceneIds = Object.keys(status.scenes || {});
  if (!sceneIds.length) scenes.innerHTML = '<span class="meta">No scenes yet — set your lights, then “Save scene”.</span>';
  for (const [sid, scene] of Object.entries(status.scenes || {})) {
    const chip = document.createElement("span");
    chip.className = "chip" + (scene.exposed === false ? " hidden-light" : "");
    // When renamed for Alexa, hovering the name shows the Domoticz name.
    const tip = scene.source_name && scene.source_name !== scene.name
      ? ` title="Domoticz: ${scene.source_name}"` : "";
    chip.innerHTML = `<span${tip}>${scene.name}</span> ` +
      `<label class="expose" title="Expose to Alexa"><input type="checkbox" data-id="${sid}" class="scene-expose" ${scene.exposed === false ? "" : "checked"}>Expose to Alexa</label>` +
      `<button class="small" data-act="rename" data-id="${sid}" title="Rename for Alexa">&#9998;</button>` +
      `<button class="small" data-act="run" data-id="${sid}">&#9654;</button>` +
      `<button class="small danger" data-act="del" data-id="${sid}">&#10005;</button>`;
    scenes.appendChild(chip);
  }
  scenes.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.id;
      try {
        if (btn.dataset.act === "run") {
          await put(`/api/${USER}/scenes/${id}/state`, {});
        } else if (btn.dataset.act === "del") {
          await api(`/api/${USER}/scenes/${id}`, { method: "DELETE" });
        } else if (btn.dataset.act === "rename") {
          // Rename for Alexa; the Domoticz name stays the source of truth.
          const current = status.scenes[id].name;
          const next = prompt("Name seen by Alexa:", current);
          if (next === null) return;
          const trimmed = next.trim();
          if (!trimmed || trimmed === current) return;
          await put(`/api/${USER}/scenes/${id}`, { name: trimmed });
        }
      } catch (e) { $("#msg").textContent = "Scene action failed: " + e.message; }
      refresh();
    });
  });
  scenes.querySelectorAll("input.scene-expose").forEach((chk) => {
    chk.addEventListener("change", async () => {
      try {
        await put(`/api/${USER}/scenes/${chk.dataset.id}`, { exposed: chk.checked });
      } catch (e) { $("#msg").textContent = "Expose change failed: " + e.message; }
      refresh();
    });
  });

  // --- groups ---
  const groups = $("#groups");
  groups.innerHTML = "";
  const groupIds = Object.keys(status.groups || {});
  if (!groupIds.length) groups.innerHTML = '<span class="meta">No groups — define them in config.json.</span>';
  for (const [gid, group] of Object.entries(status.groups || {})) {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML =
      `<h3>${group.name}</h3>` +
      `<div class="meta">${group.type} &middot; ${group.lights.length} light(s)</div>` +
      `<div class="row"><input type="range" min="1" max="254" value="${group.state.bri}" data-id="${gid}" class="gbri"></div>` +
      `<div class="row"><button data-id="${gid}" class="${group.state.on ? "on" : "off"} gtoggle">` +
      `${group.state.on ? "ON" : "OFF"}</button></div>`;
    groups.appendChild(card);
  }
  groups.querySelectorAll("button.gtoggle").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const gid = btn.dataset.id;
      try {
        await put(`/api/${USER}/groups/${gid}/action`, { on: !status.groups[gid].state.on });
      } catch (e) { $("#msg").textContent = "Group command failed: " + e.message; }
      refresh();
    });
  });
  groups.querySelectorAll("input.gbri").forEach((slider) => {
    slider.addEventListener("change", async () => {
      try {
        await put(`/api/${USER}/groups/${slider.dataset.id}/action`, { bri: parseInt(slider.value, 10) });
      } catch (e) { $("#msg").textContent = "Group command failed: " + e.message; }
    });
  });

  // --- lights (filtered, widgets or rows) ---
  renderLights();

  // --- rules ---
  const rules = $("#rules");
  const ruleList = status.rules || [];
  if (!ruleList.length) rules.innerHTML = '<span class="meta">No rules — define them in config.json.</span>';
  else {
    const dayNames = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    rules.innerHTML = ruleList.map((r) => {
      const when = r.days === null ? "every day" : r.days.map((d) => dayNames[d]).join(", ");
      const what = r.scene ? `scene "${r.scene}"` : `lights: ${r.actions.join(", ")}`;
      return `<div>&#9200; ${r.time} (${when}) &rarr; ${what}${r.name ? ` &mdash; ${r.name}` : ""}</div>`;
    }).join("");
  }

  // --- Alexa link window ---
  const link = status.link || {};
  linkOpen = !!link.open;
  linkSecondsLeft = link.seconds_left || 0;
  updateLinkUi();
  $("#api-token").value = status.username || "";

  // --- settings panels (fill once, don't clobber while typing) ---
  const domo = status.domoticz || {};
  if (!domoFilled) {
    domoFilled = true;
    $("#domo-url").value = domo.url || "";
    $("#domo-user").value = domo.username || "";
    $("#domo-pass").placeholder = domo.password_set ? "(saved - type to replace)" : "";
    $("#domo-alerts").checked = domo.alerts !== false;
  }
  const auth = status.auth || {};
  if (!authFilled) {
    authFilled = true;
    $("#admin-user").value = auth.username || "";
    $("#admin-pass").placeholder = auth.password_set ? "(saved - type to replace)" : "";
  }

  // --- first-run default password banner ---
  $("#mustchange").hidden = !auth.must_change;
  if (auth.must_change && !window._mustChangeOpened) {
    // First connection with admin/admin: open the change-password panel.
    window._mustChangeOpened = true;
    document.querySelector('[data-panel="admin"]').click();
    $("#panel-admin").scrollIntoView({ behavior: "smooth" });
  }
}
"""

# Button actions: Pull from Domoticz, save Domoticz settings, save admin
# login, save a scene.
JS_ACTIONS = """
$("#pull").addEventListener("click", async () => {
  $("#msg").textContent = "Pulling from Domoticz…";
  try {
    const r = await api("/pull", { method: "POST" });
    $("#msg").textContent = r.error
      ? "Domoticz unreachable: " + r.error
      : `Done: ${r.added} new, ${r.total} total${r.saved ? ", saved to devices.json" : ""}.`;
  } catch (e) { $("#msg").textContent = "Pull failed: " + e.message; }
  refresh();
});

$("#upgrade").addEventListener("click", async () => {
  const msg = $("#msg");
  msg.textContent = "Checking for a new version…";
  try {
    const r = await api("/upgrade", { method: "POST" });
    msg.textContent = r.message || (r.ok ? "Done." : "Upgrade failed.");
    if (r.updated) {
      // The service restarts a moment after the reply; poll until it is back.
      msg.textContent += " Reconnecting…";
      for (let i = 0; i < 30; i++) {
        await new Promise((res) => setTimeout(res, 2000));
        try {
          const s = await api("/status");
          msg.textContent = `Upgraded to v${s.product_version || "?"} — bridge is back.`;
          refresh();
          return;
        } catch (e) { /* still restarting */ }
      }
      msg.textContent = "Restart not confirmed yet — refresh the page manually.";
    }
  } catch (e) { msg.textContent = "Upgrade failed: " + e.message; }
});

$("#domo-save").addEventListener("click", async () => {
  const body = { url: $("#domo-url").value.trim(), username: $("#domo-user").value.trim(),
                 alerts: $("#domo-alerts").checked };
  const pass = $("#domo-pass").value;
  if (pass) body.password = pass;
  try {
    const r = await put(`/api/${USER}/domoticz`, body);
    $("#domo-pass").value = "";
    $("#domo-pass").placeholder = r.password_set ? "(saved - type to replace)" : "";
    $("#domo-status").textContent = r.saved
      ? "Saved to domoticz.json - Pull from Domoticz now uses these settings."
      : "Applied - no save path configured.";
  } catch (e) { $("#domo-status").textContent = "Save failed: " + e.message; }
});

$("#admin-save").addEventListener("click", async () => {
  const body = { username: $("#admin-user").value.trim() };
  const pass = $("#admin-pass").value;
  if (pass) body.password = pass;
  try {
    const u = USER || (await api("/status")).username;
    const r = await put(`/api/${u}/admin`, body);
    $("#admin-pass").value = "";
    $("#admin-pass").placeholder = r.password_set ? "(saved - type to replace)" : "";
    $("#admin-status").textContent = r.auth_enabled
      ? `Login enabled for "${r.username}"${r.saved ? " (saved to admin.json)" : ""}. The next page load will ask for credentials.`
      : "Login disabled — management interface is open again.";
    refresh();  // clears the default-password banner when must_change is gone
  } catch (e) { $("#admin-status").textContent = "Save failed: " + e.message; }
});

$("#savesScene").addEventListener("click", async () => {
  const name = prompt("Scene name:");
  if (!name || !name.trim()) return;
  try {
    await api(`/api/${USER || (await api("/status")).username}/scenes`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: name.trim(), storelightstate: true }),
    });
    $("#msg").textContent = `Scene "${name.trim()}" saved.`;
  } catch (e) { $("#msg").textContent = "Save scene failed: " + e.message; }
  refresh();
});

// --- backup / restore (state files as one JSON bundle) ---
$("#backup").addEventListener("click", async () => {
  $("#msg").textContent = "Creating backup\u2026";
  try {
    const r = await fetch("/admin/backup", { method: "POST" });
    if (!r.ok) {
      const j = await r.json().catch(() => null);
      throw new Error((j && j.error) || ("HTTP " + r.status));
    }
    const m = (r.headers.get("Content-Disposition") || "").match(/filename="?([^";]+)"?/);
    const blob = await r.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = m ? m[1] : "habridge-backup.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    $("#msg").textContent = "Backup downloaded (copy also kept in backups/ on the bridge).";
  } catch (e) { $("#msg").textContent = "Backup failed: " + e.message; }
});

$("#restore").addEventListener("click", () => {
  if (confirm("Restore overwrites the current configuration (tokens, devices, scenes, settings) "
              + "and restarts the bridge. Continue?")) {
    $("#restore-file").click();
  }
});

$("#restore-file").addEventListener("change", async () => {
  const input = $("#restore-file");
  const file = input.files && input.files[0];
  input.value = "";
  if (!file) return;
  $("#msg").textContent = "Restoring " + file.name + "\u2026";
  try {
    const text = await file.text();
    const r = await fetch("/admin/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: text,
    });
    const j = await r.json().catch(() => null);
    if (!r.ok) throw new Error((j && j.error) || ("HTTP " + r.status));
    if (j.restarting) {
      $("#msg").textContent = "Backup restored \u2014 the bridge is restarting; reload the page in a few seconds.";
    } else {
      $("#msg").textContent = "Backup restored (" + ((j.written || []).length)
        + " file(s)) \u2014 restart the bridge to apply.";
    }
  } catch (e) { $("#msg").textContent = "Restore failed: " + e.message; }
});
"""

# Activity feed: recent events (Alexa discovery/link, Domoticz status).
JS_EVENTS = """
// --- activity feed (Alexa discovery/link, Domoticz status) ---
async function loadEvents() {
  try {
    const r = await api("/events");
    const entries = (r.entries || []).slice(-8).reverse();
    const box = $("#events");
    if (!entries.length) { box.innerHTML = '<span class="meta">No events yet.</span>'; return; }
    box.innerHTML = entries.map((e) =>
      `<div class="event ${e.kind}"><span class="t">${e.time.slice(11)}</span>` +
      `<span class="k">${EVENT_LABELS[e.kind] || e.kind}</span>` +
      `<span>${e.message}</span></div>`).join("");
  } catch (e) { /* ignore transient poll errors */ }
}
"""

# Log viewer modal: load /logs, poll every 3s while open, clear button.
JS_LOGS = """
// --- log viewer (in-memory, polls while open) ---
async function loadLogs() {
  try {
    const r = await api("/logs");
    const entries = r.entries || [];
    $("#logbody").textContent = entries.length
      ? entries.map((e) => `${e.time} ${e.level} ${e.logger}: ${e.message}`).join("\\n")
      : "(no log entries yet)";
    $("#logbody").scrollTop = $("#logbody").scrollHeight;
  } catch (e) {
    $("#logbody").textContent = "Log fetch failed: " + e.message;
  }
}

$("#logs").addEventListener("click", () => {
  $("#logmodal").hidden = false;
  loadLogs();
  if (!logTimer) logTimer = setInterval(loadLogs, 3000);
});

$("#logclose").addEventListener("click", () => {
  $("#logmodal").hidden = true;
  if (logTimer) { clearInterval(logTimer); logTimer = null; }
});

$("#logclear").addEventListener("click", async () => {
  try { await api("/logs/clear", { method: "POST" }); } catch (e) { /* ignore */ }
  loadLogs();
});
"""

# Boot: initial render + event polling, then close the script tag.
JS_BOOT = """
refresh().catch((e) => { $("#msg").textContent = "Error: " + e.message; });
loadEvents();
setInterval(loadEvents, 5000);
</script>
"""

# Closing tags of the HTML document.
PAGE_TAIL = """</body>
</html>
"""

# The full document: document head, then one chunk per sub-display, in order.
PAGE = (
    PAGE_HEAD + CSS + BODY_START + TOOLBAR + SETTINGS + ACTIVITY + LINK
    + SCENES + GROUPS + DEVICES + RULES + LOGMODAL
    + JS_HELPERS + JS_LINK + JS_SETTINGS_MENU + JS_DEVICES + JS_REFRESH
    + JS_ACTIONS + JS_EVENTS + JS_LOGS + JS_BOOT + PAGE_TAIL
)


def render_page() -> str:
    """Return the single-page UI as one static HTML document (all chunks joined)."""
    return PAGE