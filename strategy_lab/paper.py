"""Append-only, hash-chained paper book for a monthly allocation strategy.

ledger.jsonl holds one event per line, each carrying prev_hash and hash
(sha256 of the canonical JSON of the event without "hash"):
  open       first run: weights from the signal on the latest close,
             filled at that close (paper MOC fill)
  mark       one per trading day after open: NAV and per-asset values
  rebalance  on the first close of a new month: weights from the signal
             on the previous month's last close, filled at this close,
             2 bp one-way cost taken from NAV

Positions are kept as dollar values and rolled forward with close-to-close
ratios from the same price fetch, so retroactive dividend re-adjustment of
adjusted closes between runs does not distort the book.

No hindsight: a rebalance is filled one close after its signal close (the
backtest engine fills on the signal close itself, so paper lags the
backtest by one day per rebalance). Late runs replay missed days from
public closes; every event records recorded_at so lateness stays visible.
"""
import datetime as _dt
import hashlib
import json
import os

COST_ONE_WAY = 0.0002
LEDGER = "ledger.jsonl"


def _hash(event):
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def read_ledger(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def verify_ledger(events):
    prev = None
    for i, e in enumerate(events):
        if e.get("prev_hash") != prev:
            raise ValueError(f"event {i}: prev_hash mismatch")
        if _hash(e) != e.get("hash"):
            raise ValueError(f"event {i}: hash mismatch")
        prev = e["hash"]
    return True


def _append(path, events, event, now):
    event["recorded_at"] = now
    event["prev_hash"] = events[-1]["hash"] if events else None
    event["hash"] = _hash(event)
    with open(path, "a") as f:
        f.write(json.dumps(event, sort_keys=True) + "\n")
    events.append(event)
    return event


def _round(d):
    return {k: round(float(v), 10) for k, v in d.items()}


def step(book_dir, prices, weights_fn, strategy_id, code_sha256,
         start_nav=1_000_000.0, now=None):
    """Bring the book up to the last row of `prices` (adjusted closes, incl. CASH).

    Returns the list of events appended in this call.
    """
    now = now or _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    os.makedirs(book_dir, exist_ok=True)
    path = os.path.join(book_dir, LEDGER)
    events = read_ledger(path)
    verify_ledger(events)
    added = []
    cols = list(prices.columns)

    if not events:
        d = prices.index[-1]
        w = weights_fn(d, prices)
        values = {t: start_nav * w.get(t, 0.0) for t in cols}
        added.append(_append(path, events, {
            "type": "open", "strategy_id": strategy_id, "code_sha256": code_sha256,
            "date": d.date().isoformat(), "signal_date": d.date().isoformat(),
            "nav": start_nav, "weights": _round({t: x for t, x in w.items() if x > 0}),
            "values": _round(values), "cost": 0.0,
        }, now))
        return added

    if events[0]["strategy_id"] != strategy_id:
        raise ValueError("ledger belongs to another strategy")
    last = events[-1]
    last_date = _dt.date.fromisoformat(last["date"])
    values = dict(last["values"])
    idx = [d for d in prices.index if d.date() >= last_date]
    if not idx or idx[0].date() != last_date:
        raise ValueError(f"price frame does not contain last ledger date {last_date}")

    for prev, d in zip(idx, idx[1:]):
        ratio = prices.loc[d] / prices.loc[prev]
        values = {t: v * float(ratio[t]) for t, v in values.items()}
        nav = sum(values.values())
        if d.month != prev.month:
            hist = prices.loc[:prev]
            w = weights_fn(prev, hist)
            cur = {t: values.get(t, 0.0) / nav for t in cols}
            one_way = sum(abs(w.get(t, 0.0) - cur[t]) for t in cols) / 2.0
            cost = nav * one_way * COST_ONE_WAY
            nav -= cost
            values = {t: nav * w.get(t, 0.0) for t in cols}
            added.append(_append(path, events, {
                "type": "rebalance", "strategy_id": strategy_id,
                "date": d.date().isoformat(), "signal_date": prev.date().isoformat(),
                "nav": round(nav, 6), "turnover_one_way": round(one_way, 10),
                "cost": round(cost, 6),
                "weights": _round({t: x for t, x in w.items() if x > 0}),
                "values": _round(values),
            }, now))
        else:
            added.append(_append(path, events, {
                "type": "mark", "strategy_id": strategy_id,
                "date": d.date().isoformat(), "nav": round(nav, 6),
                "values": _round(values),
            }, now))
    return added
