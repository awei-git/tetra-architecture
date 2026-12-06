# forward: forward capture chain, anchor and verifier

- `anchor.py`, `anchor_cli.py`: append the fetch-run chain head to a git-tracked `heads.jsonl`
  and refuse a chain that no longer verifies or no longer extends the anchored head. The chain
  comes from a `ChainSource`: `PostgresChainSource` (the forward database) or
  `TablesJsonChainSource` (a verify dump, used offline and in the tests).
- `digest.py`, `verify.py`, `verify_cli.py`: row digest v2 and the offline verifier that recomputes
  every run's digest and the chain from the tables alone. `verify.EXTENSION_CHECKS` is the hook
  for job kinds this extract does not ship (their runs are reported as unchecked).
- `deploy/`: systemd service and timer, install and rollback scripts for the daily capture. The
  fetch command itself is supplied through `TETRA_PIT_FORWARD_FETCH`.

## Tests

```bash
pytest forward
```

`tests/fixtures/pit_forward_tables.json` is a synthetic dump (invented values) that every verifier
test reads.
