"""run_platform_day.py: the single daily entry of the platform.

Runs five stages in order and writes one row per stage to ops.pipeline_run
(schema/ops_pipeline_run_v1.sql):

    S1_ingest    daily ingest job (macro series skipped and marked degraded without a FRED key)
    S2_snapshot  forward point-in-time fetch (--jobs prices,macro,expectations,freeze) into the
                 forward database ($TETRA_PIT_FORWARD_PG_URL, passed by name, never by value);
                 macro left out and marked degraded without a FRED key, the forward part skipped
                 without the forward database URL. Then the sell-side consensus snapshot: its
                 daily report is copied into the run dir and its sellside_snapshot_digest@v1 goes
                 in the S2 row
    S3_eval      strategy evaluation job (backtest + stress + scenarios per strategy)
    S4_signals   analysis job (all analysis stages, LLM optional)
    S5_paper     paper-trading cycle

The jobs themselves are ordinary command-line scripts and are not part of this showcase:
STAGE_SCRIPTS names them, and the tests replace the subprocess runner with a fake. The
measure_* queries read the tables named in TABLES.

A failed or degraded stage never stops the later ones; every gap is written down instead.
The same rows also go to <run dir>/receipt.json, so a run with the database down still
leaves evidence. Exit: 0 no stage failed, 1 a stage failed or the rows could not be stored.

    python pipeline/run_platform_day.py                 # today (New York date)
    python pipeline/run_platform_day.py --as-of 2026-11-20 --only S1,S4 --no-llm
    python pipeline/run_platform_day.py --dry-run       # print the plan, run nothing
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_SQL = Path(__file__).resolve().parent / "schema" / "ops_pipeline_run_v1.sql"
STATUSES = ("ok", "degraded", "failed", "skipped")
DATABASE_URL_ENV = "TETRA_DATABASE_URL"         # platform database: stage outputs and ops.pipeline_run
FORWARD_URL_ENV = "TETRA_PIT_FORWARD_PG_URL"   # forward database (forward/deploy/env.example)
ANCHOR_FILE_ENV = "TETRA_PIT_FORWARD_ANCHOR_FILE"  # e.g. /var/lib/tetra-pit-forward/anchors/heads.jsonl
SELLSIDE_STATE_ENV = "TETRA_SELLSIDE_STATE_DIR"      # collector state root (series/, daily/, alert-state.json)
SELLSIDE_SYMBOLS_ENV = "TETRA_SELLSIDE_SYMBOLS_FILE"  # JSON list or {"symbols": [...]}
SELLSIDE_DIGEST = "sellside_snapshot_digest@v1"

# Stage jobs, relative to ROOT. Each is a plain CLI that exits non-zero on failure and may print a
# trailing JSON summary; none of them ships with this showcase.
STAGE_SCRIPTS = {
    "ingest": "jobs/daily_ingest.py",
    "forward_fetch": "jobs/pit_forward_fetch.py",
    "sellside": "jobs/sellside_collect.py",
    "eval": "jobs/strategy_eval.py",
    "signals": "jobs/analysis.py",
    "paper": "jobs/paper_cycle.py",
}
SELLSIDE_SCRIPT = STAGE_SCRIPTS["sellside"]

# Output tables the measures read. Module constants, never user input, so they are formatted into
# the SQL text; every value goes in as a bound parameter.
TABLES = {
    "prices": "market.ohlcv",
    "macro": "economic.values",
    "news": "news.articles",
    "prediction_markets": "market.prediction_snapshots",
    "strategy_eval": "platform.strategy_eval",
    "signals": "signals.unified",
    "paper_marks": "platform.paper_book_marks",
}
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@dataclass
class StageResult:
    stage: str
    status: str
    started_at: datetime
    finished_at: datetime
    exit_code: int | None = None
    row_count: int | None = None
    latest_data_date: date | None = None
    gaps: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "exit_code": self.exit_code,
            "row_count": self.row_count,
            "latest_data_date": self.latest_data_date.isoformat() if self.latest_data_date else None,
            "gaps": self.gaps,
            "evidence": self.evidence,
        }


@dataclass
class Context:
    as_of: date
    run_dir: Path
    fred_key: bool
    llm_args: list[str]
    timeout: int
    forward_url: str | None = None


@dataclass
class Stage:
    name: str
    # returns (argv after the python executable, gaps known before running) or (None, reason)
    plan: Callable[[Context], tuple[list[str] | None, list[str]]]
    # queries the stage's output tables after it ran: (row_count, latest_data_date, evidence)
    measure: Callable[[Any, Context, datetime], tuple[int | None, date | None, dict[str, Any]]] | None
    # a second job in the same stage, run after the first (or alone when the first is skipped):
    # (ctx, started, runner, log_path) -> (status ok/degraded/failed, rows, gaps, evidence)
    extra: Callable[..., tuple[str, int | None, list[str], dict[str, Any]]] | None = None


# --- plans -------------------------------------------------------------------------------

def plan_ingest(ctx: Context) -> tuple[list[str] | None, list[str]]:
    # both ends, tied to as_of: the ingest's default start is "yesterday" by the clock, so a rerun
    # for an earlier as_of asked for a window that ends before it starts (2026-11-30: FRED 400 x75)
    argv = [STAGE_SCRIPTS["ingest"], "--start-date", (ctx.as_of - timedelta(days=1)).isoformat(),
            "--end-date", ctx.as_of.isoformat()]
    gaps = []
    if not ctx.fred_key:
        argv.append("--skip-economic")
        gaps.append("FRED key missing: economic series skipped")
    return argv, gaps


def plan_snapshot(ctx: Context) -> tuple[list[str] | None, list[str]]:
    if not ctx.forward_url:
        return None, [f"{FORWARD_URL_ENV} not set: no forward database to write to"]
    jobs, gaps = ["prices", "expectations", "freeze"], []
    if ctx.fred_key:
        jobs.insert(1, "macro")
    else:
        gaps.append("FRED key missing: forward macro job skipped")
    argv = [STAGE_SCRIPTS["forward_fetch"], "--pg-url-env", FORWARD_URL_ENV, "--jobs", ",".join(jobs),
            "--raw-dir", str(ctx.run_dir / "pit_forward_raw")]
    if os.environ.get("TETRA_PIT_FORWARD_RAW_DIR"):
        argv[-1] = os.environ["TETRA_PIT_FORWARD_RAW_DIR"]
    # the freeze job computes the unanchored_evidence audit mark (design 3.2) only from an anchor log
    anchor_file = os.environ.get(ANCHOR_FILE_ENV)
    if not anchor_file:
        gaps.append(f"{ANCHOR_FILE_ENV} not set: freeze unanchored_evidence not computed")
    elif not Path(anchor_file).is_file():
        gaps.append(f"anchor log {anchor_file} missing: freeze unanchored_evidence not computed")
    else:
        argv += ["--anchor-file", anchor_file]
    return argv, gaps


def sellside_paths(ctx: Context) -> tuple[Path, Path]:
    """(symbols file, state root). Default state sits next to the platform run dirs so the
    alert-state (each alert reported once) survives across days."""
    symbols = Path(os.environ.get(SELLSIDE_SYMBOLS_ENV) or ROOT / "config" / "sellside_symbols.json")
    state = os.environ.get(SELLSIDE_STATE_ENV)
    return symbols.resolve(), (Path(state) if state else platform_base() / "sellside").resolve()


def plan_consensus(ctx: Context) -> tuple[list[str] | None, list[str]]:
    symbols, state = sellside_paths(ctx)
    if not symbols.is_file():
        return None, [f"sell-side symbols file {symbols} missing: consensus snapshot not taken"]
    return [SELLSIDE_SCRIPT, "--symbols", str(symbols), "--state", str(state)], []


def snapshot_digest(report: dict) -> str:
    """sellside_snapshot_digest@v1: sha256 of the collector's daily report as canonical JSON
    (sorted keys, no whitespace, UTF-8). Recompute from the copy in the run dir to verify."""
    body = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def sellside_consensus(ctx: Context, started: datetime, runner, log_path: Path):
    """S2 second job: take the sell-side consensus snapshot and pin it by digest.
    The collector always exits 0, so success is read from the report it wrote. Like the forward
    jobs it can only capture what is published now; a capture on another New York date than
    as_of (a rerun, a weekend catch-up) is written down as a gap."""
    argv, gaps = plan_consensus(ctx)
    if argv is None:
        return "degraded", None, gaps, {}
    evidence: dict[str, Any] = {"command": " ".join(argv)}
    exit_code, _output = runner(argv, log_path, ctx.timeout)
    if exit_code is None or exit_code != 0:
        return "failed", None, [f"consensus collector {'timed out' if exit_code is None else f'exit code {exit_code}'}"], evidence
    state = Path(argv[argv.index("--state") + 1])
    try:
        report = json.loads((state / "latest.json").read_text())
        as_of = datetime.fromisoformat(report["as_of"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return "failed", None, [f"consensus report unreadable: {type(exc).__name__}"], evidence
    if as_of < started:
        return "failed", None, [f"consensus report is stale (as_of {report['as_of']}): this run wrote none"], evidence
    copy = ctx.run_dir / "sellside_consensus_snapshot.json"
    copy.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    rows = len(report.get("symbols") or [])
    evidence.update({
        "digest": snapshot_digest(report), "digest_version": SELLSIDE_DIGEST, "snapshot_file": str(copy),
        "as_of": report["as_of"], "status": report.get("status"), "requested": len(report.get("requested") or []),
        "covered": rows, "not_covered": len(report.get("not_covered") or []),
        "missing": report.get("missing") or [], "closes_missing": report.get("closes_missing") or [],
        "new_changes": len(report.get("new_changes") or []),
    })
    if report.get("status") == "failed":
        return "failed", rows, [f"consensus collection failed ({report.get('error_type') or 'no symbol covered'})"], evidence
    captured = as_of.astimezone(ZoneInfo("America/New_York")).date()
    if captured != ctx.as_of:
        gaps.append(f"consensus captured {captured.isoformat()} (New York), not on as_of {ctx.as_of.isoformat()}")
    if report.get("missing"):
        gaps.append(f"consensus missing for {len(report['missing'])} symbol(s)")
    if report.get("closes_missing"):
        gaps.append(f"consensus closes missing for {len(report['closes_missing'])} symbol(s)")
    return ("degraded" if gaps else "ok"), rows, gaps, evidence


def plan_eval(ctx: Context) -> tuple[list[str] | None, list[str]]:
    return [STAGE_SCRIPTS["eval"], "--as-of", ctx.as_of.isoformat(), "--out", str(ctx.run_dir)], []


def plan_signals(ctx: Context) -> tuple[list[str] | None, list[str]]:
    return [STAGE_SCRIPTS["signals"], "--stage", "all", "--as-of", ctx.as_of.isoformat(), *ctx.llm_args], []


def plan_paper(ctx: Context) -> tuple[list[str] | None, list[str]]:
    return [STAGE_SCRIPTS["paper"], "--as-of", ctx.as_of.isoformat()], []


# --- measures ----------------------------------------------------------------------------

def _scalar_row(conn, sql: str, **params) -> tuple:
    from sqlalchemy import text

    return tuple(conn.execute(text(sql), params).one())


def _probe(conn, evidence: dict, key: str, sql: str, **params) -> tuple | None:
    """Run one evidence query; a missing table becomes a recorded error, not a crash."""
    try:
        with conn.begin_nested():
            row = _scalar_row(conn, sql, **params)
    except Exception as exc:  # noqa: BLE001 - any failure here is evidence, not a stop
        evidence[key] = {"error": type(exc).__name__ + ": " + str(exc).splitlines()[0][:200]}
        return None
    evidence[key] = [v.isoformat() if isinstance(v, (date, datetime)) else v for v in row]
    return row


def measure_ingest(conn, ctx: Context, started: datetime):
    ev: dict[str, Any] = {}
    prices = TABLES["prices"]
    ohlcv = _probe(conn, ev, f"{prices}[rows_on_as_of, latest_date]",
                   f"SELECT COUNT(*) FILTER (WHERE timestamp::date = :d), MAX(timestamp)::date FROM {prices}",
                   d=ctx.as_of)
    # the other sources: rows ingested by this run and the newest data date they carry
    for key, date_col in (("macro", "timestamp"), ("news", "published_at"), ("prediction_markets", "snapshot_time")):
        table = TABLES[key]
        _probe(conn, ev, f"{table}[rows_this_run, latest_date]",
               f"SELECT COUNT(*) FILTER (WHERE ingested_at >= :t), MAX({date_col})::date FROM {table}", t=started)
    if ohlcv is None:
        return None, None, ev
    return int(ohlcv[0] or 0), ohlcv[1], ev


def measure_eval(conn, ctx: Context, started: datetime):
    ev: dict[str, Any] = {}
    row = _probe(conn, ev, "strategy_eval[rows_this_run, degraded_this_run, latest_as_of]",
                 "SELECT COUNT(*) FILTER (WHERE evaluated_at >= :t), "
                 "COUNT(*) FILTER (WHERE evaluated_at >= :t AND status <> 'ok'), MAX(as_of) "
                 f"FROM {TABLES['strategy_eval']}", t=started)
    if row is None:
        return None, None, ev
    if row[1]:
        ev["gaps"] = [f"{int(row[1])} strategy_eval row(s) degraded this run"]
    return int(row[0] or 0), row[2], ev


def measure_signals(conn, ctx: Context, started: datetime):
    ev: dict[str, Any] = {}
    row = _probe(conn, ev, "signals[rows_on_as_of, latest_date, last_created_at]",
                 "SELECT COUNT(*) FILTER (WHERE date = :d), MAX(date), MAX(created_at) "
                 f"FROM {TABLES['signals']}", d=ctx.as_of)
    if row is None:
        return None, None, ev
    return int(row[0] or 0), row[1], ev


def measure_snapshot(conn, ctx: Context, started: datetime):
    """Forward database (not ``conn``): runs and expectation rows this stage wrote, chain head."""
    from sqlalchemy import create_engine

    ev: dict[str, Any] = {}
    engine = create_engine(ctx.forward_url)
    try:
        with engine.connect() as fconn:
            _probe(fconn, ev, "forward_fetch_run[runs_this_stage, failed_runs, head_run_id, head_row_hash]",
                   "SELECT COUNT(*) FILTER (WHERE started_at >= :t), "
                   "COUNT(*) FILTER (WHERE started_at >= :t AND payload->'failures' <> '{}'::jsonb), "
                   "MAX(run_id), (SELECT row_hash FROM pit.forward_fetch_run ORDER BY run_id DESC LIMIT 1) "
                   "FROM pit.forward_fetch_run", t=started)
            obs = _probe(fconn, ev, "expectation_observation[rows_this_stage, keys_covered, latest_fetch_date]",
                         "SELECT COUNT(*) FILTER (WHERE o.fetched_at >= :t), "
                         "COUNT(DISTINCT (o.release_id, o.quantity_code, o.source_key)), "
                         "MAX((o.fetched_at AT TIME ZONE 'America/New_York')::date) "
                         "FROM pit.expectation_observation o", t=started)
            seen = _probe(fconn, ev, "expectations_run[keys_seen_this_stage, no_quantity_version]",
                          "SELECT COALESCE(SUM((SELECT COUNT(*) FROM jsonb_object_keys(payload->'seen'))), 0)::bigint, "
                          "COALESCE(jsonb_agg(payload->'no_quantity_version') FILTER "
                          "(WHERE jsonb_array_length(payload->'no_quantity_version') > 0), '[]'::jsonb) "
                          "FROM pit.forward_fetch_run WHERE job = 'expectations' AND started_at >= :t "
                          "AND payload ? 'seen'", t=started)
            _probe(fconn, ev, "expectation_freeze[rows_this_stage, frozen, stale, missing]",
                   "SELECT COUNT(*), COUNT(*) FILTER (WHERE outcome = 'frozen'), "
                   "COUNT(*) FILTER (WHERE outcome = 'stale'), COUNT(*) FILTER (WHERE outcome = 'missing') "
                   "FROM pit.expectation_freeze WHERE computed_at >= :t", t=started)
            _probe(fconn, ev, "price_daily[rows_this_stage, latest_trade_date]",
                   "SELECT COUNT(*) FILTER (WHERE fetched_at >= :t), MAX(trade_date) FROM pit.price_daily "
                   "WHERE NOT backfilled", t=started)
    finally:
        engine.dispose()
    if obs is None or seen is None:
        return None, None, ev
    # rows = keys confirmed this stage (an unchanged value writes no row but is still a snapshot)
    return int(seen[0] or 0), obs[2], ev


def measure_paper(conn, ctx: Context, started: datetime):
    ev: dict[str, Any] = {}
    row = _probe(conn, ev, "paper_book_marks[marks_on_as_of, pnl_on_as_of, latest_date]",
                 "SELECT COUNT(*) FILTER (WHERE as_of = :d), "
                 "SUM(pnl) FILTER (WHERE as_of = :d), MAX(as_of) "
                 f"FROM {TABLES['paper_marks']}", d=ctx.as_of)
    if row is None:
        return None, None, ev
    if row[1] is not None:
        ev["paper_book_marks[marks_on_as_of, pnl_on_as_of, latest_date]"][1] = float(row[1])
    return int(row[0] or 0), row[2], ev


STAGES: tuple[Stage, ...] = (
    Stage("S1_ingest", plan_ingest, measure_ingest),
    Stage("S2_snapshot", plan_snapshot, measure_snapshot, sellside_consensus),
    Stage("S3_eval", plan_eval, measure_eval),
    Stage("S4_signals", plan_signals, measure_signals),
    Stage("S5_paper", plan_paper, measure_paper),
)


# --- running -----------------------------------------------------------------------------

def run_subprocess(argv: list[str], log_path: Path, timeout: int) -> tuple[int | None, str]:
    """Run one stage script; returns (exit code or None on timeout, stdout tail)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH")) if p)
    with log_path.open("w") as log:
        try:
            proc = subprocess.run([sys.executable, *argv], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode(errors="replace")
            log.write(out)
            return None, out[-4000:]
        log.write(proc.stdout)
    return proc.returncode, proc.stdout[-4000:]


def last_json_object(output: str) -> dict | None:
    """The trailing pretty-printed JSON summary a stage script prints, if any."""
    lines = output.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == "{":
            try:
                value = json.loads("\n".join(lines[i:]))
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def classify(exit_code: int | None, rows: int | None, latest: date | None, as_of: date,
             gaps: list[str], measured: bool) -> str:
    if exit_code is None:
        gaps.append("timed out")
        return "failed"
    if exit_code != 0:
        gaps.append(f"exit code {exit_code}")
        return "failed"
    if not measured:
        gaps.append("output not measured: database unavailable")
    elif rows is None:
        gaps.append("output table unreadable")
    elif rows == 0:
        gaps.append(f"no rows for {as_of.isoformat()}"
                    + (f" (latest {latest.isoformat()})" if latest else ""))
    return "degraded" if gaps else "ok"


def run_day(ctx: Context, *, only: set[str] | None, connect: Callable[[], Any] | None,
            runner: Callable[[list[str], Path, int], tuple[int | None, str]] = run_subprocess,
            clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> list[StageResult]:
    results = []
    weekend = ctx.as_of.weekday() >= 5
    for n, stage in enumerate(STAGES, 1):
        started = clock()
        if only is not None and stage.name.split("_")[0] not in only:
            results.append(StageResult(stage.name, "skipped", started, clock(), gaps=["excluded by --only"]))
            continue
        if weekend:
            results.append(StageResult(stage.name, "skipped", started, clock(), gaps=["not a trading day"]))
            continue
        argv, gaps = stage.plan(ctx)
        if argv is None and stage.extra is None:
            results.append(StageResult(stage.name, "skipped", started, clock(), gaps=gaps))
            continue
        rows = latest = exit_code = None
        evidence: dict[str, Any] = {}
        status = "skipped"
        if argv is not None:
            status, exit_code, rows, latest = _run_main(stage, ctx, argv, n, started, gaps, evidence, connect, runner)
        if stage.extra is not None:
            x_status, x_rows, x_gaps, x_evidence = stage.extra(
                ctx, started, runner, ctx.run_dir / f"{n}-{stage.name}-{stage.extra.__name__}.log")
            gaps.extend(x_gaps)
            evidence[stage.extra.__name__] = x_evidence
            if argv is None:
                rows = x_rows
            status = max(status, x_status, key=("skipped", "ok", "degraded", "failed").index)
            if status == "ok" and gaps:
                status = "degraded"
        results.append(StageResult(stage.name, status, started, clock(), exit_code, rows, latest, gaps, evidence))
    return results


def _run_main(stage, ctx, argv, n, started, gaps, evidence, connect, runner):
    exit_code, output = runner(argv, ctx.run_dir / f"{n}-{stage.name}.log", ctx.timeout)
    rows = latest = None
    evidence["command"] = " ".join(argv)
    summary = last_json_object(output)
    if summary is not None:
        evidence["summary"] = summary
    measured = False
    if stage.measure is not None and connect is not None:
        try:
            with connect() as conn:
                rows, latest, ev = stage.measure(conn, ctx, started)
            measured = True
            gaps.extend(ev.pop("gaps", []))  # a measure may report degradation the row count can't show
            evidence.update(ev)
        except Exception as exc:  # noqa: BLE001
            evidence["measure_error"] = type(exc).__name__ + ": " + str(exc).splitlines()[0][:200]
    status = classify(exit_code, rows, latest, ctx.as_of, gaps, measured)
    return status, exit_code, rows, latest


def git_commit(root: Path = ROOT) -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    # the server runs an export tree with no git history (deploy/export_tree.py): its commit is in EXPORT_VERSION
    try:
        for line in (root / "EXPORT_VERSION").read_text().splitlines():
            key, _, value = line.partition("\t")
            if key == "commit" and value.strip():
                return value.strip()
    except OSError:
        pass
    return None


def store(engine, run_id: str, as_of: date, results: list[StageResult], commit: str | None) -> None:
    from sqlalchemy import text

    insert = text(
        "INSERT INTO ops.pipeline_run (run_id, as_of, stage, status, started_at, finished_at, "
        "exit_code, row_count, latest_data_date, gaps, evidence, git_commit, host) VALUES "
        "(:run_id, :as_of, :stage, :status, :started_at, :finished_at, :exit_code, :row_count, "
        ":latest_data_date, CAST(:gaps AS JSONB), CAST(:evidence AS JSONB), :git_commit, :host)"
    )
    with engine.begin() as conn:
        conn.exec_driver_sql(SCHEMA_SQL.read_text())
        for r in results:
            conn.execute(insert, {
                "run_id": run_id, "as_of": as_of, "stage": r.stage, "status": r.status,
                "started_at": r.started_at, "finished_at": r.finished_at, "exit_code": r.exit_code,
                "row_count": r.row_count, "latest_data_date": r.latest_data_date,
                "gaps": json.dumps(r.gaps), "evidence": json.dumps(r.evidence, default=str),
                "git_commit": commit, "host": socket.gethostname(),
            })


def fred_key_present() -> bool:
    """Keys come from the environment only (the unit's root-only environment file)."""
    return bool((os.environ.get("FRED_API_KEY") or "").strip())


def create_engine_from_env():
    """Platform database engine from $TETRA_DATABASE_URL. Stands in for the platform's own engine
    factory (connection pooling and settings live there); raises when the variable is unset."""
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise RuntimeError(f"{DATABASE_URL_ENV} not set")
    from sqlalchemy import create_engine

    return create_engine(url, pool_pre_ping=True)


def platform_base() -> Path:
    return Path(os.environ.get("STATE_DIRECTORY") or ROOT / "data" / "platform_runs")


def default_run_dir(run_id: str) -> Path:
    return platform_base() / "platform" / run_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--as-of", help="ISO date (default: today in New York)")
    parser.add_argument("--only", help="comma list of stage keys to run, e.g. S1,S4")
    parser.add_argument("--no-llm", action="store_true", help="pass --no-llm to the signal stage")
    parser.add_argument("--llm-provider", help="pass --llm-provider to the signal stage")
    parser.add_argument("--timeout", type=int, default=3600, help="seconds per stage")
    parser.add_argument("--run-dir", type=Path, help="where logs and receipt.json go")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, run nothing, write nothing")
    args = parser.parse_args(argv)

    as_of = date.fromisoformat(args.as_of) if args.as_of else datetime.now(ZoneInfo("America/New_York")).date()
    only = {s.strip().upper() for s in args.only.split(",")} if args.only else None
    llm_args = ["--no-llm"] if args.no_llm else (["--llm-provider", args.llm_provider] if args.llm_provider else [])
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    run_dir = args.run_dir or default_run_dir(run_id)
    ctx = Context(as_of, run_dir, fred_key_present(), llm_args, args.timeout,
                  os.environ.get(FORWARD_URL_ENV) or None)

    if args.dry_run:
        print(f"dry-run as_of={as_of} fred_key={'yes' if ctx.fred_key else 'no'} run_dir={run_dir}")
        for stage in STAGES:
            planned, gaps = stage.plan(ctx)
            what = ("python " + " ".join(planned)) if planned else "skip"
            print(f"  {stage.name}: {what}" + (f"  [{'; '.join(gaps)}]" if gaps else ""))
            if stage.name == "S2_snapshot":
                planned, gaps = plan_consensus(ctx)
                what = ("python " + " ".join(planned)) if planned else "skip"
                print(f"  {stage.name} (consensus): {what}" + (f"  [{'; '.join(gaps)}]" if gaps else ""))
        return 0

    run_dir.mkdir(parents=True, exist_ok=True)
    engine = None
    try:
        engine = create_engine_from_env()
    except Exception as exc:  # noqa: BLE001
        print(f"WARN database engine unavailable: {exc}", file=sys.stderr)
    connect = engine.connect if engine is not None else None

    results = run_day(ctx, only=only, connect=connect)
    commit = git_commit()
    stored, store_error = False, None
    if engine is not None:
        try:
            store(engine, run_id, as_of, results, commit)
            stored = True
        except Exception as exc:  # noqa: BLE001
            store_error = type(exc).__name__ + ": " + str(exc).splitlines()[0][:300]
    receipt = {"run_id": run_id, "as_of": as_of.isoformat(), "git_commit": commit,
               "stored_in_ops_pipeline_run": stored, "store_error": store_error,
               "stages": [r.as_json() for r in results]}
    (run_dir / "receipt.json").write_text(json.dumps(receipt, indent=2, default=str))
    for r in results:
        print(f"{r.stage:12} {r.status:8} rows={r.row_count} latest={r.latest_data_date} "
              + "; ".join(r.gaps))
    print(f"receipt {run_dir / 'receipt.json'} stored={stored}" + (f" ({store_error})" if store_error else ""))
    return 1 if (not stored or any(r.status == "failed" for r in results)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
