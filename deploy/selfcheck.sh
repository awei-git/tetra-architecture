#!/bin/bash
# Post-deploy self-check, run as root on the workbench (bootstrap.sh runs it last).
#   selfcheck.sh [--offline]
# 1. units: API active; pipeline timer listed
# 2. GUI: GET / serves the built operator page (Tetra Operator, not the "not built" 503) and its
#    first /assets/ file loads
# 3. API: /platform/infrastructure-health and /platform/pipeline-health answer 200
# 4. pipeline dry-run as the tetra user (pipeline.sh --dry-run): DB + schemas, every stage
#    imports, key names, outbound reach
# Prints PASS/FAIL per check; exit 0 only when every check passed. Paste the output as evidence:
# it holds no key values.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$HERE/lib.sh"
[ "$(id -u)" = 0 ] || die "run as root"
OFFLINE=
[ "${1:-}" = --offline ] && OFFLINE=--offline
PORT=$(sed -n 's/^TETRA_API_PORT=//p' "$WB_ENV" | tail -1); PORT=${PORT:-8001}
BASE=http://127.0.0.1:$PORT
fails=0
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; fails=$((fails + 1)); }

echo "== tetra workbench selfcheck $(date -u +%FT%TZ) host=$(hostname) commit=$(wb_version | cut -c1-12)"

# 1. units
systemctl is-active --quiet tetra-workbench-api.service && pass "unit tetra-workbench-api active" \
    || fail "unit tetra-workbench-api not active (journalctl -u tetra-workbench-api -n 50)"
for t in tetra-workbench-pipeline.timer; do
    state=$(systemctl is-enabled "$t" 2>/dev/null || true)
    echo "info $t: ${state:-not installed}, next $(systemctl show -P NextElapseUSecRealtime "$t" 2>/dev/null || echo -)"
done

# 2. GUI (wait up to 60 s for the API after a restart)
for _ in $(seq 60); do curl -fs -o /dev/null "$BASE/platform/infrastructure-health" && break; sleep 1; done
tmp=$(mktemp)
code=$(curl -sS -o "$tmp" -w '%{http_code}' "$BASE/" 2>/dev/null) || code=000
if [ "$code" = 200 ] && grep -q '<title>Tetra Operator</title>' "$tmp"; then
    asset=$(grep -o '/assets/[^"]*' "$tmp" | head -1)
    acode=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE$asset" 2>/dev/null) || acode=000
    if [ -n "$asset" ] && [ "$acode" = 200 ]; then pass "GUI $BASE/ serves the built operator page ($asset 200)"
    else fail "GUI page served but asset '${asset:-none}' returned $acode"; fi
else
    fail "GUI $BASE/ returned $code$(grep -q 'not built' "$tmp" && echo ' (frontend not built)')"
fi
rm -f "$tmp"

# 3. API
for path in /platform/infrastructure-health /platform/pipeline-health; do
    code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE$path" 2>/dev/null) || code=000
    [ "$code" = 200 ] && pass "API $path 200" || fail "API $path returned $code"
done

# 4. pipeline dry-run
echo "-- pipeline.sh --dry-run $OFFLINE"
if as_tetra env STATE_DIRECTORY="$WB_STATE" "$WB_SRC/deploy/pipeline.sh" --dry-run $OFFLINE; then
    pass "pipeline dry-run"
else
    fail "pipeline dry-run (see the lines above)"
fi

[ $fails = 0 ] && echo "== selfcheck: ALL PASS" || echo "== selfcheck: $fails FAILED"
exit $((fails > 0))
