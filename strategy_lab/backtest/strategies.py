"""Reference strategies for the backtest engine.

(a) buyhold_60_40: static 60% SPY / 40% AGG, rebalanced monthly.
(b) trend_tilt: 10-month trend filter on the equity sleeve.
    Signal (month-end, no lookahead): SPY close vs its 210-trading-day SMA.
      risk-on  -> equity sleeve 70% (SPY 35 / QQQ 12 / EFA 12 / EEM 11),
                  defensive 30% (AGG 15 / TLT 7 / GLD 4 / VNQ 4)
      risk-off -> equity sleeve 30% (SPY 15 / QQQ 5 / EFA 5 / EEM 5),
                  defensive 70% (AGG 35 / TLT 17 / GLD 9 / VNQ 9)
    Long-only by construction; engine.validate_weights() enforces it.
(c) momentum_basket: cross-asset relative momentum, top 3 of 8.
    Score (month-end, no lookahead): total return from 12 months ago to 1
    month ago (t-252 -> t-21 trading days; the last month is skipped, the
    12-1 convention of Asness, Moskowitz & Pedersen 2013). Hold the three
    highest-scoring ETFs at 1/3 each, rebalanced monthly; ties go to the
    ticker listed first. Always fully invested in ETFs: no absolute filter,
    no cash sleeve (that is rp_absmom_v1, strategy_lab/risk_parity_momentum.py).
"""
import pandas as pd

TREND_WINDOW = 210  # ~10 months of trading days
MOM_LOOKBACK = 252  # 12 months of trading days
MOM_SKIP = 21       # skip the most recent month
MOM_TOP_N = 3

EQUITY_ON = {"SPY": 0.35, "QQQ": 0.12, "EFA": 0.12, "EEM": 0.11}
DEFENSIVE_ON = {"AGG": 0.15, "TLT": 0.07, "GLD": 0.04, "VNQ": 0.04}
EQUITY_OFF = {"SPY": 0.15, "QQQ": 0.05, "EFA": 0.05, "EEM": 0.05}
DEFENSIVE_OFF = {"AGG": 0.35, "TLT": 0.17, "GLD": 0.09, "VNQ": 0.09}


def _fill(tickers):
    return {t: 0.0 for t in tickers}


def buyhold_60_40(date, history):
    w = _fill(history.columns)
    w.update({"SPY": 0.6, "AGG": 0.4})
    return w


def trend_tilt(date, history):
    spy = history["SPY"]
    sma = spy.rolling(TREND_WINDOW).mean().iloc[-1]
    risk_on = bool(spy.iloc[-1] > sma)
    w = _fill(history.columns)
    if risk_on:
        w.update({**EQUITY_ON, **DEFENSIVE_ON})
    else:
        w.update({**EQUITY_OFF, **DEFENSIVE_OFF})
    return w



def momentum_scores(history):
    """12-1 month total return per ticker, as of the last row of history."""
    if len(history) < MOM_LOOKBACK + 1:
        raise ValueError(f"momentum_basket needs {MOM_LOOKBACK + 1} rows, got {len(history)}")
    return history.iloc[-1 - MOM_SKIP] / history.iloc[-1 - MOM_LOOKBACK] - 1.0


def momentum_basket(date, history):
    scores = momentum_scores(history)
    top = sorted(history.columns, key=lambda t: (-scores[t], list(history.columns).index(t)))[:MOM_TOP_N]
    w = _fill(history.columns)
    w.update({t: 1.0 / MOM_TOP_N for t in top})
    return w


# Rows of price history the weights function needs on its first rebalance.
# The strategy evaluation passes such strategies the full history (not the engine's
# truncated window) and starts the common window once it exists.
momentum_basket.min_history = MOM_LOOKBACK + 1
