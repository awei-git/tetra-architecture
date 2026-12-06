"""Append-only hash chain for the forward ledgers (design 3.4, section 6 ``ledger.py``).

Each row's hash covers the previous row's hash and the row's own payload as canonical JSON
(sorted keys, no whitespace, UTC ISO timestamps, Decimals as strings), so a payload read back
from PostgreSQL (jsonb reorders keys, timestamptz keeps microseconds) hashes the same.

A chain can be recomputed end to end by whoever can write the table; it only means something
relative to an anchor kept elsewhere (the daily head hash committed to git, 3.4). Neither the
chain nor the anchor proves the rows were generated without future information: that is the
job of the as_of predicate (4.1) and the replay tests (4.3).
"""
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256

from .pit_store import PitIntegrityError

GENESIS = None


def _plain(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise PitIntegrityError('ledger timestamps must be timezone-aware')
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value.normalize())
    if isinstance(value, float):
        raise PitIntegrityError('ledger payloads take no floats (not canonical); use Decimal or str')
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def canonical(payload):
    return json.dumps(_plain(payload), sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def row_hash(prev_hash, payload):
    return sha256(((prev_hash or '') + '\n' + canonical(payload)).encode()).hexdigest()


def verify(rows, anchor=None):
    """``rows``: [(prev_hash, payload, row_hash)] in append order. Returns None if the chain is
    intact (and passes through ``anchor`` = (position, row_hash) when given), else the reason."""
    prev = GENESIS
    for i, (stored_prev, payload, stored) in enumerate(rows):
        if stored_prev != prev:
            return f'row {i}: prev_hash does not name row {i - 1}'
        if row_hash(prev, payload) != stored:
            return f'row {i}: row_hash does not match its payload'
        prev = stored
    if anchor is not None:
        position, expected = anchor
        if position >= len(rows) or rows[position][2] != expected:
            return f'anchor: row {position} hash differs from the anchored head'
    return None
