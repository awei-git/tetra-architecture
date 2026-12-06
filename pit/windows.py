"""Task windows, label maturity and returns (design 5.2, 5.3, 4.1 label maturity).

Pure functions over a ``TradingCalendar`` and a ``PitView``. Returns are computed from raw
OHLC plus corporate-action versions; ``adj_close`` is never used. Missing prices are
reported, never forward-filled.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import log
from typing import Optional

from .pit_store import ET, PitIntegrityError, Quality, Unrecoverable

PRE_RELEASE_CUTOFF_BEFORE_CLOSE = timedelta(minutes=30)  # 15:30 ET, half days 12:30 ET
NOT_ESTIMABLE = 'not estimable (zero coverage)'


@dataclass(frozen=True)
class Session:
    date: object
    open: datetime
    close: datetime


class TradingCalendar:
    """Exchange sessions in order; half days come through their real close time."""

    def __init__(self, sessions):
        self.sessions = sorted(sessions, key=lambda s: s.date)
        self._index = {s.date: i for i, s in enumerate(self.sessions)}

    def index(self, day):
        if day not in self._index:
            raise KeyError(f'{day} is not a trading session')
        return self._index[day]

    def at(self, i):
        if not 0 <= i < len(self.sessions):
            raise IndexError('outside the calendar')
        return self.sessions[i]

    def first_open_at_or_after(self, t):
        for s in self.sessions:
            if s.open >= t:
                return s
        return None


def nyse_calendar(start, end):
    """NYSE sessions via pandas_market_calendars (requirements.txt)."""
    import pandas_market_calendars as mcal
    schedule = mcal.get_calendar('NYSE').schedule(start_date=start, end_date=end)
    return TradingCalendar(Session(idx.date(), row.market_open.to_pydatetime(), row.market_close.to_pydatetime())
                           for idx, row in schedule.iterrows())


@dataclass(frozen=True)
class Window:
    task: str                 # pre_release / post_release
    feature_cutoff: datetime
    target_start: datetime
    start_session: object     # C0 session (pre) or O1 session (post)
    end_session: object
    sessions: tuple           # sessions whose close ends a segment


def pre_release_window(calendar, event_day, days):
    """Pre-release hint: cutoff 30 min before the prior session's close, window C0 close ->
    close of the event day (days=1) or of the 5th session from it (days=5)."""
    k = calendar.index(event_day)
    s0 = calendar.at(k - 1)
    end = calendar.at(k + days - 1)
    return Window('pre_release', s0.close - PRE_RELEASE_CUTOFF_BEFORE_CLOSE, s0.close, s0, end,
                  tuple(calendar.at(i) for i in range(k, k + days)))


def post_release_window(calendar, visible_at, days):
    """Post-release hint: starts at the first open at or after the release became visible."""
    s1 = calendar.first_open_at_or_after(visible_at)
    if s1 is None:
        return None
    k = calendar.index(s1.date)
    end = calendar.at(k + days - 1)
    return Window('post_release', visible_at, s1.open, s1, end,
                  tuple(calendar.at(i) for i in range(k, k + days)))


# ---------------------------------------------------------------- sampling by schedule

def planned_day(view, release_id):
    """New York date the visible schedule plans this release for; ('unreconstructable', None)
    when no schedule evidence is visible at the cutoff (5.2)."""
    sched = view.schedule(release_id)
    if sched is None:
        return 'unreconstructable', None
    at = sched.planned_at
    return ('cancelled', None) if at is None else ('planned', at.astimezone(ET).date())


def pre_release_sample(store, calendar, release_id, event_day, mode, min_quality):
    """Is ``event_day`` a pre-release sample for this release? Decided on the schedule visible
    at that day's feature cutoff, not on the final calendar."""
    window = pre_release_window(calendar, event_day, 1)
    view = store.as_of(window.feature_cutoff, mode, min_quality)
    status, day = planned_day(view, release_id)
    if status == 'unreconstructable':
        return 'unreconstructable'
    return 'sampled' if status == 'planned' and day == event_day else 'not_planned'


def post_release_start(store, calendar, release_id, series_id, mode, min_quality, search_until, days=1):
    """Window for the post-release task, or the exclusion reason. The release becomes usable
    at its first print's availability in this mode; date-only evidence shifts the start."""
    view = store.as_of(search_until, mode, min_quality)
    try:
        value = view.actual(release_id, series_id)
    except Unrecoverable as exc:
        return None, f'unrecoverable: {exc.reason}'
    if value is None:
        return None, f'excluded: no first print visible at min_quality={min_quality.value}'
    window = post_release_window(calendar, view.available_at(value), days)
    return (window, 'ok') if window else (None, 'excluded: no session after visibility')


def post_generation_delay(store, schedule_version_ids, release_id, now, mode, min_quality):
    """'Delayed after generation': a schedule visible at ``now`` plans this release for a different time than
    the schedule versions the hint was generated from. The original hint and window stay
    and are scored as usual; this only flags them (5.2)."""
    used = [s for s in store.schedules
            if s.schedule_version_id in schedule_version_ids and s.release_id == release_id]
    current = store.as_of(now, mode, min_quality).schedule(release_id)
    if not used or current is None:
        return False
    return current.planned_at not in {s.planned_at for s in used}


# ---------------------------------------------------------------- hint timing

def hint_timing(feature_cutoff, generated_at, target_start):
    """timing_status for the ledger: on_time iff generated_at <= target_start. generated_at is
    the real generation time and is never back-dated to the cutoff (5.2)."""
    if feature_cutoff > generated_at:
        raise PitIntegrityError('feature_cutoff must not be after generated_at')
    return 'on_time' if generated_at <= target_start else 'missed'


# ---------------------------------------------------------------- labels

@dataclass(frozen=True)
class Label:
    mature: bool
    reason: str
    total_return: Optional[float] = None
    price_return: Optional[float] = None
    missing_days: tuple = ()

    @property
    def magnitude(self):
        return None if self.total_return is None else abs(self.total_return)


def start_price_field(window):
    """The start session's price the label reads: its close before a pre-release window,
    its open after the release (5.3). Field-level quarantine filters on it."""
    return 'close' if window.task == 'pre_release' else 'open'


def window_label(view, window, symbol, provider):
    """Window label at the view's cutoff, or why it is not mature (4.1, 5.3).

    Mature iff the window has ended and every needed price row, every corporate action
    effective in (target_start, end], and a covering coverage snapshot are visible."""
    if view.cutoff < window.end_session.close:
        return Label(False, 'window not ended')
    start, end = window.start_session, window.end_session
    start_field = start_price_field(window)
    start_row = view.price(symbol, start.date, provider, fields=(start_field,))
    start_price = getattr(start_row, start_field) if start_row else None
    closes, missing = [], []
    if start_price is None:
        missing.append(start.date)
    for s in window.sessions:
        row = view.price(symbol, s.date, provider, fields=('close',))
        if row is None or row.close is None:
            missing.append(s.date)
        closes.append((s, row.close if row else None))
    if missing:
        return Label(False, 'price rows not visible', missing_days=tuple(missing))
    effective = [s for s in window.sessions if s.open > window.target_start]
    first_day = effective[0].date if effective else end.date
    if view.coverage_for(symbol, provider, first_day, end.date) is None:
        return Label(False, 'no visible corporate-action coverage for the window')
    actions = view.corp_actions(symbol, provider, first_day, end.date)
    total = price = 0.0
    prev = start_price
    for s, close in closes:
        split, cash = 1, 0
        if s.open > window.target_start:
            for a in actions:
                if a.ex_date == s.date:
                    if a.action_type == 'split':
                        split *= a.split_ratio
                    else:
                        cash += a.cash_amount
        total += log((split * close + cash) / prev)
        price += log(split * close / prev)
        prev = close
    return Label(True, 'ok', total, price)


def training_labels(view, samples, symbol, provider):
    """Only labels mature at the test sample's feature cutoff enter training; the rest are
    purged and returned so each boundary can report its purge count."""
    kept, purged = [], []
    for window in samples:
        label = window_label(view, window, symbol, provider)
        (kept if label.mature else purged).append((window, label))
    return kept, purged


def estimate_status(labels):
    """Zero mature labels in a quality tier -> NOT_ESTIMABLE, never a fallback to a lower tier."""
    mature = [l for l in labels if l.mature]
    return (NOT_ESTIMABLE, 0) if not mature else ('ok', len(mature))


STRICT, CONSERVATIVE, RESEARCH = Quality.CONFIRMED, Quality.UPPER_BOUND, Quality.RESEARCH_ASSUMPTION
