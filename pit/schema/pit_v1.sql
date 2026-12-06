-- Point-in-time event study schema (event-study design note, sections 3.2-3.4).
-- Public data only. Every version table is append-only: DELETE is refused and UPDATE may only
-- fill processed_at once (NULL -> value). Retract rules of 3.3 are enforced on insert.
-- Idempotent: safe to apply more than once.

CREATE SCHEMA IF NOT EXISTS pit;

DO $$ BEGIN
    CREATE TYPE pit.time_quality AS ENUM ('confirmed', 'upper_bound', 'research_assumption', 'unknown');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS pit.release_rule (
    event_code      text NOT NULL,
    rule_version    int  NOT NULL,
    release_time_et time NOT NULL,
    source_series   text[],
    effective_from  date NOT NULL,
    effective_to    date,
    source_url      text NOT NULL,
    confirmed_by    text NOT NULL,
    confirmed_at    timestamptz NOT NULL,
    PRIMARY KEY (event_code, rule_version),
    CHECK (effective_to IS NULL OR effective_to > effective_from)
);

CREATE TABLE IF NOT EXISTS pit.date_evidence_source (
    source_code      text PRIMARY KEY,
    meaning          text NOT NULL,
    source_tz        text NOT NULL,
    version_specific boolean NOT NULL,
    evidence_url     text NOT NULL,
    confirmed_by     text NOT NULL,
    confirmed_at     timestamptz NOT NULL
);

-- Registered checks that let an archived body bound a value version it does not print, through a
-- quantity it does print (e.g. CPI: printed seasonally adjusted change vs ALFRED levels). Human-confirmed.
CREATE TABLE IF NOT EXISTS pit.value_derivation_rule (
    rule_code     text NOT NULL,
    rule_version  int  NOT NULL,
    series_id     text NOT NULL,
    print_kinds   text[] NOT NULL CHECK (print_kinds <@ ARRAY['first_print', 'revision', 'benchmark', 'correction']
                                         AND cardinality(print_kinds) > 0),
    meaning       text NOT NULL,
    check_text    text NOT NULL,
    evidence_url  text NOT NULL,
    confirmed_by  text NOT NULL,
    confirmed_at  timestamptz NOT NULL,
    PRIMARY KEY (rule_code, rule_version)
);

CREATE TABLE IF NOT EXISTS pit.release (
    release_id        bigserial PRIMARY KEY,
    event_code        text NOT NULL,
    reference_period  date NOT NULL,
    UNIQUE (event_code, reference_period)
);

CREATE TABLE IF NOT EXISTS pit.release_schedule_version (
    schedule_version_id bigserial PRIMARY KEY,
    release_id          bigint NOT NULL REFERENCES pit.release,
    scheduled_at        timestamptz,
    status              text NOT NULL CHECK (status IN ('scheduled', 'delayed', 'cancelled', 'released')),
    released_at         timestamptz,
    public_from         timestamptz,
    public_from_quality pit.time_quality NOT NULL,
    evidence_url        text,
    evidence_sha256     text,
    vendor_available_at timestamptz,
    received_at         timestamptz NOT NULL,
    processed_at        timestamptz,
    backfilled          boolean NOT NULL,
    supersedes          bigint REFERENCES pit.release_schedule_version,
    CHECK ((public_from_quality = 'unknown') = (public_from IS NULL)),
    CHECK ((status = 'released') = (released_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS pit.release_value (
    value_version_id        bigserial PRIMARY KEY,
    release_id              bigint NOT NULL REFERENCES pit.release,
    published_in_release_id bigint NOT NULL REFERENCES pit.release,
    series_id               text   NOT NULL,
    vintage_date            date   NOT NULL,
    seq_in_vintage          int    NOT NULL CHECK (seq_in_vintage >= 1),
    value                   numeric NOT NULL,
    print_kind              text   NOT NULL CHECK (print_kind IN ('first_print', 'revision', 'benchmark', 'correction')),
    market_available_at     timestamptz,
    market_available_quality pit.time_quality NOT NULL,
    evidence_url            text,
    evidence_sha256         text,
    vendor_available_at     timestamptz,
    received_at             timestamptz NOT NULL,
    processed_at            timestamptz,
    backfilled              boolean NOT NULL,
    supersedes              bigint REFERENCES pit.release_value,
    UNIQUE (release_id, series_id, vintage_date, seq_in_vintage),
    CHECK ((market_available_quality = 'unknown') = (market_available_at IS NULL))
);

CREATE TABLE IF NOT EXISTS pit.consensus_snapshot (
    release_id   bigint NOT NULL REFERENCES pit.release,
    series_id    text   NOT NULL,
    provider     text   NOT NULL,
    forecast     numeric NOT NULL,
    frozen_at    timestamptz NOT NULL,
    received_at  timestamptz NOT NULL,
    PRIMARY KEY (release_id, series_id, provider, frozen_at)
);

CREATE TABLE IF NOT EXISTS pit.news_item (
    news_id        bigserial PRIMARY KEY,
    provider       text NOT NULL,
    external_id    text NOT NULL,
    url            text NOT NULL,
    domain         text,
    UNIQUE (provider, external_id)
);

CREATE TABLE IF NOT EXISTS pit.news_item_version (
    news_version_id bigserial PRIMARY KEY,
    news_id        bigint NOT NULL REFERENCES pit.news_item,
    headline       text NOT NULL,
    published_at   timestamptz,
    first_seen_at  timestamptz NOT NULL,
    received_at    timestamptz NOT NULL,
    processed_at   timestamptz,
    backfilled     boolean NOT NULL,
    raw_sha256     text NOT NULL,
    raw            jsonb NOT NULL
);

-- Front-end same-day dedup only; history queries never read these two tables (3.3).
CREATE TABLE IF NOT EXISTS pit.news_cluster (
    cluster_id   bigserial PRIMARY KEY,
    first_seen_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS pit.news_cluster_member (
    cluster_id bigint REFERENCES pit.news_cluster,
    news_id    bigint REFERENCES pit.news_item,
    PRIMARY KEY (cluster_id, news_id)
);

CREATE TABLE IF NOT EXISTS pit.news_release_link (
    link_version_id bigserial PRIMARY KEY,
    news_id      bigint NOT NULL REFERENCES pit.news_item,
    release_id   bigint NOT NULL REFERENCES pit.release,
    source_kind  text NOT NULL CHECK (source_kind IN ('rule', 'manual')),
    rule_name    text,
    rule_version int,
    action       text NOT NULL CHECK (action IN ('assert', 'retract')),
    retracts_link_version_id bigint REFERENCES pit.news_release_link,
    observed_at  timestamptz NOT NULL,
    processed_at timestamptz,
    backfilled   boolean NOT NULL,
    CHECK ((source_kind = 'rule') = (rule_name IS NOT NULL AND rule_version IS NOT NULL)),
    CHECK ((action = 'retract') = (retracts_link_version_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS pit.news_symbol_link (
    link_version_id bigserial PRIMARY KEY,
    news_id      bigint NOT NULL REFERENCES pit.news_item,
    symbol       text   NOT NULL,
    source_kind  text NOT NULL CHECK (source_kind IN ('rule', 'manual')),
    rule_name    text,
    rule_version int,
    action       text NOT NULL CHECK (action IN ('assert', 'retract')),
    retracts_link_version_id bigint REFERENCES pit.news_symbol_link,
    observed_at  timestamptz NOT NULL,
    processed_at timestamptz,
    backfilled   boolean NOT NULL,
    CHECK ((source_kind = 'rule') = (rule_name IS NOT NULL AND rule_version IS NOT NULL)),
    CHECK ((action = 'retract') = (retracts_link_version_id IS NOT NULL))
);
-- An assert can be retracted only once.
CREATE UNIQUE INDEX IF NOT EXISTS uq_pit_news_release_link_retract
    ON pit.news_release_link (retracts_link_version_id) WHERE action = 'retract';
CREATE UNIQUE INDEX IF NOT EXISTS uq_pit_news_symbol_link_retract
    ON pit.news_symbol_link (retracts_link_version_id) WHERE action = 'retract';

CREATE TABLE IF NOT EXISTS pit.price_daily (
    symbol      text NOT NULL,
    trade_date  date NOT NULL,
    open numeric, high numeric, low numeric, close numeric,
    adj_close   numeric,
    volume      bigint,
    provider    text NOT NULL,
    raw_sha256  text NOT NULL,
    values_sha256 text NOT NULL,
    version_scope text NOT NULL CHECK (version_scope IN ('observed_chain', 'current_version_retro')),
    market_available_at      timestamptz,
    market_available_quality pit.time_quality NOT NULL,
    market_available_basis   text NOT NULL,
    fetched_at  timestamptz NOT NULL,
    processed_at timestamptz,
    backfilled  boolean NOT NULL,
    PRIMARY KEY (symbol, trade_date, provider, fetched_at),
    CHECK ((market_available_quality = 'research_assumption') = (market_available_basis LIKE 'assumption:%')),
    CHECK ((market_available_quality = 'unknown') = (market_available_at IS NULL)),
    CHECK (market_available_quality <> 'research_assumption' OR version_scope = 'current_version_retro')
);

CREATE TABLE IF NOT EXISTS pit.corp_action (
    symbol        text NOT NULL,
    action_type   text NOT NULL CHECK (action_type IN ('split', 'cash_dividend')),
    ex_date       date NOT NULL,
    split_ratio   numeric,
    cash_amount   numeric,
    provider      text NOT NULL,
    raw_sha256    text NOT NULL,
    values_sha256 text NOT NULL,
    version_scope text NOT NULL CHECK (version_scope IN ('observed_chain', 'current_version_retro')),
    market_available_at      timestamptz,
    market_available_quality pit.time_quality NOT NULL,
    market_available_basis   text NOT NULL,
    fetched_at    timestamptz NOT NULL,
    processed_at  timestamptz,
    backfilled    boolean NOT NULL,
    PRIMARY KEY (symbol, action_type, ex_date, provider, fetched_at),
    CHECK ((action_type = 'split') = (split_ratio IS NOT NULL)),
    CHECK ((action_type = 'cash_dividend') = (cash_amount IS NOT NULL)),
    CHECK ((market_available_quality = 'research_assumption') = (market_available_basis LIKE 'assumption:%')),
    CHECK ((market_available_quality = 'unknown') = (market_available_at IS NULL)),
    CHECK (market_available_quality <> 'research_assumption' OR version_scope = 'current_version_retro')
);

CREATE TABLE IF NOT EXISTS pit.corp_action_coverage (
    symbol        text NOT NULL,
    covers_from   date NOT NULL,
    covers_to     date NOT NULL,
    provider      text NOT NULL,
    raw_sha256    text NOT NULL,
    version_scope text NOT NULL CHECK (version_scope IN ('observed_chain', 'current_version_retro')),
    market_available_at      timestamptz,
    market_available_quality pit.time_quality NOT NULL,
    market_available_basis   text NOT NULL,
    fetched_at    timestamptz NOT NULL,
    processed_at  timestamptz,
    backfilled    boolean NOT NULL,
    PRIMARY KEY (symbol, provider, fetched_at),
    CHECK (covers_from <= covers_to),
    CHECK ((market_available_quality = 'research_assumption') = (market_available_basis LIKE 'assumption:%')),
    CHECK ((market_available_quality = 'unknown') = (market_available_at IS NULL)),
    CHECK (market_available_quality <> 'research_assumption' OR version_scope = 'current_version_retro')
);

-- Backfilled trading days the sources dispute (3.4). observed_chain rows are unaffected. Immutable.
-- Price quarantine is per field: `fields` names the disputed price
-- fields and a reader drops the retro row only when it reads one of them; a disputed close still
-- quarantines the whole day (every field). NULL on a price row =
-- written before fields were recorded = every field; corporate-action rows have NULL. The same
-- finding (symbol, trade_date, kind, reason) recorded again later supersedes the earlier record,
-- so a legacy whole-row record is narrowed by appending a row, never by UPDATE.
CREATE TABLE IF NOT EXISTS pit.backfill_quarantine (
    symbol          text NOT NULL,
    trade_date      date NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('price', 'corp_action')),
    reason          text NOT NULL CHECK (reason <> ''),
    evidence_sha256 text[] NOT NULL,
    recorded_at     timestamptz NOT NULL,
    fields          text[]
);
-- Upgrade of a table created before per-field quarantine (PRIMARY KEY on symbol, trade_date, kind, reason).
ALTER TABLE pit.backfill_quarantine ADD COLUMN IF NOT EXISTS fields text[];
ALTER TABLE pit.backfill_quarantine DROP CONSTRAINT IF EXISTS backfill_quarantine_pkey;
DO $$ BEGIN
    ALTER TABLE pit.backfill_quarantine ADD CONSTRAINT backfill_quarantine_fields_check CHECK (
        fields IS NULL OR (kind = 'price' AND cardinality(fields) > 0
                           AND fields <@ ARRAY['open', 'high', 'low', 'close']::text[]));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE UNIQUE INDEX IF NOT EXISTS backfill_quarantine_key
    ON pit.backfill_quarantine (symbol, trade_date, kind, reason, (coalesce(fields, '{}'::text[])));

CREATE TABLE IF NOT EXISTS pit.hint_ledger (
    hint_id        bigserial PRIMARY KEY,
    feature_cutoff timestamptz NOT NULL,
    generated_at   timestamptz NOT NULL,
    target_start   timestamptz NOT NULL,
    timing_status  text NOT NULL CHECK (timing_status IN ('on_time', 'missed')),
    replay_mode    text NOT NULL CHECK (replay_mode IN ('market_reconstruction', 'system_replay')),
    min_quality    pit.time_quality NOT NULL,
    task           text NOT NULL CHECK (task IN ('pre_release', 'post_release')),
    schedule_version_ids bigint[] NOT NULL,
    protocol_id    text NOT NULL,
    code_commit    text NOT NULL,
    data_snapshot  text NOT NULL,
    output         jsonb NOT NULL,
    prev_hash      text,
    row_hash       text NOT NULL,
    CHECK (feature_cutoff <= generated_at),
    CHECK ((timing_status = 'on_time') = (generated_at <= target_start))
);

-- Forward fetch runs: one row per run, hash-chained (pit/ledger.py).
-- row_hash covers prev_hash and {job, started_at, finished_at, payload}; the head is anchored
-- daily outside the database (3.4). One genesis row, no forks: prev_hash is unique.
CREATE TABLE IF NOT EXISTS pit.forward_fetch_run (
    run_id      bigserial PRIMARY KEY,
    job         text NOT NULL CHECK (job <> ''),
    started_at  timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    payload     jsonb NOT NULL,
    prev_hash   text,
    row_hash    text NOT NULL UNIQUE,
    CHECK (started_at <= finished_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pit_forward_fetch_run_prev
    ON pit.forward_fetch_run ((COALESCE(prev_hash, '')));

-- Forward expectation snapshot (expectation-snapshot design note, 2.1-2.3). Forward
-- database only. Registry: human-confirmed, one row per (quantity, version), as-of lookup by
-- effective_from (interval guard below). Observations: what an `expectations` run fetched, deduped
-- per key on values_sha256. Freezes: one row per (release, quantity, key, freeze point, schedule
-- version, revision), written by `expectation_freeze`.
CREATE TABLE IF NOT EXISTS pit.expectation_quantity (
    quantity_code   text NOT NULL,
    version         int  NOT NULL CHECK (version >= 1),
    event_code      text NOT NULL,
    provider        text NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('point', 'binary_ladder', 'categorical')),
    target_def      text NOT NULL,
    unit            text NOT NULL,
    valid_min       numeric,
    valid_max       numeric,
    ladder_monotone_tol numeric,
    categorical_sum_tol numeric,
    max_obs_age_at_feature_cutoff interval NOT NULL,
    max_obs_age_at_release        interval NOT NULL,
    source_url      text NOT NULL,
    terms_note      text NOT NULL,
    effective_from  date NOT NULL,
    effective_to    date,
    confirmed_by    text NOT NULL,
    confirmed_at    timestamptz NOT NULL,
    PRIMARY KEY (quantity_code, version),
    UNIQUE (quantity_code, effective_from),
    CHECK (effective_to IS NULL OR effective_to > effective_from),
    CHECK (valid_min IS NULL OR valid_max IS NULL OR valid_min < valid_max),
    CHECK ((kind = 'binary_ladder') = (ladder_monotone_tol IS NOT NULL)),
    CHECK ((kind = 'categorical') = (categorical_sum_tol IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS pit.expectation_observation (
    obs_id          bigserial PRIMARY KEY,
    run_id          bigint NOT NULL,
    written_run_id  bigint NOT NULL,
    release_id      bigint NOT NULL REFERENCES pit.release,
    quantity_code   text   NOT NULL,
    quantity_version int   NOT NULL,
    provider        text   NOT NULL,
    source_key      text   NOT NULL,
    value           numeric,
    ladder          jsonb,
    source_as_of    text,
    values_sha256   text   NOT NULL,
    raw_sha256      text   NOT NULL,
    evidence_url    text   NOT NULL,
    fetched_at      timestamptz NOT NULL,
    market_available_at      timestamptz NOT NULL,
    market_available_quality pit.time_quality NOT NULL,
    market_available_basis   text NOT NULL,
    vendor_available_at      timestamptz,
    received_at     timestamptz NOT NULL,
    processed_at    timestamptz,
    backfilled      boolean NOT NULL,
    FOREIGN KEY (quantity_code, quantity_version) REFERENCES pit.expectation_quantity,
    FOREIGN KEY (run_id) REFERENCES pit.forward_fetch_run DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (written_run_id) REFERENCES pit.forward_fetch_run DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (release_id, quantity_code, provider, source_key, fetched_at),
    CHECK (written_run_id >= run_id),
    CHECK ((value IS NULL) <> (ladder IS NULL)),
    CHECK (market_available_at = fetched_at AND received_at = fetched_at),
    CHECK (market_available_quality = 'upper_bound' AND market_available_basis = 'evidence:fetched'),
    CHECK (backfilled = false)
);

CREATE TABLE IF NOT EXISTS pit.expectation_freeze (
    freeze_id        bigserial PRIMARY KEY,
    run_id           bigint NOT NULL,
    release_id       bigint NOT NULL REFERENCES pit.release,
    quantity_code    text   NOT NULL,
    quantity_version int    NOT NULL,
    provider         text   NOT NULL,
    source_key       text   NOT NULL,
    freeze_point     text   NOT NULL CHECK (freeze_point IN ('at_feature_cutoff', 'at_release')),
    freeze_rule      text   NOT NULL,
    schedule_version_id bigint NOT NULL REFERENCES pit.release_schedule_version,
    freeze_at        timestamptz NOT NULL,
    outcome          text   NOT NULL CHECK (outcome IN ('frozen', 'stale', 'missing')),
    obs_id           bigint REFERENCES pit.expectation_observation,
    obs_values_sha256 text,
    last_confirmed_run_id bigint REFERENCES pit.forward_fetch_run,
    last_confirmed_at timestamptz,
    eligible_run_max bigint NOT NULL,
    revision         int    NOT NULL DEFAULT 1 CHECK (revision >= 1),
    supersedes       bigint REFERENCES pit.expectation_freeze,
    revision_reason  text,
    computed_at      timestamptz NOT NULL,
    FOREIGN KEY (quantity_code, quantity_version) REFERENCES pit.expectation_quantity,
    FOREIGN KEY (run_id) REFERENCES pit.forward_fetch_run DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (release_id, quantity_code, provider, source_key, freeze_point, schedule_version_id, revision),
    UNIQUE (freeze_id, release_id, quantity_code, provider, source_key, freeze_point, schedule_version_id),
    FOREIGN KEY (supersedes, release_id, quantity_code, provider, source_key, freeze_point, schedule_version_id)
        REFERENCES pit.expectation_freeze (freeze_id, release_id, quantity_code, provider, source_key, freeze_point,
                                           schedule_version_id),
    UNIQUE (supersedes),
    CHECK ((outcome = 'missing') = (obs_id IS NULL)),
    CHECK ((obs_id IS NULL) = (obs_values_sha256 IS NULL)),
    CHECK ((obs_id IS NULL) = (last_confirmed_at IS NULL)),
    CHECK ((last_confirmed_run_id IS NULL) = (last_confirmed_at IS NULL)),
    CHECK (last_confirmed_at IS NULL OR last_confirmed_at <= freeze_at),
    CHECK (computed_at >= freeze_at),
    CHECK ((revision = 1) = (supersedes IS NULL)),
    CHECK ((revision = 1) = (revision_reason IS NULL))
);

-- Append-only guard: no DELETE; UPDATE only fills processed_at from NULL, nothing else changes.
CREATE OR REPLACE FUNCTION pit.append_only_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'pit.%: append-only, DELETE refused', TG_TABLE_NAME;
    END IF;
    IF OLD.processed_at IS NULL AND NEW.processed_at IS NOT NULL
       AND (to_jsonb(NEW) - 'processed_at') = (to_jsonb(OLD) - 'processed_at') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'pit.%: append-only, only processed_at NULL -> value may be updated', TG_TABLE_NAME;
END $$;

-- Tables without processed_at refuse every UPDATE and DELETE.
CREATE OR REPLACE FUNCTION pit.immutable_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'pit.%: append-only, % refused', TG_TABLE_NAME, TG_OP;
END $$;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['release_schedule_version', 'release_value', 'news_item_version',
                             'news_release_link', 'news_symbol_link', 'price_daily', 'corp_action',
                             'corp_action_coverage', 'expectation_observation'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS pit_append_only ON pit.%I', t);
        EXECUTE format('CREATE TRIGGER pit_append_only BEFORE UPDATE OR DELETE ON pit.%I '
                       'FOR EACH ROW EXECUTE FUNCTION pit.append_only_guard()', t);
    END LOOP;
    FOREACH t IN ARRAY ARRAY['release', 'consensus_snapshot', 'news_item', 'hint_ledger',
                             'backfill_quarantine', 'forward_fetch_run', 'expectation_quantity',
                             'expectation_freeze'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS pit_immutable ON pit.%I', t);
        EXECUTE format('CREATE TRIGGER pit_immutable BEFORE UPDATE OR DELETE ON pit.%I '
                       'FOR EACH ROW EXECUTE FUNCTION pit.immutable_guard()', t);
    END LOOP;
END $$;

-- Registry versions (forward_expectation_snapshot.md 2.1): a new version only extends the
-- quantity forward, never overlaps an explicit end, starts after today's New York date, and keeps
-- the definition columns. Same-code inserts are serialised; READ COMMITTED only, so the queries
-- below see a concurrent insert once its lock is released.
CREATE OR REPLACE FUNCTION pit.expectation_quantity_interval_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE prev pit.expectation_quantity;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'pit.expectation_quantity: insert needs READ COMMITTED, not %',
            current_setting('transaction_isolation');
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('expectation_quantity:' || NEW.quantity_code));
    IF NEW.effective_from <= (now() AT TIME ZONE 'America/New_York')::date THEN
        RAISE EXCEPTION 'pit.expectation_quantity: % v% effective_from % is not after today (New York)',
            NEW.quantity_code, NEW.version, NEW.effective_from;
    END IF;
    IF EXISTS (SELECT 1 FROM pit.expectation_quantity WHERE quantity_code = NEW.quantity_code
               AND (effective_from >= NEW.effective_from
                    OR (effective_to IS NOT NULL AND effective_to > NEW.effective_from))) THEN
        RAISE EXCEPTION 'pit.expectation_quantity: % v% overlaps or precedes an existing version',
            NEW.quantity_code, NEW.version;
    END IF;
    SELECT * INTO prev FROM pit.expectation_quantity WHERE quantity_code = NEW.quantity_code
        ORDER BY effective_from DESC LIMIT 1;
    IF NEW.version IS DISTINCT FROM COALESCE(prev.version + 1, 1) THEN
        RAISE EXCEPTION 'pit.expectation_quantity: % v% does not follow v% (versions are 1, 2, 3, ... in effective_from order)',
            NEW.quantity_code, NEW.version, COALESCE(prev.version, 0);
    END IF;
    IF FOUND AND (prev.event_code, prev.provider, prev.kind, prev.target_def, prev.unit)
                 IS DISTINCT FROM (NEW.event_code, NEW.provider, NEW.kind, NEW.target_def, NEW.unit) THEN
        RAISE EXCEPTION 'pit.expectation_quantity: % v% changes the definition; use a new quantity_code',
            NEW.quantity_code, NEW.version;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS pit_interval_guard ON pit.expectation_quantity;
CREATE TRIGGER pit_interval_guard BEFORE INSERT ON pit.expectation_quantity
    FOR EACH ROW EXECUTE FUNCTION pit.expectation_quantity_interval_guard();

-- Freeze revisions (2.3): revision = superseded revision + 1 (same key and single successor are
-- enforced by the composite foreign key and UNIQUE (supersedes)).
CREATE OR REPLACE FUNCTION pit.expectation_freeze_revision_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.supersedes IS NOT NULL AND NEW.revision IS DISTINCT FROM
       (SELECT revision + 1 FROM pit.expectation_freeze WHERE freeze_id = NEW.supersedes) THEN
        RAISE EXCEPTION 'pit.expectation_freeze: revision % does not follow freeze %', NEW.revision, NEW.supersedes;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS pit_revision_guard ON pit.expectation_freeze;
CREATE TRIGGER pit_revision_guard BEFORE INSERT ON pit.expectation_freeze
    FOR EACH ROW EXECUTE FUNCTION pit.expectation_freeze_revision_guard();

-- Retract rules (3.3): target is an assert on the same logical key, not observed later.
CREATE OR REPLACE FUNCTION pit.link_retract_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target record;
BEGIN
    IF NEW.action <> 'retract' THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'news_release_link' THEN
        SELECT action, news_id, release_id::text AS tgt, observed_at INTO target
          FROM pit.news_release_link WHERE link_version_id = NEW.retracts_link_version_id;
        IF target.tgt IS DISTINCT FROM NEW.release_id::text THEN
            RAISE EXCEPTION 'retract must target the same (news_id, release_id)';
        END IF;
    ELSE
        SELECT action, news_id, symbol AS tgt, observed_at INTO target
          FROM pit.news_symbol_link WHERE link_version_id = NEW.retracts_link_version_id;
        IF target.tgt IS DISTINCT FROM NEW.symbol THEN
            RAISE EXCEPTION 'retract must target the same (news_id, symbol)';
        END IF;
    END IF;
    IF target.action IS DISTINCT FROM 'assert' OR target.news_id <> NEW.news_id THEN
        RAISE EXCEPTION 'retract must name an assert row on the same logical key';
    END IF;
    IF NEW.observed_at < target.observed_at THEN
        RAISE EXCEPTION 'retract observed before the assert it retracts';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS pit_link_retract ON pit.news_release_link;
CREATE TRIGGER pit_link_retract BEFORE INSERT ON pit.news_release_link
    FOR EACH ROW EXECUTE FUNCTION pit.link_retract_guard();
DROP TRIGGER IF EXISTS pit_link_retract ON pit.news_symbol_link;
CREATE TRIGGER pit_link_retract BEFORE INSERT ON pit.news_symbol_link
    FOR EACH ROW EXECUTE FUNCTION pit.link_retract_guard();
