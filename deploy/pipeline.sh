#!/bin/bash
# The Tetra pipeline on the workbench, run by tetra-workbench-pipeline.service.
#   pipeline.sh                 run today's stages (weekday or weekend list by New York date)
#   pipeline.sh --dry-run       check everything a run needs and print the plan; writes nothing
#   options: --mode weekday|weekend (override the date rule), --offline (dry-run: skip the
#            outbound reachability probes)
# A real run leaves /var/lib/tetra-workbench/runs/<UTC stamp>/ with one log per stage,
# receipt.tsv (stage, exit, seconds, and "timeout" when the stage hit its time limit),
# counts.txt (rows and latest dates) and report.pdf.
# Stages go on after a failed or timed-out stage.
# Each stage has a wall-clock limit: TETRA_WB_STAGE_TIMEOUT seconds, or an even share of the
# run budget (see below).
# Exit: 0 all fine; 1 a stage failed (real run) or a hard check failed (dry run); 64 usage.
set -uo pipefail
ROOT=${TETRA_WB_ROOT:-/opt/tetra-workbench}
SRC=${TETRA_SRC:-$ROOT/src}
PY=${TETRA_PYTHON:-$ROOT/venv/bin/python}
STATE=${STATE_DIRECTORY:-/var/lib/tetra-workbench}
DRY=0 OFFLINE=0 MODE=
while [ $# -gt 0 ]; do
    case $1 in
        --dry-run) DRY=1; shift ;;
        --offline) OFFLINE=1; shift ;;
        --mode) MODE=${2:-}; shift 2 ;;
        *) echo "unknown argument $1" >&2; exit 64 ;;
    esac
done
if [ -z "$MODE" ]; then
    case $(TZ=America/New_York date +%u) in 6|7) MODE=weekend ;; *) MODE=weekday ;; esac
fi
[ "$MODE" = weekday ] || [ "$MODE" = weekend ] || { echo "--mode weekday|weekend" >&2; exit 64; }

cd "$SRC" || { echo "no tree at $SRC" >&2; exit 1; }
# The commit comes from the export's EXPORT_VERSION, not git (the tree has no history)
COMMIT=$(awk -F'\t' '$1 == "commit" {print $2}' EXPORT_VERSION 2>/dev/null); COMMIT=${COMMIT:-unknown}
export PYTHONPATH="$SRC:$SRC/src"

provider=${TETRA_WB_LLM_PROVIDER:-deepseek}
if [ "${TETRA_WB_NO_LLM:-0}" = 1 ]; then llm=(--no-llm); else llm=(--llm-provider "$provider"); fi

# name|command; the report path is filled in per run
if [ "$MODE" = weekday ]; then
    STAGES=(
        "ingest|scripts/run_daily_ingest.py"
        "factors|scripts/run_daily_factors.py"
        "analysis|scripts/run_analysis.py --stage all ${llm[*]}"
        "report|scripts/run_report.py --output @RUN@/report.pdf ${llm[*]}"
    )
else
    STAGES=(
        "ingest|scripts/run_daily_ingest.py --skip-market --skip-events --skip-fundamentals"
        "factors|scripts/run_daily_factors.py"
        "cross_asset|scripts/run_analysis.py --stage cross_asset"
        "debate|scripts/run_analysis.py --stage debate ${llm[*]}"
        "report|scripts/run_report.py --output @RUN@/report.pdf ${llm[*]}"
    )
fi

# Per-stage wall-clock limit, enforced with coreutils timeout (TERM to the stage's process
# group, KILL after KILL_AFTER seconds more). TETRA_WB_STAGE_TIMEOUT (seconds) sets it for every
# stage; unset, RUN_BUDGET is split evenly over today's stages. RUN_BUDGET is below UNIT_LIMIT
# (TimeoutStartSec=3h in systemd/tetra-workbench-pipeline.service; keep the two in step), so a
# run whose every stage hangs still ends with a complete receipt before systemd would stop it.
UNIT_LIMIT=10800 RUN_BUDGET=9900 KILL_AFTER=30
STAGE_TIMEOUT=${TETRA_WB_STAGE_TIMEOUT:-$(( RUN_BUDGET / ${#STAGES[@]} ))}
case $STAGE_TIMEOUT in
    ''|*[!0-9]*) echo "TETRA_WB_STAGE_TIMEOUT must be a whole number of seconds" >&2; exit 64 ;;
esac
STAGE_TIMEOUT=$((10#$STAGE_TIMEOUT))
[ "$STAGE_TIMEOUT" -gt 0 ] || { echo "TETRA_WB_STAGE_TIMEOUT must be greater than 0" >&2; exit 64; }
WORST=$(( (STAGE_TIMEOUT + KILL_AFTER) * ${#STAGES[@]} ))
HAVE_TIMEOUT=0; command -v timeout >/dev/null 2>&1 && HAVE_TIMEOUT=1

if [ $DRY = 1 ]; then
    hard=0
    echo "dry-run: mode=$MODE checkout=$SRC commit=${COMMIT:0:12} python=$PY"
    "$PY" -c 'import sys; print("python", sys.version.split()[0])' || { echo "FAIL python"; hard=1; }
    "$PY" deploy/wb_check.py db || hard=1
    for entry in "${STAGES[@]}"; do
        name=${entry%%|*}; script=${entry#*|}; script=${script%% *}
        if "$PY" "$script" --help >/dev/null 2>&1; then
            echo "stage $name: $script imports and parses ok"
        else
            echo "stage $name: FAIL $script --help (missing dependency or import error)"; hard=1
        fi
    done
    "$PY" deploy/wb_check.py keys ingest "$provider"
    if [ -d "$STATE" ] && [ -w "$STATE" ]; then echo "state dir $STATE writable"; else echo "FAIL state dir $STATE not writable"; hard=1; fi
    if [ $HAVE_TIMEOUT = 1 ]; then echo "stage timeout: ${STAGE_TIMEOUT}s per stage"; else echo "FAIL no timeout command (coreutils): stages would run without a time limit"; hard=1; fi
    if [ "$WORST" -lt "$UNIT_LIMIT" ]; then
        echo "worst case ${#STAGES[@]} stages x (${STAGE_TIMEOUT}s + ${KILL_AFTER}s) = ${WORST}s, inside the unit limit ${UNIT_LIMIT}s"
    else
        echo "FAIL worst case ${#STAGES[@]} stages x (${STAGE_TIMEOUT}s + ${KILL_AFTER}s) = ${WORST}s reaches the unit limit ${UNIT_LIMIT}s"; hard=1
    fi
    if [ $OFFLINE = 0 ]; then
        for url in https://query2.finance.yahoo.com https://api.stlouisfed.org https://gamma-api.polymarket.com \
                   https://api.hyperliquid.xyz https://api.deepseek.com; do
            code=$(curl -sS -o /dev/null -m 10 -w '%{http_code}' "$url" 2>/dev/null) || code=unreachable
            echo "reach $url: $code"
        done
    fi
    echo "plan (would run, in order):"
    for entry in "${STAGES[@]}"; do echo "  ${entry%%|*}: $PY ${entry#*|}" | sed "s#@RUN@#$STATE/runs/<stamp>#"; done
    [ $hard = 0 ] && echo "dry-run: OK" || echo "dry-run: FAIL"
    exit $hard
fi

RUN=$STATE/runs/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$RUN" || exit 1
printf 'commit\t%s\nmode\t%s\n' "$COMMIT" "$MODE" > "$RUN/receipt.tsv"
if [ $HAVE_TIMEOUT = 1 ]; then
    printf 'stage_timeout\t%s\n' "$STAGE_TIMEOUT" >> "$RUN/receipt.tsv"
    [ "$WORST" -lt "$UNIT_LIMIT" ] || echo "WARN stage timeouts add up to ${WORST}s, past the unit limit ${UNIT_LIMIT}s"
else
    printf 'stage_timeout\tnone\n' >> "$RUN/receipt.tsv"
    echo "WARN no timeout command (coreutils): stages run without a time limit"
fi
failed=0 n=0
for entry in "${STAGES[@]}"; do
    n=$((n + 1)); name=${entry%%|*}; cmd=${entry#*|}; cmd=${cmd//@RUN@/$RUN}
    echo "$(date -u +%FT%TZ) stage $name: $cmd"
    start=$(date +%s)
    if [ $HAVE_TIMEOUT = 1 ]; then
        # shellcheck disable=SC2086  # cmd is our own word list above
        timeout --kill-after=$KILL_AFTER "$STAGE_TIMEOUT" "$PY" $cmd > "$RUN/$n-$name.log" 2>&1
    else
        # shellcheck disable=SC2086
        "$PY" $cmd > "$RUN/$n-$name.log" 2>&1
    fi
    rc=$?
    secs=$(( $(date +%s) - start ))
    # timeout exits 124 when TERM ended the stage and 137 when it had to send KILL
    timed_out=0
    if [ $HAVE_TIMEOUT = 1 ]; then
        if [ $rc -eq 124 ] || { [ $rc -eq 137 ] && [ "$secs" -ge "$STAGE_TIMEOUT" ]; }; then timed_out=1; fi
    fi
    if [ $timed_out = 1 ]; then
        printf '%s\t%s\t%s\ttimeout\n' "$name" "$rc" "$secs" >> "$RUN/receipt.tsv"
        failed=1; echo "WARN stage $name timed out after ${STAGE_TIMEOUT}s (exit $rc, log $RUN/$n-$name.log)"; tail -20 "$RUN/$n-$name.log"
    else
        printf '%s\t%s\t%s\n' "$name" "$rc" "$secs" >> "$RUN/receipt.tsv"
        if [ $rc -ne 0 ]; then
            failed=1; echo "WARN stage $name exit $rc (log $RUN/$n-$name.log)"; tail -20 "$RUN/$n-$name.log"
        fi
    fi
done
"$PY" deploy/wb_check.py counts > "$RUN/counts.txt" 2>&1
cat "$RUN/receipt.tsv" "$RUN/counts.txt"
ln -sfn "$RUN" "$STATE/runs/latest"
exit $failed
