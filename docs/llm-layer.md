# LLM analysis layer

Language models in Tetra produce trade ideas from the same data the quantitative stages see. The design has two goals: make the models disagree for real reasons, and make every call they make accountable.

## A debate with split information

Three analyst roles each see only one slice of the data ([`llm/debate.py`](../llm/debate.py)):

| Role | Sees |
|---|---|
| Macro | Macro factors and economic releases |
| Micro | Company events: recent earnings, insider-trading signals, analyst recommendations |
| Crowd | Narrative regime, lead-lag gaps between prediction markets and asset markets, crowd factors |

Splitting the information is the point. Three models given the same data tend to converge on the same story; three analysts who each see something the others cannot are forced to argue from evidence. Agreement across slices marks a high-confidence idea. A lone dissent from the analyst who saw something the others could not is the interesting case.

- **Round 1:** each analyst gives independent views from its own slice: regime, conviction and up to five trades with thesis, data references, risk and horizon, plus what it wishes it could see.
- **Round 2:** each analyst reads the others' round-1 output and challenges it.
- **Round 3:** a synthesis step reads the debate together with the quantitative model outputs and produces the final recommendations, including entry, stop, target and sizing. When analysts disagree it must say which side it takes and why: each conflict in the output has a `sided_with` field (an analyst, the quant models, or none) and a `ruling` field for the reason. Synthesis tries a list of providers in order and falls back to the next on failure.

Role assignment prefers a different provider for each role, so the three views come from different model families. With fewer providers available, roles share a model and keep their separate data slices. In this extract the database queries that build each slice are replaced by a `DataSlices` interface.

Round 1 has a slot for the analyst's own scored history. `signal_eval.score.track_record_blocks` builds that text per role from a scoring report, and `run_debate(track_record=...)` fills the slot with it. It is off by default and nothing in this extract turns it on; with it off the prompts are byte-for-byte what they are without the feature, which a test pins.

## What a run records about itself

The payload handed to the sink and the record returned to the caller carry the run's own account:

| Field | Content |
|---|---|
| `status` | `success` when no call failed; `degraded` when a synthesis exists but something failed on the way (an analyst, a round-2 challenge, a synthesis provider before the fallback, the sink); `failed` when no synthesis was produced or no analyst produced a round-1 view; `no_llm_clients` when there was nothing to run |
| `failures` | One entry per failed call: round, role, client, error class, message cut at 300 characters. A failed round-2 challenge also leaves an `error` marker in its own output, so "failed" and "no objections" read differently |
| `attribution` | Per role: client, vendor and model. For the synthesis: the client whose reply was accepted (or none) and every provider tried, in order, with its outcome |
| `independence` | Distinct clients, vendors and models among the three analysts, which roles share one, and which analysts share a client, vendor or model with the synthesizer. The API client and the CLI client of one vendor count as one vendor. It is a report: assignment and synthesis order do not change |
| `conflict_rulings` | Per conflict whether a side and a reason are present, and the count of unruled conflicts. An unruled conflict does not fail the run |
| `track_record` | Whether a track record was supplied, and its SHA-256 |
| `deadline` | The run's overall time limit and whether it was hit |
| `recording` (returned record only) | Whether the sink confirmed its write: true, false with the error, or null when no sink is configured; for the signal ledger also the number of signals and the attempt number |

## Time limits

Every client passes a timeout on every request (600 seconds by default, 120 for Gemini), set per client or for all clients with `TETRA_LLM_TIMEOUT_SECONDS`, and reports it in its stats. A timeout raises its own error class. The provider SDKs retry transport errors themselves; the clients add a retry only for rate limits.

A debate run has an overall deadline (`deadline_seconds`, or `TETRA_DEBATE_DEADLINE_SECONDS`, 1500 seconds by default, 0 for none). A call that would start after the deadline is skipped, a call in flight when it passes is abandoned, and both are listed in `failures`. Abandoning cancels the waiting task; a client that runs its request in a worker thread or a subprocess lets that request run on until its own timeout.

## Provider routing

[`llm/clients.py`](../llm/clients.py) wraps several providers behind one client interface, plus a command-line client for subscription-based access. Tasks are routed by tier:

| Tier | Use |
|---|---|
| `critical` | Final synthesis and decisions |
| `macro` | Macro reasoning |
| `standard` | Ordinary analysis |
| `routine` | Tagging and summaries at the lowest cost |

Each tier has an ordered preference list; the first available provider wins, and keys come only from the environment.

## Accountability

Every directional call from a debate run is written to the hash-chained signal ledger and later scored against realized excess returns under a pre-registered protocol; see [signal scoring](research-discipline.md#signal-scoring). The recorder reads both ledgers back after writing, and the attempt-log entry of the run carries the run's account (status, attribution, independence, failures by class), so a scored call can be traced to the client, vendor and model that made it. A model's apparent confidence counts for nothing until the ledger shows how its calls performed.
