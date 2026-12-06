"""Daily anchor of the forward_fetch_run head outside the database (design 3.4).

The anchor file is JSON lines, one per anchored head: ``{"anchored_at", "position", "run_id",
"job", "row_hash"}``, ``position`` being the 0-based place of the run in append order. It lives
in a git repository of its own and every new line is one commit, so each day's head is kept
apart from the database that holds the chain.

What this buys (3.4): a rewrite of any run at or before an anchored position no longer matches
its anchor, even though the rewritten chain is internally consistent. What it does not buy: a
local commit can itself be rewritten and the clock that stamps it is not an independent
timestamp, so this is a checkpoint for tracing back, not proof that rows were never changed or
were generated without future information (that is 4.1 and 4.3).
"""
import json
from datetime import timezone


def read_anchors(path):
    """Anchors from a JSON-lines file, in file order; [] when the file does not exist."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def check(heads, anchors):
    """``heads``: [(run_id, job, row_hash)] in append order. None when the chain passes through
    every anchor, else the reason for the first one it misses."""
    last = -1
    for i, a in enumerate(anchors):
        position = a['position']
        if position < last:
            return f'anchor {i}: position {position} goes back from {last}'
        last = position
        if position >= len(heads):
            return f'anchor {i}: position {position} but the chain has {len(heads)} runs'
        run_id, _job, row_hash = heads[position]
        if row_hash != a['row_hash'] or run_id != a['run_id']:
            return f'anchor {i}: run at position {position} differs from the anchored head'
    return None


def next_anchor(heads, anchors, now):
    """The line to append for the current head, or None when there are no runs or the head is
    already the last anchor."""
    if not heads:
        return None
    position = len(heads) - 1
    if anchors and anchors[-1]['position'] == position:
        return None
    run_id, job, row_hash = heads[position]
    return {'anchored_at': now.astimezone(timezone.utc).isoformat(), 'position': position, 'run_id': run_id,
            'job': job, 'row_hash': row_hash}


def line(anchor):
    return json.dumps(anchor, sort_keys=True, separators=(',', ':')) + '\n'
