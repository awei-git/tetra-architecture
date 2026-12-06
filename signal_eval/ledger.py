"""Append-only, hash-chained JSONL.

Each line is one event carrying ``seq``, ``prev_hash`` and ``hash`` (sha256 of the
canonical JSON of the event without ``hash``), as in ``strategy_lab.paper``. Appends
never rewrite earlier lines; ``verify`` fails if any line was edited, dropped or
reordered.
"""
import hashlib
import json
import os

GENESIS = '0' * 64


class LedgerError(RuntimeError):
    """The ledger's hash chain is broken."""


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)


def digest(obj):
    """sha256 of the canonical JSON of ``obj``."""
    return hashlib.sha256(canonical(obj).encode('utf-8')).hexdigest()


def _hash(event):
    return digest({k: v for k, v in event.items() if k != 'hash'})


def read(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding='utf-8') as f:
        return [json.loads(line) for line in f if line.strip()]


def verify(events):
    prev = GENESIS
    for i, event in enumerate(events):
        if event.get('seq') != i + 1 or event.get('prev_hash') != prev or event.get('hash') != _hash(event):
            raise LedgerError(f'hash chain broken at line {i + 1}')
        prev = event['hash']
    return events


def append(path, records):
    """Append ``records`` (dicts) and return them with seq/prev_hash/hash filled in."""
    events = verify(read(path))
    prev = events[-1]['hash'] if events else GENESIS
    seq = len(events)
    out = []
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'a', encoding='utf-8') as f:
        for rec in records:
            seq += 1
            event = {**rec, 'seq': seq, 'prev_hash': prev}
            event['hash'] = _hash(event)
            f.write(canonical(event) + '\n')
            prev = event['hash']
            out.append(event)
    return out
