# pipeline: the platform day

`run_platform_day.py` runs five stages (ingest, snapshots, strategy evaluation, signals, paper),
each a `Stage(plan, measure, extra)`: `plan` builds the command or explains why it cannot run,
the command runs as a subprocess with a timeout, `measure` reads the stage's output tables, and
`extra` adds a second job to the stage. `classify` turns each stage into ok, degraded, failed or
skipped; a failed stage never stops the next one. Every run writes `receipt.json` and one
`ops.pipeline_run` row per stage (`schema/ops_pipeline_run_v1.sql`).

The stage jobs are not part of this extract: `STAGE_SCRIPTS` names them and `TABLES` names the
tables the measures read. The database comes from `TETRA_DATABASE_URL`.

## Tests

```bash
pytest pipeline
```

The tests replace the subprocess runner with a fake. Two PostgreSQL round-trip tests use the
root `conftest.py` fixture and skip without a server.
