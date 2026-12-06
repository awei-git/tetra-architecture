"""Signal-vs-outcome evaluation for the LLM analysis layer.

ledger    append-only, hash-chained JSONL used for both the signal ledger and the
          attempt log (same chaining as strategy_lab.paper)
extract   normalise analysis outputs (debate payloads) into scorable signal records
attempts  one record per analysis attempt: input digest, params, conclusion
score     reconcile signals with realized closes under a registered protocol and
          write a scored report (hit rate, Brier/calibration, per signal type)
"""
