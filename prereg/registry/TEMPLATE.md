# <protocol id> <title>

Basis: the section numbers of the design note. This file is a section 5.5 pre-registration; the
registration process is in `README.md`.

**Rule served / action affected (9.1)**: if this cannot be written down, the protocol is not
registered.

The body explains every field of the JSON below, one by one. When copying this file, change the
info string of the code block below to `json prereg` (the template deliberately does not use it,
so it is never read as a protocol).

```json
{
  "protocol_id": "<id>",
  "kind": "distribution | portfolio | signal_scoring",
  "title": "",
  "design_ref": "",
  "task": "",
  "information_cutoff": "",
  "event_classes": {},
  "replay": {"mode": "", "tiers": []},
  "price_assumption_rules": {},
  "delay_sensitivity_rule": "",
  "return_measure": {},
  "block_bootstrap": {"replications": 9999, "seed": 0},
  "multiplicity": {},
  "conclusion_wording": {"not_significant": "the current sample cannot distinguish them"},
  "status": "draft | frozen",

  "_distribution_only": ["windows", "metrics", "quantiles", "ordinary_day", "walk_forward", "min_training_releases", "min_ordinary_days", "first_outer_test_day", "confirmatory_tests", "exploratory"],
  "_portfolio_only": ["rule", "strategies", "universe", "execution_clock", "ledger", "deferral_ticket", "confirmatory_tests", "descriptive", "adoption_condition", "run_location", "ledger_acceptance"],
  "_signal_scoring": "common fields: protocol_id, kind, title, design_ref, task, return_measure, block_bootstrap, multiplicity, conclusion_wording, status; plus signal_sources, extraction_rules, entry_rule, horizons_trading_days, horizon_label_map, default_horizon, confidence_map, calibration_bins, groups, min_n_per_group, confirmatory_scope, confirmatory_tests, exploratory",
  "_distribution_first_outer_test_day": {"rule": "", "pinned": "null while draft; before freezing: {snapshot_digest, snapshot_at, count_report_sha256, months: {variant: {class: YYYY-MM | not_estimable}}} from the count-only run"},
  "_amendment_only": ["amends", "amendment_reason"]
}
```
