"""Offline checks of the forward tables and digest v2. Fixture: a small synthetic forward
database (tests/fixtures/pit_forward_tables.json, loaded by tests/pit_forward_fixture.py); each
table has a passing case and failing cases made by editing a copy. No network, no database.
"""
import copy
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pit_forward_fixture as X                                           # noqa: E402

from forward import digest as D                                           # noqa: E402
from forward import verify as V                                           # noqa: E402

FIXTURE = json.loads(X.PATH.read_text())['tables']
TABLES = tuple(V.TABLES)


def tables():
    return copy.deepcopy(FIXTURE)


def check(t, calendar=X.CAL):
    return V.verify(t, calendar)


def errors(report, table, kind):
    return report['tables'][table]['errors'].get(kind, [])


def only(report, table, kind):
    """The report fails, and ``table`` has an error of ``kind``."""
    assert not report['ok']
    found = errors(report, table, kind)
    assert found, json.dumps(report['tables'][table]['errors'], indent=1)
    return found


def row(t, table, **match):
    return next(r for r in t[table] if all(r[k] == v for k, v in match.items()))


# ---------------------------------------------------------------- fixture

def test_fixture_is_its_own_dump():
    """The committed fixture reads back to typed rows that dump to the same bytes: digest v2
    values and the hash chain in it are pinned."""
    assert X.PATH.read_text() == V.dump(X.typed())


def test_fixture_passes_every_check_with_and_without_a_calendar():
    for calendar in (X.CAL, None):
        r = check(tables(), calendar)
        assert r['ok'], json.dumps(r, indent=1)
        assert r['runs'] == {'checked': 5, 'unchecked': 1, 'errors': []}
        assert {t: r['tables'][t]['rows'] for t in TABLES} == {
            'price_daily': 5, 'corp_action': 1, 'corp_action_coverage': 2, 'release': 4,
            'release_schedule_version': 3, 'release_value': 3, 'consensus_snapshot': 1, 'expectation_observation': 0,
            'expectation_quantity': 0, 'expectation_freeze': 0,
            'forward_fetch_run': 6}


def test_typed_rows_and_their_json_dump_give_the_same_report():
    typed = X.typed()
    assert check(typed) == check(V.load(V.dump(typed)))


# ---------------------------------------------------------------- price_daily

def test_price_daily_schema_type_column_and_forward_row_errors():
    t = tables()
    t['price_daily'][0]['close'] = 100.0
    del t['price_daily'][1]['raw_sha256']
    t['price_daily'][2]['backfilled'] = True
    t['price_daily'][3]['fetched_at'] = '2026-11-06T02:00:00'
    found = only(check(t), 'price_daily', 'schema')
    assert any('float' in e for e in found)
    assert any('missing columns' in e for e in found)
    assert any('not a forward row' in e for e in found)
    assert any('without a time zone' in e for e in found)


def test_price_daily_values_sha256_must_match_ohlcv():
    t = tables()
    t['price_daily'][0]['close'] = '99'
    assert any('values_sha256' in e for e in only(check(t), 'price_daily', 'schema'))


def test_price_daily_duplicate_key_and_repeated_version():
    t = tables()
    t['price_daily'].append(dict(t['price_daily'][0]))
    assert any('duplicate' in e for e in only(check(t), 'price_daily', 'unique'))
    t = tables()
    again = dict(t['price_daily'][0], fetched_at='2026-11-06T02:00:00+00:00',
                 market_available_at='2026-11-06T02:00:00+00:00', processed_at='2026-11-06T02:00:00+00:00')
    t['price_daily'].append(again)
    assert any('repeats the previous one' in e for e in only(check(t), 'price_daily', 'unique'))


def test_price_daily_session_not_final_and_processed_before_fetch():
    t = tables()
    r = t['price_daily'][2]                                 # 2026-11-04, fetched 21:00 ET that day
    assert r['trade_date'] == '2026-11-04'
    for k in ('fetched_at', 'market_available_at'):
        r[k] = '2026-11-04T21:30:00+00:00'                  # 16:30 ET: before close + 4 h
    t['price_daily'][0]['processed_at'] = '2026-11-01T00:00:00+00:00'
    found = only(check(t), 'price_daily', 'time')
    assert any('not final at the fetch' in e for e in found)
    assert any('processed_at before fetched_at' in e for e in found)
    # With no calendar the 13:00 ET + 4 h bound still catches a fetch at 16:30 ET.
    assert any('not final' in e for e in errors(check(t, None), 'price_daily', 'time'))


def test_price_daily_null_rate_ceiling():
    t = tables()
    t['price_daily'][0]['volume'] = None                    # 1 of 5 rows = 20% > 5%
    found = only(check(t), 'price_daily', 'null_rate')
    assert found == ['volume: 20.00% NULL, ceiling 5.00%']
    r = check(t, X.CAL)
    assert r['tables']['price_daily']['null_rates']['volume'] == 0.2
    assert check(tables(), X.CAL)['tables']['price_daily']['null_rates']['volume'] == 0.0


# ---------------------------------------------------------------- corp_action / coverage

def test_corp_action_values_must_fit_the_type_and_ex_date_not_after_the_fetch():
    t = tables()
    t['corp_action'][0]['split_ratio'] = '2'
    assert any('do not fit the action type' in e for e in only(check(t), 'corp_action', 'schema'))
    t = tables()
    t['corp_action'][0]['action_type'] = 'merger'
    assert any("not in ['split', 'cash_dividend']" in e for e in only(check(t), 'corp_action', 'schema'))
    t = tables()
    t['corp_action'][0]['ex_date'] = '2026-11-20'
    assert any('ex-date after the fetch day' in e for e in only(check(t), 'corp_action', 'time'))


def test_corp_action_coverage_range_and_key():
    t = tables()
    t['corp_action_coverage'][0]['covers_from'] = '2026-11-05'
    assert any('covers_from after covers_to' in e for e in only(check(t), 'corp_action_coverage', 'schema'))
    t = tables()
    t['corp_action_coverage'].append(dict(t['corp_action_coverage'][0]))
    assert any('duplicate' in e for e in only(check(t), 'corp_action_coverage', 'unique'))
    t = tables()
    t['corp_action_coverage'][0]['covers_to'] = '2026-11-05'          # fetched the evening of 11-04
    assert any('not final' in e for e in only(check(t), 'corp_action_coverage', 'time'))


# ---------------------------------------------------------------- macro tables

def test_release_keys_and_dangling_ids():
    t = tables()
    t['release'].append(dict(t['release'][0], release_id=99))
    assert any('duplicate' in e for e in only(check(t), 'release', 'unique'))
    t = tables()
    t['release'] = [r for r in t['release'] if r['release_id'] != 1]   # US_CPI 2026-11
    r = check(t)
    assert any('not in pit.release' in e for e in errors(r, 'release_schedule_version', 'schema'))
    assert any('not in pit.release' in e for e in errors(r, 'consensus_snapshot', 'schema'))


def test_release_schedule_version_future_date_supersedes_and_null_rate():
    t = tables()
    row(t, 'release_schedule_version', schedule_version_id=1)['scheduled_at'] = '2026-11-15T13:30:00+00:00'
    assert any('not after the fetch' in e for e in only(check(t), 'release_schedule_version', 'time'))
    t = tables()
    row(t, 'release_schedule_version', schedule_version_id=3)['supersedes'] = None
    found = only(check(t), 'release_schedule_version', 'time')
    assert any('the previous version of its key is 1' in e for e in found)
    assert any('delayed but not later' in e for e in found)
    t = tables()
    row(t, 'release_schedule_version', schedule_version_id=2)['evidence_url'] = None
    assert only(check(t), 'release_schedule_version', 'null_rate') == [
        'evidence_url: 33.33% NULL, ceiling 0.00%']
    t = tables()
    row(t, 'release_schedule_version', schedule_version_id=2)['scheduled_at'] = '2027-01-27T19:00:00+00:00'
    assert any('NULL iff cancelled' in e for e in only(check(t), 'release_schedule_version', 'schema'))


def test_release_value_seq_correction_and_vintage_after_fetch():
    t = tables()
    row(t, 'release_value', value_version_id=3)['print_kind'] = 'first_print'
    assert any('correction iff' in e for e in only(check(t), 'release_value', 'schema'))
    t = tables()
    row(t, 'release_value', value_version_id=3)['seq_in_vintage'] = 3
    assert any('is not 1..n' in e for e in only(check(t), 'release_value', 'unique'))
    t = tables()
    for r in t['release_value']:
        r['vintage_date'] = '2026-11-20'
    assert any('after the fetch day' in e for e in only(check(t), 'release_value', 'time'))


def test_consensus_snapshot_frozen_at_fetch_and_no_repeated_forecast():
    t = tables()
    t['consensus_snapshot'][0]['frozen_at'] = '2026-11-15T00:00:00+00:00'
    assert any('frozen_at is not the fetch time' in e for e in only(check(t), 'consensus_snapshot', 'time'))
    t = tables()
    t['consensus_snapshot'].append(dict(t['consensus_snapshot'][0], frozen_at='2026-11-16T01:31:00.5+00:00',
                                        received_at='2026-11-16T01:31:00.5+00:00'))
    assert any('repeats the previous one' in e for e in only(check(t), 'consensus_snapshot', 'unique'))


# ---------------------------------------------------------------- forward_fetch_run and digests

def test_fetch_run_chain_edit_fork_and_finish_order():
    t = tables()
    t['forward_fetch_run'][1]['payload']['failures'] = {'SPY': 'edited'}
    assert any('row_hash does not match' in e for e in only(check(t), 'forward_fetch_run', 'time'))
    t = tables()
    t['forward_fetch_run'][2]['prev_hash'] = t['forward_fetch_run'][1]['prev_hash']
    assert any('duplicate' in e for e in only(check(t), 'forward_fetch_run', 'unique'))
    t = tables()
    t['forward_fetch_run'][5]['finished_at'] = '2026-11-01T00:00:00+00:00'
    found = only(check(t), 'forward_fetch_run', 'time')
    assert any('finished before run 5' in e for e in found)
    assert any('started after it finished' in e for e in found)


def test_a_changed_row_no_longer_matches_the_run_digest():
    t = tables()
    r = row(t, 'release_value', value_version_id=3)
    r['value'] = '150151'
    report = check(t)
    assert report['tables']['release_value']['error_count'] == 0     # well formed; only the digest catches it
    assert [e for e in report['runs']['errors'] if e.startswith('run 5 (macro_fred_fomc): rows_v2')]


def test_rows_outside_every_run_window_or_in_a_failed_run():
    t = tables()
    extra = dict(row(t, 'consensus_snapshot'), forecast='0.2', frozen_at='2026-11-18T00:00:00+00:00',
                 received_at='2026-11-18T00:00:00+00:00')
    t['consensus_snapshot'].append(extra)
    assert any('in no nowcast_clevelandfed run windows' in e for e in check(t)['runs']['errors'])
    t = tables()
    at = t['forward_fetch_run'][5]['started_at']
    t['consensus_snapshot'].append(dict(row(t, 'consensus_snapshot'), forecast='0.2', frozen_at=at, received_at=at))
    assert any('run 6: failure record with 1 rows' in e for e in check(t)['runs']['errors'])


# ---------------------------------------------------------------- digest v2

def test_digest_v2_is_order_free_and_ignores_spelling_and_zone():
    view = D.view_rows({k: V.coerce(k, v, []) for k, v in FIXTURE.items()})
    a = D.rows_digest(view)
    shuffled = {k: list(reversed(v)) for k, v in reversed(list(view.items()))}
    assert D.rows_digest(shuffled) == a
    respelled = copy.deepcopy(view)
    p = respelled['price_daily'][0]
    p['close'] = Decimal('100.000')
    p['fetched_at'] = p['fetched_at'].astimezone(timezone(timedelta(hours=-5)))
    assert D.rows_digest(respelled) == a
    assert a.startswith('v2:') and len(a) == 67


def test_digest_v2_covers_columns_v1_left_out():
    first = X.typed()
    view = D.view_rows(first)
    base = D.rows_digest(view)
    for table, column, value in (('price_daily', 'adj_close', Decimal('1')), ('price_daily', 'provider', 'other'),
                                 ('price_daily', 'market_available_basis', 'x'),
                                 ('release_value', 'evidence_url', 'https://elsewhere'),
                                 ('release_schedule_version', 'status', 'delayed')):
        changed = copy.deepcopy(view)
        changed[table][0][column] = value
        assert D.rows_digest(changed) != base, (table, column)
    # processed_at and surrogate ids are not part of the digest.
    changed = copy.deepcopy(view)
    changed['price_daily'][0]['processed_at'] = None
    changed['release_value'][0]['value_version_id'] = 42
    assert D.rows_digest(changed) == base


def test_digest_v2_of_nothing_differs_from_v1_and_needs_every_view_column():
    v1_of_nothing = sha256(b'').hexdigest()     # prices.rows_digest([]) in the collectors
    assert D.rows_digest({}) != 'v2:' + v1_of_nothing
    with pytest.raises(KeyError):
        D.rows_digest({'price_daily': [{'symbol': 'SPY'}]})


# ---------------------------------------------------------------- script

def _script(*args):
    return subprocess.run([sys.executable, str(HERE.parent / 'verify_cli.py'), *args],
                          capture_output=True, text=True, timeout=60)


def test_verify_script_passes_the_fixture_and_fails_a_broken_copy(tmp_path):
    ok = _script('--tables-json', str(X.PATH))
    assert ok.returncode == 0, ok.stderr
    assert json.loads(ok.stdout)['ok'] is True
    t = tables()
    t['price_daily'][0]['close'] = '99'
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({'tables': t}))
    out = _script('--tables-json', str(bad))
    assert out.returncode == 1
    assert json.loads(out.stdout)['tables']['price_daily']['errors']['schema']
