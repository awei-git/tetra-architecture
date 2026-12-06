# DEMO-SIG-1 Do the debate's directional calls beat a broad index? (synthetic example)

Basis: design note 5.4 and 5.5. An invented `signal_scoring` protocol that shows how the LLM
analysis layer is scored (`signal_eval/`). The registration process is in `README.md`.

**Rule served / action affected (9.1)**: whether debate output may be shown with a track record
next to it. It changes no position.

## Fields

- `signal_sources` and `extraction_rules`: which outputs become signals, under which versioned
  extraction rules (`signal_eval/extract.py`); the scorer refuses a version mismatch.
- `entry_rule`: the first 16:00 New York close after the call provably existed (`known_at`).
- `return_measure`: excess return over the benchmark ETF from that close to the h-th close after.
- `horizon_label_map` / `default_horizon`: each call is also scored at its own stated horizon.
- `confidence_map`: the forecast probability a confidence label stands for, for calibration.
- `confirmatory_scope`: only calls made after the protocol froze count toward the confirmatory
  test; everything earlier is exploratory.

```json prereg
{
 "protocol_id": "DEMO-SIG-1",
 "kind": "signal_scoring",
 "title": "Directional calls of the three-analyst debate against a broad index ETF (synthetic example)",
 "design_ref": "design note 5.4-5.5",
 "task": "score every long/short call of the debate against realized closes",
 "signal_sources": ["debate.r1.macro", "debate.r1.micro", "debate.r1.crowd", "debate.trade_plan", "meta_signal"],
 "extraction_rules": {"version": "sig-extract-v1", "module": "signal_eval/extract.py"},
 "entry_rule": "first 16:00 America/New_York close strictly after known_at",
 "return_measure": {"kind": "simple_excess_return", "benchmark": "SPY"},
 "horizons_trading_days": [5, 20, 60],
 "horizon_label_map": {"days": 5, "weeks": 20, "months": 60},
 "default_horizon": 20,
 "confidence_map": {"high": 0.7, "medium": 0.6, "low": 0.55},
 "calibration_bins": [0.5, 0.6, 0.7, 0.8, 1.0],
 "groups": ["source", "signal_type", "direction"],
 "min_n_per_group": 20,
 "block_bootstrap": {"seed": 7, "n": 2000, "cluster": "run_id"},
 "multiplicity": {"family": "confirmatory_tests", "method": "none (one test)", "alpha": 0.05},
 "confirmatory_scope": "signals whose known_at is at or after the registration commit time",
 "confirmatory_tests": {
  "count": 1,
  "items": [
   {"id": "H1", "statement": "hit rate at the own horizon exceeds one half", "test": "one-sided binomial", "min_n": 40, "alpha": 0.05}
  ]
 },
 "exploratory": ["fixed horizons other than the own horizon", "per-group cells", "calibration table"],
 "conclusion_wording": {
  "not_significant": "the forward sample cannot distinguish the calls from a coin flip",
  "significant": "forward calls beat the benchmark more often than half the time in this sample"
 },
 "status": "draft"
}
```
