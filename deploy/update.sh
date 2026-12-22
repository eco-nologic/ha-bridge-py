#!/bin/bash
# Update ha-bridge-py in place on the Pi: download the latest main tarball
# from GitHub, overlay the code, restart the service, health-check.
#
# No git and no apt required (the Pi 1 is ARMv6: Debian armhf packages do
# not run on it). Runtime state — config.json, devices.json, admin.json,
# domoticz.json, tokens.json, scenes.json — is never in the archive and is
# never touched.
#
# Run as root:  sudo bash /home/pi/ha-bridge-py/deploy/update.sh
set -e
REPO=/home/pi/ha-bridge-py
API=https://api.github.com/repos/eco-nologic/ha-bridge-py/commits/main
TARBALL=https://codeload.github.com/eco-nologic/ha-bridge-py/tar.gz/refs/heads/main
VERSION_FILE="$REPO/.deploy-version"

CURRENT=$(cat "$VERSION_FILE" 2>/dev/null || echo "")
LATEST=$(curl -fsSL -m 20 "$API" | grep -o '"sha": *"[0-9a-f]*"' | head -1 | grep -o '[0-9a-f]\{7,\}' || true)

if [ -n "$LATEST" ] && [ "$LATEST" = "$CURRENT" ]; then
  echo "Already up to date ($CURRENT)"
  exit 0
fi

echo "Updating ${CURRENT:-unknown} -> ${LATEST:-latest}"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
curl -fsSL -m 120 "$TARBALL" | tar -xz -C "$TMP"
cp -a "$TMP"/ha-bridge-py-*/. "$REPO"/
[ -n "$LATEST" ] && echo "$LATEST" > "$VERSION_FILE"

systemctl restart habridge-py.service
sleep 3
echo "service: $(systemctl is-active habridge-py.service)"
curl -s -m 5 http://127.0.0.1/description.xml | grep -o "serialNumber>[^<]*" | head -1
echo "UPDATE_DONE ${CURRENT:-unknown} -> ${LATEST:-latest}"