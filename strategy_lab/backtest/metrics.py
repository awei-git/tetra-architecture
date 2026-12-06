"""Backtest metrics: CAGR, Sharpe (annualized, rf=0), max drawdown, turnover."""
import numpy as np
import pandas as pd

TRADING_DAYS = 252


def cagr(equity):
    yrs = (equity.index[-1] - equity.index[0]).days / 365.25
    return float(equity.iloc[-1] ** (1 / yrs) - 1)


def sharpe(daily_returns):
    return float(daily_returns.mean() / daily_returns.std() * np.sqrt(TRADING_DAYS))


def max_drawdown(equity):
    dd = equity / equity.cummax() - 1
    return float(dd.min())


def summarize(result):
    eq = result["equity"]
    to = result["turnover_monthly"]
    return {
        "strategy": result["label"],
        "start": eq.index[0].date().isoformat(),
        "end": eq.index[-1].date().isoformat(),
        "CAGR": round(cagr(eq), 4),
        "Sharpe": round(sharpe(result["daily_returns"]), 3),
        "MaxDD": round(max_drawdown(eq), 4),
        "Turnover_ann": round(float(to.mean() * 12), 4),
        "n_rebalances": len(to),
    }
