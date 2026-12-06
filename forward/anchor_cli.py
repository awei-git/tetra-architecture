#!/usr/bin/env python3
"""Anchor the forward_fetch_run head in a git repository (design 3.4).

    python forward/anchor_cli.py --pg-url ... --repo /var/lib/tetra-pit-forward/anchors
    python forward/anchor_cli.py --pg-url ... --repo ... --check
    python forward/anchor_cli.py --pg-url ... --repo ... --push origin
    python forward/anchor_cli.py --tables-json forward_tables.json --repo ...

Recomputes the run chain, checks it still passes through every line of <repo>/heads.jsonl
(forward/anchor.py), then appends the current head as one new line and commits it. Refuses
(exit 2) and appends nothing when the chain is broken, an anchored run was rewritten, or
heads.jsonl differs from the last commit. ``--check`` stops after the checks. ``--push`` pushes
the commit to that remote; a failed push is exit 1 and the local commit stays. Reads the run
chain only; writes only the anchor repository.

The chain comes from a ``ChainSource``: the forward database (``--pg-url``, SELECT only, through
pit/pg_source.py) or a dump of the forward tables (``--tables-json``, the file
``verify_cli.py --dump`` writes), so the same checks run offline.
"""
import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Protocol

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from forward import anchor                                                   # noqa: E402

FILE = 'heads.jsonl'
IDENTITY = ['-c', 'user.name=tetra-pit-anchor', '-c', 'user.email=tetra-pit-anchor@invalid']

Head = tuple  # (run_id, job, row_hash)


class ChainSource(Protocol):
    """Where the forward_fetch_run chain is read from."""

    def read(self) -> tuple[Optional[str], list[Head]]:
        """(reason the chain is broken or None, heads in append order). A source with no run
        table yet returns (None, [])."""


class PostgresChainSource:
    """The forward database, SELECT only (pit.pg_source.verify_fetch_runs / fetch_run_heads)."""

    def __init__(self, url):
        self.url = url

    def read(self):
        from sqlalchemy import create_engine, text
        from pit.pg_source import fetch_run_heads, verify_fetch_runs
        engine = create_engine(self.url)
        try:
            with engine.connect() as connection:
                if connection.execute(text("SELECT to_regclass('pit.forward_fetch_run')")).scalar() is None:
                    return None, []         # before the first fetch applies the schema
                return verify_fetch_runs(connection), fetch_run_heads(connection)
        finally:
            engine.dispose()


class TablesJsonChainSource:
    """A dump of the forward tables (``forward.verify.dump`` form). The chain is recomputed with
    ``pit.ledger.verify`` exactly as ``pit.pg_source.verify_fetch_runs`` does on the database."""

    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        from forward import verify as V
        from pit import ledger
        if not self.path.exists():
            return None, []
        rows = V.load(self.path.read_text()).get('forward_fetch_run')
        if not rows:
            return None, []
        errors = []
        runs = sorted(V.coerce('forward_fetch_run', rows, errors), key=lambda r: r['run_id'])
        if errors:
            return f'unreadable run rows: {errors[0]}', []
        broken = ledger.verify([(r['prev_hash'], {'job': r['job'], 'started_at': r['started_at'],
                                                  'finished_at': r['finished_at'], 'payload': r['payload']},
                                 r['row_hash']) for r in runs])
        return broken, [(r['run_id'], r['job'], r['row_hash']) for r in runs]


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True,
                          timeout=60).stdout


def run(source: ChainSource, repo: Path, check=False, push=None):
    broken, heads = source.read()
    if broken:
        print(f'forward_fetch_run chain broken ({broken}); nothing anchored', file=sys.stderr)
        return 2

    path = repo / FILE
    if not (repo / '.git').exists():
        if check:
            print(f'no anchor repository at {repo}; chain intact ({len(heads)} runs), nothing to check against')
            return 0
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, 'init', '-q', '-b', 'main')
    elif git(repo, 'status', '--porcelain', '--', FILE).strip():
        print(f'{path} differs from the last commit; refusing', file=sys.stderr)
        return 2
    anchors = anchor.read_anchors(path)
    missed = anchor.check(heads, anchors)
    if missed:
        print(f'{missed}; nothing anchored', file=sys.stderr)
        return 2
    if check:
        print(f'chain intact through {len(anchors)} anchors ({len(heads)} runs)')
        return 0

    new = anchor.next_anchor(heads, anchors, datetime.now(timezone.utc))
    if new is None:
        print(f'head unchanged ({len(heads)} runs); nothing to anchor')
    else:
        with path.open('a') as f:
            f.write(anchor.line(new))
        git(repo, 'add', '--', FILE)
        git(repo, *IDENTITY, 'commit', '-q', '-m', f'anchor run {new["run_id"]} {new["row_hash"][:12]}')
        print(f'anchored run {new["run_id"]} ({new["job"]}) {new["row_hash"]} at position {new["position"]}')
    if push:
        try:
            git(repo, 'push', '-q', push, 'HEAD:refs/heads/main')
        except subprocess.CalledProcessError as exc:
            print(f'push to {push} failed: {exc.stderr.strip()}', file=sys.stderr)
            return 1
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument('--pg-url', help='read the run chain from this database (SELECT only)')
    src.add_argument('--tables-json', type=Path, help='read the run chain from a forward-tables dump')
    ap.add_argument('--repo', required=True, type=Path, help='anchor git repository (created if missing)')
    ap.add_argument('--check', action='store_true', help='verify against the anchors, append nothing')
    ap.add_argument('--push', metavar='REMOTE', help='push the new commit to this remote')
    args = ap.parse_args(argv)
    source = PostgresChainSource(args.pg_url) if args.pg_url else TablesJsonChainSource(args.tables_json)
    return run(source, args.repo, check=args.check, push=args.push)


if __name__ == '__main__':
    sys.exit(main())
