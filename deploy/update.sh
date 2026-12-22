#!/bin/bash
# Update ha-bridge-py in place on the Pi: git pull + service restart +
# health check. Runtime state (config.json, devices.json, admin.json,
# domoticz.json, tokens.json, scenes.json) is git-ignored and never touched.
#
# Run as root:  sudo bash /home/pi/ha-bridge-py/deploy/update.sh
set -e
REPO=/home/pi/ha-bridge-py
cd "$REPO"

BEFORE=$(git rev-parse --short HEAD)
git pull --ff-only origin main
AFTER=$(git rev-parse --short HEAD)

if [ "$BEFORE" = "$AFTER" ]; then
  echo "Already up to date ($BEFORE)"
  exit 0
fi

echo "Updating $BEFORE -> $AFTER"
systemctl restart habridge-py.service
sleep 3
echo "service: $(systemctl is-active habridge-py.service)"
curl -s -m 5 http://127.0.0.1/description.xml | grep -o "serialNumber>[^<]*" | head -1
echo "UPDATE_DONE $BEFORE -> $AFTER"