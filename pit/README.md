# pit: point-in-time store

The visibility predicate and replay modes (`pit_store.py`), the append-only hash-chain helpers
(`ledger.py`), event windows (`windows.py`), the PostgreSQL schema with append-only triggers
(`schema/pit_v1.sql`) and the loader that reads it back into the store (`pg_source.py`).

`pg_source.py` here keeps the schema, load and fetch-run chain functions; the collectors that write
forward rows are not part of this extract.

## Tests

```bash
pytest pit
```

`tests/test_replay.py` needs no database. `tests/test_pit_postgres.py` uses the `pg_database`
fixture from the root `conftest.py`: the server named by `TETRA_TEST_POSTGRES_SOCKET` (as in CI),
otherwise a throwaway local cluster when `initdb`, `pg_ctl` and `postgres` are installed, and a
skip when they are not.
