"""The ledger hash chain behind forward fetch runs, and the daily git anchor of its head.
Synthetic inputs only; no network, no database.
"""
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from forward import anchor
from pit import ledger
from pit.pit_store import PitIntegrityError


# ---------------------------------------------------------------- ledger

T0 = datetime(2026, 11, 16, 1, 30, tzinfo=timezone.utc)


def chain(payloads):
    rows, prev = [], ledger.GENESIS
    for p in payloads:
        h = ledger.row_hash(prev, p)
        rows.append((prev, p, h))
        prev = h
    return rows


def test_canonical_is_stable_across_key_order_timezones_and_decimal_spelling():
    a = {'b': 1, 'a': [T0, Decimal('1.50')], 'd': date(2026, 11, 13)}
    b = {'d': date(2026, 11, 13), 'a': [T0.astimezone(timezone(timedelta(hours=-5))), Decimal('1.5')], 'b': 1}
    assert ledger.canonical(a) == ledger.canonical(b)
    # what jsonb hands back (already plain) hashes like the original
    assert ledger.canonical(json.loads(ledger.canonical(a))) == ledger.canonical(a)
    with pytest.raises(PitIntegrityError):
        ledger.canonical({'x': 0.1})
    with pytest.raises(PitIntegrityError):
        ledger.canonical({'x': datetime(2026, 11, 16)})


def test_verify_detects_edits_reordering_and_anchor_mismatch():
    rows = chain([{'n': i, 'at': T0 + timedelta(days=i)} for i in range(4)])
    assert ledger.verify(rows) is None
    assert ledger.verify(rows, anchor=(2, rows[2][2])) is None
    edited = list(rows)
    edited[1] = (rows[1][0], {'n': 99, 'at': T0}, rows[1][2])
    assert 'row 1: row_hash' in ledger.verify(edited)
    assert 'row 1: prev_hash' in ledger.verify([rows[0], rows[2], rows[1], rows[3]])
    # a rewritten chain is internally consistent but no longer passes through the anchor
    rewritten = chain([{'n': 0, 'at': T0}, {'n': 'x', 'at': T0}, {'n': 2, 'at': T0}])
    assert ledger.verify(rewritten) is None
    assert ledger.verify(rewritten, anchor=(2, rows[2][2])).startswith('anchor')
    assert ledger.verify(rows[:2], anchor=(3, rows[3][2])).startswith('anchor')


# ---------------------------------------------------------------- daily anchor

def heads_of(rows):
    return [(i + 1, 'prices_daily_yahoo', h) for i, (_prev, _p, h) in enumerate(rows)]


def test_anchor_appends_only_a_new_head_and_catches_a_rewritten_chain():
    heads = heads_of(chain([{'n': i} for i in range(3)]))
    assert anchor.next_anchor([], [], T0) is None
    first = anchor.next_anchor(heads[:2], [], T0)
    assert first == {'anchored_at': T0.isoformat(), 'position': 1, 'run_id': 2, 'job': 'prices_daily_yahoo',
                     'row_hash': heads[1][2]}
    assert anchor.next_anchor(heads[:2], [first], T0) is None
    second = anchor.next_anchor(heads, [first], T0 + timedelta(days=1))
    assert second['position'] == 2
    assert anchor.check(heads, [first, second]) is None
    # same length, different history: internally consistent, but not the anchored one
    rewritten = heads_of(chain([{'n': 0}, {'n': 'x'}, {'n': 2}]))
    assert anchor.check(rewritten, [first]).startswith('anchor 0')
    # truncated, renumbered, or anchors out of order
    assert 'chain has 1 runs' in anchor.check(heads[:1], [first])
    assert anchor.check([(9, j, h) for _r, j, h in heads], [first]).startswith('anchor 0')
    assert 'goes back' in anchor.check(heads, [second, first])
    assert anchor.line(first).endswith('\n') and json.loads(anchor.line(first)) == first
