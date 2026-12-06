#!/bin/bash
# Install, run as root on the collection host only after the change package is approved.
# Installs the service and timer, runs the service once, and enables the timer only if that run
# succeeded. Does not create the database (create_db.sql), the checkout or the env file
# (env.example) and does not handle the FRED key.
#   install.sh --src /opt/tetra-forward --commit <pinned sha>
set -euo pipefail
SRC= COMMIT=
while [ $# -gt 0 ]; do
    case $1 in
        --src) SRC=$2; shift 2 ;;
        --commit) COMMIT=$2; shift 2 ;;
        *) echo "unknown argument $1" >&2; exit 64 ;;
    esac
done
[ -n "$SRC" ] && [ -n "$COMMIT" ] || { echo "usage: install.sh --src DIR --commit SHA" >&2; exit 64; }
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
ENV=/etc/tetra-pit-forward/env
UNIT=/etc/systemd/system

v=$(systemctl --version | awk 'NR==1{print $2}')
[ "$v" -ge 235 ] || { echo "systemd $v: OnCalendar with a time zone needs >= 235" >&2; exit 1; }
[ "$(git -C "$SRC" rev-parse HEAD)" = "$COMMIT" ] || { echo "$SRC is not at $COMMIT" >&2; exit 1; }
[ -z "$(git -C "$SRC" status --porcelain --untracked-files=no)" ] || { echo "$SRC has local changes" >&2; exit 1; }
[ "$(stat -c '%U:%G %a' "$ENV")" = "root:root 600" ] || { echo "$ENV must exist, root:root 0600" >&2; exit 1; }
set -a; . "$ENV"; set +a
[ "${TETRA_PIT_FORWARD_COMMIT:-}" = "$COMMIT" ] || { echo "TETRA_PIT_FORWARD_COMMIT in $ENV is not $COMMIT" >&2; exit 1; }
[ -n "${FRED_API_KEY:-}" ] && [ -n "${TETRA_PIT_FORWARD_PG_URL:-}" ] && [ -n "${TETRA_PYTHON:-}" ] \
    && [ -n "${TETRA_PIT_FORWARD_FETCH:-}" ] \
    || { echo "$ENV lacks FRED_API_KEY, TETRA_PIT_FORWARD_PG_URL, TETRA_PYTHON or TETRA_PIT_FORWARD_FETCH" >&2; exit 1; }

id tetra_pit_forward >/dev/null 2>&1 \
    || useradd --system --no-create-home --home-dir /var/lib/tetra-pit-forward --shell /usr/sbin/nologin tetra_pit_forward
runuser -u tetra_pit_forward -- "$TETRA_PYTHON" -c 'import sqlalchemy, psycopg, pandas_market_calendars' \
    || { echo "tetra_pit_forward cannot import the dependencies with $TETRA_PYTHON" >&2; exit 1; }

sed "s#@SRC@#$SRC#g" "$SRC/forward/deploy/tetra-pit-forward.service" > "$UNIT/tetra-pit-forward.service"
install -m 0644 "$SRC/forward/deploy/tetra-pit-forward.timer" "$UNIT/tetra-pit-forward.timer"
chmod 0644 "$UNIT/tetra-pit-forward.service"
systemctl daemon-reload
systemd-analyze verify "$UNIT/tetra-pit-forward.service" "$UNIT/tetra-pit-forward.timer"

echo "first run (journalctl -u tetra-pit-forward for the log)"
if systemctl start tetra-pit-forward.service; then
    systemctl enable --now tetra-pit-forward.timer
    systemctl list-timers tetra-pit-forward.timer --no-pager
    echo "installed; anchor head: $(tail -1 /var/lib/tetra-pit-forward/anchors/heads.jsonl)"
    echo "receipt (attach to the change record):"
    echo "commit $COMMIT"
    sha256sum "$UNIT/tetra-pit-forward.service" "$UNIT/tetra-pit-forward.timer" \
        "$SRC/forward/deploy/run.sh" "$SRC/$TETRA_PIT_FORWARD_FETCH" "$SRC/forward/anchor_cli.py"
else
    journalctl -u tetra-pit-forward --no-pager -n 50 || true
    echo "first run failed; timer NOT enabled (rollback.sh removes the units)" >&2
    exit 1
fi
