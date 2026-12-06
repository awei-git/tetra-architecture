"""Strategy lab: risk-parity signal, paper book, trend-tilt book, backtest engine. Offline."""
import json
import math
import os
import random

import pandas as pd
import pytest

from strategy_lab import paper
from strategy_lab import risk_parity_momentum as rp
from strategy_lab.backtest import engine, metrics, strategies

DRIFT = {"SPY": 0.0004, "QQQ": 0.0005, "EFA": 0.0003, "EEM": 0.0003,
         "AGG": 0.0001, "TLT": -0.0003, "GLD": 0.0002, "VNQ": 0.0002}
VOL = {"SPY": 0.010, "QQQ": 0.015, "EFA": 0.011, "EEM": 0.016,
       "AGG": 0.003, "TLT": 0.008, "GLD": 0.012, "VNQ": 0.013}


def synthetic_prices(n=700, seed=7, start="2020-01-01"):
    rng = random.Random(seed)
    idx = pd.bdate_range(start, periods=n)
    data = {}
    for t in rp.UNIVERSE:
        level, path = 100.0, []
        for _ in range(n):
            level *= math.exp(DRIFT[t] + VOL[t] * rng.gauss(0, 1))
            path.append(level)
        data[t] = path
    return rp.add_cash(pd.DataFrame(data, index=idx))


def test_weights_long_only_fully_invested_and_risk_sized():
    px = synthetic_prices()
    w = rp.weights(px.index[-1], px)
    assert all(v >= 0 for v in w.values())
    assert abs(sum(w.values()) - 1.0) < 1e-12
    sig = rp.signal(px)
    passing = sig[sig["mom_252d"] > 0]
    # lower vol -> larger weight among assets that pass the filter
    order = passing.sort_values("vol_63d").index.tolist()
    assert [w[t] for t in order] == sorted((w[t] for t in order), reverse=True)


def test_negative_momentum_goes_to_cash():
    px = synthetic_prices()
    px.loc[px.index[-1], "TLT"] = px["TLT"].iloc[-1 - rp.MOM_WINDOW] * 0.5
    sig = rp.signal(px)
    w = rp.weights(px.index[-1], px)
    assert w["TLT"] == 0.0
    assert w[rp.CASH] >= sig.loc["TLT", "raw_weight"] - 1e-12


def test_short_history_raises():
    px = synthetic_prices(n=200)
    with pytest.raises(ValueError):
        rp.weights(px.index[-1], px)


def _book(tmp_path, px, **kw):
    return paper.step(str(tmp_path), px, rp.weights, rp.STRATEGY_ID, "sha", **kw)


def test_paper_open_marks_rebalance_and_chain(tmp_path):
    px = synthetic_prices(n=700)
    open_at = px.index.get_loc(px.index[px.index.month != px.index[-1].month][-1]) - 5
    first = _book(tmp_path, px.iloc[:open_at + 1], now="t0")
    assert [e["type"] for e in first] == ["open"]
    assert first[0]["nav"] == 1_000_000.0
    added = _book(tmp_path, px, now="t1")
    types = [e["type"] for e in added]
    assert types.count("rebalance") >= 1 and "mark" in types
    reb = next(e for e in added if e["type"] == "rebalance")
    sig_day = pd.Timestamp(reb["signal_date"])
    fill_day = pd.Timestamp(reb["date"])
    assert sig_day.month != fill_day.month and px.index.get_loc(fill_day) == px.index.get_loc(sig_day) + 1
    expect = rp.weights(sig_day, px.loc[:sig_day])
    assert reb["weights"] == pytest.approx({t: x for t, x in expect.items() if x > 0}, abs=1e-9)
    events = paper.read_ledger(os.path.join(tmp_path, paper.LEDGER))
    assert paper.verify_ledger(events)
    assert events[-1]["date"] == px.index[-1].date().isoformat()
    assert _book(tmp_path, px, now="t2") == []  # idempotent


def test_paper_detects_tampering(tmp_path):
    px = synthetic_prices(n=320)
    _book(tmp_path, px.iloc[:-5])
    _book(tmp_path, px)
    path = os.path.join(tmp_path, paper.LEDGER)
    lines = open(path).read().splitlines()
    e = json.loads(lines[2])
    e["nav"] = 2e6
    lines[2] = json.dumps(e, sort_keys=True)
    open(path, "w").write("\n".join(lines) + "\n")
    with pytest.raises(ValueError):
        _book(tmp_path, px)


def test_paper_ignores_retroactive_adjustment(tmp_path):
    px = synthetic_prices(n=320)
    a, b = tmp_path / "a", tmp_path / "b"
    paper.step(str(a), px.iloc[:-5], rp.weights, rp.STRATEGY_ID, "sha", now="t")
    paper.step(str(b), px.iloc[:-5], rp.weights, rp.STRATEGY_ID, "sha", now="t")
    rescaled = px.copy()
    rescaled["SPY"] *= 0.97  # a dividend re-adjusts every past adjusted close
    paper.step(str(a), px, rp.weights, rp.STRATEGY_ID, "sha", now="t")
    paper.step(str(b), rescaled, rp.weights, rp.STRATEGY_ID, "sha", now="t")
    na = paper.read_ledger(os.path.join(a, paper.LEDGER))[-1]["nav"]
    nb = paper.read_ledger(os.path.join(b, paper.LEDGER))[-1]["nav"]
    assert na == pytest.approx(nb, rel=1e-9)


def test_paper_rejects_gap_before_last_date(tmp_path):
    px = synthetic_prices(n=320)
    _book(tmp_path, px)
    with pytest.raises(ValueError):
        _book(tmp_path, px.iloc[:-1])  # frame ends before the ledger's last date


def _trend_book(tmp_path, px):
    return paper.step(str(tmp_path), px, strategies.trend_tilt, "trend_tilt_v1", "sha")


def test_trend_tilt_book_opens_with_regime_weights_and_flips(tmp_path):
    px = synthetic_prices(n=700)
    open_at = px.index.get_loc(px.index[px.index.month != px.index[-1].month][-1]) - 5
    opened = px.iloc[:open_at + 1]
    (first,) = _trend_book(tmp_path, opened)
    assert first["type"] == "open" and first["strategy_id"] == "trend_tilt_v1"
    spy = opened["SPY"]
    on = bool(spy.iloc[-1] > spy.rolling(strategies.TREND_WINDOW).mean().iloc[-1])
    assert first["weights"]["SPY"] == (0.35 if on else 0.15)
    assert sum(first["weights"].values()) == pytest.approx(1.0)
    # crash SPY on the signal close so the next rebalance goes risk-off
    sig_day = px.index[px.index.month != px.index[-1].month][-1]
    crashed = px.copy()
    crashed.loc[sig_day:, "SPY"] *= 0.5
    _trend_book(tmp_path, crashed)
    events = paper.read_ledger(os.path.join(tmp_path, paper.LEDGER))
    reb = [e for e in events if e["type"] == "rebalance"]
    assert reb and reb[-1]["signal_date"] == sig_day.date().isoformat()
    assert reb[-1]["weights"]["SPY"] == pytest.approx(0.15)
    assert events[-1]["date"] == px.index[-1].date().isoformat()


def test_trend_tilt_book_refuses_foreign_ledger(tmp_path):
    px = synthetic_prices(n=320)
    _book(tmp_path, px.iloc[:-3])  # an rp_absmom_v1 ledger in the same dir
    with pytest.raises(ValueError):
        _trend_book(tmp_path, px)


# ---------------------------------------------------------------- backtest engine

def test_validate_weights_enforces_long_only_and_no_leverage():
    assert engine.validate_weights({"SPY": 0.6, "AGG": 0.4}).sum() == pytest.approx(1.0)
    with pytest.raises(AssertionError, match="long-only"):
        engine.validate_weights({"SPY": 1.2, "AGG": -0.2})
    with pytest.raises(AssertionError, match="leverage"):
        engine.validate_weights({"SPY": 0.9, "AGG": 0.4})
    with pytest.raises(AssertionError, match="leverage"):
        engine.validate_weights({"SPY": 0.5, "AGG": 0.3})


def test_engine_refuses_a_strategy_that_shorts():
    px = synthetic_prices(n=320)
    with pytest.raises(AssertionError, match="long-only"):
        engine.backtest(px, lambda d, h: {**{t: 0.0 for t in h.columns}, "SPY": 1.5, "AGG": -0.5})


def test_no_lookahead():
    """The engine hands the weights function only rows up to the rebalance date, and the
    risk-parity weights at a date do not change when later prices change."""
    px = synthetic_prices()
    seen = []

    def spy(date, history):
        seen.append((date, history.index[-1]))
        return strategies.buyhold_60_40(date, history)

    engine.backtest(px, spy, start=px.index[300])
    assert seen and all(last == date for date, last in seen)
    d = px.index[400]
    before = rp.weights(d, px.loc[:d])
    shocked = px.copy()
    shocked.loc[shocked.index > d, rp.UNIVERSE] *= 3.0
    assert rp.weights(d, shocked.loc[:d]) == before


def test_backtest_reference_strategies_and_metrics():
    px = synthetic_prices()
    def rp_full_history(date, _window):
        return rp.weights(date, px.loc[:date])     # the engine passes only rows from `start` on

    for fn in (strategies.buyhold_60_40, strategies.trend_tilt, rp_full_history):
        res = engine.backtest(px, fn, start=px.index[300], label=fn.__name__)
        m = metrics.summarize(res)
        assert m["n_rebalances"] > 10 and -1 < m["MaxDD"] <= 0
        assert (res["equity"] > 0).all()
