"""PostgreSQL side of the point-in-time store: apply schema/pit_v1.sql, load it into a PitStore,
append rows, and keep the forward fetch-run hash chain.

Reads go through the same row constructors and predicate as the replay tests, so a row
that breaks a constraint raises PitIntegrityError on load instead of being skipped.

The writers for the forward macro, expectation and freeze tables live with their collectors,
which are not part of this repository; the schema still defines those tables.
"""
from pathlib import Path

from sqlalchemy import text

from .pit_store import (
    BackfillQuarantine, CorpAction, CorpActionCoverage, DateEvidenceSource, NewsLink, NewsVersion, PitStore,
    PriceDaily, Quality, Release, ReleaseValue, ScheduleVersion,
)

SCHEMA_SQL = Path(__file__).resolve().parent / 'schema' / 'pit_v1.sql'


def apply_schema(connection):
    """Apply schema/pit_v1.sql (idempotent) through a DBAPI cursor: the file has DO blocks."""
    raw = connection.connection.driver_connection
    with raw.cursor() as cursor:
        cursor.execute(SCHEMA_SQL.read_text())


def _rows(connection, sql):
    return [dict(r) for r in connection.execute(text(sql)).mappings()]


def _q(row, column):
    row[column] = Quality(row[column])
    return row


def load_date_sources(connection):
    return {r['source_code']: DateEvidenceSource(**r)
            for r in _rows(connection, 'SELECT * FROM pit.date_evidence_source')}


def load_store(connection):
    store = PitStore()
    for r in _rows(connection, 'SELECT * FROM pit.release ORDER BY release_id'):
        store.add_release(Release(**r))
    for r in _rows(connection, 'SELECT * FROM pit.release_schedule_version ORDER BY schedule_version_id'):
        store.add_schedule(ScheduleVersion(**_q(r, 'public_from_quality')))
    for r in _rows(connection, 'SELECT * FROM pit.release_value ORDER BY value_version_id'):
        store.add_value(ReleaseValue(**_q(r, 'market_available_quality')))
    for r in _rows(connection, 'SELECT news_version_id, news_id, headline, first_seen_at, received_at, '
                               'processed_at, backfilled, raw_sha256, published_at '
                               'FROM pit.news_item_version ORDER BY news_version_id'):
        store.add_news_version(NewsVersion(**r))
    links = []
    for kind, table, column in (('release', 'news_release_link', 'release_id'),
                                ('symbol', 'news_symbol_link', 'symbol')):
        for r in _rows(connection, f'SELECT * FROM pit.{table} ORDER BY link_version_id'):
            r['target_kind'], r['target'] = kind, r.pop(column)
            links.append(NewsLink(**r))
    store.add_links(sorted(links, key=lambda l: (l.observed_at, l.link_version_id)))
    for r in _rows(connection, 'SELECT * FROM pit.price_daily ORDER BY fetched_at'):
        store.add_price(PriceDaily(**_q(r, 'market_available_quality')))
    for r in _rows(connection, 'SELECT * FROM pit.corp_action ORDER BY fetched_at'):
        store.add_corp_action(CorpAction(**_q(r, 'market_available_quality')))
    for r in _rows(connection, 'SELECT * FROM pit.corp_action_coverage ORDER BY fetched_at'):
        store.add_coverage(CorpActionCoverage(**_q(r, 'market_available_quality')))
    for r in _rows(connection, 'SELECT * FROM pit.backfill_quarantine ORDER BY recorded_at, symbol, trade_date'):
        r['evidence_sha256'] = tuple(r['evidence_sha256'])
        r['fields'] = None if r['fields'] is None else tuple(r['fields'])
        store.add_backfill_quarantine(BackfillQuarantine(**r))
    for r in _rows(connection, 'SELECT cluster_id, news_id FROM pit.news_cluster_member'):
        store.clusters.setdefault(r['cluster_id'], set()).add(r['news_id'])
    return store


# ---------------------------------------------------------------- backfill writers

def write_confirmed_registry(connection, rules, date_sources, derivation_rules=()):
    """Insert only human-confirmed release_rule / date_evidence_source / value_derivation_rule
    rows (the registry objects built by the backfill, not part of this repository)."""
    for r in rules:
        connection.execute(text(
            'INSERT INTO pit.release_rule (event_code, rule_version, release_time_et, source_series, '
            'effective_from, effective_to, source_url, confirmed_by, confirmed_at) VALUES '
            '(:event_code, :rule_version, :release_time_et, :source_series, :effective_from, '
            ':effective_to, :source_url, :confirmed_by, :confirmed_at) ON CONFLICT DO NOTHING'),
            dict(event_code=r.event_code, rule_version=r.rule_version, release_time_et=r.release_time_et,
                 source_series=list(r.source_series), effective_from=r.effective_from,
                 effective_to=r.effective_to, source_url=r.source_url, confirmed_by=r.confirmed_by,
                 confirmed_at=r.confirmed_at))
    for d in date_sources:
        connection.execute(text(
            'INSERT INTO pit.date_evidence_source (source_code, meaning, source_tz, version_specific, '
            'evidence_url, confirmed_by, confirmed_at) VALUES (:source_code, :meaning, :source_tz, '
            ':version_specific, :evidence_url, :confirmed_by, :confirmed_at) ON CONFLICT DO NOTHING'),
            dict(source_code=d.source_code, meaning=d.meaning, source_tz=d.source_tz,
                 version_specific=d.version_specific, evidence_url=d.evidence_url,
                 confirmed_by=d.confirmed_by, confirmed_at=d.confirmed_at))
    for d in derivation_rules:
        connection.execute(text(
            'INSERT INTO pit.value_derivation_rule (rule_code, rule_version, series_id, print_kinds, meaning, '
            'check_text, evidence_url, confirmed_by, confirmed_at) VALUES (:rule_code, :rule_version, '
            ':series_id, :print_kinds, :meaning, :check_text, :evidence_url, :confirmed_by, :confirmed_at) '
            'ON CONFLICT DO NOTHING'),
            dict(rule_code=d.rule_code, rule_version=d.rule_version, series_id=d.series_id,
                 print_kinds=list(d.print_kinds), meaning=d.meaning, check_text=d.check,
                 evidence_url=d.evidence_url, confirmed_by=d.confirmed_by, confirmed_at=d.confirmed_at))


def write_macro(connection, store):
    """Append a built store's releases, schedule versions and value versions. Ids are the
    database's own; a rerun adds nothing that is already there (same release key, same value
    key, same schedule evidence), so the backfill can be resumed without duplicates."""
    rid = {}
    for r in store.releases.values():
        rid[r.release_id] = connection.execute(text(
            'WITH ins AS (INSERT INTO pit.release (event_code, reference_period) VALUES (:e, :p) '
            'ON CONFLICT (event_code, reference_period) DO NOTHING RETURNING release_id) '
            'SELECT release_id FROM ins UNION ALL SELECT release_id FROM pit.release '
            'WHERE event_code = :e AND reference_period = :p'), dict(e=r.event_code, p=r.reference_period)).scalar()
    sid = {}
    for s in sorted(store.schedules, key=lambda s: s.schedule_version_id):
        params = dict(release_id=rid[s.release_id], scheduled_at=s.scheduled_at, status=s.status,
                      released_at=s.released_at, public_from=s.public_from,
                      public_from_quality=s.public_from_quality.value, evidence_url=s.evidence_url,
                      evidence_sha256=s.evidence_sha256, vendor_available_at=s.vendor_available_at,
                      received_at=s.received_at, processed_at=s.processed_at, backfilled=s.backfilled,
                      supersedes=sid.get(s.supersedes))
        existing = connection.execute(text(
            'SELECT schedule_version_id FROM pit.release_schedule_version WHERE release_id = :release_id '
            'AND status = :status AND scheduled_at IS NOT DISTINCT FROM :scheduled_at '
            'AND public_from IS NOT DISTINCT FROM :public_from '
            'AND evidence_sha256 IS NOT DISTINCT FROM :evidence_sha256'), params).scalar()
        sid[s.schedule_version_id] = existing or connection.execute(text(
            'INSERT INTO pit.release_schedule_version (release_id, scheduled_at, status, released_at, '
            'public_from, public_from_quality, evidence_url, evidence_sha256, vendor_available_at, '
            'received_at, processed_at, backfilled, supersedes) VALUES (:release_id, :scheduled_at, '
            ':status, :released_at, :public_from, CAST(:public_from_quality AS pit.time_quality), '
            ':evidence_url, :evidence_sha256, :vendor_available_at, :received_at, :processed_at, '
            ':backfilled, :supersedes) RETURNING schedule_version_id'), params).scalar()
    written = 0
    for v in sorted(store.values, key=lambda v: v.value_version_id):
        written += connection.execute(text(
            'INSERT INTO pit.release_value (release_id, published_in_release_id, series_id, vintage_date, '
            'seq_in_vintage, value, print_kind, market_available_at, market_available_quality, '
            'evidence_url, evidence_sha256, vendor_available_at, received_at, processed_at, backfilled) '
            'VALUES (:release_id, :published_in, :series_id, :vintage_date, :seq, :value, :print_kind, '
            ':market_available_at, CAST(:quality AS pit.time_quality), :evidence_url, :evidence_sha256, '
            ':vendor_available_at, :received_at, :processed_at, :backfilled) '
            'ON CONFLICT (release_id, series_id, vintage_date, seq_in_vintage) DO NOTHING'),
            dict(release_id=rid[v.release_id], published_in=rid[v.published_in_release_id],
                 series_id=v.series_id, vintage_date=v.vintage_date, seq=v.seq_in_vintage, value=v.value,
                 print_kind=v.print_kind, market_available_at=v.market_available_at,
                 quality=v.market_available_quality.value, evidence_url=v.evidence_url,
                 evidence_sha256=v.evidence_sha256, vendor_available_at=v.vendor_available_at,
                 received_at=v.received_at, processed_at=v.processed_at, backfilled=v.backfilled)).rowcount
    return {'releases': len(rid), 'schedule_versions': len(sid), 'values_inserted': written}


def write_prices(connection, store):
    """Append a built store's price rows, corporate actions, coverage snapshots and backfill
    quarantine. Keys include fetched_at, so a rerun from the same archived response adds
    nothing and a new fetch adds a new version (3.4)."""
    counts = {}
    for name, rows, sql in (
        ('price_daily', store.prices,
         'INSERT INTO pit.price_daily (symbol, trade_date, open, high, low, close, adj_close, volume, provider, '
         'raw_sha256, values_sha256, version_scope, market_available_at, market_available_quality, '
         'market_available_basis, fetched_at, processed_at, backfilled) VALUES (:symbol, :trade_date, :open, '
         ':high, :low, :close, :adj_close, :volume, :provider, :raw_sha256, :values_sha256, :version_scope, '
         ':market_available_at, CAST(:market_available_quality AS pit.time_quality), :market_available_basis, '
         ':fetched_at, :processed_at, :backfilled) ON CONFLICT DO NOTHING'),
        ('corp_action', store.corp_actions,
         'INSERT INTO pit.corp_action (symbol, action_type, ex_date, split_ratio, cash_amount, provider, '
         'raw_sha256, values_sha256, version_scope, market_available_at, market_available_quality, '
         'market_available_basis, fetched_at, processed_at, backfilled) VALUES (:symbol, :action_type, '
         ':ex_date, :split_ratio, :cash_amount, :provider, :raw_sha256, :values_sha256, :version_scope, '
         ':market_available_at, CAST(:market_available_quality AS pit.time_quality), :market_available_basis, '
         ':fetched_at, :processed_at, :backfilled) ON CONFLICT DO NOTHING'),
        ('corp_action_coverage', store.coverage,
         'INSERT INTO pit.corp_action_coverage (symbol, covers_from, covers_to, provider, raw_sha256, '
         'version_scope, market_available_at, market_available_quality, market_available_basis, fetched_at, '
         'processed_at, backfilled) VALUES (:symbol, :covers_from, :covers_to, :provider, :raw_sha256, '
         ':version_scope, :market_available_at, CAST(:market_available_quality AS pit.time_quality), '
         ':market_available_basis, :fetched_at, :processed_at, :backfilled) ON CONFLICT DO NOTHING'),
        ('backfill_quarantine', store.backfill_quarantine,
         'INSERT INTO pit.backfill_quarantine (symbol, trade_date, kind, reason, evidence_sha256, recorded_at, '
         'fields) VALUES (:symbol, :trade_date, :kind, :reason, :evidence_sha256, :recorded_at, :fields) '
         'ON CONFLICT DO NOTHING'),
    ):
        written = 0
        for row in rows:
            params = dict(vars(row))
            if 'market_available_quality' in params:
                params['market_available_quality'] = params['market_available_quality'].value
            if 'evidence_sha256' in params:
                params['evidence_sha256'] = list(params['evidence_sha256'])
            if name == 'backfill_quarantine' and params['fields'] is not None:
                params['fields'] = list(params['fields'])
            written += connection.execute(text(sql), params).rowcount
        counts[f'{name}_inserted'] = written
    return counts


# ---------------------------------------------------------------- forward collection

def latest_observed(connection, provider, symbol, since):
    """Latest stored observed_chain versions for one symbol from ``since`` on, in the shape
    ``forward.prices.build_observed`` takes as ``previous``."""
    price = {r['trade_date']: r['values_sha256'] for r in connection.execute(text(
        'SELECT DISTINCT ON (trade_date) trade_date, values_sha256 FROM pit.price_daily '
        "WHERE version_scope = 'observed_chain' AND provider = :p AND symbol = :s AND trade_date >= :since "
        'ORDER BY trade_date, fetched_at DESC'), dict(p=provider, s=symbol, since=since)).mappings()}
    action = {(r['action_type'], r['ex_date']): r['values_sha256'] for r in connection.execute(text(
        'SELECT DISTINCT ON (action_type, ex_date) action_type, ex_date, values_sha256 FROM pit.corp_action '
        "WHERE version_scope = 'observed_chain' AND provider = :p AND symbol = :s AND ex_date >= :since "
        'ORDER BY action_type, ex_date, fetched_at DESC'), dict(p=provider, s=symbol, since=since)).mappings()}
    return {'price': price, 'action': action}


def lock_fetch_runs(connection):
    """Serialise forward runs for the rest of the transaction: the chain head read next stays the
    head until this transaction appends after it."""
    connection.execute(text('LOCK TABLE pit.forward_fetch_run IN SHARE ROW EXCLUSIVE MODE'))


def _run_document(job, started_at, finished_at, payload):
    return {'job': job, 'started_at': started_at, 'finished_at': finished_at, 'payload': payload}


def reserve_run_id(connection):
    """Take the next run_id before the rows that cite it (call ``lock_fetch_runs`` first): the
    expectation tables reference their run, whose record is written last (FKs are deferred)."""
    return connection.execute(text(
        "SELECT nextval(pg_get_serial_sequence('pit.forward_fetch_run', 'run_id'))")).scalar()


def append_fetch_run(connection, job, started_at, finished_at, payload, run_id=None):
    """Append one run record after the current head (call ``lock_fetch_runs`` first, in the same
    transaction), under ``run_id`` when one was reserved. Returns (run_id, row_hash)."""
    from .ledger import canonical, row_hash
    prev = connection.execute(text(
        'SELECT row_hash FROM pit.forward_fetch_run ORDER BY run_id DESC LIMIT 1')).scalar()
    digest = row_hash(prev, _run_document(job, started_at, finished_at, payload))
    run_id = connection.execute(text(
        'INSERT INTO pit.forward_fetch_run (run_id, job, started_at, finished_at, payload, prev_hash, row_hash) '
        "VALUES (COALESCE(:run_id, nextval(pg_get_serial_sequence('pit.forward_fetch_run', 'run_id'))), "
        ':job, :started_at, :finished_at, CAST(:payload AS jsonb), :prev, :digest) RETURNING run_id'),
        dict(run_id=run_id, job=job, started_at=started_at, finished_at=finished_at, payload=canonical(payload),
             prev=prev, digest=digest)).scalar()
    return run_id, digest


def verify_fetch_runs(connection, anchor=None):
    """Recompute the run chain from the stored rows; None = intact (see ledger.verify)."""
    from .ledger import verify
    rows = connection.execute(text(
        'SELECT job, started_at, finished_at, payload, prev_hash, row_hash FROM pit.forward_fetch_run '
        'ORDER BY run_id')).mappings()
    return verify([(r['prev_hash'], _run_document(r['job'], r['started_at'], r['finished_at'], r['payload']),
                    r['row_hash']) for r in rows], anchor)


def fetch_run_heads(connection):
    """[(run_id, job, row_hash)] of every run, in append order (what forward.anchor checks)."""
    return [(r['run_id'], r['job'], r['row_hash']) for r in connection.execute(text(
        'SELECT run_id, job, row_hash FROM pit.forward_fetch_run ORDER BY run_id')).mappings()]


def forward_tables(connection):
    """Every row of the forward tables, as {table: [row dict]} in key order: the input of
    ``forward.verify.verify``. SELECT only."""
    from forward.verify import TABLES
    return {name: [dict(r) for r in connection.execute(text(
                f'SELECT {", ".join(c.name for c in spec.columns)} FROM pit.{name} '
                f'ORDER BY {", ".join(spec.order)}')).mappings()]
            for name, spec in TABLES.items()}
