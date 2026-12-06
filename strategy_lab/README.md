# strategy_lab: backtest engine and paper books

- `backtest/`: an event-driven, long-only, no-leverage engine (`engine.py`), reference
  strategies and metrics (CAGR, Sharpe, max drawdown, turnover).
- `risk_parity_momentum.py`: a risk-parity book with an absolute-momentum filter.
- `paper.py`: the paper-book ledger (hash-chained, append-only).
- `paper_daily.py`: the daily driver. A book refuses to advance when the code that computes its
  weights no longer hashes to the value it was opened with. Prices come from a CSV
  (`load_price_csv`); alerts go to an `AlertSink` (stderr by default, a GitHub issue with
  `--alert-issue`).

## Tests

```bash
pytest strategy_lab
```

All prices in the tests are synthetic.
