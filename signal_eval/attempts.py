"""Attempt log: one hash-chained record per analysis attempt.

Every analysis run that can produce a conclusion appends a record before it returns:
what ran (entrypoint, code commit), under which protocol and mode, on which inputs
(sha256 of each input snapshot), with which parameters, and what it concluded (sha256 of
each output plus a short summary). The attempt number is the ledger ``seq``; numbers run
1, 2, 3, ... and the chain shows none was dropped, so a reported result can be read
against how many attempts preceded it (design 5.4: every attempt counts).
"""
import datetime as _dt
import os
import subprocess
from pathlib import Path

from . import ledger

DEFAULT_DIR = Path(os.environ.get('TETRA_SIGNAL_EVAL_DIR', Path.home() / '.tetra' / 'signal-eval'))


def attempts_path():
    return Path(os.environ.get('TETRA_ATTEMPT_LOG', DEFAULT_DIR / 'attempts.jsonl'))


def signals_path():
    return Path(os.environ.get('TETRA_SIGNAL_LEDGER', DEFAULT_DIR / 'signals.jsonl'))


def code_commit(root=None):
    root = root or Path(__file__).resolve().parents[1]
    try:
        head = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'], capture_output=True, text=True)
        dirty = subprocess.run(['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=no'],
                               capture_output=True, text=True)
    except OSError:
        return 'unknown'
    if head.returncode != 0:
        return 'unknown'
    return head.stdout.strip() + ('+dirty' if dirty.stdout.strip() else '')


def log_attempt(*, entrypoint, mode, inputs, params, outputs, conclusion,
                protocol_id=None, protocol_sha256=None, path=None, started_at=None):
    """Append one attempt and return it (with its ``seq`` = attempt number)."""
    now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds')
    rec = {
        'kind': 'attempt', 'entrypoint': entrypoint, 'mode': mode,
        'protocol_id': protocol_id, 'protocol_sha256': protocol_sha256,
        'code_commit': code_commit(), 'started_at': started_at or now, 'finished_at': now,
        'inputs': inputs, 'params': params, 'outputs': outputs, 'conclusion': conclusion,
    }
    return ledger.append(str(path or attempts_path()), [rec])[0]
