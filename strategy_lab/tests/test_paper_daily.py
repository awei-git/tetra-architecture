"""Daily paper driver: target session, idempotence, guards, alerts. Offline."""
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategy_lab import paper  # noqa: E402
from strategy_lab import paper_daily as pdl  # noqa: E402
from test_strategy_lab import synthetic_prices  # noqa: E402

BOOK = "trend_tilt_v1"
HOLIDAYS = {pd.Timestamp("2026-11-26")}       # Thanksgiving
EARLY = {pd.Timestamp("2026-11-27"): "18:00"}  # 13:00 New York close, in UTC


def sessions(start, end):
    days = [d for d in pd.bdate_range(start, end) if d not in HOLIDAYS]
    close = [pd.Timestamp(f"{d.date()} {EARLY.get(d, '21:00')}", tz="UTC") for d in days]
    return pd.DataFrame({"market_close": close}, index=pd.DatetimeIndex(days))


def prices_through(end):
    px = synthetic_prices(n=820, start="2023-11-01")
    idx = [d for d in pd.bdate_range("2023-11-01", periods=900) if d not in HOLIDAYS][:820]
    px.index = pd.DatetimeIndex(idx)
    return px.loc[:pd.Timestamp(end)]


def open_book(tmp_path, end="2026-11-20"):
    d = tmp_path / "paper" / BOOK
    paper.step(str(d), prices_through(end), pdl.BOOKS[BOOK].weights, BOOK,
               pdl.BOOKS[BOOK].code_sha256())
    return d


class RecordingSink:
    def __init__(self):
        self.posts = []

    def post(self, rec, body):
        self.posts.append((rec["book"], body))


def run(tmp_path, now, px, extra=(), sink=None):
    code = pdl.main(["--book", BOOK, "--paper-root", str(tmp_path / "paper"),
                     "--log-dir", str(tmp_path / "runs"), "--now", now, *extra],
                    sessions_fn=sessions, loader=lambda *a: px, sink=sink or RecordingSink())
    with open(tmp_path / "runs" / "paper_daily.jsonl") as f:
        recs = [json.loads(line) for line in f]
    return code, recs[-1]


def fake_gh(calls):
    def fake_run(cmd, input, **kw):
        calls.append((cmd, input))
        return type("R", (), {"returncode": 0, "stderr": ""})()
    return fake_run


def ledger(d):
    return paper.read_ledger(os.path.join(d, paper.LEDGER))


def test_target_session_respects_settle_time_holidays_and_early_close():
    t = lambda s: pd.Timestamp(s).to_pydatetime()  # noqa: E731
    assert pdl.target_session(t("2026-11-23 21:10Z"), sessions)[0] == pd.Timestamp("2026-11-20")
    assert pdl.target_session(t("2026-11-23 21:15Z"), sessions)[0] == pd.Timestamp("2026-11-23")
    assert pdl.target_session(t("2026-11-26 23:00Z"), sessions)[0] == pd.Timestamp("2026-11-25")
    assert pdl.target_session(t("2026-11-27 18:20Z"), sessions)[0] == pd.Timestamp("2026-11-27")
    assert pdl.target_session(t("2026-11-29 12:00Z"), sessions)[0] == pd.Timestamp("2026-11-27")


def test_advances_one_session_then_is_idempotent(tmp_path):
    d = open_book(tmp_path)
    code, rec = run(tmp_path, "2026-11-23T17:00:00-05:00", prices_through("2026-11-23"))
    assert code == 0 and rec["status"] == "advanced"
    assert [e["type"] + ":" + e["date"] for e in rec["appended"]] == ["mark:2026-11-23"]
    assert len(ledger(d)) == 2 and paper.verify_ledger(ledger(d))
    code, rec = run(tmp_path, "2026-11-23T20:30:00-05:00", None)  # no load when up to date
    assert code == 0 and rec["status"] == "up_to_date" and len(ledger(d)) == 2


def test_never_books_past_the_target_session(tmp_path):
    d = open_book(tmp_path)
    run(tmp_path, "2026-11-23T17:00:00-05:00", prices_through("2026-11-25"))
    assert ledger(d)[-1]["date"] == "2026-11-23"


def test_missing_bar_waits_inside_grace_then_alerts_once(tmp_path):
    d = open_book(tmp_path)
    stale = prices_through("2026-11-20")
    sink = RecordingSink()
    code, rec = run(tmp_path, "2026-11-23T17:00:00-05:00", stale, sink=sink)
    assert code == 0 and rec["status"] == "waiting" and not sink.posts
    code, rec = run(tmp_path, "2026-11-23T20:30:00-05:00", stale, sink=sink)
    assert code == 1 and rec["status"] == "alert" and rec["problems"][0][0] == "data_missing"
    assert len(sink.posts) == 1 and sink.posts[0][1].startswith(pdl.MARKER)
    assert rec["alerted"] == ["data_missing"]
    run(tmp_path, "2026-11-23T21:00:00-05:00", stale, sink=sink)
    assert len(sink.posts) == 1  # deduplicated
    assert len(ledger(d)) == 1


def test_price_spike_blocks_the_step(tmp_path):
    d = open_book(tmp_path)
    px = prices_through("2026-11-23").copy()
    px.loc[pd.Timestamp("2026-11-23"), "GLD"] *= 1.4
    code, rec = run(tmp_path, "2026-11-23T17:00:00-05:00", px, extra=["--no-alert"])
    assert code == 1 and rec["problems"][0][0] == "price_anomaly" and "GLD" in rec["problems"][0][1]
    assert len(ledger(d)) == 1


def test_non_session_bar_is_an_anomaly(tmp_path):
    open_book(tmp_path, end="2026-11-25")
    px = prices_through("2026-11-27")
    extra_row = px.loc[[pd.Timestamp("2026-11-25")]].set_axis([pd.Timestamp("2026-11-26")])
    px = pd.concat([px, extra_row]).sort_index()
    code, rec = run(tmp_path, "2026-11-27T17:00:00-05:00", px, extra=["--no-alert"])
    assert code == 1 and any(k == "price_anomaly" and "2026-11-26" in d for k, d in rec["problems"])


def test_code_drift_refuses_to_write(tmp_path):
    d = open_book(tmp_path)
    orig = pdl.BOOKS[BOOK]
    pdl.BOOKS[BOOK] = pdl.Book(orig.weights, lambda: "0" * 64)
    try:
        code, rec = run(tmp_path, "2026-11-23T17:00:00-05:00", prices_through("2026-11-23"),
                        extra=["--no-alert"])
    finally:
        pdl.BOOKS[BOOK] = orig
    assert code == 1 and rec["problems"][0][0] == "code_drift" and len(ledger(d)) == 1


def test_replays_missed_sessions_across_a_holiday(tmp_path):
    d = open_book(tmp_path)
    code, rec = run(tmp_path, "2026-11-30T09:00:00-05:00", prices_through("2026-11-27"))
    assert code == 0
    assert [e["date"] for e in ledger(d)[1:]] == ["2026-11-23", "2026-11-24", "2026-11-25",
                                                  "2026-11-27"]


def test_nav_jump_flags_after_the_fact():
    events = [{"date": "a", "nav": 100.0}, {"date": "b", "nav": 111.0}]
    assert pdl.check_nav(events, 1, 0.08)[0][0] == "nav_jump"
    assert pdl.check_nav(events, 1, 0.2) == []


def test_default_sink_is_standard_error(tmp_path, capsys):
    open_book(tmp_path)
    code = pdl.main(["--book", BOOK, "--paper-root", str(tmp_path / "paper"), "--log-dir", str(tmp_path / "runs"),
                     "--now", "2026-11-23T20:30:00-05:00"],
                    sessions_fn=sessions, loader=lambda *a: prices_through("2026-11-20"))
    assert code == 1
    err = capsys.readouterr().err
    assert err.startswith(pdl.MARKER) and "data_missing" in err


def test_alert_issue_posts_through_gh(tmp_path, monkeypatch):
    open_book(tmp_path)
    calls = []
    monkeypatch.setattr(pdl.subprocess, "run", fake_gh(calls))
    opts = pdl.argparse.Namespace(alert_issue="example/Repo#7")
    run(tmp_path, "2026-11-23T20:30:00-05:00", prices_through("2026-11-20"), sink=pdl.make_sink(opts))
    assert calls[0][0][:6] == ["gh", "issue", "comment", "7", "-R", "example/Repo"]
    assert calls[0][1].startswith(pdl.MARKER)
    pdl.GitHubIssueSink("#7").post({}, "body")              # no repo: gh reads it from the git remote
    assert calls[-1][0] == ["gh", "issue", "comment", "7", "--body-file", "-"]
