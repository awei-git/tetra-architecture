#!/bin/bash
# One-command install of the Tetra pipeline and GUI on a fresh workbench VM.
# Run as root from the export tree at /opt/tetra-workbench/src (install_export.sh):
#   bootstrap.sh [--no-timers] [--skip-selfcheck]
# Idempotent: re-running repairs a half-finished install and never overwrites the env file.
# Steps: OS packages -> tetra user -> env file -> Postgres role/db -> venv -> GUI build ->
# schemas -> systemd units (API now, pipeline timer) -> selfcheck.sh. Updates come as a new
# export from the build machine (install_export.sh); the server never pulls from a git host.
# Does not touch the cloud account, does not create git credentials, sends nothing anywhere.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$HERE/lib.sh"
TIMERS=1 SELFCHECK=1
while [ $# -gt 0 ]; do
    case $1 in
        --no-timers) TIMERS=0; shift ;;
        --skip-selfcheck) SELFCHECK=0; shift ;;
        *) echo "unknown argument $1" >&2; exit 64 ;;
    esac
done
[ "$(id -u)" = 0 ] || die "run as root"
[ "$(cd "$HERE/.." && pwd -P)" = "$(cd "$WB_SRC" 2>/dev/null && pwd -P)" ] \
    || die "the tree must be at $WB_SRC (install_export.sh <archive> <sha256>, then run $WB_SRC/deploy/bootstrap.sh)"
[ -f "$WB_SRC/EXPORT_VERSION" ] && [ ! -e "$WB_SRC/.git" ] \
    || die "$WB_SRC is not an export tree (EXPORT_VERSION missing or .git present; no git history on the server)"
v=$(systemctl --version | awk 'NR==1{print $2}')
[ "$v" -ge 235 ] || die "systemd $v: the timers use OnCalendar with a time zone, needs >= 235"

# 1. OS packages
FAMILY=$(os_family)
mapfile -t PKGS < <(grep -v -e '^#' -e '^$' "$HERE/packages-$FAMILY.txt")
log "installing ${#PKGS[@]} OS packages ($FAMILY)"
if [ "$FAMILY" = al2023 ]; then
    dnf install -y -q "${PKGS[@]}"
else
    DEBIAN_FRONTEND=noninteractive apt-get update -q
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${PKGS[@]}"
fi

# 2. service user; it owns the tree so install_export.sh can swap it and the pipeline can write
#    output/ and feedback/ next to the code
id "$WB_USER" >/dev/null 2>&1 \
    || useradd --system --home-dir "$WB_STATE" --shell /usr/sbin/nologin "$WB_USER"
install -d -o "$WB_USER" -g "$WB_USER" -m 0750 "$WB_STATE" "$WB_STATE/runs" "$WB_STATE/sync"
install -d -o "$WB_USER" -g "$WB_USER" -m 0755 "$WB_ROOT/venv"
chown -R "$WB_USER:$WB_USER" "$WB_SRC"

# 3. env file: created once from the template; random per-box values filled in, keys left empty
install -d -m 0700 /etc/tetra-workbench
if [ ! -f "$WB_ENV" ]; then
    install -m 0600 "$HERE/env.example" "$WB_ENV"
    log "created $WB_ENV from env.example"
fi
chown root:root "$WB_ENV"; chmod 0600 "$WB_ENV"
for name in TETRA_DATABASE_PASSWORD TETRA_SECRET_KEY TETRA_API_KEY_SALT; do
    if ! grep -q "^$name=." "$WB_ENV"; then
        value=$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
        if grep -q "^$name=" "$WB_ENV"; then sed -i "s/^$name=.*/$name=$value/" "$WB_ENV"; else echo "$name=$value" >> "$WB_ENV"; fi
        log "generated $name in $WB_ENV"
    fi
done
set -a; . "$WB_ENV"; set +a
[[ $TETRA_DATABASE_PASSWORD =~ ^[A-Za-z0-9._-]+$ ]] || die "TETRA_DATABASE_PASSWORD: use [A-Za-z0-9._-] only"

# 4. local Postgres: role + database, password login from localhost only
if [ "$FAMILY" = al2023 ] && [ ! -f /var/lib/pgsql/data/PG_VERSION ]; then
    postgresql-setup --initdb
fi
systemctl enable --now postgresql
for _ in $(seq 30); do runuser -u postgres -- psql -tAc 'select 1' >/dev/null 2>&1 && break; sleep 1; done
HBA=$(runuser -u postgres -- psql -tAc 'SHOW hba_file')
if ! grep -q '# tetra-workbench' "$HBA"; then
    log "allowing $DATABASE_USER password login on localhost in $HBA"
    sed -i "1i host $DATABASE_NAME $DATABASE_USER ::1/128 scram-sha-256 # tetra-workbench" "$HBA"
    sed -i "1i host $DATABASE_NAME $DATABASE_USER 127.0.0.1/32 scram-sha-256 # tetra-workbench" "$HBA"
    systemctl reload postgresql
fi
# the password goes through stdin, not argv
runuser -u postgres -- psql -q -v ON_ERROR_STOP=1 <<SQL
SET password_encryption = 'scram-sha-256';
SELECT format('CREATE ROLE %I LOGIN', '$DATABASE_USER')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$DATABASE_USER')\gexec
ALTER ROLE "$DATABASE_USER" LOGIN PASSWORD '$TETRA_DATABASE_PASSWORD';
SELECT format('CREATE DATABASE %I OWNER %I', '$DATABASE_NAME', '$DATABASE_USER')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '$DATABASE_NAME')\gexec
SQL

# 5. python venv + requirements
PY=$(pick_python)
[ -x "$WB_VENV/bin/python" ] || { log "creating venv with $PY"; runuser -u "$WB_USER" -- "$PY" -m venv "$WB_VENV"; }
pip_install

# 6. operator GUI
build_frontend

# 7. schemas
init_schemas

# 8. systemd units
install -m 0644 "$HERE"/systemd/tetra-workbench-*.service "$HERE"/systemd/tetra-workbench-*.timer /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify /etc/systemd/system/tetra-workbench-*.service /etc/systemd/system/tetra-workbench-*.timer
systemctl enable tetra-workbench-api.service
systemctl restart tetra-workbench-api.service
if [ $TIMERS = 1 ]; then
    systemctl enable --now tetra-workbench-pipeline.timer
else
    log "--no-timers: pipeline timer installed but not enabled"
fi
mkdir -p "$WB_STATE/sync"
printf '%s\tbootstrap\t-\t%s\n' "$(date -u +%FT%TZ)" "$(wb_version)" >> "$WB_STATE/sync/receipts.tsv"
chown "$WB_USER:$WB_USER" "$WB_STATE/sync/receipts.tsv"

# 9. selfcheck
if [ $SELFCHECK = 1 ]; then
    "$HERE/selfcheck.sh"
fi
log "bootstrap done; commit $(wb_version)"
