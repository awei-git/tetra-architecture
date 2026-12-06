"""Offline checks of the forward database tables.

Input: {table: [row dict]} for the tables in ``TABLES``, either typed (what
``pg_source.forward_tables`` reads) or JSON (what ``dump`` writes: timestamps as ISO strings
with an offset, dates as ``YYYY-MM-DD``, numerics as strings). No database and no network: the
same checks run on a dump copied off the box or on the fixtures in tests.

Four kinds of check, reported per table:

- ``schema``: every column present and no extra ones, values of the column's type, NOT NULL,
  the enum and CHECK constraints of schema/pit_v1.sql, and the invariants of a forward row
  (observed_chain, upper_bound at the fetch, ``backfilled = false``; the forward database holds
  nothing else), ``values_sha256`` recomputed from the values, release ids that resolve.
- ``unique``: the primary and unique keys, and no two consecutive versions of the same logical
  key with the same values (the writers append only what is new or changed).
- ``time``: availability and processing never before the fetch; a bar or coverage day final at
  the fetch (close + 4 h); schedules in the future of the fetch; ex-dates and vintages not after
  it; ``supersedes`` naming the previous version of the same key, received no later; run
  records finished in append order, and the hash chain intact (``ledger.verify``).
- ``null_rate``: share of NULLs per nullable column, against ``MAX_NULL_RATE``.

And per run (``runs``): a run record carrying ``rows_v2`` must match digest v2
(``forward.digest``) of the rows its job tables hold inside [started_at, finished_at]; every
forward row must lie in exactly one window of a run of its job; a failure record that inserted
nothing must have no rows in its window. Runs written before digest v2 carry no ``rows_v2`` and
are counted as unchecked.

The checks say the stored rows are well formed and match what the runs committed to. They do
not say the values are right (that is the source), nor that the rows were written without
future information (as_of predicate 4.1 and replay tests 4.3).
"""
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from pit import ledger
from pit.pit_store import ET, values_sha256

from . import digest

QUALITIES = ('confirmed', 'upper_bound', 'research_assumption', 'unknown')
FORWARD_BASIS = 'evidence:fetched'
NOWCAST_PROVIDER = 'clevelandfed_nowcast'
SETTLE = timedelta(hours=4)              # close + 4 h, the settle margin of forward.prices
EARLIEST_CLOSE = time(13, 0)             # NYSE half day: the bound used when no calendar is given
MAX_ERRORS = 20                          # messages kept per table and kind; the count is exact


@dataclass(frozen=True)
class Column:
    name: str
    type: str                            # text date ts num int bool json
    nullable: bool = False
    choices: tuple = ()


@dataclass(frozen=True)
class Table:
    columns: tuple
    keys: tuple                          # unique column tuples, the first is the primary key
    order: tuple                         # read order (pg_source.forward_tables)


def _c(spec):
    """'name:type[?][=a|b]': ? = nullable, = choices."""
    name, rest = spec.split(':')
    rest, _, choices = rest.partition('=')
    return Column(name, rest.rstrip('?'), rest.endswith('?'), tuple(choices.split('|')) if choices else ())


def _cols(*specs):
    return tuple(_c(s) for s in specs)


_MARKET = ('version_scope:text=observed_chain|current_version_retro', 'market_available_at:ts?',
           f'market_available_quality:text={"|".join(QUALITIES)}', 'market_available_basis:text',
           'fetched_at:ts', 'processed_at:ts?', 'backfilled:bool')

TABLES = {
    'price_daily': Table(_cols('symbol:text', 'trade_date:date', 'open:num?', 'high:num?', 'low:num?', 'close:num?',
                               'adj_close:num?', 'volume:int?', 'provider:text', 'raw_sha256:text',
                               'values_sha256:text', *_MARKET),
                         (('symbol', 'trade_date', 'provider', 'fetched_at'),),
                         ('symbol', 'trade_date', 'provider', 'fetched_at')),
    'corp_action': Table(_cols('symbol:text', 'action_type:text=split|cash_dividend', 'ex_date:date',
                               'split_ratio:num?', 'cash_amount:num?', 'provider:text', 'raw_sha256:text',
                               'values_sha256:text', *_MARKET),
                         (('symbol', 'action_type', 'ex_date', 'provider', 'fetched_at'),),
                         ('symbol', 'action_type', 'ex_date', 'provider', 'fetched_at')),
    'corp_action_coverage': Table(_cols('symbol:text', 'covers_from:date', 'covers_to:date', 'provider:text',
                                        'raw_sha256:text', *_MARKET),
                                  (('symbol', 'provider', 'fetched_at'),), ('symbol', 'provider', 'fetched_at')),
    'release': Table(_cols('release_id:int', 'event_code:text', 'reference_period:date'),
                     (('release_id',), ('event_code', 'reference_period')), ('release_id',)),
    'release_schedule_version': Table(
        _cols('schedule_version_id:int', 'release_id:int', 'scheduled_at:ts?',
              'status:text=scheduled|delayed|cancelled|released', 'released_at:ts?', 'public_from:ts?',
              f'public_from_quality:text={"|".join(QUALITIES)}', 'evidence_url:text?', 'evidence_sha256:text?',
              'vendor_available_at:ts?', 'received_at:ts', 'processed_at:ts?', 'backfilled:bool', 'supersedes:int?'),
        (('schedule_version_id',),), ('schedule_version_id',)),
    'release_value': Table(
        _cols('value_version_id:int', 'release_id:int', 'published_in_release_id:int', 'series_id:text',
              'vintage_date:date', 'seq_in_vintage:int', 'value:num',
              'print_kind:text=first_print|revision|benchmark|correction', 'market_available_at:ts?',
              f'market_available_quality:text={"|".join(QUALITIES)}', 'evidence_url:text?', 'evidence_sha256:text?',
              'vendor_available_at:ts?', 'received_at:ts', 'processed_at:ts?', 'backfilled:bool', 'supersedes:int?'),
        (('value_version_id',), ('release_id', 'series_id', 'vintage_date', 'seq_in_vintage')), ('value_version_id',)),
    'consensus_snapshot': Table(_cols('release_id:int', 'series_id:text', 'provider:text', 'forecast:num',
                                      'frozen_at:ts', 'received_at:ts'),
                                (('release_id', 'series_id', 'provider', 'frozen_at'),),
                                ('release_id', 'series_id', 'provider', 'frozen_at')),
    'expectation_observation': Table(
        _cols('obs_id:int', 'run_id:int', 'written_run_id:int', 'release_id:int', 'quantity_code:text',
              'quantity_version:int', 'provider:text', 'source_key:text', 'value:num?', 'ladder:json?',
              'source_as_of:text?', 'values_sha256:text', 'raw_sha256:text', 'evidence_url:text', 'fetched_at:ts',
              'market_available_at:ts', 'market_available_quality:text=upper_bound', 'market_available_basis:text',
              'vendor_available_at:ts?', 'received_at:ts', 'processed_at:ts?', 'backfilled:bool'),
        (('obs_id',), ('release_id', 'quantity_code', 'provider', 'source_key', 'fetched_at')), ('obs_id',)),
    'expectation_quantity': Table(
        _cols('quantity_code:text', 'version:int', 'event_code:text', 'provider:text',
              'kind:text=point|binary_ladder|categorical', 'target_def:text', 'unit:text', 'valid_min:num?',
              'valid_max:num?', 'ladder_monotone_tol:num?', 'categorical_sum_tol:num?',
              'max_obs_age_at_feature_cutoff:interval', 'max_obs_age_at_release:interval', 'source_url:text',
              'terms_note:text', 'effective_from:date', 'effective_to:date?', 'confirmed_by:text', 'confirmed_at:ts'),
        (('quantity_code', 'version'), ('quantity_code', 'effective_from')), ('quantity_code', 'version')),
    'expectation_freeze': Table(
        _cols('freeze_id:int', 'run_id:int', 'release_id:int', 'quantity_code:text', 'quantity_version:int',
              'provider:text', 'source_key:text', 'freeze_point:text=at_feature_cutoff|at_release', 'freeze_rule:text',
              'schedule_version_id:int', 'freeze_at:ts', 'outcome:text=frozen|stale|missing', 'obs_id:int?',
              'obs_values_sha256:text?', 'last_confirmed_run_id:int?', 'last_confirmed_at:ts?',
              'eligible_run_max:int', 'revision:int', 'supersedes:int?', 'revision_reason:text?', 'computed_at:ts'),
        (('freeze_id',), ('release_id', 'quantity_code', 'provider', 'source_key', 'freeze_point',
                          'schedule_version_id', 'revision')), ('freeze_id',)),
    'forward_fetch_run': Table(_cols('run_id:int', 'job:text', 'started_at:ts', 'finished_at:ts', 'payload:json',
                                     'prev_hash:text?', 'row_hash:text'),
                               (('run_id',), ('row_hash',), ('prev_hash',)), ('run_id',)),
}

# Ceiling on the share of NULLs per nullable column. 0 = the forward writers always fill it;
# volume / adj_close: Yahoo may leave a bar's volume or adjclose empty and the row is still written.
# Columns not listed are reported but not limited (NULL by design or set by a CHECK).
MAX_NULL_RATE = {
    'price_daily': {'open': 0, 'high': 0, 'low': 0, 'close': 0, 'volume': 0.05, 'adj_close': 0.05,
                    'market_available_at': 0, 'processed_at': 0},
    'corp_action': {'market_available_at': 0, 'processed_at': 0},
    'corp_action_coverage': {'market_available_at': 0, 'processed_at': 0},
    'release_schedule_version': {'public_from': 0, 'evidence_url': 0, 'evidence_sha256': 0, 'processed_at': 0},
    'release_value': {'market_available_at': 0, 'evidence_url': 0, 'evidence_sha256': 0, 'processed_at': 0},
}


# ---------------------------------------------------------------- types

def _value(col, v):
    """Typed value, or raise ValueError with the reason."""
    t = col.type
    if t == 'text':
        if not isinstance(v, str):
            raise ValueError('not text')
        return v
    if t == 'bool':
        if not isinstance(v, bool):
            raise ValueError('not a boolean')
        return v
    if t == 'int':
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError('not an integer')
        return v
    if t == 'num':
        if isinstance(v, float):
            raise ValueError('float (not canonical); write numerics as strings')
        if isinstance(v, bool) or not isinstance(v, (Decimal, int, str)):
            raise ValueError('not a numeric')
        try:
            d = Decimal(v) if not isinstance(v, Decimal) else v
        except InvalidOperation:
            raise ValueError('not a numeric') from None
        if not d.is_finite():
            raise ValueError('not a finite numeric')
        return d
    if t == 'interval':
        if isinstance(v, timedelta):
            return v
        if isinstance(v, str):
            try:
                return timedelta(seconds=float(Decimal(v)))
            except InvalidOperation:
                raise ValueError('not an interval (seconds)') from None
        raise ValueError('not an interval')
    if t == 'date':
        if isinstance(v, datetime):
            raise ValueError('timestamp where a date is expected')
        if isinstance(v, date):
            return v
        if isinstance(v, str):
            return date.fromisoformat(v)
        raise ValueError('not a date')
    if t == 'ts':
        out = datetime.fromisoformat(v) if isinstance(v, str) else v
        if not isinstance(out, datetime):
            raise ValueError('not a timestamp')
        if out.tzinfo is None:
            raise ValueError('timestamp without a time zone')
        return out
    if t == 'json':
        if not isinstance(v, dict):
            raise ValueError('not a JSON object')
        return v
    raise AssertionError(t)


def coerce(name, rows, errors):
    """Typed rows of one table; schema errors go to ``errors``. A row with a missing column or
    an untyped value is dropped from the later checks (its key may be unusable)."""
    spec = TABLES[name]
    names = [c.name for c in spec.columns]
    out = []
    for i, raw in enumerate(rows):
        bad = []
        missing = [n for n in names if n not in raw]
        extra = sorted(set(raw) - set(names))
        if missing:
            bad.append(f'missing columns {missing}')
        if extra:
            bad.append(f'unknown columns {extra}')
        row = {}
        for c in spec.columns:
            if c.name not in raw:
                continue
            v = raw[c.name]
            if v is None:
                if not c.nullable:
                    bad.append(f'{c.name} is NULL (NOT NULL)')
                row[c.name] = None
                continue
            try:
                row[c.name] = _value(c, v)
            except ValueError as exc:
                bad.append(f'{c.name}={v!r}: {exc}')
                continue
            if c.choices and row[c.name] not in c.choices:
                bad.append(f'{c.name}={v!r} not in {list(c.choices)}')
        if bad:
            errors.append(f'row {i}: ' + '; '.join(bad))
        else:
            out.append(row)
    return out


# ---------------------------------------------------------------- checks

class Report:
    def __init__(self):
        self.tables = defaultdict(lambda: {'rows': 0, 'errors': defaultdict(list), 'null_rates': {}})
        self.runs = {'checked': 0, 'unchecked': 0, 'errors': []}

    def add(self, table, kind, message):
        self.tables[table]['errors'][kind].append(message)

    def as_dict(self):
        def cap(messages):
            return messages[:MAX_ERRORS] + ([f'... and {len(messages) - MAX_ERRORS} more']
                                            if len(messages) > MAX_ERRORS else [])
        tables = {t: {'rows': v['rows'], 'error_count': sum(map(len, v['errors'].values())),
                      'errors': {k: cap(m) for k, m in sorted(v['errors'].items()) if m},
                      'null_rates': v['null_rates']}
                  for t, v in sorted(self.tables.items())}
        count = sum(t['error_count'] for t in tables.values()) + len(self.runs['errors'])
        return {'ok': count == 0, 'error_count': count, 'digest_version': digest.VERSION, 'tables': tables,
                'runs': {**self.runs, 'errors': cap(self.runs['errors'])}}


def _key(row, cols):
    return tuple(row[c] for c in cols)


def _et_day(ts):
    return ts.astimezone(ET).date()


def _final_at(day, fetched_at, calendar):
    """True when the session ``day`` was final (close + 4 h) at ``fetched_at``. With no calendar,
    the necessary condition with the earliest NYSE close (13:00 ET)."""
    if calendar is not None:
        try:
            session = calendar.at(calendar.index(day))
        except KeyError:
            return False
        return session.close + SETTLE <= fetched_at
    return datetime.combine(day, EARLIEST_CLOSE, ET) + SETTLE <= fetched_at


def _check_unique(report, name, rows):
    for cols in TABLES[name].keys:
        seen = {}
        for row in rows:
            k = _key(row, cols)
            if k in seen:
                report.add(name, 'unique', f'duplicate {dict(zip(cols, map(str, k)))}')
            seen[k] = row


def _check_versions(report, name, rows, key_cols, time_col, value_of):
    """Consecutive versions of one logical key (ordered by ``time_col``) must differ."""
    groups = defaultdict(list)
    for row in rows:
        groups[_key(row, key_cols)].append(row)
    for k, versions in groups.items():
        versions.sort(key=lambda r: r[time_col])
        for a, b in zip(versions, versions[1:]):
            if value_of(a) == value_of(b):
                at = b[time_col].isoformat() if isinstance(b[time_col], datetime) else b[time_col]
                report.add(name, 'unique', f'{dict(zip(key_cols, map(str, k)))}: version {time_col}={at} '
                                           'repeats the previous one (writers append only changes)')


def _market_rows(report, name, rows, calendar, day_col):
    for row in rows:
        label = f'{row["symbol"]} {row[day_col]} @ {row["fetched_at"].isoformat()}'
        q, basis = row['market_available_quality'], row['market_available_basis']
        problems = []
        if (q == 'research_assumption') != basis.startswith('assumption:'):
            problems.append('quality research_assumption iff basis assumption:*')
        if (q == 'unknown') != (row['market_available_at'] is None):
            problems.append('quality unknown iff market_available_at NULL')
        if row['version_scope'] != 'observed_chain' or row['backfilled']:
            problems.append('not a forward row (observed_chain, backfilled = false)')
        if q != 'upper_bound' or basis != FORWARD_BASIS:
            problems.append(f'forward rows are upper_bound / {FORWARD_BASIS}, got {q} / {basis}')
        for p in problems:
            report.add(name, 'schema', f'{label}: {p}')
        if row['market_available_at'] is not None and row['market_available_at'] != row['fetched_at']:
            report.add(name, 'time', f'{label}: market_available_at {row["market_available_at"].isoformat()} '
                                     'is not the fetch time')
        if row['processed_at'] is not None and row['processed_at'] < row['fetched_at']:
            report.add(name, 'time', f'{label}: processed_at before fetched_at')
        if not _final_at(row[day_col], row['fetched_at'], calendar):
            report.add(name, 'time', f'{label}: session {row[day_col]} not final at the fetch (close + 4 h)')


def check_prices(report, t, calendar):
    rows = t['price_daily']
    _market_rows(report, 'price_daily', rows, calendar, 'trade_date')
    for row in rows:
        if row['values_sha256'] != values_sha256(row['open'], row['high'], row['low'], row['close'], row['volume']):
            report.add('price_daily', 'schema', f'{row["symbol"]} {row["trade_date"]}: values_sha256 does not match OHLCV')
    _check_versions(report, 'price_daily', rows, ('symbol', 'trade_date', 'provider'), 'fetched_at',
                    lambda r: (r['values_sha256'], r['adj_close']))

    rows = t['corp_action']
    for row in rows:
        label = f'{row["symbol"]} {row["action_type"]} {row["ex_date"]}'
        if (row['action_type'] == 'split') != (row['split_ratio'] is not None) or \
                (row['action_type'] == 'cash_dividend') != (row['cash_amount'] is not None):
            report.add('corp_action', 'schema', f'{label}: split_ratio / cash_amount do not fit the action type')
        if row['values_sha256'] != values_sha256(row['split_ratio'], row['cash_amount']):
            report.add('corp_action', 'schema', f'{label}: values_sha256 does not match the action values')
        if row['ex_date'] > _et_day(row['fetched_at']):
            report.add('corp_action', 'time', f'{label}: ex-date after the fetch day')
    for row in rows:      # the market checks need a day column; the ex-date is not a settled bar
        label = f'{row["symbol"]} {row["action_type"]} {row["ex_date"]}'
        if row['version_scope'] != 'observed_chain' or row['backfilled'] or \
                row['market_available_quality'] != 'upper_bound' or row['market_available_basis'] != FORWARD_BASIS:
            report.add('corp_action', 'schema', f'{label}: not a forward row (observed_chain, upper_bound / '
                                                f'{FORWARD_BASIS}, backfilled = false)')
        if row['market_available_at'] != row['fetched_at']:
            report.add('corp_action', 'time', f'{label}: market_available_at is not the fetch time')
        if row['processed_at'] is not None and row['processed_at'] < row['fetched_at']:
            report.add('corp_action', 'time', f'{label}: processed_at before fetched_at')
    _check_versions(report, 'corp_action', rows, ('symbol', 'action_type', 'ex_date', 'provider'), 'fetched_at',
                    lambda r: r['values_sha256'])

    rows = t['corp_action_coverage']
    for row in rows:
        if row['covers_from'] > row['covers_to']:
            report.add('corp_action_coverage', 'schema', f'{row["symbol"]} @ {row["fetched_at"].isoformat()}: '
                                                         'covers_from after covers_to')
    _market_rows(report, 'corp_action_coverage', rows, calendar, 'covers_to')


def _check_supersedes(report, name, rows, id_col, same):
    """``supersedes`` names the previous version (by id) of the same key, received no later."""
    by_id = {r[id_col]: r for r in rows}
    groups = defaultdict(list)
    for r in sorted(rows, key=lambda r: r[id_col]):
        groups[same(r)].append(r)
    for versions in groups.values():
        for prev, row in zip([None, *versions], versions):
            want = prev[id_col] if prev else None
            if row['supersedes'] != want:
                report.add(name, 'time', f'{id_col} {row[id_col]}: supersedes {row["supersedes"]}, '
                                         f'the previous version of its key is {want}')
            target = by_id.get(row['supersedes'])
            if target is not None and target['received_at'] > row['received_at']:
                report.add(name, 'time', f'{id_col} {row[id_col]}: received before the version it supersedes')


def check_macro(report, t, releases):
    rows = t['release_schedule_version']
    for row in rows:
        label = f'schedule_version_id {row["schedule_version_id"]}'
        problems = []
        if row['release_id'] not in releases:
            problems.append(f'release_id {row["release_id"]} not in pit.release')
        if (row['public_from_quality'] == 'unknown') != (row['public_from'] is None):
            problems.append('public_from_quality unknown iff public_from NULL')
        if (row['status'] == 'released') != (row['released_at'] is not None):
            problems.append('status released iff released_at set')
        if row['backfilled'] or row['public_from_quality'] != 'upper_bound' or row['status'] == 'released' \
                or row['vendor_available_at'] is not None:
            problems.append('not a forward row (upper_bound, not released, no vendor time, backfilled = false)')
        if (row['status'] == 'cancelled') != (row['scheduled_at'] is None):
            problems.append('scheduled_at NULL iff cancelled')
        for p in problems:
            report.add('release_schedule_version', 'schema', f'{label}: {p}')
        if row['public_from'] is not None and row['public_from'] != row['received_at']:
            report.add('release_schedule_version', 'time', f'{label}: public_from is not the fetch time')
        if row['processed_at'] is not None and row['processed_at'] < row['received_at']:
            report.add('release_schedule_version', 'time', f'{label}: processed_at before received_at')
        if row['scheduled_at'] is not None and row['scheduled_at'] <= row['received_at']:
            report.add('release_schedule_version', 'time', f'{label}: scheduled_at not after the fetch '
                                                           '(forward schedules are future dates)')
    _check_supersedes(report, 'release_schedule_version', rows, 'schedule_version_id', lambda r: r['release_id'])
    by_id = {r['schedule_version_id']: r for r in rows}
    for row in rows:
        target = by_id.get(row['supersedes'])
        if row['status'] == 'delayed' and not (target and target['scheduled_at'] and row['scheduled_at']
                                               and row['scheduled_at'] > target['scheduled_at']):
            report.add('release_schedule_version', 'time', f'schedule_version_id {row["schedule_version_id"]}: '
                                                           'delayed but not later than the version it supersedes')
    _check_versions(report, 'release_schedule_version', rows, ('release_id',), 'schedule_version_id',
                    lambda r: (r['scheduled_at'], r['status'] == 'cancelled'))

    rows = t['release_value']
    for row in rows:
        label = f'value_version_id {row["value_version_id"]}'
        problems = []
        for col in ('release_id', 'published_in_release_id'):
            if row[col] not in releases:
                problems.append(f'{col} {row[col]} not in pit.release')
        if row['release_id'] in releases and row['published_in_release_id'] in releases and \
                releases[row['release_id']]['event_code'] != releases[row['published_in_release_id']]['event_code']:
            problems.append('published in a release of another event')
        if (row['market_available_quality'] == 'unknown') != (row['market_available_at'] is None):
            problems.append('quality unknown iff market_available_at NULL')
        if row['backfilled'] or row['market_available_quality'] != 'upper_bound' or \
                row['vendor_available_at'] is not None:
            problems.append('not a forward row (upper_bound, no vendor time, backfilled = false)')
        if (row['print_kind'] == 'correction') != (row['seq_in_vintage'] > 1):
            problems.append('correction iff seq_in_vintage > 1')
        if row['seq_in_vintage'] < 1:
            problems.append('seq_in_vintage < 1')
        for p in problems:
            report.add('release_value', 'schema', f'{label}: {p}')
        if row['market_available_at'] is not None and row['market_available_at'] != row['received_at']:
            report.add('release_value', 'time', f'{label}: market_available_at is not the fetch time')
        if row['processed_at'] is not None and row['processed_at'] < row['received_at']:
            report.add('release_value', 'time', f'{label}: processed_at before received_at')
        if row['vintage_date'] > _et_day(row['received_at']):
            report.add('release_value', 'time', f'{label}: vintage {row["vintage_date"]} after the fetch day')
    key = lambda r: (r['release_id'], r['series_id'], r['vintage_date'])     # noqa: E731
    _check_supersedes(report, 'release_value', rows, 'value_version_id', key)
    seqs = defaultdict(list)
    for row in rows:
        seqs[key(row)].append(row['seq_in_vintage'])
    for k, s in seqs.items():
        if sorted(s) != list(range(1, len(s) + 1)):
            report.add('release_value', 'unique', f'release {k[0]} {k[1]} vintage {k[2]}: seq_in_vintage {sorted(s)} '
                                                  'is not 1..n')
    _check_versions(report, 'release_value', rows, ('release_id', 'series_id', 'vintage_date'), 'seq_in_vintage',
                    lambda r: r['value'])

    rows = t['consensus_snapshot']
    for row in rows:
        label = f'release {row["release_id"]} {row["series_id"]} @ {row["frozen_at"].isoformat()}'
        rel = releases.get(row['release_id'])
        if rel is None:
            report.add('consensus_snapshot', 'schema', f'{label}: release_id not in pit.release')
        elif rel['event_code'] != 'US_CPI':
            report.add('consensus_snapshot', 'schema', f'{label}: nowcast on a {rel["event_code"]} release')
        if row['provider'] != NOWCAST_PROVIDER:
            report.add('consensus_snapshot', 'schema', f'{label}: provider {row["provider"]} is not the forward nowcast')
        if row['frozen_at'] != row['received_at']:
            report.add('consensus_snapshot', 'time', f'{label}: frozen_at is not the fetch time')
    _check_versions(report, 'consensus_snapshot', rows, ('release_id', 'series_id', 'provider'), 'frozen_at',
                    lambda r: r['forecast'])


# ---------------------------------------------------------------- expectation tables

# The run-level checks of the expectation tables (each observation's values_sha256 and evidence
# run, each freeze recomputed from its freeze time and eligible_run_max, and each run's
# rows_sha256) live with the expectation collectors, which are not part of this repository. They
# plug in here as callables ``check(report, typed, releases, runs, calendar)``. With none
# registered, rows of those tables still get the schema, key and NULL-rate checks above, and runs
# of their jobs are counted as unchecked rather than passed.
EXTRA_JOBS = ('expectations', 'expectation_freeze')   # verified by EXTENSION_CHECKS, not digest v2
EXTENSION_CHECKS = []


def check_extensions(report, typed, releases, runs, calendar=None):
    if EXTENSION_CHECKS:
        for check in EXTENSION_CHECKS:
            check(report, typed, releases, runs, calendar)
        return
    report.runs['unchecked'] += sum(1 for r in runs if r['job'] in EXTRA_JOBS)


def check_run_chain(report, runs):
    for row in runs:
        if row['job'] not in digest.JOB_TABLES and row['job'] not in EXTRA_JOBS:
            report.add('forward_fetch_run', 'schema', f'run {row["run_id"]}: unknown job {row["job"]!r}')
        if row['started_at'] > row['finished_at']:
            report.add('forward_fetch_run', 'time', f'run {row["run_id"]}: started after it finished')
    for a, b in zip(runs, runs[1:]):
        if b['finished_at'] < a['finished_at']:
            report.add('forward_fetch_run', 'time', f'run {b["run_id"]}: finished before run {a["run_id"]} '
                                                    '(records are appended under a lock, in finish order)')
    broken = ledger.verify([(r['prev_hash'], {'job': r['job'], 'started_at': r['started_at'],
                                              'finished_at': r['finished_at'], 'payload': r['payload']},
                             r['row_hash']) for r in runs])
    if broken:
        report.add('forward_fetch_run', 'time', f'hash chain: {broken}')


def check_run_digests(report, t, runs):
    view = digest.view_rows(t)
    windows = defaultdict(list)                         # job -> runs
    for run in runs:
        windows[run['job']].append(run)
    claimed = defaultdict(list)                         # (table, row index) -> run ids
    for job, tables in digest.JOB_TABLES.items():
        for table in tables:
            col = digest.TIME_COLUMN[table]
            for i, row in enumerate(view[table]):
                for run in windows.get(job, []):
                    if run['started_at'] <= row[col] <= run['finished_at']:
                        claimed[(table, i)].append(run['run_id'])
                ids = claimed[(table, i)]
                if len(ids) != 1:
                    report.runs['errors'].append(
                        f'{table} row at {row[col].isoformat()}: in {"no" if not ids else len(ids)} {job} run '
                        f'windows {ids or ""}'.rstrip())
    for run in runs:
        tables = digest.JOB_TABLES.get(run['job'])
        if tables is None:
            continue
        mine = {table: [row for i, row in enumerate(view[table]) if run['run_id'] in claimed[(table, i)]]
                for table in tables}
        payload = run['payload']
        if 'rows_v2' not in payload:
            report.runs['unchecked'] += 1
            if payload.get('failures') and payload.get('inserted') == {} and any(mine.values()):
                report.runs['errors'].append(f'run {run["run_id"]}: failure record with '
                                             f'{sum(map(len, mine.values()))} rows in its window')
            continue
        report.runs['checked'] += 1
        got = digest.summary(mine)
        want = payload['rows_v2']
        if got != want:
            report.runs['errors'].append(f'run {run["run_id"]} ({run["job"]}): rows_v2 {want} but the tables give {got}')


def verify(tables, calendar=None, max_null_rate=None):
    """Report (dict) over {table: [row]}; ``report['ok']`` is the verdict. ``calendar``: a
    ``windows.TradingCalendar`` covering the stored days (else the 13:00 ET bound is used)."""
    report = Report()
    limits = MAX_NULL_RATE if max_null_rate is None else max_null_rate
    unknown = sorted(set(tables) - set(TABLES))
    for name in unknown:
        report.add(name, 'schema', 'not a forward table')
    typed = {}
    for name, spec in TABLES.items():
        raw = tables.get(name, [])
        report.tables[name]['rows'] = len(raw)
        errors = []
        typed[name] = coerce(name, raw, errors)
        for e in errors:
            report.add(name, 'schema', e)
        _check_unique(report, name, typed[name])
        rates = {}
        for c in spec.columns:
            if c.nullable and raw:
                rate = sum(1 for r in raw if r.get(c.name) is None) / len(raw)
                rates[c.name] = round(rate, 6)
                cap = limits.get(name, {}).get(c.name)
                if cap is not None and rate > cap:
                    report.add(name, 'null_rate', f'{c.name}: {rate:.2%} NULL, ceiling {cap:.2%}')
        report.tables[name]['null_rates'] = rates
    releases = {r['release_id']: r for r in typed['release']}
    check_prices(report, typed, calendar)
    check_macro(report, typed, releases)
    runs = sorted(typed['forward_fetch_run'], key=lambda r: r['run_id'])
    check_run_chain(report, runs)
    # Digest needs every release a row names; a dangling id is already a schema error above.
    resolvable = {**typed,
                  'release_schedule_version': [r for r in typed['release_schedule_version'] if r['release_id'] in releases],
                  'release_value': [r for r in typed['release_value']
                                    if r['release_id'] in releases and r['published_in_release_id'] in releases],
                  'consensus_snapshot': [r for r in typed['consensus_snapshot'] if r['release_id'] in releases]}
    check_run_digests(report, resolvable, runs)
    check_extensions(report, typed, releases, runs, calendar)
    return report.as_dict()


# ---------------------------------------------------------------- JSON form

def _json(value):
    """``ledger._plain`` with numerics in positional notation ('100', not '1E+2'), for reading."""
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f')
    if isinstance(value, timedelta):
        return format(Decimal(value.days * 86400 + value.seconds) + Decimal(value.microseconds) / 10 ** 6, 'f')
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in value]
    return ledger._plain(value)


def dump(tables):
    """JSON text of {table: [row]} that ``load`` reads back to the same check results."""
    return json.dumps({'tables': _json(tables)}, sort_keys=True, indent=1, ensure_ascii=False) + '\n'


def load(text):
    doc = json.loads(text)
    return doc['tables'] if 'tables' in doc else doc
