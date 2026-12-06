"""Strategy 2: inverse-volatility risk parity with an absolute-momentum filter.

Rule, evaluated on each month-end close with data up to that close only:
  1. Universe: the eight backtest ETFs.
  2. Raw weight of each ETF is proportional to 1 / (63-day realised vol).
  3. An ETF whose 252-day total return is <= 0 gives its raw weight to CASH.
CASH is an explicit zero-return ticker (no T-bill yield is credited, which
understates the strategy slightly). Long-only, fully invested, no leverage:
backtest/engine.validate_weights enforces it.

Difference from strategy 1 (trend_tilt): trend_tilt switches between two
fixed weight sets on one SPY signal and is always fully in ETFs; this one
sizes every asset by its own risk and exits each asset on its own trend.
"""
import math

import pandas as pd

STRATEGY_ID = "rp_absmom_v1"
UNIVERSE = ["SPY", "QQQ", "EFA", "EEM", "AGG", "TLT", "GLD", "VNQ"]
CASH = "CASH"
VOL_WINDOW = 63
MOM_WINDOW = 252
MIN_HISTORY = MOM_WINDOW + 1


def add_cash(prices):
    """Return a copy of a price frame with a constant CASH column."""
    out = prices.copy()
    out[CASH] = 1.0
    return out


def signal(history):
    """Per-ETF diagnostics behind the weights: vol, momentum, raw and final weight."""
    risky = history[UNIVERSE]
    if len(risky) < MIN_HISTORY:
        raise ValueError(f"need {MIN_HISTORY} rows of history, got {len(risky)}")
    rets = risky.pct_change().iloc[-VOL_WINDOW:]
    vol = rets.std() * math.sqrt(252)
    if (vol <= 0).any() or vol.isna().any():
        raise ValueError(f"degenerate volatility: {vol.to_dict()}")
    inv = 1.0 / vol
    raw = inv / inv.sum()
    mom = risky.iloc[-1] / risky.iloc[-1 - MOM_WINDOW] - 1.0
    final = raw.where(mom > 0, 0.0)
    return pd.DataFrame({"vol_63d": vol, "mom_252d": mom,
                         "raw_weight": raw, "weight": final})


def weights(date, history):
    sig = signal(history)
    w = {t: 0.0 for t in history.columns}
    for t in UNIVERSE:
        w[t] = float(sig.loc[t, "weight"])
    w[CASH] = max(0.0, 1.0 - sum(w[t] for t in UNIVERSE))  # float noise when all pass
    return w
