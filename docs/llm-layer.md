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
- **Round 3:** a synthesis step reads the debate together with the quantitative model outputs and produces the final recommendations, including entry, stop, target and sizing. When analysts disagree it must say which side it takes and why. Synthesis tries a list of providers in order and falls back to the next on failure.

Role assignment prefers a different provider for each role, so the three views come from different model families. With fewer providers available, roles share a model and keep their separate data slices. In this extract the database queries that build each slice are replaced by a `DataSlices` interface.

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

Every directional call from a debate run is written to the hash-chained signal ledger and later scored against realized excess returns under a pre-registered protocol; see [signal scoring](research-discipline.md#signal-scoring). A model's apparent confidence counts for nothing until the ledger shows how its calls performed.
