# Pre-registered protocols (design 5.5)

One file per analysis protocol, in git. Before any event-study, portfolio or signal-scoring
result is produced, the protocol it rests on must already be registered and frozen; results are
delivered item by item against the protocol.

## File format

- File name = protocol id, e.g. `DEMO-RS-1.md`. The body explains the protocol; the file holds
  **exactly one** code block with the info string `json prereg`, containing every field section
  5.5 requires (`TEMPLATE.md` lists them). Code reads only that block:
  `prereg/prereg.py::load_protocol` checks that the fields are complete, the bootstrap seed is
  fixed, and the number of confirmatory tests matches the declared count.
- Where the body and the JSON disagree, the JSON wins, and the disagreement counts as a protocol
  defect that needs an amending protocol.

## Registration and freezing

1. Write the protocol file, compute the sha256 of the whole file
   (`shasum -a 256 prereg/registry/<id>.md`), and add a row to the protocol table in
   `REGISTRY.md`: id, file, sha256, status, registration date, note. The `status` in the file
   and in the registry row must be the same.
2. Status `draft`: the protocol still needs fields that depend on the data (for a distribution
   study, the first outer test month, see the next step). It may change; update the sha256 with
   it. Only steps that produce no result may run on a draft (`prereg.require_registered`), such
   as a count-only run.
3. Before a distribution study (`kind: distribution`) is frozen, run the count-only entry on the
   draft and write the first outer test months it reports, with the data snapshot digest, into
   `first_outer_test_day.pinned`. The parser refuses to read a distribution protocol without
   `pinned` as `frozen` (design 5.4: the first outer test day is fixed from the data in the
   pre-registration file).
4. Freeze: change the file's `status` and the registry row to `frozen` together, update the
   sha256, and merge the change to main through a reviewed pull request. **The protocol is frozen
   at the moment it is merged to main.**
5. Result-producing code first calls `prereg.require_frozen(<id>)`: in the current checkout the
   registry row is `frozen`, the file bytes hash to the registered sha256, and neither file has
   uncommitted changes; and on `origin/main` the registry has the same row, also `frozen`, with
   the same sha256, and the protocol file there hashes to it too. A freeze that exists only on a
   branch, or a row main has since marked `superseded`, is refused. The registration commit is
   the first commit in main's history with that `frozen` row (a `draft` row with the same sha256
   does not count). If any condition fails, it raises and no result is produced.
6. Every result carries `prereg.result_stamp(...)` in its header: protocol id, file, sha256,
   registration commit and time, code commit, data snapshot digest, and two fixed sentences:
   that this is a retrospective study under a pre-registered protocol, and that pre-registration
   does not prove the historical sample was unseen before.

## Amendments

A frozen file is never edited. To change any field, create a new protocol file and add
`"amends": "<old id>"` and `"amendment_reason"` to its JSON. The old row is handled in one of
two ways:

- **Rule amendment** (sample inclusion, scoring, test family or another rule changed): the old
  row becomes `superseded` and the new row `frozen`, in the same pull request. Changing the old
  file's `status` changes its bytes, so this is done only while the old protocol is still a
  `draft`; when a frozen protocol's rules change, the old protocol stays `frozen` and the new
  protocol's `amendment_reason` states that it replaces it.
- **Data-snapshot-only amendment** (the same rules re-pinned on a newer snapshot): the old
  protocol stays `frozen`; its file, registry row, count report and result files do not change.
  Each protocol binds its own snapshot through `pinned.snapshot_digest`, and the scoring entry
  refuses a snapshot whose digest differs, so the two can coexist without ambiguity and the old
  protocol's conclusions stay valid. The new protocol is registered as a `draft`, the count-only
  run is repeated on the new snapshot, `pinned` is written, and then it is frozen. The freeze
  pull request shows that the diff of the old protocol file, count report and result directory
  against main is empty.

An amendment must be registered before the affected results are produced. A change made after
seeing results is recorded as a new exploratory attempt and never replaces the original
conclusion.

## Attempt count

The attempts table in `REGISTRY.md` records every analysis actually run (sensitivity runs,
variants and reruns included), numbered without gaps, and counted (design 5.4). A rerun that only
changes the data snapshot gets its own row, with the snapshot digest.

## Basis

- Design note, section 5 and the phase-1 plan in section 9.
- Merging a pre-registration file into git shows only when the protocol was frozen; it does not
  prove the historical sample was unseen before (5.5).

Everything in this directory is a synthetic example: `DEMO-RS-1` is an invented protocol used to
show the format and the tooling.
