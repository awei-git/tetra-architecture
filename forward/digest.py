"""Forward rows digest v2.

v1 (``prices.rows_digest`` / ``macro.rows_digest`` in the collectors, which are not part of
this repository; kept unchanged in the run record as ``rows_sha256``) cannot be recomputed from
the stored tables: it hashes ``isoformat()`` of timestamps in whatever zone the writer held,
Decimals as spelled, the macro *intents* rather than the rows written, and leaves out columns
that are stored (price ``adj_close``, provider, quality, basis, ``raw_sha256`` of values). v2
hashes the rows themselves, column by column, in the form a reader of the forward database gets
back, so ``forward.verify`` can recompute the digest a run committed to from the tables alone.

One line per row: ``ledger.canonical`` of {"table": name, column: value, ...} over the view
columns below (UTC ISO timestamps, normalised Decimals, no floats). Surrogate ids
(``release_id``, ``*_version_id``, ``supersedes``) are replaced by natural keys or left out:
they depend on insert order in one database, not on what was observed. ``processed_at`` is left
out: the schema lets it go from NULL to a value later. Lines are sorted, joined with ``\\n``
after the domain line, and hashed with sha256; the digest is ``"v2:" + hex``.
"""
from enum import Enum
from hashlib import sha256

from pit.ledger import canonical

VERSION = 'v2'
DOMAIN = 'tetra.pit.forward.rows/v2'

VIEW = {
    'price_daily': ('symbol', 'trade_date', 'provider', 'fetched_at', 'open', 'high', 'low', 'close', 'adj_close',
                    'volume', 'raw_sha256', 'values_sha256', 'version_scope', 'market_available_at',
                    'market_available_quality', 'market_available_basis', 'backfilled'),
    'corp_action': ('symbol', 'action_type', 'ex_date', 'provider', 'fetched_at', 'split_ratio', 'cash_amount',
                    'raw_sha256', 'values_sha256', 'version_scope', 'market_available_at',
                    'market_available_quality', 'market_available_basis', 'backfilled'),
    'corp_action_coverage': ('symbol', 'provider', 'fetched_at', 'covers_from', 'covers_to', 'raw_sha256',
                             'version_scope', 'market_available_at', 'market_available_quality',
                             'market_available_basis', 'backfilled'),
    'release_schedule_version': ('event_code', 'reference_period', 'scheduled_at', 'status', 'released_at',
                                 'public_from', 'public_from_quality', 'evidence_url', 'evidence_sha256',
                                 'vendor_available_at', 'received_at', 'backfilled'),
    'release_value': ('event_code', 'reference_period', 'published_in', 'series_id', 'vintage_date',
                      'seq_in_vintage', 'value', 'print_kind', 'market_available_at', 'market_available_quality',
                      'evidence_url', 'evidence_sha256', 'vendor_available_at', 'received_at', 'backfilled'),
    'consensus_snapshot': ('event_code', 'reference_period', 'series_id', 'provider', 'forecast', 'frozen_at',
                           'received_at'),
}

# The tables each forward job writes, and the column that dates a row to the run that wrote it.
JOB_TABLES = {
    'prices_daily_yahoo': ('price_daily', 'corp_action', 'corp_action_coverage'),
    'macro_fred_fomc': ('release_schedule_version', 'release_value'),
    'nowcast_clevelandfed': ('consensus_snapshot',),
}
TIME_COLUMN = {'price_daily': 'fetched_at', 'corp_action': 'fetched_at', 'corp_action_coverage': 'fetched_at',
               'release_schedule_version': 'received_at', 'release_value': 'received_at',
               'consensus_snapshot': 'received_at'}


def row_line(table, row):
    """Canonical line for one row in its view form; a missing view column raises KeyError."""
    return canonical({'table': table, **{c: row[c] for c in VIEW[table]}})


def rows_digest(rows_by_table):
    """``rows_by_table``: {table: [view row dict]}. Order of tables and rows does not matter."""
    lines = sorted(row_line(t, r) for t, rows in rows_by_table.items() for r in rows)
    return f'{VERSION}:' + sha256('\n'.join([DOMAIN, *lines]).encode()).hexdigest()


def summary(rows_by_table):
    """What a run record carries as ``rows_v2``: the digest and the row count per table."""
    return {'digest': rows_digest(rows_by_table),
            'rows': {t: len(rows) for t, rows in sorted(rows_by_table.items())}}


def _plain_row(row):
    return {k: v.value if isinstance(v, Enum) else v for k, v in vars(row).items()}


def price_rows(builds):
    """View rows of the prices job from its ``ForwardBuild`` list (the rows ``write_prices`` inserts)."""
    out = {'price_daily': [], 'corp_action': [], 'corp_action_coverage': []}
    for b in builds:
        out['price_daily'] += [_plain_row(r) for r in b.prices]
        out['corp_action'] += [_plain_row(r) for r in b.actions]
        out['corp_action_coverage'] += [_plain_row(r) for r in b.coverage]
    return out


def view_rows(tables):
    """View rows of the job tables from stored rows (``forward.verify`` input form, typed):
    release ids resolved to (event_code, reference_period) through ``tables['release']``."""
    releases = {r['release_id']: r for r in tables.get('release', [])}
    out = {t: [dict(r) for r in tables.get(t, [])]
           for t in ('price_daily', 'corp_action', 'corp_action_coverage')}

    def natural(row):
        rel = releases[row['release_id']]
        return {**row, 'event_code': rel['event_code'], 'reference_period': rel['reference_period']}

    out['release_schedule_version'] = [natural(r) for r in tables.get('release_schedule_version', [])]
    out['release_value'] = [{**natural(r), 'published_in': releases[r['published_in_release_id']]['reference_period']}
                            for r in tables.get('release_value', [])]
    out['consensus_snapshot'] = [natural(r) for r in tables.get('consensus_snapshot', [])]
    return out
