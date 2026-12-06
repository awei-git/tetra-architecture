"""PostgreSQL acceptance for pit/schema/pit_v1.sql and pit/pg_source.py against a disposable database.

The database comes from the ``pg_database`` fixture in the root conftest.py: CI's server when
TETRA_TEST_POSTGRES_SOCKET is set, otherwise a throwaway local cluster, and a skip when no
PostgreSQL server binary is installed.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import subprocess
from pathlib import Path

import pytest

sqlalchemy = pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402

from pit.pg_source import apply_schema, load_store  # noqa: E402
from pit.pit_store import ET, Mode, Quality, values_sha256  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TODAY = datetime(2026, 11, 10, 15, tzinfo=timezone.utc)


@pytest.fixture()
def engine(pg_database):
    """A fresh database (root conftest.py) with pit_v1.sql applied twice: the DDL is idempotent."""
    _url, engine = pg_database
    with engine.begin() as connection:
        apply_schema(connection)
    with engine.begin() as connection:
        apply_schema(connection)
    yield engine


def rejected(engine, sql, **params):
    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            connection.execute(text(sql), params)


def seed(connection):
    connection.execute(text("INSERT INTO pit.release (release_id, event_code, reference_period) "
                            "VALUES (1, 'US_CPI', '2024-01-01')"))
    first = datetime(2024, 2, 13, 8, 30, tzinfo=ET)
    nxt = datetime(2024, 2, 14, tzinfo=ET)
    insert = text("INSERT INTO pit.release_value (value_version_id, release_id, published_in_release_id, "
                  "series_id, vintage_date, seq_in_vintage, value, print_kind, market_available_at, "
                  "market_available_quality, received_at, processed_at, backfilled) VALUES "
                  "(:id, 1, 1, 'CPIAUCSL', '2024-02-13', :seq, :v, :kind, :at, :q, :now, :now, true)")
    connection.execute(insert, dict(id=1, seq=1, v=100, kind='first_print', at=first, q='confirmed', now=TODAY))
    connection.execute(insert, dict(id=2, seq=2, v=101, kind='correction', at=nxt, q='upper_bound', now=TODAY))


def test_round_trip_through_the_shared_predicate(engine):
    with engine.begin() as connection:
        seed(connection)
        connection.execute(text(
            "INSERT INTO pit.price_daily (symbol, trade_date, close, provider, raw_sha256, values_sha256, "
            "version_scope, market_available_at, market_available_quality, market_available_basis, "
            "fetched_at, processed_at, backfilled) VALUES ('SPY', '2005-01-03', 120.30, 'yahoo', 'raw', :h, "
            "'current_version_retro', :at, 'research_assumption', 'assumption:close_plus_4h@v1', :now, :now, true)"),
            dict(h=values_sha256(None, None, None, Decimal('120.30'), None),
                 at=datetime(2005, 1, 3, 20, tzinfo=ET), now=TODAY))
    with engine.connect() as connection:
        store = load_store(connection)
    late = datetime(2024, 2, 13, 23, 59, 59, tzinfo=ET)
    assert store.as_of(late, Mode.MARKET_RECONSTRUCTION, Quality.UPPER_BOUND).latest_value(1, 'CPIAUCSL').value == 100
    assert store.as_of(late + timedelta(seconds=1), Mode.MARKET_RECONSTRUCTION,
                       Quality.UPPER_BOUND).latest_value(1, 'CPIAUCSL').value == 101
    assert store.as_of(TODAY, Mode.SYSTEM_REPLAY, Quality.UNKNOWN).latest_value(1, 'CPIAUCSL') is None
    assert store.as_of(TODAY, Mode.MARKET_RECONSTRUCTION, Quality.UPPER_BOUND).price('SPY', date(2005, 1, 3), 'yahoo') is None
    assert store.as_of(TODAY, Mode.MARKET_RECONSTRUCTION,
                       Quality.RESEARCH_ASSUMPTION).price('SPY', date(2005, 1, 3), 'yahoo').close == Decimal('120.30')


def test_check_constraints(engine):
    with engine.begin() as connection:
        seed(connection)
    rejected(engine, "INSERT INTO pit.release_schedule_version (release_id, scheduled_at, status, public_from, "
                     "public_from_quality, received_at, backfilled) VALUES (1, now(), 'released', now(), "
                     "'upper_bound', now(), false)")
    rejected(engine, "INSERT INTO pit.release_schedule_version (release_id, scheduled_at, status, public_from, "
                     "public_from_quality, received_at, backfilled) VALUES (1, now(), 'scheduled', now(), "
                     "'unknown', now(), false)")
    rejected(engine, "INSERT INTO pit.release_value (release_id, published_in_release_id, series_id, vintage_date, "
                     "seq_in_vintage, value, print_kind, market_available_at, market_available_quality, "
                     "received_at, backfilled) VALUES (1, 1, 'CPIAUCSL', '2024-03-12', 1, 1, 'first_print', NULL, "
                     "'upper_bound', now(), false)")
    rejected(engine, "INSERT INTO pit.price_daily (symbol, trade_date, provider, raw_sha256, values_sha256, "
                     "version_scope, market_available_at, market_available_quality, market_available_basis, "
                     "fetched_at, backfilled) VALUES ('SPY', '2005-01-03', 'yahoo', 'r', 'h', 'observed_chain', "
                     "now(), 'research_assumption', 'assumption:close_plus_4h@v1', now(), false)")
    rejected(engine, "INSERT INTO pit.hint_ledger (feature_cutoff, generated_at, target_start, timing_status, "
                     "replay_mode, min_quality, task, schedule_version_ids, protocol_id, code_commit, "
                     "data_snapshot, output, row_hash) VALUES (now(), now(), now() - interval '1 minute', "
                     "'on_time', 'system_replay', 'upper_bound', 'pre_release', '{}', 'p', 'c', 'd', '{}', 'h')")


def test_append_only(engine):
    with engine.begin() as connection:
        seed(connection)
        connection.execute(text(
            "INSERT INTO pit.release_value (value_version_id, release_id, published_in_release_id, series_id, "
            "vintage_date, seq_in_vintage, value, print_kind, market_available_at, market_available_quality, "
            "received_at, backfilled) VALUES (3, 1, 1, 'CPILFESL', '2024-02-13', 1, 5, 'first_print', now(), "
            "'upper_bound', now(), false)"))
    rejected(engine, "UPDATE pit.release_value SET value = 99 WHERE value_version_id = 1")
    rejected(engine, "DELETE FROM pit.release_value WHERE value_version_id = 1")
    rejected(engine, "UPDATE pit.release SET event_code = 'X' WHERE release_id = 1")
    rejected(engine, "UPDATE pit.release_value SET processed_at = now(), value = 6 WHERE value_version_id = 3")
    with engine.begin() as connection:
        connection.execute(text("UPDATE pit.release_value SET processed_at = now() WHERE value_version_id = 3"))
    rejected(engine, "UPDATE pit.release_value SET processed_at = now() WHERE value_version_id = 3")


def test_retract_rules(engine):
    with engine.begin() as connection:
        seed(connection)
        connection.execute(text("INSERT INTO pit.release (release_id, event_code, reference_period) "
                                "VALUES (2, 'US_CPI', '2024-02-01')"))
        connection.execute(text("INSERT INTO pit.news_item (news_id, provider, external_id, url) "
                                "VALUES (10, 'gdelt_raw', 'a', 'https://example.org/a')"))
        connection.execute(text(
            "INSERT INTO pit.news_release_link (link_version_id, news_id, release_id, source_kind, rule_name, "
            "rule_version, action, observed_at, processed_at, backfilled) VALUES "
            "(1, 10, 1, 'rule', 'kw', 1, 'assert', '2024-02-13 15:00Z', '2024-02-13 15:00Z', false), "
            "(2, 10, 2, 'manual', NULL, NULL, 'assert', '2024-02-13 15:00Z', '2024-02-13 15:00Z', false)"))
        connection.execute(text(
            "INSERT INTO pit.news_symbol_link (link_version_id, news_id, symbol, source_kind, action, observed_at, "
            "processed_at, backfilled) VALUES (1, 10, 'SPY', 'manual', 'assert', '2024-02-13 15:00Z', "
            "'2024-02-13 15:00Z', false)"))
    retract = ("INSERT INTO pit.news_release_link (news_id, release_id, source_kind, rule_name, rule_version, "
               "action, retracts_link_version_id, observed_at, processed_at, backfilled) VALUES "
               "(10, :rid, 'rule', 'kw', 2, 'retract', :target, :at, :at, false)")
    rejected(engine, retract, rid=2, target=1, at=TODAY)                                    # other key
    rejected(engine, retract, rid=1, target=1, at=datetime(2024, 2, 13, 14, tzinfo=timezone.utc))  # earlier
    rejected(engine, "INSERT INTO pit.news_release_link (news_id, release_id, source_kind, action, observed_at, "
                     "backfilled) VALUES (10, NULL, 'manual', 'assert', now(), false)")    # no target
    with engine.begin() as connection:
        connection.execute(text(retract), dict(rid=1, target=1, at=TODAY))
    rejected(engine, retract, rid=1, target=1, at=TODAY)                                    # twice
    with engine.connect() as connection:
        store = load_store(connection)
    view = store.as_of(TODAY, Mode.SYSTEM_REPLAY, Quality.UPPER_BOUND)
    assert not view.relation_holds(10, 'release', 1)
    assert view.relation_holds(10, 'release', 2)
    assert view.relation_holds(10, 'symbol', 'SPY')


def test_quarantine_table_upgrade_keeps_legacy_rows_and_accepts_narrowing(engine):
    """A table created before per-field quarantine (primary key without fields) is upgraded in place by
    apply_schema: legacy rows load as whole-row, a later record of the same finding with
    fields is accepted and narrows it, and fields are checked."""
    reason = 'weekly 2024-01-08..2024-01-12: open differ (yahoo vs alphavantage)'
    t0 = datetime(2026, 11, 10, tzinfo=timezone.utc)
    with engine.begin() as connection:
        connection.execute(text('DROP TABLE pit.backfill_quarantine'))
        connection.execute(text(
            "CREATE TABLE pit.backfill_quarantine (symbol text NOT NULL, trade_date date NOT NULL, "
            "kind text NOT NULL CHECK (kind IN ('price', 'corp_action')), reason text NOT NULL CHECK (reason <> ''), "
            "evidence_sha256 text[] NOT NULL, recorded_at timestamptz NOT NULL, "
            "PRIMARY KEY (symbol, trade_date, kind, reason))"))
        connection.execute(text("INSERT INTO pit.backfill_quarantine VALUES ('SPY', '2024-01-10', 'price', :r, "
                                "'{y}', :t)"), {'r': reason, 't': t0})
        apply_schema(connection)
        apply_schema(connection)        # idempotent
    with engine.connect() as connection:
        (legacy,) = load_store(connection).backfill_quarantine
    assert legacy.fields is None and legacy.covers == frozenset(('open', 'high', 'low', 'close'))
    with engine.begin() as connection:
        sql = ("INSERT INTO pit.backfill_quarantine (symbol, trade_date, kind, reason, evidence_sha256, recorded_at, "
               "fields) VALUES ('SPY', '2024-01-10', 'price', :r, '{y}', :t, :f) ON CONFLICT DO NOTHING")
        assert connection.execute(text(sql), {'r': reason, 't': t0 + timedelta(days=1), 'f': ['open']}).rowcount == 1
        assert connection.execute(text(sql), {'r': reason, 't': t0 + timedelta(days=2), 'f': ['open']}).rowcount == 0
    with engine.connect() as connection:
        store = load_store(connection)
    assert store.price_quarantine() == {('SPY', date(2024, 1, 10)): frozenset(('open',))}
    rejected(engine, "INSERT INTO pit.backfill_quarantine VALUES ('SPY', '2024-01-11', 'price', 'x', '{}', now(), "
                     "'{volume}')")
    rejected(engine, "INSERT INTO pit.backfill_quarantine VALUES ('SPY', '2024-01-11', 'price', 'x', '{}', now(), '{}')")
    rejected(engine, "INSERT INTO pit.backfill_quarantine VALUES ('SPY', '2024-01-11', 'corp_action', 'x', '{}', "
                     "now(), '{close}')")
    rejected(engine, "UPDATE pit.backfill_quarantine SET fields = NULL")


def test_fetch_run_chain_verifies_refuses_edits_and_cannot_fork(engine):
    """Run records chain under the table lock, verify end to end and against an anchor, refuse
    UPDATE and DELETE, and cannot start a second genesis or fork an existing head."""
    from pit.pg_source import append_fetch_run, fetch_run_heads, lock_fetch_runs, verify_fetch_runs

    t1 = TODAY
    with engine.begin() as connection:
        lock_fetch_runs(connection)
        run1 = append_fetch_run(connection, 'prices_daily_yahoo', t1, t1 + timedelta(seconds=3),
                                {'inserted': {'price_daily': 4}, 'requests': [
                                    {'symbol': 'SPY', 'status': 200, 'fetched_at': t1}]})
    t2 = t1 + timedelta(days=1)
    with engine.begin() as connection:
        lock_fetch_runs(connection)
        run2 = append_fetch_run(connection, 'macro_fred_fomc', t2, t2, {'inserted': {}, 'failures': {}})
    with engine.connect() as connection:
        assert verify_fetch_runs(connection) is None
        assert verify_fetch_runs(connection, anchor=(0, run1[1])) is None
        assert verify_fetch_runs(connection, anchor=(1, run1[1])).startswith('anchor')
        prev2 = connection.execute(text('SELECT prev_hash FROM pit.forward_fetch_run WHERE run_id = :r'),
                                   dict(r=run2[0])).scalar()
        heads = fetch_run_heads(connection)
    assert prev2 == run1[1]
    assert heads == [(run1[0], 'prices_daily_yahoo', run1[1]), (run2[0], 'macro_fred_fomc', run2[1])]

    rejected(engine, "UPDATE pit.forward_fetch_run SET payload = '{}'")
    rejected(engine, "DELETE FROM pit.forward_fetch_run")
    rejected(engine, "INSERT INTO pit.forward_fetch_run (job, started_at, finished_at, payload, prev_hash, row_hash) "
                     "VALUES ('x', now(), now(), '{}', NULL, 'second-genesis')")
    rejected(engine, "INSERT INTO pit.forward_fetch_run (job, started_at, finished_at, payload, prev_hash, row_hash) "
                     "VALUES ('x', now(), now(), '{}', :p, 'fork')", p=run1[1])


def test_forward_anchor_script_appends_heads_and_refuses_a_mismatch(engine, tmp_path):
    """forward/anchor_cli.py over PostgreSQL commits one line per new head, adds nothing
    when the head is unchanged, and refuses (exit 2, nothing appended) when an anchor no longer
    matches the chain or heads.jsonl was edited outside git."""
    import json
    import subprocess
    import sys
    from pit.pg_source import append_fetch_run, lock_fetch_runs

    script = ROOT / 'forward' / 'anchor_cli.py'
    url = engine.url.render_as_string(hide_password=False)
    repo = tmp_path / 'anchors'

    def anchor(*extra):
        return subprocess.run([sys.executable, str(script), '--pg-url', url, '--repo', str(repo), *extra],
                              capture_output=True, text=True, timeout=60, cwd=ROOT)

    def append(n):
        with engine.begin() as connection:
            lock_fetch_runs(connection)
            return append_fetch_run(connection, 'prices_daily_yahoo', TODAY, TODAY, {'n': n})

    def lines():
        return [json.loads(x) for x in (repo / 'heads.jsonl').read_text().splitlines()]

    def commits():
        return int(subprocess.run(['git', '-C', str(repo), 'rev-list', '--count', 'HEAD'], capture_output=True,
                                  text=True, check=True).stdout)

    with engine.begin() as connection:                         # a database the fetch has not touched yet
        connection.execute(text('DROP TABLE pit.expectation_freeze, pit.expectation_observation, '
                                'pit.forward_fetch_run'))
    assert anchor('--check').returncode == 0                 # no repository, no table
    assert anchor().returncode == 0 and not (repo / 'heads.jsonl').exists()
    with engine.begin() as connection:
        apply_schema(connection)
    assert anchor().returncode == 0 and not (repo / 'heads.jsonl').exists()   # no runs yet
    run1, run2 = append(1), append(2)
    assert anchor().returncode == 0
    assert [(a['position'], a['run_id'], a['row_hash']) for a in lines()] == [(1, run2[0], run2[1])]
    assert commits() == 1
    out = anchor()
    assert out.returncode == 0 and 'unchanged' in out.stdout and commits() == 1
    run3 = append(3)
    assert anchor().returncode == 0 and lines()[-1]['row_hash'] == run3[1] and commits() == 2
    assert anchor('--check').returncode == 0

    good = (repo / 'heads.jsonl').read_text()
    (repo / 'heads.jsonl').write_text(good + '{}\n')
    assert anchor('--check').returncode == 2                 # edited outside git
    forged = good.replace(run2[1], run1[1])
    (repo / 'heads.jsonl').write_text(forged)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@invalid', 'commit', '-qam',
                    'forged'], check=True)
    append(4)
    out = anchor()
    assert out.returncode == 2 and 'differs from the anchored head' in out.stderr
    assert (repo / 'heads.jsonl').read_text() == forged      # nothing appended
