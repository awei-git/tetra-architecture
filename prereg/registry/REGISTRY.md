# Pre-registration registry (synthetic example)

Process: `README.md`. sha256 is the hash of the whole protocol file's bytes. A protocol is frozen
when a `frozen` row and the file are merged to main together; a `draft` row cannot produce
results. A frozen file is never edited; changes are new protocol files.

Both rows below are invented examples used by the tests and the tooling.

## Protocols

| protocol_id | file | sha256 | status | registered_at | note |
|---|---|---|---|---|---|
| DEMO-RS-1 | prereg/registry/DEMO-RS-1.md | 6706c5c0e90b9e5f31ebee1f36189b1a12f8f459010b95ba6e7e47563840b9df | draft | 2026-01-05 | synthetic distribution protocol; first outer months not pinned yet |
| DEMO-SIG-1 | prereg/registry/DEMO-SIG-1.md | 26cf20f255d9a8f3573610ba68ce4cc0bf8f9e11f29e57a3c7f3a3ad1b8310c6 | draft | 2026-01-05 | synthetic signal-scoring protocol |

## Attempts

Every analysis actually run, numbered without gaps (design 5.4).

| attempt | protocol_id | what | snapshot | run_at |
|---|---|---|---|---|
| 1 | DEMO-RS-1 | count-only run on the draft (no result) | sha256:0000000000000000000000000000000000000000000000000000000000000000 | 2026-01-06 |
