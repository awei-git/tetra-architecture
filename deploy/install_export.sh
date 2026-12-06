#!/bin/bash
# Install or update the workbench tree from an export archive (export_tree.py on the build
# machine), run as root on the workbench. The tree never comes from a git host, so no commit
# metadata and no git credential ever reach the machine.
#   install_export.sh <tetra-export-*.tar.gz> <sha256> [--check]
#   --check: verify and report what would change, change nothing
# 1. Verifies the archive's sha256 (the value export_tree.py printed), unpacks it to
#    /opt/tetra-workbench/src.new and refuses a tree with a .git or without EXPORT_VERSION.
# 2. First install: moves it to /opt/tetra-workbench/src; run bootstrap.sh next.
#    Update: keeps runtime state (output/, feedback/, frontend/app/{node_modules,dist}), swaps
#    src -> src.prev and src.new -> src, then pip install / GUI rebuild / schema init when their
#    inputs changed, and restarts the API. Roll back: mv src.prev back and restart the API.
# Appends (time, export[actions], old commit, new commit) to /var/lib/tetra-workbench/sync/receipts.tsv.
# Exit: 0 ok or nothing to do; 1 refused or a step failed; 64 usage.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$HERE/lib.sh"
[ $# -ge 2 ] || { echo "usage: $0 <archive> <sha256> [--check]" >&2; exit 64; }
ARCHIVE=$1 WANT=$2 CHECK=0
[ "${3:-}" = --check ] && CHECK=1
[ "$(id -u)" = 0 ] || die "run as root"
[ -f "$ARCHIVE" ] || die "no archive $ARCHIVE"
[[ $WANT =~ ^[0-9a-f]{64}$ ]] || die "sha256 must be 64 hex characters"
HAVE=$(sha256sum "$ARCHIVE" | awk '{print $1}')
[ "$HAVE" = "$WANT" ] || die "sha256 mismatch: archive is $HAVE"

NEW=$WB_ROOT/src.new PREV=$WB_ROOT/src.prev
rm -rf "$NEW"
install -d -m 0755 "$NEW"
tar -xzf "$ARCHIVE" -C "$NEW" --no-same-owner
[ ! -e "$NEW/.git" ] || die "archive carries a .git; not an export tree"
[ -f "$NEW/EXPORT_VERSION" ] || die "archive has no EXPORT_VERSION; not an export tree"
NEWC=$(wb_version "$NEW")
log "archive ok: commit ${NEWC:0:12}, $(find "$NEW" -type f | wc -l) files"

if [ ! -d "$WB_SRC" ]; then
    if [ $CHECK = 1 ]; then log "--check: would install a fresh tree at $WB_SRC"; rm -rf "$NEW"; exit 0; fi
    mv "$NEW" "$WB_SRC"
    log "installed $WB_SRC; next: $WB_SRC/deploy/bootstrap.sh [--no-timers]"
    exit 0
fi

OLDC=$(wb_version "$WB_SRC")
# what changed: sha256 manifests of both trees, ignoring the runtime state that lives inside the tree
manifest() {
    (cd "$1" && find . \( -path ./frontend/app/node_modules -o -path ./frontend/app/dist -o -path ./output \
        -o -path ./feedback -o -name __pycache__ \) -prune -o -type f ! -path ./EXPORT_VERSION -print0 \
        | sort -z | xargs -0 -r sha256sum)
}
CHANGED=$(diff <(manifest "$WB_SRC") <(manifest "$NEW") | sed -n 's#^[<>] [0-9a-f]*  \./##p' | sort -u || true)
if [ -z "$CHANGED" ]; then
    log "tree content unchanged (${OLDC:0:12} -> ${NEWC:0:12})"
    rm -rf "$NEW"
    exit 0
fi
log "${OLDC:0:12} -> ${NEWC:0:12}: $(echo "$CHANGED" | wc -l) files changed"
if [ $CHECK = 1 ]; then echo "$CHANGED"; rm -rf "$NEW"; exit 0; fi

for keep in output feedback frontend/app/node_modules frontend/app/dist; do
    if [ -e "$WB_SRC/$keep" ]; then
        rm -rf "${NEW:?}/$keep"
        mkdir -p "$(dirname "$NEW/$keep")"
        cp -a "$WB_SRC/$keep" "$NEW/$keep"
    fi
done
rm -rf "$PREV"
mv "$WB_SRC" "$PREV"
mv "$NEW" "$WB_SRC"
chown -R "$WB_USER:$WB_USER" "$WB_SRC"

actions=tree
if grep -qx 'requirements.txt' <<<"$CHANGED"; then pip_install; actions+=",pip"; fi
if grep -q '^frontend/app/' <<<"$CHANGED"; then build_frontend; actions+=",gui"; fi
if grep -qE '^(src/db/schema\.py|scripts/migrate_schemas\.sql|src/tetra/infrastructure/sqlalchemy_models\.py)$' <<<"$CHANGED"; then
    init_schemas; actions+=",schemas"
fi
if ! cmp -s "$HERE/systemd/tetra-workbench-api.service" /etc/systemd/system/tetra-workbench-api.service; then
    log "unit files changed: re-run bootstrap.sh to install them (not done automatically)"
fi
systemctl restart tetra-workbench-api.service
printf '%s\texport[%s]\t%s\t%s\n' "$(date -u +%FT%TZ)" "$actions" "$OLDC" "$NEWC" >> "$WB_STATE/sync/receipts.tsv"
log "updated to ${NEWC:0:12} ($actions); previous tree kept at $PREV"
