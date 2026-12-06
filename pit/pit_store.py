"""Point-in-time store for the event study (section numbers below refer to the event-study design note).

Every read goes through ``PitStore.as_of(cutoff, mode, min_quality)``; the three
arguments have no defaults (4.1). One availability predicate, ``available_at``,
serves both replay modes, and the live run is ``system_replay`` with
cutoff = now, so live and replay cannot disagree.

Rows are append-only. Constructors re-check the table CHECK constraints so a
row that violates them is rejected when written or loaded, never skipped (4.1 rule 6).

Output of this package is probability hints and risk labels only; it produces
no trading signal (design section 0).
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')


class PitIntegrityError(ValueError):
    """A row violates a pit table constraint, or a write breaks the append-only contract."""


class Quality(Enum):
    """pit.time_quality. Order: confirmed > upper_bound > research_assumption > unknown."""
    CONFIRMED = 'confirmed'
    UPPER_BOUND = 'upper_bound'
    RESEARCH_ASSUMPTION = 'research_assumption'
    UNKNOWN = 'unknown'

    @property
    def rank(self):
        return _RANK[self]

    def at_least(self, other):
        return self.rank >= other.rank


_RANK = {Quality.CONFIRMED: 3, Quality.UPPER_BOUND: 2,
         Quality.RESEARCH_ASSUMPTION: 1, Quality.UNKNOWN: 0}


class Mode(Enum):
    MARKET_RECONSTRUCTION = 'market_reconstruction'
    SYSTEM_REPLAY = 'system_replay'


class Unrecoverable(Exception):
    """A derived value is not uniquely recoverable; carries the candidate versions (3.2)."""

    def __init__(self, reason, candidates):
        super().__init__(reason)
        self.reason = reason
        self.candidates = list(candidates)


def _check(condition, message):
    if not condition:
        raise PitIntegrityError(message)


def _aware(value, name):
    if value is not None:
        _check(isinstance(value, datetime) and value.tzinfo is not None,
               f'{name} must be a timezone-aware datetime')


def _iff(a, b, message):
    _check(bool(a) == bool(b), message)


@dataclass(frozen=True)
class Timing:
    """The four time classes of 4.1, mapped from one row.

    market_quality None = the table has no market time (news links)."""
    market_at: Optional[datetime]
    market_quality: Optional[Quality]
    vendor_at: Optional[datetime]
    system_times: tuple
    backfilled: bool


def available_at(timing, mode, min_quality):
    """When the row becomes visible in ``mode`` at ``min_quality``; None = never (4.1)."""
    _check(isinstance(mode, Mode), 'mode is required and must be a Mode')
    _check(isinstance(min_quality, Quality), 'min_quality is required and must be a Quality')
    if mode is Mode.MARKET_RECONSTRUCTION:
        if timing.market_quality is None or timing.market_at is None:
            return None
        return timing.market_at if timing.market_quality.at_least(min_quality) else None
    if timing.backfilled or not timing.system_times or any(t is None for t in timing.system_times):
        return None
    if timing.market_quality is not None and not timing.market_quality.at_least(min_quality):
        return None
    candidates = [max(timing.system_times)]
    if timing.vendor_at is not None:
        candidates.append(timing.vendor_at)
    if timing.market_quality is Quality.CONFIRMED:
        candidates.append(timing.market_at)
    return max(candidates)


# ---------------------------------------------------------------- date evidence

@dataclass(frozen=True)
class DateEvidenceSource:
    """pit.date_evidence_source: a registered, human-confirmed meaning of a date."""
    source_code: str
    meaning: str
    source_tz: str
    version_specific: bool
    evidence_url: str
    confirmed_by: str
    confirmed_at: datetime

    def __post_init__(self):
        _aware(self.confirmed_at, 'confirmed_at')
        ZoneInfo(self.source_tz)  # raises on an unknown zone


def date_upper_bound(source, local_date):
    """Exclusive upper bound for a date-only publication: 00:00 of the next day in the
    source's time zone, as UTC. This is a "use no earlier than" rule, not a release time.
    Unregistered or release-level (not version-specific) sources give None (4.2)."""
    if source is None or not source.version_specific:
        return None
    nxt = local_date + timedelta(days=1)
    return datetime.combine(nxt, time(0), ZoneInfo(source.source_tz)).astimezone(timezone.utc)


@dataclass(frozen=True)
class Graded:
    at: Optional[datetime]
    quality: Quality
    basis: str


def grade_publication(*, confirmed_at=None, confirmed_basis=None, archive_snapshot_at=None,
                      archive_basis=None, evidence_date=None, date_source=None):
    """Quality grade for one version's public time from the evidence we have (3.2, 4.2).

    confirmed_at only from a first-hand record of the actual release stating the time;
    embargo times and calendars prove a plan, not a release, and must not be passed here.
    Several upper bounds: the earliest one is the tightest valid bound."""
    if confirmed_at is not None:
        _aware(confirmed_at, 'confirmed_at')
        _check(confirmed_basis, 'confirmed time needs its evidence basis')
        return Graded(confirmed_at, Quality.CONFIRMED, f'evidence:{confirmed_basis}')
    bounds = []
    if archive_snapshot_at is not None:
        _aware(archive_snapshot_at, 'archive_snapshot_at')
        bounds.append((archive_snapshot_at, f'evidence:archive:{archive_basis}'))
    if evidence_date is not None:
        bound = date_upper_bound(date_source, evidence_date)
        if bound is not None:
            bounds.append((bound, f'evidence:date:{date_source.source_code}'))
    if bounds:
        at, basis = min(bounds)
        return Graded(at, Quality.UPPER_BOUND, basis)
    return Graded(None, Quality.UNKNOWN, 'none')


# ---------------------------------------------------------------- rows

SCHEDULE_STATUSES = {'scheduled', 'delayed', 'cancelled', 'released'}
PRINT_KINDS = {'first_print', 'revision', 'benchmark', 'correction'}
VERSION_SCOPES = {'observed_chain', 'current_version_retro'}


def _quality_time(quality, at, name):
    _check(isinstance(quality, Quality), f'{name}_quality must be a Quality')
    _aware(at, name)
    _iff(quality is Quality.UNKNOWN, at is None,
         f'{name}: quality unknown <=> time is NULL')


@dataclass(frozen=True)
class Release:
    release_id: int
    event_code: str
    reference_period: date


@dataclass(frozen=True)
class ScheduleVersion:
    schedule_version_id: int
    release_id: int
    scheduled_at: Optional[datetime]
    status: str
    released_at: Optional[datetime]
    public_from: Optional[datetime]
    public_from_quality: Quality
    received_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool
    evidence_url: Optional[str] = None
    evidence_sha256: Optional[str] = None
    vendor_available_at: Optional[datetime] = None
    supersedes: Optional[int] = None

    def __post_init__(self):
        _check(self.status in SCHEDULE_STATUSES, f'unknown schedule status {self.status!r}')
        _quality_time(self.public_from_quality, self.public_from, 'public_from')
        _iff(self.status == 'released', self.released_at is not None,
             "status='released' <=> released_at IS NOT NULL")
        for name in ('scheduled_at', 'released_at', 'received_at', 'processed_at', 'vendor_available_at'):
            _aware(getattr(self, name), name)
        _check(self.received_at is not None, 'received_at is required')

    @property
    def timing(self):
        return Timing(self.public_from, self.public_from_quality, self.vendor_available_at,
                      (self.received_at, self.processed_at), self.backfilled)

    @property
    def planned_at(self):
        """The release time this schedule version announces; None when cancelled."""
        if self.status == 'cancelled':
            return None
        return self.released_at if self.status == 'released' else self.scheduled_at


@dataclass(frozen=True)
class ReleaseValue:
    value_version_id: int
    release_id: int
    published_in_release_id: int
    series_id: str
    vintage_date: date
    seq_in_vintage: int
    value: Decimal
    print_kind: str
    market_available_at: Optional[datetime]
    market_available_quality: Quality
    received_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool
    evidence_url: Optional[str] = None
    evidence_sha256: Optional[str] = None
    vendor_available_at: Optional[datetime] = None
    supersedes: Optional[int] = None

    def __post_init__(self):
        _check(self.print_kind in PRINT_KINDS, f'unknown print_kind {self.print_kind!r}')
        _check(self.seq_in_vintage >= 1, 'seq_in_vintage starts at 1')
        _quality_time(self.market_available_quality, self.market_available_at, 'market_available_at')
        for name in ('received_at', 'processed_at', 'vendor_available_at'):
            _aware(getattr(self, name), name)
        _check(self.received_at is not None, 'received_at is required')

    @property
    def timing(self):
        return Timing(self.market_available_at, self.market_available_quality, self.vendor_available_at,
                      (self.received_at, self.processed_at), self.backfilled)


@dataclass(frozen=True)
class NewsVersion:
    news_version_id: int
    news_id: int
    headline: str
    first_seen_at: datetime
    received_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool
    raw_sha256: str
    published_at: Optional[datetime] = None  # never used as evidence (4.2 item 6)

    def __post_init__(self):
        for name in ('first_seen_at', 'received_at', 'processed_at', 'published_at'):
            _aware(getattr(self, name), name)
        _check(self.first_seen_at is not None and self.received_at is not None,
               'first_seen_at and received_at are required')

    @property
    def timing(self):
        return Timing(self.first_seen_at, Quality.UPPER_BOUND, self.first_seen_at,
                      (self.received_at, self.processed_at), self.backfilled)


LINK_TARGETS = {'release', 'symbol'}


@dataclass(frozen=True)
class NewsLink:
    """One row of pit.news_release_link (target_kind='release') or pit.news_symbol_link."""
    link_version_id: int
    news_id: int
    target_kind: str
    target: object
    source_kind: str
    action: str
    observed_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool
    rule_name: Optional[str] = None
    rule_version: Optional[int] = None
    retracts_link_version_id: Optional[int] = None

    def __post_init__(self):
        _check(self.target_kind in LINK_TARGETS, f'unknown link target kind {self.target_kind!r}')
        _check(self.target is not None, 'a news link needs a target')
        _check(self.source_kind in {'rule', 'manual'}, 'source_kind must be rule or manual')
        _check(self.action in {'assert', 'retract'}, 'action must be assert or retract')
        _iff(self.source_kind == 'rule', self.rule_name is not None and self.rule_version is not None,
             "source_kind='rule' <=> rule_name and rule_version present")
        _iff(self.action == 'retract', self.retracts_link_version_id is not None,
             "action='retract' <=> retracts_link_version_id present")
        _aware(self.observed_at, 'observed_at')
        _aware(self.processed_at, 'processed_at')

    @property
    def key(self):
        return (self.news_id, self.target_kind, self.target)

    @property
    def timing(self):
        return Timing(None, None, None, (self.observed_at, self.processed_at), self.backfilled)


def values_sha256(*values):
    """Hash of a row's numeric values; a different hash is a different version (3.4)."""
    text = '|'.join('' if v is None else str(Decimal(str(v)).normalize()) for v in values)
    return sha256(text.encode()).hexdigest()


def _versioned_market(row):
    _check(row.version_scope in VERSION_SCOPES, f'unknown version_scope {row.version_scope!r}')
    _quality_time(row.market_available_quality, row.market_available_at, 'market_available_at')
    _iff(row.market_available_quality is Quality.RESEARCH_ASSUMPTION,
         row.market_available_basis.startswith('assumption:'),
         "quality research_assumption <=> basis LIKE 'assumption:%'")
    _check(row.market_available_quality is not Quality.RESEARCH_ASSUMPTION
           or row.version_scope == 'current_version_retro',
           'research_assumption only for current_version_retro rows')
    _aware(row.fetched_at, 'fetched_at')
    _aware(row.processed_at, 'processed_at')
    _check(row.fetched_at is not None, 'fetched_at is required')


def _versioned_timing(row):
    return Timing(row.market_available_at, row.market_available_quality, None,
                  (row.fetched_at, row.processed_at), row.backfilled)


@dataclass(frozen=True)
class PriceDaily:
    symbol: str
    trade_date: date
    open: Optional[Decimal]
    high: Optional[Decimal]
    low: Optional[Decimal]
    close: Optional[Decimal]
    adj_close: Optional[Decimal]  # stored, never used for labels (3.4 item 5)
    volume: Optional[int]
    provider: str
    raw_sha256: str
    version_scope: str
    market_available_at: Optional[datetime]
    market_available_quality: Quality
    market_available_basis: str
    fetched_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool
    values_sha256: str = field(default='')

    def __post_init__(self):
        expected = values_sha256(self.open, self.high, self.low, self.close, self.volume)
        if not self.values_sha256:
            object.__setattr__(self, 'values_sha256', expected)
        _check(self.values_sha256 == expected, 'values_sha256 does not match OHLCV')
        _versioned_market(self)

    @property
    def timing(self):
        return _versioned_timing(self)


@dataclass(frozen=True)
class CorpAction:
    symbol: str
    action_type: str
    ex_date: date  # effective at the ex-date open; does not prove the factor was known then
    provider: str
    raw_sha256: str
    version_scope: str
    market_available_at: Optional[datetime]
    market_available_quality: Quality
    market_available_basis: str
    fetched_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool
    split_ratio: Optional[Decimal] = None   # new shares per old share; 2:1 = 2
    cash_amount: Optional[Decimal] = None   # cash per pre-ex old share
    values_sha256: str = field(default='')

    def __post_init__(self):
        _check(self.action_type in {'split', 'cash_dividend'}, f'unknown action_type {self.action_type!r}')
        _iff(self.action_type == 'split', self.split_ratio is not None, "split <=> split_ratio")
        _iff(self.action_type == 'cash_dividend', self.cash_amount is not None, "cash_dividend <=> cash_amount")
        expected = values_sha256(self.split_ratio, self.cash_amount)
        if not self.values_sha256:
            object.__setattr__(self, 'values_sha256', expected)
        _check(self.values_sha256 == expected, 'values_sha256 does not match the action values')
        _versioned_market(self)

    @property
    def timing(self):
        return _versioned_timing(self)


@dataclass(frozen=True)
class CorpActionCoverage:
    """Proof that, as of the fetch, the listing had no other actions in [covers_from, covers_to]."""
    symbol: str
    covers_from: date
    covers_to: date
    provider: str
    raw_sha256: str
    version_scope: str
    market_available_at: Optional[datetime]
    market_available_quality: Quality
    market_available_basis: str
    fetched_at: datetime
    processed_at: Optional[datetime]
    backfilled: bool

    def __post_init__(self):
        _check(self.covers_from <= self.covers_to, 'covers_from must not be after covers_to')
        _versioned_market(self)

    @property
    def timing(self):
        return _versioned_timing(self)


QUARANTINE_KINDS = {'price', 'corp_action'}
PRICE_FIELDS = ('open', 'high', 'low', 'close')


@dataclass(frozen=True)
class BackfillQuarantine:
    """A backfilled trading day the sources dispute (3.4): two sources today give different
    prices, or different corporate actions. observed_chain rows (fetched forward, with
    evidence) are unaffected.

    A price quarantine names the disputed ``fields``: a reader
    drops the day's retro row only when it reads one of them, so an open that disagrees no
    longer removes the close. ``fields=None`` is a row written before fields were recorded
    and covers every price field. Corporate-action quarantines carry no fields. The same
    finding (symbol, day, kind, reason) recorded again later supersedes the earlier record,
    so a whole-row legacy row is narrowed by appending, never by updating (see
    ``PitStore.price_quarantine``)."""
    symbol: str
    trade_date: date
    kind: str
    reason: str
    evidence_sha256: tuple
    recorded_at: datetime
    fields: Optional[tuple] = None

    def __post_init__(self):
        _check(self.kind in QUARANTINE_KINDS, f'unknown quarantine kind {self.kind!r}')
        _check(bool(self.reason), 'quarantine reason is required')
        _aware(self.recorded_at, 'recorded_at')
        if self.fields is not None:
            _check(self.kind == 'price', 'only price quarantines name fields')
            _check(isinstance(self.fields, tuple) and bool(self.fields), 'fields must be a non-empty tuple')
            _check(set(self.fields) <= set(PRICE_FIELDS), f'unknown price field in {self.fields!r}')
            _check(self.fields == tuple(f for f in PRICE_FIELDS if f in self.fields),
                   'fields must be distinct and in open, high, low, close order')

    def __repr__(self):
        # snapshot_digest hashes repr: a row without fields must repr exactly as before the
        # field existed, so a snapshot pinned then still recomputes.
        out = (f'{type(self).__qualname__}(symbol={self.symbol!r}, trade_date={self.trade_date!r}, '
               f'kind={self.kind!r}, reason={self.reason!r}, evidence_sha256={self.evidence_sha256!r}, '
               f'recorded_at={self.recorded_at!r}')
        if self.fields is not None:
            out += f', fields={self.fields!r}'
        return out + ')'

    @property
    def covers(self):
        """Price fields a reader must treat as disputed: all four for a legacy row, and all four
        when the close is disputed (a disputed close still quarantines the whole
        day; design 3.4). ``fields`` itself keeps what the sources actually disagreed on."""
        if self.fields is None or 'close' in self.fields:
            return frozenset(PRICE_FIELDS)
        return frozenset(self.fields)


# ---------------------------------------------------------------- store

def _visible(row, cutoff, mode, quality):
    at = available_at(row.timing, mode, quality)
    return at is not None and at <= cutoff


def _latest(rows, mode, quality, tie_key):
    """Latest visible row by availability, ties broken by tie_key."""
    return max(rows, key=lambda r: (available_at(r.timing, mode, quality), tie_key(r)), default=None)


class PitStore:
    """Append-only in-memory pit store. The PostgreSQL loader fills one of these, so the
    tests and production share a single predicate implementation."""

    def __init__(self):
        self.releases = {}
        self.schedules = []
        self.values = []
        self.news_versions = []
        self.links = []
        self.prices = []
        self.corp_actions = []
        self.coverage = []
        self.backfill_quarantine = []
        self._price_index = None  # (rows by (symbol, date, provider), conflicting days); reset on append
        self.clusters = {}        # cluster_id -> set(news_id); never read by as_of views (3.3)
        self._ids = set()

    def _unique(self, kind, ident):
        _check((kind, ident) not in self._ids, f'{kind} {ident} already written (append-only)')
        self._ids.add((kind, ident))

    def add_release(self, release):
        self._unique('release', release.release_id)
        self.releases[release.release_id] = release
        return release

    def add_schedule(self, row):
        _check(row.release_id in self.releases, 'schedule version for unknown release')
        self._unique('schedule', row.schedule_version_id)
        self.schedules.append(row)
        return row

    def add_value(self, row):
        _check(row.release_id in self.releases and row.published_in_release_id in self.releases,
               'value version for unknown release')
        key = (row.release_id, row.series_id, row.vintage_date, row.seq_in_vintage)
        self._unique('value_key', key)
        self._unique('value', row.value_version_id)
        self.values.append(row)
        return row

    def add_news_version(self, row):
        self._unique('news_version', row.news_version_id)
        self.news_versions.append(row)
        return row

    def add_links(self, rows):
        """Write several link rows atomically (one transaction): all or none.

        A retract must name an assert on the same logical key, must not be observed
        before it, and an assert can be retracted only once (3.3)."""
        rows = list(rows)
        # Ids are per link table (news_release_link / news_symbol_link), as in the schema.
        by_id = {(r.target_kind, r.link_version_id): r for r in self.links}
        retracted = {(r.target_kind, r.retracts_link_version_id) for r in self.links if r.action == 'retract'}
        for row in rows:
            ident = (row.target_kind, row.link_version_id)
            _check(ident not in by_id, f'link {ident} already written')
            by_id[ident] = row
        for row in rows:
            if row.action != 'retract':
                continue
            ident = (row.target_kind, row.retracts_link_version_id)
            target = by_id.get(ident)
            _check(target is not None and target.action == 'assert',
                   'retract must name an assert row in the same link table')
            _check(target.key == row.key, 'retract must target the same logical relation key')
            _check(row.observed_at >= target.observed_at, 'retract observed before the assert it retracts')
            _check(ident not in retracted, 'assert already retracted')
            retracted.add(ident)
        self.links.extend(rows)
        return rows

    def add_price(self, row):
        self._unique('price', (row.symbol, row.trade_date, row.provider, row.fetched_at))
        self.prices.append(row)
        self._price_index = None
        return row

    def add_corp_action(self, row):
        self._unique('corp_action', (row.symbol, row.action_type, row.ex_date, row.provider, row.fetched_at))
        self.corp_actions.append(row)
        return row

    def add_coverage(self, row):
        self._unique('coverage', (row.symbol, row.provider, row.fetched_at))
        self.coverage.append(row)
        return row

    def add_backfill_quarantine(self, row):
        self._unique('backfill_quarantine', (row.symbol, row.trade_date, row.kind, row.reason, row.fields))
        self.backfill_quarantine.append(row)
        self._price_index = None
        return row

    def price_rows(self, symbol, trade_date, provider):
        """All stored versions for one day and provider, and the price fields disputed on that
        day (empty: none; every field when backfilled versions conflict)."""
        if self._price_index is None:
            rows = {}
            for p in self.prices:
                rows.setdefault((p.symbol, p.trade_date, p.provider), []).append(p)
            disputed = dict(self.price_quarantine())
            for key in self._conflicting_retro_versions():
                disputed[key] = frozenset(PRICE_FIELDS)
            self._price_index = (rows, disputed)
        rows, disputed = self._price_index
        return rows.get((symbol, trade_date, provider), []), disputed.get((symbol, trade_date), frozenset())

    def quarantined_days(self, kind):
        """Days with any quarantine of ``kind`` in effect (for price: any field)."""
        if kind == 'price':
            return set(self.price_quarantine())
        return {(q.symbol, q.trade_date) for q in self.backfill_quarantine if q.kind == kind}

    def price_quarantine_records(self):
        """Price quarantine rows in effect: for each finding (symbol, day, reason) only its
        latest record(s) by ``recorded_at``; earlier records of the same finding are superseded."""
        latest = {}
        for q in self.backfill_quarantine:
            if q.kind == 'price':
                key = (q.symbol, q.trade_date, q.reason)
                latest[key] = max(latest.get(key, q.recorded_at), q.recorded_at)
        return [q for q in self.backfill_quarantine
                if q.kind == 'price' and q.recorded_at == latest[(q.symbol, q.trade_date, q.reason)]]

    def legacy_price_quarantine(self):
        """{symbol: n} price quarantine records in effect that name no fields: written before
        field-level quarantine existed and not narrowed since, so they still cover the whole row. Expected empty
        after a full rerun; anything left is listed for review, not dropped."""
        return dict(sorted(Counter(q.symbol for q in self.price_quarantine_records() if q.fields is None).items()))

    def price_quarantine(self):
        """{(symbol, trade_date): disputed fields} in effect: the union over the day's findings
        (ties between records of one finding: union too)."""
        out = {}
        for q in self.price_quarantine_records():
            out[(q.symbol, q.trade_date)] = out.get((q.symbol, q.trade_date), frozenset()) | q.covers
        return out

    def merge_clusters(self, keep, absorb):
        """Front-end same-day dedup only; history views never read clusters (3.3)."""
        self.clusters.setdefault(keep, set()).update(self.clusters.pop(absorb, set()))

    def as_of(self, cutoff, mode, min_quality):
        _aware(cutoff, 'cutoff')
        _check(cutoff is not None, 'cutoff is required')
        _check(isinstance(mode, Mode), 'mode is required and must be a Mode')
        _check(isinstance(min_quality, Quality), 'min_quality is required and must be a Quality')
        return PitView(self, cutoff, mode, min_quality)

    # Quarantine lists are about the data, not one cutoff.
    def quarantine(self):
        items = []
        for v in self.values:
            if v.market_available_quality is Quality.UNKNOWN:
                items.append(('release_value', v.value_version_id, 'no time evidence (unknown)'))
        for s in self.schedules:
            if s.public_from_quality is Quality.UNKNOWN:
                items.append(('release_schedule_version', s.schedule_version_id, 'no time evidence (unknown)'))
        stored = {}
        for p in self.prices:
            if p.version_scope == 'current_version_retro':
                stored.setdefault((p.symbol, p.trade_date), set()).add(p.values_sha256)
        for key in sorted(k for k, hashes in stored.items() if len(hashes) > 1):
            items.append(('price_daily', key, 'backfilled versions with different values'))
        effective = set(map(id, self.price_quarantine_records()))
        for q in sorted(self.backfill_quarantine, key=lambda q: (q.symbol, q.trade_date, q.kind, q.reason,
                                                                 q.fields or ())):
            if q.kind == 'corp_action':
                items.append(('corp_action', (q.symbol, q.trade_date), q.reason))
            elif id(q) in effective:     # superseded records of a finding are not listed
                fields = ','.join(q.fields or PRICE_FIELDS)
                scope = '' if q.covers == frozenset(q.fields or PRICE_FIELDS) else '; whole day'
                items.append(('price_daily', (q.symbol, q.trade_date), f'{q.reason} [fields: {fields}{scope}]'))
        return items

    def _conflicting_retro_versions(self):
        seen = {}
        for p in self.prices:
            if p.version_scope == 'current_version_retro':
                seen.setdefault((p.symbol, p.trade_date), set()).add(p.values_sha256)
        return {k for k, hashes in seen.items() if len(hashes) > 1}

    def conflicting_retro_price_days(self):
        """(symbol, trade_date) whose backfilled current-version rows disagree, stored or found by
        the second-source check (any field). Conflicting stored versions dispute the whole row:
        the later version must not inherit the original day's assumption time (3.4)."""
        return self._conflicting_retro_versions() | self.quarantined_days('price')


class PitView:
    """Everything visible at one (cutoff, mode, min_quality). History queries read only here."""

    def __init__(self, store, cutoff, mode, min_quality):
        self.store, self.cutoff, self.mode, self.min_quality = store, cutoff, mode, min_quality

    def visible(self, row):
        return _visible(row, self.cutoff, self.mode, self.min_quality)

    def available_at(self, row):
        return available_at(row.timing, self.mode, self.min_quality)

    # -- macro releases
    def schedule(self, release_id):
        """The latest visible schedule version; None = no schedule evidence at this cutoff."""
        rows = [s for s in self.store.schedules if s.release_id == release_id and self.visible(s)]
        return _latest(rows, self.mode, self.min_quality, lambda s: s.schedule_version_id)

    def schedules_for(self, event_code):
        out = {}
        for rid, rel in self.store.releases.items():
            if rel.event_code == event_code:
                out[rid] = self.schedule(rid)
        return out

    def value_versions(self, release_id, series_id, published_in=None):
        return [v for v in self.store.values
                if v.release_id == release_id and v.series_id == series_id and self.visible(v)
                and (published_in is None or v.published_in_release_id == published_in)]

    def actual(self, release_id, series_id):
        """The first print published with this release, if visible; None before it is."""
        rows = [v for v in self.value_versions(release_id, series_id, published_in=release_id)
                if v.print_kind == 'first_print']
        return _unique_latest(rows, self.mode, self.min_quality)

    def latest_value(self, release_id, series_id):
        return _unique_latest(self.value_versions(release_id, series_id), self.mode, self.min_quality)

    def prior_as_known(self, prior_release_id, series_id, release_time):
        """Last version of the prior period available strictly before this release's time."""
        rows = [v for v in self.value_versions(prior_release_id, series_id)
                if self.available_at(v) < release_time]
        return _unique_latest(rows, self.mode, self.min_quality)

    def prior_revised_here(self, prior_release_id, series_id, release_id):
        """Revision of the prior period published together with this release."""
        rows = self.value_versions(prior_release_id, series_id, published_in=release_id)
        return _unique_latest(rows, self.mode, self.min_quality)

    # -- news
    def headline(self, news_id):
        rows = [n for n in self.store.news_versions if n.news_id == news_id and self.visible(n)]
        row = _latest(rows, self.mode, self.min_quality, lambda n: n.news_version_id)
        return row.headline if row else None

    def relation_holds(self, news_id, target_kind, target):
        key = (news_id, target_kind, target)
        visible = [r for r in self.store.links if r.key == key and self.visible(r)]
        retracted = {r.retracts_link_version_id for r in visible if r.action == 'retract'}
        return any(r.action == 'assert' and r.link_version_id not in retracted for r in visible)

    # -- prices and corporate actions
    def price(self, symbol, trade_date, provider, fields=PRICE_FIELDS):
        """Latest visible row for the day. ``fields`` are the price fields the caller reads:
        a retro row is dropped only if one of them is disputed (default: all four)."""
        _check(bool(fields) and set(fields) <= set(PRICE_FIELDS), f'unknown price fields {fields!r}')
        rows, disputed = self.store.price_rows(symbol, trade_date, provider)
        blocked = bool(disputed.intersection(fields))
        rows = [p for p in rows if self.visible(p) and not (blocked and p.version_scope != 'observed_chain')]
        return _latest(rows, self.mode, self.min_quality, lambda p: p.fetched_at)

    def corp_actions(self, symbol, provider, start, end):
        """Latest visible version of each action with ex_date in [start, end]."""
        latest = {}
        for a in self.store.corp_actions:
            if a.symbol == symbol and a.provider == provider and start <= a.ex_date <= end and self.visible(a):
                key = (a.action_type, a.ex_date)
                if key not in latest or (self.available_at(a), a.fetched_at) > (self.available_at(latest[key]), latest[key].fetched_at):
                    latest[key] = a
        return list(latest.values())

    def coverage_for(self, symbol, provider, start, end):
        """A visible coverage snapshot spanning [start, end] whose own listing is fully visible.
        A backfilled snapshot cannot prove a range containing a disputed corporate action."""
        disputed = {d for s, d in self.store.quarantined_days('corp_action') if s == symbol and start <= d <= end}
        for c in self.store.coverage:
            if c.version_scope == 'current_version_retro' and disputed:
                continue
            if (c.symbol == symbol and c.provider == provider and c.covers_from <= start
                    and c.covers_to >= end and self.visible(c)):
                listing = [a for a in self.store.corp_actions if a.symbol == symbol and a.provider == provider
                           and a.fetched_at == c.fetched_at and start <= a.ex_date <= end]
                if all(self.visible(a) for a in listing):
                    return c
        return None


def _unique_latest(rows, mode, quality):
    if not rows:
        return None
    times = [(available_at(r.timing, mode, quality), r) for r in rows]
    top = max(t for t, _ in times)
    candidates = [r for t, r in times if t == top]
    if len(candidates) > 1:
        raise Unrecoverable('several versions available at the same instant', candidates)
    if candidates[0].market_available_quality is Quality.UNKNOWN:
        raise Unrecoverable('latest version has unknown time quality', candidates)
    return candidates[0]
