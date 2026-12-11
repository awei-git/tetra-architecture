# Daily pipeline and deployment

## The platform day

[`pipeline/run_platform_day.py`](../pipeline/run_platform_day.py) runs one trading day of the platform as five stages:

| Stage | Work | Evidence written |
|---|---|---|
| S1 ingest | Prices, macro series, news, prediction markets | Rows per source for the day, latest data date |
| S2 snapshots | Forward point-in-time capture and consensus snapshots | Snapshot date, coverage, chain-head anchor |
| S3 evaluation | Backtest, stress tests and scenarios for every registered strategy | One row per strategy: period, return, drawdown, Sharpe, scenario losses |
| S4 signals | Unified signal table | Signal count and generation time |
| S5 paper | Paper orders and marks at the close | Marks for the day, cumulative P&L |

Each stage is a `Stage(plan, measure, extra)`:

- `plan` builds the command line, or explains why the stage cannot run (for example, a missing API key), which records the stage as skipped with that reason.
- The command runs as a subprocess with its own log file and a timeout.
- `measure` queries the stage's output tables for rows written for the day and the latest data date.
- `extra` attaches side jobs whose status folds into the stage.

`classify` turns each stage into one status:

```text
timed out or non-zero exit                     -> failed
output not measurable, unreadable or empty     -> degraded (with the reason)
otherwise                                      -> ok
```

A failed or degraded stage never stops the stages after it: a missing input is skipped and annotated, not propagated as a crash. Weekends skip every stage with "not a trading day". Each run writes a `receipt.json` and one `ops.pipeline_run` row per stage (stage, status, rows, latest date, gaps, evidence), and the web console reads those rows for its pipeline-status page.

**Status.** The five-stage runner is implemented and tested. The scheduled job on the cloud workbench still runs the earlier four-step chain (ingest, factors, analysis, report) from [`deploy/pipeline.sh`](../deploy/pipeline.sh), which leaves a receipt, row counts and a PDF report per run. Moving the timer to the five-stage runner is the next step.

`deploy/pipeline.sh` gives each stage a wall-clock limit, enforced with coreutils `timeout` (TERM, then KILL 30 seconds later). The limit is `TETRA_WB_STAGE_TIMEOUT` seconds, or a run budget of 9900 seconds split evenly over the day's stages (2475 seconds each on weekdays, 1980 on weekends). The budget is below the unit's `TimeoutStartSec=3h`, so a run whose every stage hangs still writes a complete receipt before systemd would stop it. A stage that hits its limit is marked `timeout` in the receipt, the run exits 1, and the stages after it still run. `--dry-run` prints the limit and fails when the machine has no `timeout` command or the limits add up past the unit's; a real run without the command runs unbounded and records `stage_timeout none`.

## Workbench deployment

The platform runs on a cloud workbench VM: no inbound ports, entered only through an SSM session, a local Postgres, and the API and console listening on 127.0.0.1. The console is reached through SSM port forwarding.

### Export instead of clone

[`deploy/export_tree.py`](../deploy/export_tree.py) builds what goes onto the server:

1. `git archive` of one commit.
2. Remove everything matched by the exclude list.
3. Write an `EXPORT_VERSION` file with the commit.
4. Run [`deploy/privacy_scan.py`](../deploy/privacy_scan.py) with an identifier file kept outside the repository. Any hit aborts the export.
5. Produce a reproducible tarball: entries owned by root, fixed modification times, no user or group names.

The server never receives git history (author names and emails live there) or a deploy key. `install_export.sh` checks the archive's SHA-256 before installing it, `bootstrap.sh` prepares a fresh machine, and `selfcheck.sh` verifies the result.

### Hardened units

The pipeline and API run as systemd units under a dedicated user with `ProtectSystem=strict`, `NoNewPrivileges` and an environment file readable only by root. Secrets reach that file through a port-forwarded channel, never through the repository, an issue or a log.

### Logs that cannot leak keys

HTTP client libraries log full request URLs at INFO level, and some data APIs take the key as a query parameter. The first real run on the workbench wrote a key into a stage log this way. [`security/log_safety.py`](../security/log_safety.py) adds a logging filter that rewrites `api_key`, `token` and `access_token` query parameters to `REDACTED` in every record before it is written.

### Access to the console (designed)

[`security/access_auth.py`](../security/access_auth.py) verifies Cloudflare Access JWTs for a read-only market console: the signature against the team's published certificates, the audience and issuer, and a subject ID on an operator-configured allow list (email is not trusted as identity). Any failure denies the request with a fixed error that reveals nothing about the token. The application side is implemented and tested; the Access and Tunnel configuration in front of it has not been applied.
