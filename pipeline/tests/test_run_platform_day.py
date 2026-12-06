"""run_platform_day.py runs every stage and writes every gap down."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from pipeline import run_platform_day as rpd

FRIDAY = date(2026, 11, 20)
S = rpd.STAGE_SCRIPTS


@pytest.fixture(autouse=True)
def no_consensus_by_default(tmp_path, monkeypatch):
    """Keep the S2 consensus job off the network and out of the repo unless a test sets it up."""
    monkeypatch.setenv("TETRA_SELLSIDE_SYMBOLS_FILE", str(tmp_path / "no-symbols.json"))
    monkeypatch.setenv("TETRA_SELLSIDE_STATE_DIR", str(tmp_path / "no-sellside-state"))


def make_ctx(tmp_path, *, fred_key=True, as_of=FRIDAY):
    return rpd.Context(as_of, tmp_path, fred_key, ["--no-llm"], 60)


class FakeRunner:
    def __init__(self, exits=None, outputs=None):
        self.exits = exits or {}
        self.outputs = outputs or {}
        self.calls = []

    def __call__(self, argv, log_path, timeout):
        self.calls.append(argv)
        script = argv[0]
        return self.exits.get(script, 0), self.outputs.get(script, "")


def ticking_clock():
    t = [datetime(2026, 11, 20, 23, 15, tzinfo=timezone.utc)]

    def clock():
        t[0] += timedelta(seconds=1)
        return t[0]
    return clock


def by_stage(results):
    return {r.stage: r for r in results}


def test_failed_ingest_does_not_stop_later_stages(tmp_path):
    runner = FakeRunner(exits={S["ingest"]: 2})
    results = by_stage(rpd.run_day(make_ctx(tmp_path), only=None, connect=None, runner=runner,
                                   clock=ticking_clock()))

    assert [c[0] for c in runner.calls] == [S["ingest"], S["eval"], S["signals"], S["paper"]]
    assert results["S1_ingest"].status == "failed"
    assert "exit code 2" in results["S1_ingest"].gaps
    assert results["S4_signals"].status == "degraded"  # ran, but nothing measured without a db
    assert results["S5_paper"].status == "degraded"


def test_missing_fred_key_skips_economic_and_marks_degraded(tmp_path):
    runner = FakeRunner()
    results = by_stage(rpd.run_day(make_ctx(tmp_path, fred_key=False), only={"S1"}, connect=None,
                                   runner=runner, clock=ticking_clock()))

    assert "--skip-economic" in runner.calls[0]
    assert results["S1_ingest"].status == "degraded"
    assert "FRED key missing: economic series skipped" in results["S1_ingest"].gaps
    assert results["S4_signals"].status == "skipped"
    assert results["S4_signals"].gaps == ["excluded by --only"]


def test_snapshot_without_forward_database_is_skipped_with_reason(tmp_path):
    results = by_stage(rpd.run_day(make_ctx(tmp_path), only=None, connect=None, runner=FakeRunner(),
                                   clock=ticking_clock()))

    assert [r for r in results] == ["S1_ingest", "S2_snapshot", "S3_eval", "S4_signals", "S5_paper"]
    assert results["S2_snapshot"].status == "degraded"   # forward part skipped, consensus has no symbols
    assert any("sell-side symbols file" in g for g in results["S2_snapshot"].gaps)
    assert "TETRA_PIT_FORWARD_PG_URL not set" in results["S2_snapshot"].gaps[0]
    assert results["S3_eval"].status == "degraded"  # ran; unmeasured without a db


def test_snapshot_runs_forward_jobs_and_keeps_the_url_off_the_command_line(tmp_path, monkeypatch):
    monkeypatch.delenv("TETRA_PIT_FORWARD_ANCHOR_FILE", raising=False)
    secret = "postgresql+psycopg://u:pw@h/db"
    ctx = rpd.Context(FRIDAY, tmp_path, False, [], 60, secret)
    runner = FakeRunner()
    results = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=runner, clock=ticking_clock()))

    argv = runner.calls[0]
    assert argv[:3] == [S["forward_fetch"], "--pg-url-env", "TETRA_PIT_FORWARD_PG_URL"]
    assert argv[argv.index("--jobs") + 1] == "prices,expectations,freeze"   # no FRED key: macro left out
    assert secret not in " ".join(argv) and secret not in json.dumps(results["S2_snapshot"].evidence)
    assert results["S2_snapshot"].status == "degraded"
    assert "FRED key missing: forward macro job skipped" in results["S2_snapshot"].gaps

    assert "TETRA_PIT_FORWARD_ANCHOR_FILE not set: freeze unanchored_evidence not computed" in results[
        "S2_snapshot"].gaps
    assert "--anchor-file" not in argv

    anchors = tmp_path / "heads.jsonl"
    anchors.write_text("")
    monkeypatch.setenv("TETRA_PIT_FORWARD_ANCHOR_FILE", str(anchors))
    argv, gaps = rpd.plan_snapshot(rpd.Context(FRIDAY, tmp_path, True, [], 60, secret))
    assert argv[argv.index("--jobs") + 1] == "prices,macro,expectations,freeze" and gaps == []
    assert argv[argv.index("--anchor-file") + 1] == str(anchors)

    monkeypatch.setenv("TETRA_PIT_FORWARD_ANCHOR_FILE", str(tmp_path / "gone.jsonl"))
    argv, gaps = rpd.plan_snapshot(rpd.Context(FRIDAY, tmp_path, True, [], 60, secret))
    assert "--anchor-file" not in argv
    assert gaps == [f"anchor log {tmp_path / 'gone.jsonl'} missing: freeze unanchored_evidence not computed"]


class ConsensusRunner(FakeRunner):
    """Plays the collector: writes <state>/latest.json the way sellside_collect.collect does."""
    def __init__(self, report=None, **kw):
        super().__init__(**kw)
        self.report = report

    def __call__(self, argv, log_path, timeout):
        code, out = super().__call__(argv, log_path, timeout)
        if argv[0] == rpd.SELLSIDE_SCRIPT and self.report is not None:
            state = Path(argv[argv.index("--state") + 1])
            state.mkdir(parents=True, exist_ok=True)
            (state / "latest.json").write_text(json.dumps(self.report))
        return code, out


def consensus_report(status="ok", as_of="2026-11-20T23:30:00+00:00", **extra):
    return {"schema": "sellside-consensus-v1", "as_of": as_of, "status": status,
            "requested": ["AAA", "BBB", "CCC"], "not_covered": ["CCC"], "missing": [], "closes_missing": [],
            "symbols": [{"symbol": "AAA", "target_mean": 25.0}, {"symbol": "BBB", "target_mean": 60.0}],
            "new_changes": [], "changes": [], **extra}


def consensus_ctx(tmp_path, monkeypatch, forward_url=None):
    symbols = tmp_path / "symbols.json"
    symbols.write_text(json.dumps({"symbols": ["AAA", "BBB", "CCC"]}))
    monkeypatch.setenv("TETRA_SELLSIDE_SYMBOLS_FILE", str(symbols))
    monkeypatch.setenv("TETRA_SELLSIDE_STATE_DIR", str(tmp_path / "sellside"))
    monkeypatch.delenv("TETRA_PIT_FORWARD_ANCHOR_FILE", raising=False)
    return rpd.Context(FRIDAY, tmp_path, True, [], 60, forward_url)


def test_s2_takes_the_consensus_snapshot_and_records_its_digest(tmp_path, monkeypatch):
    ctx = consensus_ctx(tmp_path, monkeypatch, forward_url="postgresql+psycopg://u:pw@h/db")
    runner = ConsensusRunner(consensus_report())
    results = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=runner, clock=ticking_clock()))

    assert [c[0] for c in runner.calls] == [S["forward_fetch"], rpd.SELLSIDE_SCRIPT]
    s2 = results["S2_snapshot"]
    ev = s2.evidence["sellside_consensus"]
    copy = Path(ev["snapshot_file"])
    assert copy.parent == tmp_path
    assert ev["digest"] == rpd.snapshot_digest(json.loads(copy.read_text()))   # re-verifiable from the copy
    assert len(ev["digest"]) == 64 and ev["digest_version"] == "sellside_snapshot_digest@v1"
    assert (ev["requested"], ev["covered"], ev["not_covered"]) == (3, 2, 1)
    assert s2.evidence["command"].startswith(S["forward_fetch"])   # forward part still recorded
    # forward part unmeasured without a db, so degraded; the consensus part itself added no gap
    assert s2.status == "degraded" and not any("consensus" in g for g in s2.gaps)


def test_digest_is_canonical_and_content_sensitive():
    a = consensus_report()
    b = json.loads(json.dumps(a, indent=3))
    assert rpd.snapshot_digest(a) == rpd.snapshot_digest(dict(reversed(list(b.items()))))
    b["symbols"][0]["target_mean"] = 25.5
    assert rpd.snapshot_digest(a) != rpd.snapshot_digest(b)


def test_consensus_runs_without_the_forward_database(tmp_path, monkeypatch):
    ctx = consensus_ctx(tmp_path, monkeypatch)
    runner = ConsensusRunner(consensus_report(missing=["BBB"]))
    s2 = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=runner, clock=ticking_clock()))["S2_snapshot"]

    assert [c[0] for c in runner.calls] == [rpd.SELLSIDE_SCRIPT]
    assert s2.status == "degraded" and s2.row_count == 2
    assert "TETRA_PIT_FORWARD_PG_URL not set" in s2.gaps[0]
    assert "consensus missing for 1 symbol(s)" in s2.gaps
    assert "digest" in s2.evidence["sellside_consensus"]


def test_stale_or_failed_consensus_report_fails_the_stage(tmp_path, monkeypatch):
    ctx = consensus_ctx(tmp_path, monkeypatch)
    stale = ConsensusRunner(consensus_report(as_of="2026-11-19T23:30:00+00:00"))
    s2 = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=stale, clock=ticking_clock()))["S2_snapshot"]
    assert s2.status == "failed" and any("stale" in g for g in s2.gaps)
    assert "digest" not in s2.evidence["sellside_consensus"]

    failed = ConsensusRunner(consensus_report(status="failed", symbols=[], error_type="ValueError"))
    s2 = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=failed, clock=ticking_clock()))["S2_snapshot"]
    assert s2.status == "failed" and "consensus collection failed (ValueError)" in s2.gaps

    monkeypatch.setenv("TETRA_SELLSIDE_STATE_DIR", str(tmp_path / "empty-state"))
    nothing = ConsensusRunner(None)   # collector wrote no report at all
    s2 = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=nothing, clock=ticking_clock()))["S2_snapshot"]
    assert s2.status == "failed" and any("unreadable" in g for g in s2.gaps)


def test_consensus_capture_off_as_of_is_a_gap_and_symbols_file_is_required(tmp_path, monkeypatch):
    ctx = consensus_ctx(tmp_path, monkeypatch)
    runner = ConsensusRunner(consensus_report(as_of="2026-11-22T15:00:00+00:00"))   # Sunday catch-up
    s2 = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=runner, clock=ticking_clock()))["S2_snapshot"]
    assert "consensus captured 2026-11-22 (New York), not on as_of 2026-11-20" in s2.gaps
    assert "digest" in s2.evidence["sellside_consensus"]

    runner = ConsensusRunner(consensus_report())
    monkeypatch.setenv("TETRA_SELLSIDE_SYMBOLS_FILE", str(tmp_path / "nope.json"))
    s2 = by_stage(rpd.run_day(ctx, only={"S2"}, connect=None, runner=runner, clock=ticking_clock()))["S2_snapshot"]
    assert runner.calls == [] and s2.status == "degraded" and any("symbols file" in g for g in s2.gaps)


def test_weekend_skips_everything(tmp_path):
    runner = FakeRunner()
    results = rpd.run_day(make_ctx(tmp_path, as_of=date(2026, 11, 21)), only=None, connect=None,
                          runner=runner, clock=ticking_clock())

    assert runner.calls == []
    assert {r.status for r in results} == {"skipped"}


def test_timeout_is_failed(tmp_path):
    runner = FakeRunner(exits={S["paper"]: None})
    results = by_stage(rpd.run_day(make_ctx(tmp_path), only={"S5"}, connect=None, runner=runner,
                                   clock=ticking_clock()))

    assert results["S5_paper"].status == "failed"
    assert "timed out" in results["S5_paper"].gaps


def test_measured_rows_decide_ok_or_degraded(tmp_path, monkeypatch):
    @contextmanager
    def connect():
        yield object()

    stages = list(rpd.STAGES)
    stages[3] = rpd.Stage("S4_signals", rpd.plan_signals, lambda c, ctx, t: (42, FRIDAY, {"n": 42}))
    stages[4] = rpd.Stage("S5_paper", rpd.plan_paper, lambda c, ctx, t: (0, date(2026, 11, 19), {}))
    monkeypatch.setattr(rpd, "STAGES", tuple(stages))
    shadow_out = 'log line\n{\n  "as_of": "2026-11-20",\n  "paper_orders_inserted": 3\n}\n'
    runner = FakeRunner(outputs={S["paper"]: shadow_out})

    results = by_stage(rpd.run_day(make_ctx(tmp_path), only={"S4", "S5"}, connect=connect,
                                   runner=runner, clock=ticking_clock()))

    assert results["S4_signals"].status == "ok"
    assert results["S4_signals"].row_count == 42
    assert results["S5_paper"].status == "degraded"
    assert results["S5_paper"].gaps == ["no rows for 2026-11-20 (latest 2026-11-19)"]
    assert results["S5_paper"].evidence["summary"]["paper_orders_inserted"] == 3


def test_gaps_a_measure_reports_make_the_stage_degraded(tmp_path, monkeypatch):
    @contextmanager
    def connect():
        yield object()

    stages = list(rpd.STAGES)
    stages[2] = rpd.Stage("S3_eval", rpd.plan_eval,
                          lambda c, ctx, t: (1, FRIDAY, {"n": 1, "gaps": ["1 strategy_eval row(s) degraded this run"]}))
    monkeypatch.setattr(rpd, "STAGES", tuple(stages))

    results = by_stage(rpd.run_day(make_ctx(tmp_path), only={"S3"}, connect=connect,
                                   runner=FakeRunner(), clock=ticking_clock()))

    assert results["S3_eval"].status == "degraded"
    assert results["S3_eval"].gaps == ["1 strategy_eval row(s) degraded this run"]
    assert "gaps" not in results["S3_eval"].evidence


def test_measure_error_is_evidence_not_a_crash(tmp_path, monkeypatch):
    @contextmanager
    def connect():
        raise ConnectionError("db down")
        yield

    results = by_stage(rpd.run_day(make_ctx(tmp_path), only={"S4"}, connect=connect,
                                   runner=FakeRunner(), clock=ticking_clock()))

    assert results["S4_signals"].status == "degraded"
    assert "db down" in results["S4_signals"].evidence["measure_error"]


def test_last_json_object():
    assert rpd.last_json_object('x\n{\n  "a": 1\n}') == {"a": 1}
    assert rpd.last_json_object("no json here") is None
    assert rpd.last_json_object("{\n broken") is None


def test_dry_run_writes_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("TETRA_SELLSIDE_SYMBOLS_FILE")   # default: config/sellside_symbols.json
    run_dir = tmp_path / "run"
    assert rpd.main(["--dry-run", "--as-of", "2026-11-20", "--run-dir", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert f"S1_ingest: python {S['ingest']}" in out
    assert "S2_snapshot: skip" in out
    # the default symbols file is not shipped here, so the consensus job is planned as a skip with its reason
    assert ("S2_snapshot (consensus): skip  [sell-side symbols file "
            + str(rpd.ROOT / "config" / "sellside_symbols.json") + " missing: consensus snapshot not taken]") in out
    assert f"S3_eval: python {S['eval']}" in out
    assert not run_dir.exists()


def test_schema_constrains_status_and_keys_one_row_per_stage():
    sql = rpd.SCHEMA_SQL.read_text()
    assert "CREATE TABLE IF NOT EXISTS ops.pipeline_run" in sql
    for status in rpd.STATUSES:
        assert f"'{status}'" in sql
    assert "UNIQUE (run_id, stage)" in sql


def test_postgres_store_and_measure_round_trip(tmp_path, pg_database):
    from sqlalchemy import text

    _url, engine = pg_database
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA signals; CREATE TABLE signals.unified "
                             "(symbol TEXT, date DATE, created_at TIMESTAMPTZ DEFAULT NOW())")
        conn.exec_driver_sql("INSERT INTO signals.unified (symbol, date) VALUES "
                             "('AAA', '2026-11-20'), ('BBB', '2026-11-20'), ('AAA', '2026-11-19')")
    results = rpd.run_day(make_ctx(tmp_path), only=None, connect=engine.connect,
                          runner=FakeRunner(), clock=ticking_clock())
    got = by_stage(results)
    assert got["S4_signals"].status == "ok" and got["S4_signals"].row_count == 2
    # the price table and paper marks do not exist here: unreadable, recorded, not fatal
    assert got["S1_ingest"].status == "degraded"
    assert "output table unreadable" in got["S1_ingest"].gaps
    assert "error" in got["S5_paper"].evidence[
        "paper_book_marks[marks_on_as_of, pnl_on_as_of, latest_date]"]

    rpd.store(engine, "run-1", FRIDAY, results, "abc123")
    rpd.store(engine, "run-2", FRIDAY, results, "abc123")  # schema DDL is idempotent
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT stage, status, gaps FROM ops.pipeline_run "
                                 "WHERE run_id = 'run-1' ORDER BY stage")).all()
    assert [r.stage for r in rows] == ["S1_ingest", "S2_snapshot", "S3_eval", "S4_signals", "S5_paper"]
    assert rows[1].status == "degraded" and "TETRA_PIT_FORWARD_PG_URL" in rows[1].gaps[0]
    assert got["S3_eval"].status == "degraded"  # strategy_eval absent here: unreadable, recorded


def test_postgres_degraded_eval_row_makes_s3_degraded(tmp_path, pg_database):
    from datetime import datetime as dt

    _url, engine = pg_database
    table = rpd.TABLES["strategy_eval"]
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {table.split('.')[0]}; CREATE TABLE {table} "
                             "(strategy_key TEXT, as_of DATE, status TEXT, evaluated_at TIMESTAMPTZ)")
        # written "now" by the evaluation job: after the ticking clock's start
        for key, status in (("trend_tilt", "ok"), ("buyhold_60_40", "degraded")):
            conn.exec_driver_sql(f"INSERT INTO {table} VALUES (%s, %s, %s, %s)",
                                 (key, FRIDAY, status, dt(2026, 11, 20, 23, 30, tzinfo=timezone.utc)))
    got = by_stage(rpd.run_day(make_ctx(tmp_path), only={"S3"}, connect=engine.connect,
                               runner=FakeRunner(), clock=ticking_clock()))

    assert got["S3_eval"].status == "degraded"
    assert got["S3_eval"].row_count == 2
    assert got["S3_eval"].gaps == ["1 strategy_eval row(s) degraded this run"]
    assert got["S3_eval"].evidence["strategy_eval[rows_this_run, degraded_this_run, latest_as_of]"][:2] == [2, 1]


def test_commit_comes_from_export_version_when_the_tree_has_no_git(tmp_path):
    assert rpd.git_commit(tmp_path) is None
    (tmp_path / "EXPORT_VERSION").write_text("format\t1\ncommit\t" + "ab" * 20 + "\nexported_at\t2026-11-29T22:07:46Z\n")
    assert rpd.git_commit(tmp_path) == "ab" * 20


def test_ingest_window_follows_as_of_so_a_rerun_for_an_earlier_day_is_not_inverted(tmp_path):
    argv, _ = rpd.plan_ingest(make_ctx(tmp_path, as_of=FRIDAY))
    start = argv[argv.index("--start-date") + 1]
    end = argv[argv.index("--end-date") + 1]
    assert (start, end) == ("2026-11-19", "2026-11-20")
