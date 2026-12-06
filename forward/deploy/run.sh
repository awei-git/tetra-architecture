#!/bin/bash
# One day's forward collection, run by tetra-pit-forward.service.
# 1. refuse unless the checkout is clean and at TETRA_PIT_FORWARD_COMMIT;
# 2. check the run chain against the anchors (refuse on a mismatch, before appending anything);
# 3. the forward collectors ($TETRA_PIT_FORWARD_FETCH, not part of this repository), all three
#    jobs (each its own transaction and run record);
# 4. anchor the new head, even after a partly failed fetch (the runs it did append get anchored).
# Exit: 0 all fine; 1 a source or the anchor push failed; 2 chain/anchor refused; 3 bad checkout.
set -uo pipefail
: "${TETRA_SRC:?}" "${TETRA_PYTHON:?}" "${TETRA_PIT_FORWARD_PG_URL:?}" "${TETRA_PIT_FORWARD_COMMIT:?}" \
  "${TETRA_PIT_FORWARD_FETCH:?}"
STATE=${STATE_DIRECTORY:-/var/lib/tetra-pit-forward}
ANCHORS=$STATE/anchors
cd "$TETRA_SRC" || exit 3

head=$(git rev-parse HEAD) || exit 3
if [ "$head" != "$TETRA_PIT_FORWARD_COMMIT" ]; then
    echo "checkout at $head, pinned $TETRA_PIT_FORWARD_COMMIT; refusing" >&2; exit 3
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "checkout has local changes; refusing" >&2; exit 3
fi

"$TETRA_PYTHON" forward/anchor_cli.py --pg-url "$TETRA_PIT_FORWARD_PG_URL" --repo "$ANCHORS" --check \
    || exit 2
"$TETRA_PYTHON" "$TETRA_PIT_FORWARD_FETCH" --pg-url "$TETRA_PIT_FORWARD_PG_URL" --raw-dir "$STATE/raw"
fetch=$?
"$TETRA_PYTHON" forward/anchor_cli.py --pg-url "$TETRA_PIT_FORWARD_PG_URL" --repo "$ANCHORS" \
    ${TETRA_PIT_FORWARD_ANCHOR_PUSH:+--push "$TETRA_PIT_FORWARD_ANCHOR_PUSH"}
anchor=$?
[ $anchor -ge 2 ] && exit 2
[ $fetch -ne 0 ] || [ $anchor -ne 0 ] && exit 1
exit 0
