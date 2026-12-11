# llm: provider clients and the debate

- `clients.py`: one async `generate` interface over several providers plus a Claude Code CLI
  bridge, and `get_routed_client` for tier routing (`TIER_PREFERENCE`). Keys are read from the
  environment only (`create_clients`); provider SDKs are imported when a client is built.
  Every request carries a timeout (constructor argument `timeout`, or
  `TETRA_LLM_TIMEOUT_SECONDS`), reported by `get_stats()`.
- `debate.py`: the three-analyst debate. Role assignment, round 1 (each analyst sees only its
  own data slice), round 2 (each sees the others' output, never their data), round 3 (synthesis
  through a fallback chain of providers). Data comes through the `DataSlices` interface
  (`StaticSlices` serves fixed dictionaries); results go to an optional sink, for example
  `signal_ledger_sink`, which writes every directional call to `signal_eval`.
  The payload and the returned record also say what happened in the run: `status`
  (`success` / `degraded` / `failed`), `failures`, `attribution`, `independence`,
  `conflict_rulings`, `track_record`, `deadline`, and in the returned record `recording`.
  Options: `track_record` (off by default) and `deadline_seconds`
  (`TETRA_DEBATE_DEADLINE_SECONDS`).

## Tests

```bash
pytest llm
```

All LLM calls are recorded fakes; no SDK, key or network is needed.
