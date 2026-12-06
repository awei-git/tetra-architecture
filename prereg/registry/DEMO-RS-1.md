# DEMO-RS-1 Next-session index return after US retail sales releases (synthetic example)

Basis: design note sections 5.2 to 5.5. This is an invented protocol that shows the format; it
was never run. The registration process is in `README.md`.

**Rule served / action affected (9.1)**: a risk label on the session after the monthly US advance
retail sales release ("expect a wider range than an ordinary day" or "no evidence of a
difference"). It changes no position and produces no trading signal.

## Question

Is the absolute return of a broad US equity index ETF over the first regular session after the
advance monthly retail sales report becomes visible larger than over an ordinary session?

## Fields

- `event_classes`: the first print of the advance retail sales series at 08:30 ET. Revisions and
  benchmark prints are excluded; a release is in the sample only if its first print is visible at
  the replay tier.
- `replay`: market reconstruction at the confirmed and upper-bound tiers. A tier with zero mature
  labels is reported as not estimable, never filled from a lower tier.
- `return_measure`: log total return from the open to the close of the first session that starts
  after the release is visible; raw OHLC plus corporate-action versions, never `adj_close`.
- `ordinary_day`: a session with no registered release of any class in its window or in the two
  sessions before it.
- `walk_forward`: expanding training window, monthly test blocks; the first outer test month is
  pinned from a count-only run before the protocol may be frozen.
- `block_bootstrap`: 9999 replications of 5-session blocks with a fixed seed.
- `multiplicity`: Holm over the four confirmatory tests at alpha 0.05.
- `conclusion_wording`: fixed sentences for both outcomes, so a result cannot be worded after the
  fact.

```json prereg
{
 "protocol_id": "DEMO-RS-1",
 "kind": "distribution",
 "title": "Next-session absolute index return after US advance retail sales releases versus ordinary sessions (synthetic example)",
 "design_ref": "design note 5.2-5.5",
 "task": "post_release",
 "information_cutoff": "the release's visibility time in the replay mode; nothing published after it is read",
 "event_classes": {
  "US_RETAIL_SALES": {"source_series": ["RSAFS"], "release_time_et": "08:30", "include": "first prints only"}
 },
 "replay": {"mode": "market_reconstruction", "tiers": ["confirmed", "upper_bound"]},
 "price_assumption_rules": {
  "retro_rows": "research_assumption tier only; the confirmed and upper_bound tiers read observed_chain rows",
  "adj_close": "never used"
 },
 "delay_sensitivity_rule": "releases whose schedule moved after the hint was generated stay in the sample and are also reported separately",
 "return_measure": {"kind": "log_total_return", "from": "open of the first session after visibility", "to": "close of the same session", "symbol": "SPY", "provider": "yahoo"},
 "block_bootstrap": {"replications": 9999, "seed": 20240101, "block_length_sessions": 5},
 "multiplicity": {"family": "confirmatory_tests", "method": "holm", "alpha": 0.05},
 "conclusion_wording": {
  "not_significant": "the current sample cannot distinguish the two distributions",
  "significant": "in this sample the post-release distribution is wider; this is a risk label, not a trading signal"
 },
 "status": "draft",
 "windows": {"post_release": {"sessions": 1}},
 "metrics": ["abs_return", "squared_return"],
 "quantiles": [0.5, 0.9],
 "ordinary_day": {"definition": "no registered release of any class in the window or in the two sessions before it"},
 "walk_forward": {"training": "expanding", "test_block": "calendar_month"},
 "min_training_releases": 24,
 "min_ordinary_days": 120,
 "first_outer_test_day": {"rule": "first month in which both minimum counts are met, from the count-only run", "pinned": null},
 "confirmatory_tests": {
  "count": 4,
  "items": [
   {"id": "C1", "metric": "abs_return", "statistic": "median_difference", "tier": "confirmed"},
   {"id": "C2", "metric": "abs_return", "statistic": "median_difference", "tier": "upper_bound"},
   {"id": "C3", "metric": "abs_return", "statistic": "q90_difference", "tier": "confirmed"},
   {"id": "C4", "metric": "abs_return", "statistic": "q90_difference", "tier": "upper_bound"}
  ]
 },
 "exploratory": ["squared_return", "pre_release window", "weekday split"]
}
```
