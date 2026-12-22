#!/bin/bash
# Update ha-bridge-py in place on the Pi, then restart and health-check.
#
# Two modes:
#   sudo bash deploy/update.sh              # pull latest main from GitHub
#   sudo bash deploy/update.sh update.tar   # apply a locally uploaded tarball
#
# The tarball mode exists because some LANs cannot reach github.com at all;
# upload a fresh archive from the dev machine instead:
#   git archive --format=tar -o update.tar HEAD        (on the dev machine)
#   pscp update.tar pi@<pi>:/home/pi/update.tar
#   sudo bash /home/pi/ha-bridge-py/deploy/update.sh /home/pi/update.tar
#
# No git and no apt required (the Pi 1 is ARMv6: Debian armhf packages do
# not run on it). Runtime state — config.json, devices.json, admin.json,
# domoticz.json, tokens.json, scenes.json — is never in the archive and is
# never touched.
set -e
REPO=/home/pi/ha-bridge-py
API=https://api.github.com/repos/eco-nologic/ha-bridge-py/commits/main
TARBALL_URL=https://codeload.github.com/eco-nologic/ha-bridge-py/tar.gz/refs/heads/main
VERSION_FILE="$REPO/.deploy-version"

CURRENT=$(cat "$VERSION_FILE" 2>/dev/null || echo "")
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

if [ -n "$1" ]; then
  # --- local tarball mode ---
  [ -f "$1" ] || { echo "No such file: $1" >&2; exit 1; }
  echo "Applying local tarball $1 (current: ${CURRENT:-unknown})"
  tar -xf "$1" -C "$TMP"
  if [ -f "$TMP/run.py" ]; then
    SRC="$TMP"
  else
    SRC=$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -1)
    [ -n "$SRC" ] || { echo "Tarball has no run.py" >&2; exit 1; }
  fi
  cp -a "$SRC"/. "$REPO"/
  # cp -a "src/." also copies the temp dir's own metadata onto $REPO
  # (root-owned, mode 700) — restore access for the pi user and the service.
  chown pi:pi "$REPO" 2>/dev/null || true
  chmod 755 "$REPO"
  echo "local $(date +%Y%m%d)" > "$VERSION_FILE"
  chmod 644 "$VERSION_FILE"
else
  # --- GitHub mode ---
  LATEST=$(curl -fsSL -m 20 "$API" | grep -o '"sha": *"[0-9a-f]*"' | head -1 | grep -o '[0-9a-f]\{7,\}' || true)
  if [ -z "$LATEST" ]; then
    echo "GitHub API unreachable from this machine." >&2
    echo "Use tarball mode instead (see header of this script)." >&2
    exit 1
  fi
  if [ "$LATEST" = "$CURRENT" ]; then
    echo "Already up to date ($CURRENT)"
    exit 0
  fi
  echo "Updating ${CURRENT:-unknown} -> $LATEST"
  curl -fsSL -m 120 "$TARBALL_URL" | tar -xz -C "$TMP"
  SRC=$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -1)
  [ -n "$SRC" ] || { echo "Downloaded tarball unexpected" >&2; exit 1; }
  cp -a "$SRC"/. "$REPO"/
  chown pi:pi "$REPO" 2>/dev/null || true
  chmod 755 "$REPO"
  echo "$LATEST" > "$VERSION_FILE"
  chmod 644 "$VERSION_FILE"
fi

systemctl restart habridge-py.service
echo "service: $(systemctl is-active habridge-py.service)"
# The bridge takes ~10s to come up (Domoticz pull); wait for description.xml.
for _ in 1 2 3 4 5 6 7 8 9 10; do
  sleep 3
  SERIAL=$(curl -s -m 5 http://127.0.0.1/description.xml | grep -o "serialNumber>[^<]*" | head -1 || true)
  [ -n "$SERIAL" ] && break
done
echo "health: ${SERIAL:-description.xml not answering}"
echo "UPDATE_DONE ${CURRENT:-unknown} -> $(cat "$VERSION_FILE")"