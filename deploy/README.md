# deploy: export, privacy scan and the workbench package

- `export_tree.py`: builds the server archive from one commit with `git archive`, drops the
  paths in the exclude list (`export-exclude.example.txt`), writes `EXPORT_VERSION`, runs
  `privacy_scan.py` with an identifier file kept outside the repository, and packs a
  reproducible tarball (root-owned entries, fixed mtimes, no names).
- `privacy_scan.py`: built-in category rules plus the private identifier list; reports locations
  only, never the matched text.
- `install_export.sh`, `bootstrap.sh`, `lib.sh`, `selfcheck.sh`, `pipeline.sh`, `wb_check.py`:
  install, first-time setup, self-check and the scheduled pipeline on the workbench VM.
  `env.example` is the template for the root-only environment file. `pipeline.sh` runs each
  stage under a time limit (`TETRA_WB_STAGE_TIMEOUT`, or an even share of a budget below the
  unit's 3 h limit) and marks a stage that hit it as `timeout` in the receipt.
- `systemd/`: API and pipeline units with sandboxing options, and the daily timer.

## Tests

```bash
pytest deploy
```

The export tests build a temporary git repository and a synthetic identifier list.
