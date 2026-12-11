"""Daily driver for the paper books, run by a scheduler (launchd or a systemd timer).

usage: python strategy_lab/paper_daily.py [--book trend_tilt_v1] [--book rp_absmom_v1]
                                          [--paper-root DIR] [--data-dir DIR] [--log-dir DIR]
                                          [--alert-issue [OWNER/REPO]#N] [--grace-hours H]
                                          [--no-refresh] [--no-alert] [--now ISO]
       python strategy_lab/paper_daily.py --check-observation [--book ...] [--paper-root DIR]

One run brings each book up to the latest NYSE session whose close is at least
15 minutes old (exchange calendar, so holidays and early closes are handled).
It is idempotent: a book already at that session is left alone without touching
the network, so the scheduler can fire it several times an evening and again on wake.

Before a step the run refuses to write and raises an alert when
  code_drift     the checkout's code_sha256 differs from the book's open event
  data_missing   a session between the ledger and the target has no bar, once
                 the close is older than --grace-hours (before that: "waiting")
  price_anomaly  a non-session bar, a non-positive or missing price, or a daily
                 move larger than --max-move on a new bar
  error          the ledger fails verification or the step raises
and after a step it alerts on nav_jump (|NAV change| > --max-nav-move between
consecutive events; the ledger is append-only, so this one is after the fact).

Every run appends one JSON line per book to <log-dir>/paper_daily.jsonl. Alerts go
to an ``AlertSink`` once per (book, kind, target session): standard error by default,
or a GitHub issue comment (through ``gh``) when --alert-issue names one.

Each line of a book whose ledger verifies carries observation_sessions (sessions marked
after the open), observation_required (20) and observation_complete: a paper book is
reported only after a full observation period of 20 trading days. --check-observation
reads the ledgers and nothing else (no step, no price load, no alert, no log line) and
exits 0 only when every selected book has a verifying ledger and a complete observation
period, so a reporting step can be gated on it.

Books come from ``BOOKS``, a registry of ``Book(weights, code_sha256)``; prices from a
``PriceLoader``. The default loader reads a closes CSV; the market-data fetcher that
refreshed it in the original deployment is not part of this repository.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from strategy_lab import paper  # noqa: E402
from strategy_lab import risk_parity_momentum as rp  # noqa: E402
from strategy_lab.backtest import strategies  # noqa: E402

NY = ZoneInfo("America/New_York")
SETTLE = pd.Timedelta(minutes=15)  # prices are read only after 16:15 New York time
MARKER = "<!-- tetra-paper-daily -->"
STATE_DIR = Path(os.environ.get("TETRA_STATE_DIR") or Path.home() / ".tetra")


# ---------------------------------------------------------------- book registry

@dataclass(frozen=True)
class Book:
    """A paper book the driver can advance: the weights function ``paper.step`` calls, and the
    hash of the code that defines it (pinned in the book's open event)."""
    weights: Callable
    code_sha256: Callable[[], str]


def code_sha256_of(*rel_paths):
    """sha256 over (path, bytes) of the given files, relative to the repository root."""
    def digest():
        h = hashlib.sha256()
        for rel in rel_paths:
            with open(os.path.join(ROOT, rel), "rb") as f:
                h.update(rel.encode() + b"\0" + f.read())
        return h.hexdigest()
    return digest


TREND_TILT_ID = "trend_tilt_v1"
BOOKS = {
    TREND_TILT_ID: Book(strategies.trend_tilt,
                        code_sha256_of("strategy_lab/backtest/strategies.py", "strategy_lab/paper.py")),
    rp.STRATEGY_ID: Book(rp.weights,
                         code_sha256_of("strategy_lab/risk_parity_momentum.py", "strategy_lab/paper.py",
                                        "strategy_lab/backtest/engine.py")),
}


# ---------------------------------------------------------------- prices

PriceLoader = Callable[[str, bool, object], pd.DataFrame]   # (data_dir, refresh, end) -> closes


def load_price_csv(data_dir, refresh, end):
    """Adjusted closes from <data_dir>/closes.csv (a ``date`` column, one column per ETF of
    ``rp.UNIVERSE``), cut at today's bar before 16:15 New York time, plus the CASH column.
    ``refresh`` is accepted for the loader interface; this loader never fetches."""
    px = pd.read_csv(os.path.join(data_dir, "closes.csv"), index_col="date", parse_dates=["date"])
    px = px[rp.UNIVERSE].sort_index()
    assert not px.isna().any().any(), "gaps in price matrix"
    now_ny = dt.datetime.now(NY)
    today = pd.Timestamp(now_ny.date())
    if px.index[-1] == today and (now_ny.hour, now_ny.minute) < (16, 15):
        px = px.iloc[:-1]
    if end:
        px = px.loc[:pd.Timestamp(end)]
    return rp.add_cash(px)


# ---------------------------------------------------------------- alert sinks

class AlertSink(Protocol):
    def post(self, rec: dict, body: str) -> None:
        """Deliver one alert; raise on failure (the run records the error and goes on)."""


class StderrSink:
    def post(self, rec, body):
        print(body, file=sys.stderr, end="")


class GitHubIssueSink:
    """A comment on issue ``N`` through the gh CLI. ``repo`` empty: gh resolves the repository
    from the checkout's git remote."""

    def __init__(self, target):
        repo, _, num = target.rpartition("#")
        if not num.isdigit():
            raise ValueError(f"--alert-issue wants [OWNER/REPO]#N, got {target!r}")
        self.repo, self.num = repo, num

    def post(self, rec, body):
        cmd = ["gh", "issue", "comment", self.num, *(["-R", self.repo] if self.repo else []), "--body-file", "-"]
        r = subprocess.run(cmd, input=body, text=True, capture_output=True, timeout=120, cwd=ROOT)
        if r.returncode != 0:
            raise RuntimeError(f"gh issue comment failed: {r.stderr.strip()}")


def make_sink(opts):
    return GitHubIssueSink(opts.alert_issue) if opts.alert_issue else StderrSink()


# ---------------------------------------------------------------- driver

def nyse_sessions(start, end):
    """Sessions in [start, end] as a frame indexed by date with a UTC market_close."""
    import pandas_market_calendars as mcal
    sched = mcal.get_calendar("NYSE").schedule(start_date=start, end_date=end)
    sched.index = pd.DatetimeIndex(sched.index).normalize().tz_localize(None)
    return sched[["market_close"]]


def target_session(now_utc, sessions_fn=nyse_sessions):
    """(date, close_utc) of the latest session whose close + 15 min is <= now."""
    today = now_utc.astimezone(NY).date()
    sched = sessions_fn(today - dt.timedelta(days=14), today)
    ready = sched[sched["market_close"] + SETTLE <= pd.Timestamp(now_utc)]
    if ready.empty:
        raise RuntimeError("no settled NYSE session in the last 14 days")
    return ready.index[-1], ready["market_close"].iloc[-1]


def check_prices(px, last_date, target, sessions):
    """Problems with the bars after the ledger's last date, as (kind, detail) pairs."""
    problems = []
    want = [d for d in sessions if last_date < d <= target]
    have = [d for d in px.index if last_date < d <= target]
    missing = [d for d in want if d not in set(have)]
    extra = [d for d in have if d not in set(want)]
    if missing:
        problems.append(("data_missing", "no bar for " + ", ".join(str(d.date()) for d in missing)))
    if extra:
        problems.append(("price_anomaly",
                         "bar on a non-session date " + ", ".join(str(d.date()) for d in extra)))
    if last_date not in px.index:
        problems.append(("error", f"price frame has no bar for ledger date {last_date.date()}"))
        return problems
    window = px.loc[last_date:target]
    bad = window.columns[(window.isna() | (window <= 0)).any()].tolist()
    if bad:
        problems.append(("price_anomaly", "missing or non-positive price: " + ", ".join(bad)))
    return problems


def check_moves(px, last_date, target, max_move):
    window = px.loc[last_date:target]
    moves = window.pct_change().iloc[1:]
    out = []
    for d, row in moves.iterrows():
        for t, r in row.items():
            if pd.notna(r) and abs(r) > max_move:
                out.append(f"{t} {d.date()} {r:+.2%}")
    return [("price_anomaly", "daily move over limit: " + ", ".join(out))] if out else []


def check_nav(events, start, max_nav_move):
    out = []
    for prev, e in zip(events[start - 1:], events[start:]):
        r = e["nav"] / prev["nav"] - 1.0
        if abs(r) > max_nav_move:
            out.append(f"{prev['date']}->{e['date']} {r:+.2%}")
    return [("nav_jump", "NAV change over limit: " + ", ".join(out))] if out else []


MIN_OBSERVATION_SESSIONS = 20


def observation_period(events, required=MIN_OBSERVATION_SESSIONS):
    """Where a paper book stands in its observation period, from its ledger events alone.

    The hash chain is verified first (``ValueError`` when it does not hold, or when there is no
    open event), so the count never comes from a ledger that fails verification. A session
    counts once the book has a mark or rebalance event for it after the open; the open date
    itself does not count. ``required`` may be raised, never lowered below 20.
    """
    if not events:
        raise ValueError("ledger missing or empty")
    paper.verify_ledger(events)
    required = max(MIN_OBSERVATION_SESSIONS, int(required))
    sessions = len({e["date"] for e in events[1:] if e["type"] in ("mark", "rebalance")})
    return {"observation_sessions": sessions, "observation_required": required,
            "observation_complete": sessions >= required}


def run_book(book, paper_dir, load, target, close_utc, now_utc, sessions_fn, opts):
    """Advance one book to `target`; returns the run record."""
    spec = BOOKS[book]
    path = os.path.join(paper_dir, paper.LEDGER)
    rec = {"book": book, "target": str(target.date()), "ledger": path}
    events = paper.read_ledger(path)
    if not events:
        return {**rec, "status": "alert", "problems": [("error", "ledger missing or empty; "
                                                         "open the book by hand first")]}
    try:
        paper.verify_ledger(events)
    except ValueError as e:
        return {**rec, "status": "alert", "problems": [("error", f"ledger verify: {e}")]}
    if events[0]["strategy_id"] != book:
        return {**rec, "status": "alert", "problems": [("error", "ledger belongs to "
                                                         + events[0]["strategy_id"])]}
    last_date = pd.Timestamp(events[-1]["date"])
    rec["last_before"] = events[-1]["date"]
    rec.update(observation_period(events))
    if last_date >= target:
        return {**rec, "status": "up_to_date"}

    sha = spec.code_sha256()
    if sha != events[0]["code_sha256"]:
        return {**rec, "status": "alert", "problems": [(
            "code_drift", f"checkout code_sha256 {sha[:12]} != ledger open "
                          f"{events[0]['code_sha256'][:12]}; pin the runner to the book's code")]}

    try:
        px = load()
    except Exception as e:  # noqa: BLE001 — every failure must reach the log and the alert
        return {**rec, "status": "alert" if now_utc >= close_utc + opts.grace else "waiting",
                "problems": [("data_missing", f"price load failed: {e}")]}
    px = px.loc[:target]
    rec["prices_last"] = str(px.index[-1].date())
    sessions = list(sessions_fn(last_date.date(), target.date()).index)
    problems = check_prices(px, last_date, target, sessions)
    if any(k == "data_missing" for k, _ in problems) and len(problems) == 1 \
            and now_utc < close_utc + opts.grace:
        return {**rec, "status": "waiting", "problems": problems}
    if not problems:
        problems = check_moves(px, last_date, target, opts.max_move)
    if problems:
        return {**rec, "status": "alert", "problems": problems}

    try:
        added = paper.step(paper_dir, px, spec.weights, book, sha)
    except Exception as e:  # noqa: BLE001
        return {**rec, "status": "alert", "problems": [("error", f"paper.step: {e}")]}
    events = paper.read_ledger(path)
    rec.update(status="advanced", appended=added, last=events[-1]["date"],
               nav=events[-1]["nav"], head_hash=events[-1]["hash"])
    rec.update(observation_period(events))
    nav_problems = check_nav(events, len(events) - len(added), opts.max_nav_move)
    if nav_problems:
        rec.update(status="alert", problems=nav_problems)
    return rec


def alert_body(rec, log_path):
    lines = [MARKER, f"[paper-daily] alert {rec['book']} target session {rec['target']}"]
    lines += [f"- **{k}**: {d}" for k, d in rec.get("problems", [])]
    lines += [f"- ledger `{rec['ledger']}`, last row {rec.get('last', rec.get('last_before'))}",
              f"- run log `{log_path}`",
              "- driver strategy_lab/paper_daily.py; on data_missing / price_anomaly / code_drift this run "
              "wrote nothing to the ledger, and the next scheduled run catches up once the cause is fixed."]
    return "\n".join(lines) + "\n"


def post_alerts(rec, opts, log_path, sink):
    """Post one alert per new (book, kind, target); returns the kinds posted."""
    sent_path = os.path.join(opts.log_dir, "alerts_sent.json")
    sent = {}
    if os.path.exists(sent_path):
        with open(sent_path) as f:
            sent = json.load(f)
    keys = [f"{rec['book']}|{k}|{rec['target']}" for k, _ in rec["problems"]]
    if all(k in sent for k in keys):
        return []
    sink.post(rec, alert_body(rec, log_path))
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    sent.update({k: now for k in keys})
    with open(sent_path, "w") as f:
        json.dump(sent, f, indent=2, sort_keys=True)
    return [k for k, _ in rec["problems"]]


def check_observation(books, paper_root):
    """Read-only gate: print one JSON line per book; 0 only when every book's ledger verifies,
    belongs to that book and has a complete observation period, 1 otherwise."""
    worst = 0
    for book in books:
        path = os.path.join(paper_root, book, paper.LEDGER)
        rec = {"book": book, "ledger": path}
        try:
            events = paper.read_ledger(path)
            rec.update(observation_period(events))
            if events[0]["strategy_id"] != book:
                raise ValueError("ledger belongs to " + events[0]["strategy_id"])
            rec["last"] = events[-1]["date"]
        except (ValueError, KeyError) as e:
            rec.update(observation_complete=False, error=f"ledger verify: {e}")
        if not rec["observation_complete"]:
            worst = 1
        print(json.dumps(rec, sort_keys=True))
    return worst


def main(argv=None, sessions_fn=nyse_sessions, loader=None, sink=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", action="append", choices=sorted(BOOKS))
    ap.add_argument("--paper-root", default=str(STATE_DIR / "strategy_lab" / "paper"))
    ap.add_argument("--data-dir", default=str(STATE_DIR / "strategy_lab" / "data"))
    ap.add_argument("--log-dir", default=str(STATE_DIR / "strategy_lab" / "runs"))
    ap.add_argument("--alert-issue", default=os.environ.get("TETRA_ALERT_ISSUE") or None,
                    help="[OWNER/REPO]#N: post alerts as comments on that issue (default: standard error)")
    ap.add_argument("--grace-hours", type=float, default=4.0)
    ap.add_argument("--max-move", type=float, default=0.15)
    ap.add_argument("--max-nav-move", type=float, default=0.08)
    ap.add_argument("--no-refresh", action="store_true")
    ap.add_argument("--no-alert", action="store_true")
    ap.add_argument("--now", help="ISO timestamp with offset, for replays and tests")
    ap.add_argument("--check-observation", action="store_true",
                    help="only report whether each book's 20-session observation period is complete; "
                         "exit 1 when any is not (writes nothing)")
    opts = ap.parse_args(argv)
    opts.grace = pd.Timedelta(hours=opts.grace_hours)
    books = opts.book or [TREND_TILT_ID]
    if opts.check_observation:
        return check_observation(books, opts.paper_root)
    sink = sink or make_sink(opts)

    os.makedirs(opts.log_dir, exist_ok=True)
    log_path = os.path.join(opts.log_dir, "paper_daily.jsonl")
    lock = open(os.path.join(opts.log_dir, ".paper_daily.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another paper_daily run holds the lock; exiting")
        return 0

    now_utc = (dt.datetime.fromisoformat(opts.now).astimezone(dt.timezone.utc) if opts.now
               else dt.datetime.now(dt.timezone.utc))
    target, close_utc = target_session(now_utc, sessions_fn)
    cache = {}

    def load():
        if "px" not in cache:
            cache["px"] = (loader or load_price_csv)(opts.data_dir, not opts.no_refresh, None)
        return cache["px"]

    worst = 0
    for book in books:
        rec = run_book(book, os.path.join(opts.paper_root, book), load, target,
                       pd.Timestamp(close_utc), pd.Timestamp(now_utc), sessions_fn, opts)
        rec["run_at"] = now_utc.isoformat(timespec="seconds")
        rec["problems"] = [list(p) for p in rec.get("problems", [])]
        if rec["status"] == "alert":
            worst = 1
            if not opts.no_alert:
                try:
                    rec["alerted"] = post_alerts(rec, opts, log_path, sink)
                except Exception as e:  # noqa: BLE001 - keep the log line even if the sink fails
                    rec["alert_error"] = str(e)
        with open(log_path, "a") as f:
            f.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        print(json.dumps(rec, indent=2, sort_keys=True, default=str))
    return worst


if __name__ == "__main__":
    sys.exit(main())
