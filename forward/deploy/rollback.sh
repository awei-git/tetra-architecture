#!/bin/bash
# Rollback, run as root on the collection host: stops and removes the timer and service and the
# env file (it holds the FRED key). Keeps the forward database, /var/lib/tetra-pit-forward (raw
# archive, anchor repository) and the tetra_pit_forward user: the database is append-only and
# separate from the research database, so leaving it changes no study; deleting data is a
# separate, explicit decision.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
systemctl disable --now tetra-pit-forward.timer 2>/dev/null || true
systemctl stop tetra-pit-forward.service 2>/dev/null || true
rm -f /etc/systemd/system/tetra-pit-forward.timer /etc/systemd/system/tetra-pit-forward.service
systemctl daemon-reload
systemctl reset-failed tetra-pit-forward.service 2>/dev/null || true
rm -f /etc/tetra-pit-forward/env
rmdir /etc/tetra-pit-forward 2>/dev/null || true
systemctl list-timers --all --no-pager | grep tetra-pit-forward && { echo "timer still listed" >&2; exit 1; }
echo "rolled back: no tetra-pit-forward units; data kept"
