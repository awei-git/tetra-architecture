"""forward/anchor_cli.py end to end over a forward-tables dump: one commit per new head, nothing
added when the head is unchanged, and a refusal (exit 2, nothing appended) when an anchor no
longer matches the chain, the chain itself is broken, or heads.jsonl was edited outside git.
The same flow against PostgreSQL is in pit/tests/test_pit_postgres.py.
"""
import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forward import verify as V
from pit import ledger

pytestmark = pytest.mark.skipif(shutil.which('git') is None, reason='git is not installed')

SCRIPT = Path(__file__).resolve().parents[1] / 'anchor_cli.py'
T0 = datetime(2026, 11, 10, 15, tzinfo=timezone.utc)


class Runs:
    """forward_fetch_run rows appended the way pit.pg_source.append_fetch_run appends them."""

    def __init__(self, path):
        self.path, self.rows, self.head = path, [], ledger.GENESIS

    def append(self, n, job='prices_daily_yahoo'):
        at = T0 + timedelta(days=n)
        doc = {'job': job, 'started_at': at, 'finished_at': at, 'payload': {'n': n}}
        h = ledger.row_hash(self.head, doc)
        run_id = len(self.rows) + 1
        self.rows.append({'run_id': run_id, 'job': job, 'started_at': at, 'finished_at': at,
                          'payload': ledger._plain(doc['payload']), 'prev_hash': self.head, 'row_hash': h})
        self.head = h
        self.save()
        return run_id, h

    def save(self, rows=None):
        self.path.write_text(V.dump({'forward_fetch_run': self.rows if rows is None else rows}))


def test_anchor_cli_appends_heads_and_refuses_a_mismatch(tmp_path):
    dump, repo = tmp_path / 'forward_tables.json', tmp_path / 'anchors'
    runs = Runs(dump)

    def anchor(*extra):
        return subprocess.run([sys.executable, str(SCRIPT), '--tables-json', str(dump), '--repo', str(repo), *extra],
                              capture_output=True, text=True, timeout=60)

    def lines():
        return [json.loads(x) for x in (repo / 'heads.jsonl').read_text().splitlines()]

    def commits():
        return int(subprocess.run(['git', '-C', str(repo), 'rev-list', '--count', 'HEAD'], capture_output=True,
                                  text=True, check=True).stdout)

    assert anchor('--check').returncode == 0                 # no repository, no dump yet
    assert anchor().returncode == 0 and not (repo / 'heads.jsonl').exists()
    runs.save()
    assert anchor().returncode == 0 and not (repo / 'heads.jsonl').exists()   # no runs yet
    run1, run2 = runs.append(1), runs.append(2)
    assert anchor().returncode == 0
    assert [(a['position'], a['run_id'], a['row_hash']) for a in lines()] == [(1, run2[0], run2[1])]
    assert commits() == 1
    out = anchor()
    assert out.returncode == 0 and 'unchanged' in out.stdout and commits() == 1
    run3 = runs.append(3)
    assert anchor().returncode == 0 and lines()[-1]['row_hash'] == run3[1] and commits() == 2
    assert anchor('--check').returncode == 0

    good = (repo / 'heads.jsonl').read_text()
    (repo / 'heads.jsonl').write_text(good + '{}\n')
    assert anchor('--check').returncode == 2                 # edited outside git
    forged = good.replace(run2[1], run1[1])
    (repo / 'heads.jsonl').write_text(forged)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@invalid', 'commit', '-qam',
                    'forged'], check=True)
    runs.append(4)
    out = anchor()
    assert out.returncode == 2 and 'differs from the anchored head' in out.stderr
    assert (repo / 'heads.jsonl').read_text() == forged      # nothing appended


def test_anchor_cli_refuses_a_broken_chain(tmp_path):
    dump, repo = tmp_path / 'forward_tables.json', tmp_path / 'anchors'
    runs = Runs(dump)
    runs.append(1)
    runs.append(2)
    edited = [dict(r) for r in runs.rows]
    edited[0]['payload'] = {'n': 99}
    runs.save(edited)
    out = subprocess.run([sys.executable, str(SCRIPT), '--tables-json', str(dump), '--repo', str(repo)],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 2 and 'chain broken' in out.stderr
    assert not (repo / 'heads.jsonl').exists()
