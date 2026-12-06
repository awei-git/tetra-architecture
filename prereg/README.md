# prereg: pre-registration registry and freeze checks

`prereg.py` parses protocol files, checks that they are complete, and refuses to produce a result
unless the protocol is registered, hash-frozen and merged to `origin/main`
(`require_frozen`). `registry/` holds the process (`registry/README.md`), the template and two
synthetic draft protocols used by the tests and by `signal_eval/`.

## Tests

```bash
pytest prereg
```

The freeze tests build temporary git repositories of their own.
