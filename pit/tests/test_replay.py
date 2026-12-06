"""Replay tests of design 4.3 and the phase-0 acceptance list.

Synthetic data only; no network, no database.
"""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from itertools import permutations
from math import isclose, log

import pytest

from pit.pit_store import (
    ET, CorpAction, CorpActionCoverage, DateEvidenceSource, Mode, NewsLink, NewsVersion,
    PitIntegrityError, PitStore, PriceDaily, Quality, Release, ReleaseValue, ScheduleVersion,
    Unrecoverable, available_at, grade_publication,
)
from pit.windows import (
    NOT_ESTIMABLE, Session, TradingCalendar, estimate_status, hint_timing, post_generation_delay,
    post_release_start, pre_release_sample, pre_release_window, training_labels, window_label,
)

MR, SR = Mode.MARKET_RECONSTRUCTION, Mode.SYSTEM_REPLAY
STRICT, CONS, RESEARCH, ANY = Quality.CONFIRMED, Quality.UPPER_BOUND, Quality.RESEARCH_ASSUMPTION, Quality.UNKNOWN
TODAY = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
ALFRED = DateEvidenceSource('alfred_realtime_start', 'version public within this local day',
                            'America/New_York', True, 'https://fred.stlouisfed.org/docs/api/fred/realtime_period.html',
                            'test', TODAY)


def et(d, hh=0, mm=0, ss=0):
    return datetime.combine(d, time(hh, mm, ss), ET)


def calendar(start, end, half_days=()):
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(Session(d, et(d, 9, 30), et(d, 13) if d in half_days else et(d, 16)))
        d += timedelta(days=1)
    return TradingCalendar(days)


def value(vid, rid, at, quality, *, seq=1, kind='first_print', published_in=None, vintage=None,
          received=None, processed='same', backfilled=False, vendor=None, v='100', series='CPIAUCSL'):
    received = received or at or TODAY
    return ReleaseValue(vid, rid, published_in or rid, series, vintage or (at or TODAY).astimezone(ET).date(),
                        seq, Decimal(v), kind, at, quality, received,
                        received if processed == 'same' else processed, backfilled,
                        vendor_available_at=vendor)


def schedule(svid, rid, planned, public_from, quality, *, status='scheduled', received=None,
             processed='same', backfilled=False, supersedes=None):
    received = received or public_from or TODAY
    return ScheduleVersion(svid, rid, planned, status, planned if status == 'released' else None,
                           public_from, quality, received, received if processed == 'same' else processed,
                           backfilled, supersedes=supersedes)


def retro_price(symbol, d, close, *, open_=None, provider='yahoo', fetched=TODAY, at=None):
    return PriceDaily(symbol, d, Decimal(open_ or close), None, None, Decimal(close), None, None, provider,
                      'raw', 'current_version_retro', at or et(d, 20), RESEARCH,
                      'assumption:close_plus_4h@v1', fetched, fetched, True)


def observed_price(symbol, d, close, fetched, *, open_=None, provider='yahoo'):
    return PriceDaily(symbol, d, Decimal(open_ or close), None, None, Decimal(close), None, None, provider,
                      'raw', 'observed_chain', fetched, CONS, 'evidence:fetched', fetched, fetched, False)


def retro_coverage(symbol, start, end, *, fetched=TODAY, provider='yahoo'):
    return CorpActionCoverage(symbol, start, end, provider, 'raw', 'current_version_retro', et(start, 9),
                              RESEARCH, 'assumption:known_before_ex_open@v1', fetched, fetched, True)


def retro_action(symbol, kind, ex, *, ratio=None, cash=None, fetched=TODAY, processed='same', provider='yahoo',
                 at=None):
    return CorpAction(symbol, kind, ex, provider, 'raw', 'current_version_retro', at or et(ex, 9), RESEARCH,
                      'assumption:known_before_ex_open@v1', fetched, fetched if processed == 'same' else processed,
                      True, split_ratio=None if ratio is None else Decimal(ratio),
                      cash_amount=None if cash is None else Decimal(cash))


def store_with_release(rid=1, code='US_CPI', period=date(2024, 1, 1)):
    store = PitStore()
    store.add_release(Release(rid, code, period))
    return store


# ------------------------------------------------------------------ predicate basics

def test_as_of_has_no_defaults_and_rejects_bad_arguments():
    store = PitStore()
    with pytest.raises(TypeError):
        store.as_of(TODAY, MR)
    with pytest.raises(PitIntegrityError):
        store.as_of(TODAY, 'market_reconstruction', STRICT)
    with pytest.raises(PitIntegrityError):
        store.as_of(datetime(2024, 1, 1), MR, STRICT)


def test_one_minute_before_release_has_no_actual():
    store = store_with_release()
    release = et(date(2024, 2, 13), 8, 30)
    store.add_value(value(1, 1, release, STRICT))
    assert store.as_of(release - timedelta(minutes=1), MR, STRICT).actual(1, 'CPIAUCSL') is None
    assert store.as_of(release, MR, STRICT).actual(1, 'CPIAUCSL').value == Decimal('100')


def test_same_day_second_version():
    store = store_with_release()
    d = date(2024, 2, 13)
    store.add_value(value(1, 1, et(d, 8, 30), STRICT))
    g = grade_publication(evidence_date=d, date_source=ALFRED)
    assert g.quality is CONS and g.at == et(d + timedelta(days=1))
    store.add_value(value(2, 1, g.at, g.quality, seq=2, kind='correction', vintage=d, v='101'))
    assert store.as_of(et(d, 8, 31), MR, CONS).latest_value(1, 'CPIAUCSL').value_version_id == 1
    for cutoff in (et(d, 8, 31), et(d, 23, 59, 59), et(d + timedelta(days=30))):
        assert store.as_of(cutoff, MR, STRICT).latest_value(1, 'CPIAUCSL').value_version_id == 1
    assert store.as_of(et(d, 23, 59, 59), MR, CONS).latest_value(1, 'CPIAUCSL').value_version_id == 1
    assert store.as_of(et(d + timedelta(days=1)), MR, CONS).latest_value(1, 'CPIAUCSL').value_version_id == 2


def test_upper_bound_is_next_local_midnight_across_dst():
    # 2024-11-03 is the fall-back day: next midnight ET is 05:00 UTC, not 04:00.
    assert grade_publication(evidence_date=date(2024, 11, 2), date_source=ALFRED).at == \
        datetime(2024, 11, 3, 4, tzinfo=timezone.utc)
    assert grade_publication(evidence_date=date(2024, 11, 3), date_source=ALFRED).at == \
        datetime(2024, 11, 4, 5, tzinfo=timezone.utc)


def test_unregistered_date_source_is_not_converted_and_goes_to_quarantine():
    release_level = DateEvidenceSource('fred_release_dates', 'release-level date', 'America/New_York', False,
                                       'u', 'test', TODAY)
    for source in (None, release_level):
        assert grade_publication(evidence_date=date(2024, 2, 13), date_source=source).quality is ANY
    snap = et(date(2024, 2, 13), 9, 2)
    g = grade_publication(evidence_date=date(2024, 2, 13), date_source=None, archive_snapshot_at=snap,
                          archive_basis='wayback:20240213140200')
    assert (g.quality, g.at) == (CONS, snap)
    store = store_with_release()
    store.add_value(value(1, 1, None, ANY, received=TODAY, backfilled=True))
    assert store.as_of(TODAY, MR, ANY).latest_value(1, 'CPIAUCSL') is None
    assert ('release_value', 1, 'no time evidence (unknown)') in store.quarantine()


def test_table_constraints_are_enforced_not_skipped():
    with pytest.raises(PitIntegrityError):
        value(1, 1, None, CONS)
    with pytest.raises(PitIntegrityError):
        value(1, 1, TODAY, ANY)
    with pytest.raises(PitIntegrityError):
        ScheduleVersion(1, 1, TODAY, 'released', None, TODAY, CONS, TODAY, TODAY, False)
    with pytest.raises(PitIntegrityError):
        ScheduleVersion(1, 1, TODAY, 'scheduled', TODAY, TODAY, CONS, TODAY, TODAY, False)
    with pytest.raises(PitIntegrityError):  # assumption basis with an evidence quality
        PriceDaily('SPY', date(2005, 1, 3), None, None, None, Decimal(1), None, None, 'yahoo', 'r',
                   'current_version_retro', TODAY, CONS, 'assumption:close_plus_4h@v1', TODAY, TODAY, True)
    with pytest.raises(PitIntegrityError):  # research assumption on an observed chain row
        PriceDaily('SPY', date(2005, 1, 3), None, None, None, Decimal(1), None, None, 'yahoo', 'r',
                   'observed_chain', TODAY, RESEARCH, 'assumption:close_plus_4h@v1', TODAY, TODAY, False)
    store = store_with_release()
    store.add_value(value(1, 1, TODAY, CONS))
    with pytest.raises(PitIntegrityError):  # append-only: same version key twice
        store.add_value(value(2, 1, TODAY, CONS))


# ------------------------------------------------------------------ schedules

def test_delay_before_and_after_announcement():
    cal = calendar(date(2025, 9, 1), date(2025, 10, 31))
    d, d1, d7 = date(2025, 10, 15), date(2025, 10, 14), date(2025, 10, 22)
    store = store_with_release()
    store.add_schedule(schedule(1, 1, et(d, 8, 30), et(date(2025, 1, 2), 12), CONS))
    store.add_schedule(schedule(2, 1, et(d7, 8, 30), et(d1, 10), CONS, status='delayed', supersedes=1))
    assert store.as_of(et(date(2025, 10, 13), 12), MR, CONS).schedule(1).planned_at == et(d, 8, 30)
    assert store.as_of(et(d1, 10, 1), MR, CONS).schedule(1).planned_at == et(d7, 8, 30)
    assert pre_release_sample(store, cal, 1, d, MR, CONS) == 'not_planned'
    assert pre_release_sample(store, cal, 1, d7, MR, CONS) == 'sampled'


def test_post_generation_delay_keeps_original_hint_and_window():
    cal = calendar(date(2025, 9, 1), date(2025, 10, 31))
    d, d7 = date(2025, 10, 15), date(2025, 10, 22)
    store = store_with_release()
    store.add_schedule(schedule(1, 1, et(d, 8, 30), et(date(2025, 1, 2), 12), CONS))
    original = pre_release_window(cal, d, 1)
    assert pre_release_sample(store, cal, 1, d, MR, CONS) == 'sampled'
    # Delay announced at 16:30 on D-1: after the 15:30 cutoff and after the C0 close.
    store.add_schedule(schedule(2, 1, et(d7, 8, 30), et(date(2025, 10, 14), 16, 30), CONS,
                                status='delayed', supersedes=1))
    assert pre_release_sample(store, cal, 1, d, MR, CONS) == 'sampled'
    assert pre_release_window(cal, d, 1) == original
    assert post_generation_delay(store, [1], 1, et(d7), MR, CONS) is True
    rescheduled = pre_release_window(cal, d7, 1)
    assert pre_release_sample(store, cal, 1, d7, MR, CONS) == 'sampled'
    assert rescheduled.target_start != original.target_start


def test_historical_schedule_found_only_today():
    cal = calendar(date(2010, 1, 1), date(2010, 3, 31))
    d = date(2010, 2, 17)
    store = store_with_release()
    store.add_schedule(schedule(1, 1, et(d, 8, 30), None, ANY, received=TODAY, backfilled=True))
    assert pre_release_sample(store, cal, 1, d, MR, CONS) == 'unreconstructable'
    assert pre_release_sample(store, cal, 1, d, MR, ANY) == 'unreconstructable'
    store.add_release(Release(2, 'US_CPI', date(2010, 2, 1)))
    d2 = date(2010, 3, 18)
    snapshot = et(date(2010, 1, 5), 11)
    store.add_schedule(schedule(2, 2, et(d2, 8, 30), snapshot, CONS, received=TODAY, backfilled=True))
    assert pre_release_sample(store, cal, 2, d2, MR, CONS) == 'sampled'
    assert store.as_of(snapshot - timedelta(seconds=1), MR, CONS).schedule(2) is None
    assert pre_release_sample(store, cal, 2, d2, SR, ANY) == 'unreconstructable'


# ------------------------------------------------------------------ post-release start

def test_date_only_release_shifts_post_task_and_not_pre_task():
    cal = calendar(date(2024, 1, 1), date(2024, 3, 29))
    d = date(2024, 2, 13)
    confirmed = store_with_release()
    confirmed.add_value(value(1, 1, et(d, 8, 30), STRICT))
    date_only = store_with_release()
    g = grade_publication(evidence_date=d, date_source=ALFRED)
    date_only.add_value(value(1, 1, g.at, g.quality, vintage=d))
    later = et(date(2024, 3, 1))
    w, _ = post_release_start(confirmed, cal, 1, 'CPIAUCSL', MR, CONS, later)
    assert w.target_start == et(d, 9, 30)
    w, _ = post_release_start(date_only, cal, 1, 'CPIAUCSL', MR, CONS, later)
    assert w.target_start == et(date(2024, 2, 14), 9, 30)
    w, reason = post_release_start(date_only, cal, 1, 'CPIAUCSL', MR, STRICT, later)
    assert w is None and reason.startswith('excluded')
    for store in (confirmed, date_only):
        store.add_schedule(schedule(1, 1, et(d, 8, 30), et(date(2023, 12, 1)), CONS))
        assert pre_release_sample(store, cal, 1, d, MR, CONS) == 'sampled'
    assert pre_release_window(cal, d, 1).target_start == et(date(2024, 2, 12), 16)


def test_fomc_statement_starts_next_open():
    cal = calendar(date(2024, 1, 1), date(2024, 2, 29))
    store = store_with_release(code='FOMC_STATEMENT', period=date(2024, 1, 31))
    store.add_value(value(1, 1, et(date(2024, 1, 31), 14), STRICT, series='DFEDTARU', v='5.5'))
    w, _ = post_release_start(store, cal, 1, 'DFEDTARU', MR, STRICT, et(date(2024, 2, 20)))
    assert w.target_start == et(date(2024, 2, 1), 9, 30)


# ------------------------------------------------------------------ previous values

def test_prior_as_known_and_prior_revised_here_differ():
    store = PitStore()
    store.add_release(Release(1, 'US_NFP', date(2024, 1, 1)))
    store.add_release(Release(2, 'US_NFP', date(2024, 2, 1)))
    feb_release = et(date(2024, 3, 8), 8, 30)
    store.add_value(value(1, 1, et(date(2024, 2, 2), 8, 30), STRICT, v='157700', series='PAYEMS'))
    store.add_value(value(2, 1, feb_release, STRICT, kind='revision', published_in=2, v='157533', series='PAYEMS'))
    store.add_value(value(3, 2, feb_release, STRICT, v='157808', series='PAYEMS'))
    view = store.as_of(feb_release, MR, STRICT)
    assert view.prior_as_known(1, 'PAYEMS', feb_release).value == Decimal('157700')
    assert view.prior_revised_here(1, 'PAYEMS', 2).value == Decimal('157533')


def test_two_candidates_at_same_instant_are_unrecoverable():
    store = PitStore()
    store.add_release(Release(1, 'US_NFP', date(2024, 1, 1)))
    store.add_release(Release(2, 'US_NFP', date(2024, 2, 1)))
    t = et(date(2024, 3, 8), 8, 30)
    store.add_value(value(1, 1, t, STRICT, kind='revision', published_in=2, v='1', series='PAYEMS'))
    store.add_value(value(2, 1, t, STRICT, seq=2, kind='revision', published_in=2, v='2', series='PAYEMS'))
    with pytest.raises(Unrecoverable) as exc:
        store.as_of(t, MR, STRICT).prior_revised_here(1, 'PAYEMS', 2)
    assert len(exc.value.candidates) == 2


# ------------------------------------------------------------------ news and links

def news(vid, nid, headline, seen, *, received=None, processed='same', backfilled=False):
    received = received or seen
    return NewsVersion(vid, nid, headline, seen, received, received if processed == 'same' else processed,
                       backfilled, 'sha')


def link(lid, observed, *, action='assert', retracts=None, source='rule', rule='kw', version=1,
         target_kind='release', target=1, news_id=10):
    return NewsLink(lid, news_id, target_kind, target, source, action, observed, observed, False,
                    rule_name=rule if source == 'rule' else None,
                    rule_version=version if source == 'rule' else None, retracts_link_version_id=retracts)


def test_late_edited_headline_and_late_link():
    t = et(date(2024, 2, 13), 9)
    store = PitStore()
    store.add_news_version(news(1, 10, 'CPI hotter than expected', t))
    store.add_news_version(news(2, 10, 'CPI in line, revised', t + timedelta(days=3)))
    store.add_links([link(1, t + timedelta(days=2))])
    window_end = t + timedelta(days=1)
    assert store.as_of(window_end, SR, CONS).headline(10) == 'CPI hotter than expected'
    assert store.as_of(t + timedelta(days=4), SR, CONS).headline(10) == 'CPI in line, revised'
    assert not store.as_of(window_end, SR, CONS).relation_holds(10, 'release', 1)
    assert store.as_of(t + timedelta(days=2), SR, CONS).relation_holds(10, 'release', 1)
    store.add_links([link(2, t + timedelta(days=5), action='retract', retracts=1)])
    assert not store.as_of(t + timedelta(days=6), SR, CONS).relation_holds(10, 'release', 1)
    # Links are not market facts: never visible in market reconstruction.
    assert not store.as_of(t + timedelta(days=2), MR, CONS).relation_holds(10, 'release', 1)
    # News market time is a fixed upper bound: invisible in the strict tier.
    assert store.as_of(t + timedelta(days=4), MR, STRICT).headline(10) is None


def test_cross_rule_version_retract_keeps_manual_assert():
    t = et(date(2024, 2, 13), 9)
    store = PitStore()
    store.add_links([link(1, t, version=1), link(2, t, source='manual')])
    v2 = t + timedelta(days=10)
    store.add_links([link(3, v2, action='retract', retracts=1, version=2)])
    assert store.as_of(v2 - timedelta(seconds=1), SR, CONS).relation_holds(10, 'release', 1)
    assert store.as_of(v2, SR, CONS).relation_holds(10, 'release', 1)  # manual assert remains
    only_rule = PitStore()
    only_rule.add_links([link(1, t, version=1)])
    only_rule.add_links([link(3, v2, action='retract', retracts=1, version=2)])
    assert only_rule.as_of(v2 - timedelta(seconds=1), SR, CONS).relation_holds(10, 'release', 1)
    assert not only_rule.as_of(v2, SR, CONS).relation_holds(10, 'release', 1)


def test_same_instant_change_is_order_independent_and_bad_retracts_rejected():
    t = et(date(2024, 2, 13), 9)
    v2 = t + timedelta(days=10)
    rows = [link(3, v2, action='retract', retracts=1, version=2),
            link(4, v2, version=2, target=2)]
    results = set()
    for order in permutations(rows):
        store = PitStore()
        store.add_links([link(1, t, version=1)])
        store.add_links(order)
        view = store.as_of(v2, SR, CONS)
        results.add((view.relation_holds(10, 'release', 1), view.relation_holds(10, 'release', 2)))
    assert results == {(False, True)}
    store = PitStore()
    store.add_links([link(1, t, version=1)])
    with pytest.raises(PitIntegrityError):  # other logical key
        store.add_links([link(5, v2, action='retract', retracts=1, target=2)])
    with pytest.raises(PitIntegrityError):  # observed before the target
        store.add_links([link(6, t - timedelta(seconds=1), action='retract', retracts=1)])
    with pytest.raises(PitIntegrityError):  # whole batch rejected, nothing written
        store.add_links([link(7, v2, version=2, target=3), link(8, v2, action='retract', retracts=99)])
    assert [r.link_version_id for r in store.links] == [1]
    store.add_links([link(9, v2, action='retract', retracts=1)])
    with pytest.raises(PitIntegrityError):  # an assert is retracted at most once
        store.add_links([link(10, v2, action='retract', retracts=1)])


def test_late_cluster_merge_does_not_change_history():
    t = et(date(2024, 2, 13), 9)
    store = PitStore()
    store.add_news_version(news(1, 10, 'a', t))
    store.add_news_version(news(2, 11, 'b', t))
    store.add_links([link(1, t), link(2, t, news_id=11)])
    store.clusters = {1: {10}, 2: {11}}

    def snapshot():
        view = store.as_of(t + timedelta(hours=1), SR, CONS)
        return (view.headline(10), view.headline(11), view.relation_holds(10, 'release', 1),
                view.relation_holds(11, 'release', 1))

    before = snapshot()
    store.merge_clusters(1, 2)
    assert snapshot() == before


def test_link_targets_event_symbol_or_both_and_never_none():
    t = et(date(2024, 2, 13), 9)
    store = PitStore()
    store.add_links([link(1, t, target_kind='release', target=1)])
    store.add_links([link(2, t, target_kind='symbol', target='SPY', news_id=11)])
    store.add_links([link(3, t, target_kind='release', target=1, news_id=12),
                     link(4, t, target_kind='symbol', target='SPY', news_id=12)])
    view = store.as_of(t, SR, CONS)
    assert view.relation_holds(12, 'release', 1) and view.relation_holds(12, 'symbol', 'SPY')
    with pytest.raises(PitIntegrityError):
        link(5, t, target=None)
    with pytest.raises(PitIntegrityError):  # retract across link tables
        store.add_links([link(6, t, action='retract', retracts=1, target_kind='symbol', target=1)])


# ------------------------------------------------------------------ system replay

def test_backfilled_rows_never_visible_in_system_replay():
    store = store_with_release()
    store.add_value(value(1, 1, et(date(2005, 2, 23), 8, 30), STRICT, received=TODAY, backfilled=True))
    assert store.as_of(TODAY + timedelta(days=1), SR, ANY).latest_value(1, 'CPIAUCSL') is None
    assert store.as_of(TODAY, MR, STRICT).latest_value(1, 'CPIAUCSL').value_version_id == 1


def test_live_run_and_system_replay_agree_on_the_later_time():
    received = et(date(2026, 12, 10), 8, 30, 5)
    vendor = et(date(2026, 12, 10), 8, 31)
    store = store_with_release()
    row = store.add_value(value(1, 1, et(date(2026, 12, 10), 8, 32), STRICT, received=received, vendor=vendor))
    assert available_at(row.timing, SR, STRICT) == et(date(2026, 12, 10), 8, 32)
    for now in (received, vendor, et(date(2026, 12, 10), 8, 31, 59), et(date(2026, 12, 10), 8, 32)):
        live = store.as_of(now, SR, STRICT).latest_value(1, 'CPIAUCSL')
        replay = store.as_of(now, SR, STRICT).latest_value(1, 'CPIAUCSL')
        assert live == replay
        assert (live is not None) == (now >= et(date(2026, 12, 10), 8, 32))
    # An upper-bound market time does not delay system replay: our receipt proves earlier.
    ub = store_with_release()
    ub_row = ub.add_value(value(1, 1, et(date(2026, 12, 11)), CONS, received=received))
    assert available_at(ub_row.timing, SR, CONS) == received
    # The quality requirement is the same in both modes.
    assert available_at(ub_row.timing, SR, STRICT) is None


def test_unprocessed_rows_are_invisible():
    store = store_with_release()
    t = et(date(2026, 12, 10), 8, 30)
    store.add_value(value(1, 1, t, STRICT, received=t, processed=None))
    assert store.as_of(t + timedelta(days=30), SR, ANY).latest_value(1, 'CPIAUCSL') is None
    store.add_schedule(schedule(1, 1, t, t - timedelta(days=60), CONS, processed=None))
    assert store.as_of(t, SR, ANY).schedule(1) is None


def test_unknown_rows_visible_in_system_replay_only_when_explicitly_asked():
    store = store_with_release()
    t = et(date(2026, 12, 10), 8, 31)
    store.add_value(value(1, 1, None, ANY, received=t))
    assert store.as_of(t, SR, RESEARCH).value_versions(1, 'CPIAUCSL') == []
    assert len(store.as_of(t, SR, ANY).value_versions(1, 'CPIAUCSL')) == 1
    assert store.as_of(t, MR, ANY).value_versions(1, 'CPIAUCSL') == []


# ------------------------------------------------------------------ prices

def test_historical_price_backfill():
    cal = calendar(date(2005, 1, 3), date(2005, 1, 31))
    store = PitStore()
    for i, d in enumerate([date(2005, 1, 3), date(2005, 1, 4), date(2005, 1, 5)]):
        store.add_price(retro_price('SPY', d, 120 + i))
    store.add_coverage(retro_coverage('SPY', date(2005, 1, 1), date(2005, 1, 31)))
    row = store.prices[0]
    assert row.fetched_at == TODAY and row.backfilled and row.market_available_quality is RESEARCH
    w = pre_release_window(cal, date(2005, 1, 4), 1)
    assert not window_label(store.as_of(et(date(2005, 1, 4), 19, 59), MR, RESEARCH), w, 'SPY', 'yahoo').mature
    label = window_label(store.as_of(et(date(2005, 1, 4), 20), MR, RESEARCH), w, 'SPY', 'yahoo')
    assert label.mature and isclose(label.total_return, log(121 / 120))
    assert not window_label(store.as_of(TODAY + timedelta(days=1), SR, ANY), w, 'SPY', 'yahoo').mature


def test_later_price_correction_does_not_reach_old_cutoffs():
    d = date(2026, 12, 1)
    f1, f2 = et(d, 16, 20), et(date(2026, 12, 3), 7)
    store = PitStore()
    store.add_price(observed_price('SPY', d, '600.00', f1))
    store.add_price(observed_price('SPY', d, '601.50', f2))
    for mode in (MR, SR):
        assert store.as_of(f1, mode, CONS).price('SPY', d, 'yahoo').close == Decimal('600.00')
        assert store.as_of(f2 - timedelta(seconds=1), mode, CONS).price('SPY', d, 'yahoo').close == Decimal('600.00')
        assert store.as_of(f2, mode, CONS).price('SPY', d, 'yahoo').close == Decimal('601.50')
    assert store.prices[1].market_available_at == f2


def test_conflicting_backfill_quarantines_the_day():
    d = date(2005, 1, 3)
    store = PitStore()
    store.add_price(retro_price('SPY', d, '120.30'))
    store.add_price(retro_price('SPY', d, '120.31', provider='alphavantage'))
    store.add_price(retro_price('SPY', date(2005, 1, 4), '121'))
    store.add_price(retro_price('SPY', date(2005, 1, 4), '121', provider='alphavantage'))
    view = store.as_of(TODAY, MR, RESEARCH)
    assert view.price('SPY', d, 'yahoo') is None and view.price('SPY', d, 'alphavantage') is None
    assert ('price_daily', ('SPY', d), 'backfilled versions with different values') in store.quarantine()
    agreed = view.price('SPY', date(2005, 1, 4), 'yahoo')
    assert agreed.market_available_quality is RESEARCH  # agreement does not upgrade quality


def test_two_for_one_split_has_zero_return():
    cal = calendar(date(2025, 6, 2), date(2025, 6, 30))
    c0, ex = date(2025, 6, 9), date(2025, 6, 10)
    w = pre_release_window(cal, ex, 1)
    later = et(date(2025, 6, 20))

    def build(split_at=None, coverage=True):
        store = PitStore()
        store.add_price(retro_price('XYZ', c0, 100))
        store.add_price(retro_price('XYZ', ex, 50))
        store.add_corp_action(retro_action('XYZ', 'split', ex, ratio=2, at=split_at))
        if coverage:
            store.add_coverage(retro_coverage('XYZ', date(2025, 6, 1), date(2025, 6, 30)))
        return store

    label = window_label(build().as_of(later, MR, RESEARCH), w, 'XYZ', 'yahoo')
    assert label.mature and label.total_return == 0 and label.price_return == 0
    assert not window_label(build(coverage=False).as_of(later, MR, RESEARCH), w, 'XYZ', 'yahoo').mature
    hidden = build(split_at=et(date(2025, 7, 1)))  # split listed in the snapshot but not yet visible
    assert not window_label(hidden.as_of(later, MR, RESEARCH), w, 'XYZ', 'yahoo').mature


def test_assumption_prices_invisible_in_strict_and_conservative_tiers():
    cal = calendar(date(2005, 1, 3), date(2005, 1, 31))
    store = PitStore()
    for i, d in enumerate([date(2005, 1, 3), date(2005, 1, 4)]):
        store.add_price(retro_price('SPY', d, 120 + i))
    store.add_coverage(retro_coverage('SPY', date(2005, 1, 1), date(2005, 1, 31)))
    w = pre_release_window(cal, date(2005, 1, 4), 1)
    for tier in (STRICT, CONS):
        view = store.as_of(TODAY, MR, tier)
        assert view.price('SPY', date(2005, 1, 3), 'yahoo') is None
        assert estimate_status([window_label(view, w, 'SPY', 'yahoo')]) == (NOT_ESTIMABLE, 0)
    assert estimate_status([window_label(store.as_of(TODAY, MR, RESEARCH), w, 'SPY', 'yahoo')]) == ('ok', 1)


def test_immature_labels_are_purged_from_training():
    cal = calendar(date(2006, 1, 2), date(2006, 2, 28))
    store = PitStore()
    for d in [s.date for s in cal.sessions]:
        store.add_price(retro_price('SPY', d, 125))
    store.add_coverage(retro_coverage('SPY', date(2006, 1, 1), date(2006, 2, 28)))
    test_cutoff = pre_release_window(cal, date(2006, 1, 20), 1).feature_cutoff
    samples = [pre_release_window(cal, date(2006, 1, 10), 5), pre_release_window(cal, date(2006, 1, 16), 5)]
    kept, purged = training_labels(store.as_of(test_cutoff, MR, RESEARCH), samples, 'SPY', 'yahoo')
    assert [w.end_session.date for w, _ in kept] == [date(2006, 1, 16)]  # synthetic calendar: no holidays
    assert [w.end_session.date for w, _ in purged] == [date(2006, 1, 20)]


def test_dividend_total_vs_price_return_and_missing_day():
    cal = calendar(date(2024, 3, 11), date(2024, 3, 29))
    store = PitStore()
    store.add_price(retro_price('SPY', date(2024, 3, 14), 515))
    store.add_price(retro_price('SPY', date(2024, 3, 15), 513.20))
    store.add_corp_action(retro_action('SPY', 'cash_dividend', date(2024, 3, 15), cash='1.80'))
    store.add_coverage(retro_coverage('SPY', date(2024, 3, 1), date(2024, 3, 29)))
    w = pre_release_window(cal, date(2024, 3, 15), 1)
    label = window_label(store.as_of(TODAY, MR, RESEARCH), w, 'SPY', 'yahoo')
    assert isclose(label.total_return, 0.0, abs_tol=1e-12)
    assert isclose(label.price_return, log(513.20 / 515))
    gap = pre_release_window(cal, date(2024, 3, 18), 1)  # no row for 03-18: not forward-filled
    missing = window_label(store.as_of(TODAY, MR, RESEARCH), gap, 'SPY', 'yahoo')
    assert not missing.mature and missing.missing_days == (date(2024, 3, 18),)


def test_dividend_on_post_release_start_day_is_not_in_window():
    cal = calendar(date(2024, 3, 11), date(2024, 3, 29))
    store = PitStore()
    store.add_price(retro_price('SPY', date(2024, 3, 15), 513.20, open_=514))
    store.add_corp_action(retro_action('SPY', 'cash_dividend', date(2024, 3, 15), cash='1.80'))
    store.add_coverage(retro_coverage('SPY', date(2024, 3, 1), date(2024, 3, 29)))
    store.add_release(Release(1, 'US_CPI', date(2024, 2, 1)))
    store.add_value(value(1, 1, et(date(2024, 3, 15), 8, 30), STRICT))
    w, _ = post_release_start(store, cal, 1, 'CPIAUCSL', MR, STRICT, TODAY)
    label = window_label(store.as_of(TODAY, MR, RESEARCH), w, 'SPY', 'yahoo')
    assert isclose(label.total_return, log(513.20 / 514)) and label.total_return == label.price_return


# ------------------------------------------------------------------ ledger timing

def test_late_generation():
    cal = calendar(date(2025, 3, 3), date(2025, 3, 31))
    w = pre_release_window(cal, date(2025, 3, 12), 1)
    assert w.feature_cutoff == et(date(2025, 3, 11), 15, 30)
    assert hint_timing(w.feature_cutoff, et(date(2025, 3, 11), 15, 31), w.target_start) == 'on_time'
    assert hint_timing(w.feature_cutoff, et(date(2025, 3, 11), 16, 0, 1), w.target_start) == 'missed'
    with pytest.raises(PitIntegrityError):
        hint_timing(w.feature_cutoff, et(date(2025, 3, 11), 15, 29), w.target_start)


def test_half_day_cutoff_is_thirty_minutes_before_early_close():
    cal = calendar(date(2025, 11, 24), date(2025, 12, 5), half_days={date(2025, 11, 28)})
    w = pre_release_window(cal, date(2025, 12, 1), 1)
    assert w.feature_cutoff == et(date(2025, 11, 28), 12, 30)
