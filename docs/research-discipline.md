# Research discipline

Point-in-time data stops a backtest from seeing the future. It does not stop a researcher, human or agent, from trying twenty variants and reporting the best one, or from adjusting a test after seeing its result. Tetra closes that gap in code: protocols are frozen before results exist, every attempt is counted, strategies prove themselves on paper before anyone hears about them, and model calls are scored by a protocol fixed in advance.

## Pre-registration

Each analysis protocol is a markdown file in git with exactly one fenced block tagged `json prereg` holding the machine-readable fields: hypothesis, sample rules, metrics, test family, seeds, and for distribution studies the first out-of-sample month pinned against a data snapshot hash. [`prereg/prereg.py`](../prereg/prereg.py) reads only that block. The template is [`prereg/registry/TEMPLATE.md`](../prereg/registry/TEMPLATE.md).

### Register and freeze

1. Write the protocol and add a row to `REGISTRY.md`: ID, file, SHA-256 of the whole file, status, date.
2. While `draft`, the protocol may change, and only steps that produce no results may run on it (for example, counting eligible events).
3. Freezing means setting the status to `frozen` in both the file and the registry and merging that change to the main branch through review. **A protocol is frozen at the moment it is merged to main.**
4. Every entry point that produces results first calls `require_frozen(id)`, which checks:
   - the registry row in the checkout is `frozen`;
   - the file's SHA-256 matches the registry;
   - neither file has uncommitted changes;
   - `origin/main` carries the same frozen row and the same file bytes.

   A protocol frozen only on a branch, or already superseded on main, is refused.
5. Every result carries a stamp: protocol ID, file hash, registration commit and time, code commit, data snapshot digest, and two fixed sentences: that the study is retrospective, and that pre-registration does not prove the historical sample was never looked at.

### Amendments

A frozen file never changes. Any change means a new protocol that names the one it amends and why. A rule change supersedes the old protocol. A change of data snapshot only creates a new protocol bound to the new snapshot digest while the old one and its results stay valid; scoring entry points refuse a snapshot whose digest does not match the protocol. An amendment made after seeing results is recorded as a new exploratory attempt and never replaces the original conclusion.

### Attempt counting

Every analysis that actually runs, including sensitivity checks, variants and reruns, gets a numbered row in the attempt table. Numbering must be gapless, and a test enforces it. The signal-scoring pipeline keeps its own automatic, hash-chained attempt log.

## Strategy lifecycle

A strategy is reported only after the platform has produced all of the following for it:

1. **Backtest** on point-in-time data with a long-only, no-leverage engine ([`strategy_lab/backtest/`](../strategy_lab/backtest/)); weights that are negative, do not sum to one, or contain gaps raise an error instead of being clipped.
2. **Stress tests** under historical shock scenarios and portfolio stress.
3. **Forward-looking scenarios.**
4. **A paper-trading observation period** of 20 trading days, then a comparison of paper results with what the backtest predicted.

The observation period is counted in code from the paper ledger: `observation_period` in [`strategy_lab/paper_daily.py`](../strategy_lab/paper_daily.py) verifies the book's hash chain, then counts the sessions that have a mark or rebalance event after the open. The daily driver writes the count and whether the period is complete into every run line, and `paper_daily.py --check-observation` exits non-zero until every selected book has a verifying ledger and 20 sessions. The check reads the ledgers and writes nothing. This extract contains no reporting step, so nothing here calls the check before a result is reported.

## Paper books

[`strategy_lab/paper.py`](../strategy_lab/paper.py) keeps each paper book as an append-only, hash-chained `ledger.jsonl`:

- `open`: weights from the signal on the latest close, filled at that close, with the SHA-256 of the strategy code recorded in the event;
- `mark`: one per trading day, NAV and per-asset values;
- `rebalance`: on the first close of a new month, filled one close after the signal close, with a one-way cost taken from NAV.

There is no hindsight in the fill: a paper rebalance lags the backtest by one close. Positions are held as dollar values and rolled forward with close-to-close ratios from a single price fetch, so retroactive dividend re-adjustment of adjusted closes cannot distort the book. Every event records when it was written, so a late run that replays missed days stays visible as late.

[`strategy_lab/paper_daily.py`](../strategy_lab/paper_daily.py) advances every book once per NYSE session:

- The target is the latest session whose close is at least 15 minutes old, using the exchange calendar for holidays and early closes. A book already at the target is left alone, so extra scheduled runs cost nothing, and a run after an outage replays every session in between.
- Before writing, it refuses to step a book and raises an alert on:
  - `code_drift`: the running code's hash differs from the book's open event;
  - `data_missing`: no bar after a four-hour grace period;
  - `price_anomaly`: an off-session bar, a missing or non-positive price, or a one-day move over 15%;
  - `error`: the ledger fails verification or the step raises.
- After writing, it alerts on a NAV jump over 8% between events.
- It runs from a dedicated clean checkout, so the drift guard also catches a runner whose code was updated without opening a new book. Each alert is posted once per book, kind and session.

## Signal scoring

Every directional call from the LLM layer is held to account by [`signal_eval/`](../signal_eval/):

- **Signal ledger:** each debate or meta-signal run appends its calls to an append-only, hash-chained `signals.jsonl`.
- **Attempt log:** every recording and every scoring run appends a hash-chained row with the input snapshot hash, parameters, protocol hash, code commit and conclusion. The attempt number is the line number, so a deleted or edited line fails verification. The row of a debate run also carries that run's account of itself: status, which client, vendor and model played each role and wrote the synthesis, and what failed.
- **Read-back:** after each append the recorder reads the ledger again and requires that the chain verifies and ends with the events just written; the debate reports the outcome as `recording`.
- **Scoring:** entry is the first close after the signal's `known_at` time. Excess return is measured against a benchmark, and calibration is reported with Brier scores and Wilson intervals.

Scoring parameters (horizon, benchmark, confidence mapping, bins, groups, minimum sample size, confirmatory tests) come only from the protocol's `json prereg` block; the command line has no switches for them. Changing any of them changes the protocol's hash, and the pre-registration gate then refuses to run. A confirmatory report requires a frozen protocol and counts only signals whose `known_at` is later than the freeze commit. Signals that existed before the freeze are permanently exploratory.
