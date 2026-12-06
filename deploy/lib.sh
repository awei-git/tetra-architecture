# shellcheck shell=bash
# Shared steps for bootstrap.sh and install_export.sh (sourced, run as root).
# Layout (fixed; the systemd units hard-code it):
#   /opt/tetra-workbench/src    export tree (export_tree.py, no .git), owned by tetra
#   /opt/tetra-workbench/venv   python venv, owned by tetra
#   /opt/tetra-workbench/node   node runtime when the distro one is too old
#   /var/lib/tetra-workbench    runs/, sync/ (tetra's home)
#   /etc/tetra-workbench/env    keys and settings, root:root 0600
WB_ROOT=/opt/tetra-workbench
WB_SRC=$WB_ROOT/src
WB_VENV=$WB_ROOT/venv
WB_STATE=/var/lib/tetra-workbench
WB_ENV=/etc/tetra-workbench/env
WB_USER=tetra
# vite 7 needs node >= 20.19; fetched from nodejs.org only when the distro node is older
WB_NODE_VERSION=22.12.0
WB_PNPM=pnpm@9.15.0

log() { echo "$(date -u +%FT%TZ) $*"; }
die() { echo "FAIL: $*" >&2; exit 1; }
# The commit a tree was exported from (its EXPORT_VERSION file), "unknown" without one;
# nothing on the server asks git, the tree has no history
wb_version() {
    local f=${1:-$WB_SRC}/EXPORT_VERSION
    [ -f "$f" ] && awk -F'\t' '$1 == "commit" {print $2; found=1} END {exit !found}' "$f" || echo unknown
}

# run a command as the tetra user from the checkout, with a clean environment plus the env file;
# root reads the file (it is root-only 0600), as systemd does for the units
# /usr/sbin is on the PATH because that is where runuser lives on AL2023 (first deploy, 2026-11-30:
# "exec: runuser: not found" at pip install).
as_tetra() {
    (cd "$WB_SRC" && exec env -i PATH="$WB_ROOT/node/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
        HOME="$WB_STATE" LANG=C.UTF-8 PYTHONPATH="$WB_SRC:$WB_SRC/src" PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
        bash -c 'set -a; . "$0"; set +a; exec runuser -u "$1" -- "${@:2}"' "$WB_ENV" "$WB_USER" "$@")
}

os_family() {
    . /etc/os-release
    case "$ID $ID_LIKE" in
        *amzn*|*fedora*|*rhel*) echo al2023 ;;
        *debian*|*ubuntu*) echo debian ;;
        *) die "unsupported OS $ID (packages-al2023.txt / packages-debian.txt)" ;;
    esac
}

pick_python() {
    local c
    for c in python3.12 python3.11 python3; do
        command -v "$c" >/dev/null || continue
        "$c" -c 'import sys; sys.exit(not ((3, 11) <= sys.version_info[:2] < (3, 14)))' && { command -v "$c"; return; }
    done
    die "no python 3.11-3.13 found"
}

pip_install() {
    log "pip install -r requirements.txt"
    as_tetra "$WB_VENV/bin/pip" install --quiet --upgrade pip
    as_tetra "$WB_VENV/bin/pip" install --quiet -r requirements.txt
}

ensure_node() {
    local have
    have=$(node -e 'const [a,b]=process.versions.node.split(".").map(Number);console.log(a>20||(a===20&&b>=19)?"ok":"old")' 2>/dev/null || echo none)
    [ "$have" = ok ] && return
    [ -x "$WB_ROOT/node/bin/node" ] && return
    local arch tarball base tmp
    case $(uname -m) in aarch64|arm64) arch=arm64 ;; x86_64) arch=x64 ;; *) die "no node build for $(uname -m)" ;; esac
    tarball=node-v$WB_NODE_VERSION-linux-$arch.tar.xz
    base=https://nodejs.org/dist/v$WB_NODE_VERSION
    tmp=$(mktemp -d)
    log "fetching $tarball (distro node: $have)"
    curl -fsSL -o "$tmp/$tarball" "$base/$tarball" && curl -fsSL -o "$tmp/SHASUMS256.txt" "$base/SHASUMS256.txt" \
        || die "node download failed"
    (cd "$tmp" && grep " $tarball\$" SHASUMS256.txt | sha256sum -c -) || die "node checksum mismatch"
    mkdir -p "$WB_ROOT/node"
    tar -xJf "$tmp/$tarball" -C "$WB_ROOT/node" --strip-components=1
    rm -rf "$tmp"
}

build_frontend() {
    ensure_node
    log "building the operator GUI (frontend/app/dist)"
    as_tetra bash -c 'cd frontend/app && npx --yes '"$WB_PNPM"' install --frozen-lockfile && npx --yes '"$WB_PNPM"' exec vite build'
    [ -f "$WB_SRC/frontend/app/dist/index.html" ] || die "frontend build left no dist/index.html"
}

# idempotent: init_db.py creates the real dataset tables first, because platform_dev init-db
# creates placeholder tables for the same names when they do not exist yet
init_schemas() {
    log "creating schemas (init_db.py, migrate_schemas.sql, platform tables)"
    as_tetra "$WB_VENV/bin/python" scripts/init_db.py
    as_tetra bash -c 'PGPASSWORD=$TETRA_DATABASE_PASSWORD psql -q -v ON_ERROR_STOP=1 -h "$DATABASE_HOST" -p "$DATABASE_PORT" -U "$DATABASE_USER" -d "$DATABASE_NAME" -f scripts/migrate_schemas.sql'
    as_tetra bash -c 'TETRA_SYNC_DATABASE_URL=$("$0" -c "from config.config import settings; print(settings.sync_database_url)") "$0" scripts/platform_dev.py init-db >/dev/null' "$WB_VENV/bin/python"
}
