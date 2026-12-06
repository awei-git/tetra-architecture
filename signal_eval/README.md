# signal_eval: signal ledger, attempt log and scoring

`extract.py` turns debate and meta-signal output into directional signals under a versioned
extraction rule; `ledger.py` appends them to a hash-chained JSONL ledger; `attempts.py` logs every
run; `score.py` scores signals against realized closes; `signal_eval_run.py` is the scoring entry,
gated by `prereg` (protocol `DEMO-SIG-1`). Ledger paths default to `$TETRA_SIGNAL_EVAL_DIR`
(or `.tetra/signal-eval` under the home directory).

## Tests

```bash
pytest signal_eval
```

The fixture debate (`tests/fixtures/sample_debate.json`) is synthetic. Two tests need the
repository to be a git checkout and skip otherwise.
