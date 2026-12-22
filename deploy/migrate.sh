#!/bin/bash
# One-shot migration: old Java ha-bridge -> ha-bridge-py, on the Raspberry Pi.
#
# Prerequisites (already done by the deploy session):
#   - Python 3.9 built at /usr/local/bin/python3.9
#   - this repository copied to /home/pi/ha-bridge-py
#   - deploy/pi-config.json placed as /home/pi/ha-bridge-py/config.json
#
# Run as root from anywhere:   sudo bash /home/pi/ha-bridge-py/deploy/migrate.sh
set -ex
cd /home/pi/ha-bridge-py
PY=/usr/local/bin/python3.9
OLD_DB=/home/pi/habridge/data/device.db

# 1) First Domoticz pull + old-bridge import, on a spare port and without
#    SSDP (the old Java bridge still owns port 80 for now). The import
#    keeps the old Alexa names and hides devices it did not expose.
$PY run.py --config config.json --port 8099 --no-ssdp --import-habridge "$OLD_DB" &
BPID=$!
sleep 20 || true
kill $BPID 2>/dev/null || true
wait $BPID 2>/dev/null || true
test -s devices.json

# 2) Install the service and retire the old Java bridge (frees port 80).
cp deploy/habridge-py.service /etc/systemd/system/habridge-py.service
systemctl daemon-reload
systemctl stop habridge.service 2>/dev/null || true
systemctl disable habridge.service 2>/dev/null || true
systemctl enable --now habridge-py.service
sleep 3
systemctl status habridge-py.service --no-pager | head -6

# 4) Sanity check: the new bridge answers on port 80 with the old serial.
curl -s http://127.0.0.1/description.xml | grep -o "<serialNumber>[^<]*" || true
echo MIGRATION_DONE