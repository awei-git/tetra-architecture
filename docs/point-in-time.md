# Point-in-time data

A backtest is only as honest as its data. The usual leaks are quiet: a macro value that was revised after the fact, a news headline edited later, a price adjusted for a dividend paid years afterwards, a release that was delayed but is stored at its planned time. Tetra's research store is designed so that these leaks cannot happen by construction, and so that a later reader can check that they did not.

## Four time classes

Every row maps to up to four kinds of time:

| Time | Meaning |
|---|---|
| Market time | When the fact became public in the market, with a quality grade |
| Vendor time | When the data vendor says it made the value available |
| System times | When Tetra received the row and when it finished processing it |
| Backfilled flag | Whether the row was collected later for a past period |

Market times carry a quality grade, ordered `confirmed > upper_bound > research_assumption > unknown`:

- `confirmed`: first-hand evidence of the actual release time. A published schedule only proves the plan, so it does not qualify.
- `upper_bound`: the latest time by which the value was certainly public, for example the earliest timestamped archive snapshot, or 00:00 of the next day in the source's time zone for a date-only publication from a registered source. It is a "use no earlier than" rule, never a claimed release time.
- `research_assumption`: a time assumed by a pre-registered research protocol, for example the close plus four hours for backfilled prices.
- `unknown`: quarantined.

## Two replay modes, one predicate

Every read goes through `PitStore.as_of(cutoff, mode, min_quality)`, and none of the three arguments has a default. There are two modes, each answering a different question:

- **Market reconstruction:** what could the market have seen at the cutoff? Historical backfills can reach this level at best.
- **System replay:** what had the system actually received and processed at the cutoff? The live run is system replay with the cutoff set to now.

One function, `available_at(timing, mode, min_quality)` in [`pit/pit_store.py`](../pit/pit_store.py), decides when a row becomes visible in a mode, or that it never does:

```text
market reconstruction: the market time, if its quality >= min_quality; otherwise never
system replay:         never, if the row is backfilled or not yet processed
                       never, if its market-time quality < min_quality
                       otherwise the latest of: system times, vendor time,
                       and the market time when it is confirmed
visible  <=>  available_at is defined and available_at <= cutoff
```

Because the live run and replay use the same predicate, a row cannot be invisible live and visible in replay. Some consequences:

- A row whose processing has not finished is invisible.
- A later known time always wins. If the vendor or a confirmed market time is later than receipt, the row becomes visible at the later time.
- Quality requirements do not relax when the mode changes. When a quality level has no coverage, the result is reported as "not estimable" instead of silently falling back to a weaker level.
- A row that violates a table constraint is rejected with an error at write and at load. It is never skipped.

Labels mature by the same rules: a return window's label is usable at a cutoff only when the window has ended and every price row, corporate action and coverage snapshot it needs is visible in that mode at that quality. Labels that cross a train/test boundary are purged.

## Storage that cannot be rewritten

The schema is [`pit/schema/pit_v1.sql`](../pit/schema/pit_v1.sql).

- An `append_only_guard` trigger rejects every `DELETE`. It allows exactly one kind of `UPDATE`: filling `processed_at` from `NULL`. The remaining tables use an `immutable_guard` that rejects every update and delete.
- A revision never overwrites. A changed macro value, a new release schedule, a re-edited headline or a corrected price is a new row, and the old row stays visible to queries whose cutoff precedes the change.
- Price rows include `fetched_at` in the primary key, so a correction fetched later is a separate version, visible only from its own fetch time.
- Row constructors in Python re-check the table's `CHECK` constraints, so an invalid row is rejected before it reaches the database.

### Traps the replay tests pin down

The design lists the leaks found while collecting real data, and each became a replay test:

- A query one minute before a release does not see its actual value.
- A same-day correction known only by date never appears under the strict grade, and under the conservative grade appears at 00:00 the next day, not at 08:30.
- A release delayed by a later announcement: a cutoff before the announcement sees the original schedule, one after sees the new date.
- First prints and later benchmark revisions return different values; an event-study surprise uses only the first print.
- A headline edited after the window: replay returns the original headline.
- A 2-for-1 split gives a window return of zero, not log(0.5).
- Backfilled rows are never visible in system replay.

## Forward capture

Historical backfills reach `research_assumption` quality at best. To build a sample with confirmed system times, a daily forward job captures prices, macro releases and schedules, and nowcasts as they appear.

- Each job runs in its own transaction and writes a run record into `forward_fetch_run`. Each record's hash covers the previous record's hash and the run's payload, and a unique constraint on `prev_hash` means the chain cannot fork.
- The job refuses to write if the clock reads earlier than the chain head.
- Forward data lives in a **separate database**. The research database is frozen by a digest over all of its rows, and protocols pin that digest. Writing forward rows into it daily would change the digest and break every frozen study. A study that wants forward samples reads the forward database explicitly, truncated at a run position written into its protocol.

### Row digest v2

Each run record commits to the rows it wrote with a digest that can be recomputed from the tables alone ([`forward/digest.py`](../forward/digest.py)):

1. Take a fixed set of view columns per table. Surrogate keys, which depend on insertion order, are replaced by natural keys; `processed_at` is excluded because the schema allows filling it later.
2. Serialise each row with the same canonical function the run chain uses: sorted keys, no whitespace, timestamps in UTC ISO format, decimals normalised to strings, floats rejected.
3. Sort the row texts, prefix a domain line, join with newlines and hash with SHA-256.

The first digest version could not be recomputed from the tables: time-zone-dependent timestamps, unnormalised decimals, and a hash over intended writes instead of actual rows. Version 2 fixes all three, and a pinned fixture fails the test suite if the definition ever drifts. Any future change becomes v3.

### Offline verifier

[`forward/verify.py`](../forward/verify.py) takes the tables (from the database or a JSON export) and checks, without a database or network:

- **schema:** columns, types, enums, `CHECK` constraints and forward-row invariants;
- **unique:** keys, a single genesis record, no fork, no duplicate consecutive versions;
- **time:** availability equals fetch time, prices fetched at least four hours after the session close, supersession pointing to the previous version of the same key, run completion times never going backwards, an intact hash chain;
- **null rates** per column;
- **runs:** each run's digest and row counts recomputed from the rows in its time window; every forward row belongs to exactly one run, and failed runs wrote nothing.

### Anchor

A chain stored in the same database can be rewritten wholesale by anyone with write access. After each capture, [`forward/anchor.py`](../forward/anchor.py) appends the chain head to a file in a separate git repository and commits it. It first recomputes the whole chain and refuses to append if any earlier anchor no longer matches. The anchor turns a silent database rewrite into a detectable one; pushing the anchor repository to a remote moves the checkpoint off the host.

### What the verifier cannot prove

It shows that stored rows are well-formed and match what each run committed to. Whether a value is correct is up to the source. Whether a row was written without future information is the job of the visibility predicate and the replay tests.
