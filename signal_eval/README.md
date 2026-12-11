# signal_eval: signal ledger, attempt log and scoring

`extract.py` turns debate and meta-signal output into directional signals under a versioned
extraction rule; `ledger.py` appends them to a hash-chained JSONL ledger; `attempts.py` logs every
run; `score.py` scores signals against realized closes; `signal_eval_run.py` is the scoring entry,
gated by `prereg` (protocol `DEMO-SIG-1`). Ledger paths default to `$TETRA_SIGNAL_EVAL_DIR`
(or `.tetra/signal-eval` under the home directory).

`record.py` reads each ledger back after its append: the chain must verify and end with the
events just written, and the signals are confirmed before the attempt entry that cites them is
written. For a debate payload that carries its own account (`status`, `attribution`,
`independence`, `failures`, ...), the attempt entry keeps it under `params.debate_run`, with
failures reduced to round, role, client and error class. Signal records and the extraction
version are the same with or without it; a signal joins its attempt through `run_id`.

`score.track_record_blocks(report)` turns a scoring report into one short text per analyst role
(that role's own `debate.r1.<role>` results only), for the debate's optional `track_record`.

## Tests

```bash
pytest signal_eval
```

The fixture debate (`tests/fixtures/sample_debate.json`) is synthetic. Two tests need the
repository to be a git checkout and skip otherwise.
