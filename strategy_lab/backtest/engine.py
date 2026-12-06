"""Backtest engine: vectorized, monthly rebalance, long-only.

The engine's design constraints are enforced by validate_weights(); they are
assertions, not comments:
  * long-only: every weight >= 0
  * no leverage: weights sum to 1 (fully invested; cash is an explicit
    ticker when a strategy uses it)
  * one instrument type: the engine only allocates across long ETF
    tickers; there are no derivatives.

Transaction cost: 2 bps (0.0002) on one-way traded notional, applied as a
drag on the first trading day after each rebalance.
"""
import pandas as pd

TCOST_BPS = 0.0002  # 2 bps one-way
TRADING_DAYS = 252


def validate_weights(w):
    """Enforce the long-only, fully invested, no-leverage constraints. Raises on violation."""
    w = pd.Series(w, dtype=float)
    assert (w >= 0).all(), f"long-only constraint violated: {w[w < 0].to_dict()}"
    assert abs(w.sum() - 1.0) < 1e-8, \
        f"weights sum to {w.sum()}, not 1 (leverage check)"
    assert not w.isna().any(), "NaN weight"
    return w


def month_ends(index):
    """Last actual trading day of each month present in the price index."""
    s = pd.Series(index, index=index)
    last = s.groupby(s.index.to_period("M")).max().sort_values()
    return pd.DatetimeIndex(last.values)


def backtest(prices, weights_fn, start=None, label="strategy"):
    """Run monthly-rebalanced backtest.

    prices: DataFrame of adjusted closes (columns = tickers), daily index.
    weights_fn(date, history) -> dict/Series of target weights, using only
        data up to and including `date` (no lookahead).
    Returns dict with equity curve, weights history, trades, turnover.
    """
    prices = prices.copy()
    if start is not None:
        prices = prices.loc[start:]
    dates = month_ends(prices.index)
    dates = dates[dates >= prices.index[0]]

    daily_ret = prices.pct_change().fillna(0.0)
    cost = pd.Series(0.0, index=prices.index)

    w_hist = []
    trades = []  # (date, ticker, delta_weight) — drift-aware: target minus
                 # drifted weight just before rebalance
    prev_w = pd.Series(0.0, index=prices.columns)
    prev_d = None
    turnover_monthly = []

    for d in dates:
        hist = prices.loc[:d]
        w = validate_weights(weights_fn(d, hist))
        if prev_d is None:
            drifted = pd.Series(0.0, index=prices.columns)
        else:
            g = prices.loc[d] / prices.loc[prev_d]  # per-ticker gross return
            drifted = prev_w * g
            drifted = drifted / drifted.sum()
        dw = w - drifted
        one_way = dw.abs().sum() / 2.0
        turnover_monthly.append(one_way)
        for t, delta in dw.items():
            if abs(delta) > 1e-12:
                trades.append((d.date().isoformat(), t, float(delta)))
        loc = prices.index.get_loc(d)
        if loc + 1 < len(prices):
            cost.iloc[loc + 1] += one_way * TCOST_BPS
        prev_w = w
        prev_d = d
        w_hist.append((d, w))

    # build held-weight matrix: new weights take effect next trading day
    wmat = pd.DataFrame(0.0, index=prices.index, columns=prices.columns)
    new_w_at = {prices.index.get_loc(d) + 1: w for d, w in w_hist}
    cur = pd.Series(0.0, index=prices.columns)
    for i in range(len(prices)):
        if i in new_w_at:
            cur = new_w_at[i]
        wmat.iloc[i] = cur.values

    # outputs start when the first rebalance takes effect (pre-funding = cash)
    i0 = prices.index.get_loc(dates[0]) + 1
    wmat = wmat.iloc[i0:]
    port_ret = (wmat * daily_ret.iloc[i0:]).sum(axis=1) - cost.iloc[i0:]
    equity = (1 + port_ret).cumprod()

    assert not equity.isna().any(), "NaN in equity curve"
    assert (wmat >= 0).all().all(), "negative weight held"
    assert ((wmat.sum(axis=1) - 1.0).abs() < 1e-8).all(), "held weights != 1"

    return {
        "label": label,
        "equity": equity,
        "daily_returns": port_ret,
        "weights": w_hist,
        "trades": trades,
        "turnover_monthly": pd.Series(turnover_monthly,
                                      index=[d for d, _ in w_hist]),
    }

