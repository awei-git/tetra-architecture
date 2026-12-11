"""Reconcile signals with realized closes and score them.

All scoring parameters come from the registered protocol (``kind: signal_scoring``), never
from the command line, so changing a horizon, benchmark or confidence map after seeing a
result means a new protocol file and a new registry row.

Per signal and horizon h (trading days):
  entry   first close whose 16:00 America/New_York timestamp is after ``known_at``
          (the earliest provable existence of the call: no fill on a close the call
          could not have been acted on)
  exit    the h-th trading close after entry, from the same price snapshot
  excess  (exit/entry - 1) - (benchmark exit/entry - 1)
  hit     direction * excess > 0 (long: +1, short: -1)
Signals without h closes after entry are ``pending``; symbols missing from the snapshot
are ``no_price``. Both are listed, never dropped silently.

Calibration: ``confidence_p`` (numeric confidence) or the protocol's map of the label is
read as the forecast probability of a hit at the signal's own horizon; Brier score and a
reliability table by the protocol's bins.
"""
import datetime as _dt
import math
from collections import defaultdict
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo('America/New_York')
_DIR = {'long': 1, 'short': -1}


def entry_index(dates, known_at):
    """Position in ``dates`` of the first close after ``known_at`` (ISO 8601 with offset)."""
    t = _dt.datetime.fromisoformat(known_at)
    if t.tzinfo is None:
        raise ValueError(f'known_at {known_at!r} has no UTC offset')
    for i, d in enumerate(dates):
        close_at = _dt.datetime.combine(pd.Timestamp(d).date(), _dt.time(16, 0), ET)
        if close_at > t:
            return i
    return None


def own_horizon(sig, proto):
    return proto['horizon_label_map'].get(sig.get('horizon_label') or '', proto['default_horizon'])


def forecast_p(sig, proto):
    if sig.get('confidence_p') is not None:
        return float(sig['confidence_p'])
    return proto['confidence_map'].get(sig.get('confidence_label') or '')


def score_signals(signals, closes, proto):
    """One row per (signal, horizon) with entry/exit dates, returns and hit."""
    bench = proto['return_measure']['benchmark']
    closes = closes.sort_index()
    dates = list(closes.index)
    rows = []
    for sig in signals:
        base = {k: sig.get(k) for k in ('signal_id', 'run_id', 'source', 'signal_type', 'symbol', 'direction',
                                        'confidence_label', 'horizon_label', 'data_as_of', 'known_at')}
        base['forecast_p'] = forecast_p(sig, proto)
        base['own_horizon'] = own_horizon(sig, proto)
        i0 = entry_index(dates, sig['known_at'])
        for h in proto['horizons_trading_days']:
            row = {**base, 'horizon': h}
            sym = sig['symbol']
            if sym not in closes.columns or bench not in closes.columns:
                rows.append({**row, 'status': 'no_price'})
                continue
            if i0 is None or i0 + h >= len(dates):
                rows.append({**row, 'status': 'pending'})
                continue
            p0, p1 = closes[sym].iloc[i0], closes[sym].iloc[i0 + h]
            b0, b1 = closes[bench].iloc[i0], closes[bench].iloc[i0 + h]
            if any(pd.isna(x) or x <= 0 for x in (p0, p1, b0, b1)):
                rows.append({**row, 'status': 'no_price'})
                continue
            ret, bret = p1 / p0 - 1, b1 / b0 - 1
            signed = _DIR[sig['direction']] * (ret - bret)
            rows.append({**row, 'status': 'scored',
                         'entry_date': str(pd.Timestamp(dates[i0]).date()),
                         'exit_date': str(pd.Timestamp(dates[i0 + h]).date()),
                         'return': round(float(ret), 6), 'benchmark_return': round(float(bret), 6),
                         'signed_excess': round(float(signed), 6), 'hit': bool(signed > 0)})
    return rows


def wilson(k, n, z=1.959964):
    if n == 0:
        return None
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(mid - half, 4), round(mid + half, 4)]


def binom_sf(k, n, p=0.5):
    """P(X >= k), X ~ Binomial(n, p)."""
    return float(sum(math.comb(n, j) * p ** j * (1 - p) ** (n - j) for j in range(k, n + 1)))


def cluster_bootstrap_mean(values, clusters, *, seed, n_boot):
    """95% interval of the mean, resampling whole clusters (signals of one run share news)."""
    groups = defaultdict(list)
    for v, c in zip(values, clusters):
        groups[c].append(v)
    keys = sorted(groups)
    if len(keys) < 2:
        return {'status': 'not_estimable', 'reason': f'{len(keys)} cluster(s); need >= 2 runs'}
    rng = np.random.default_rng(seed)
    means = []
    for _ in range(n_boot):
        pick = rng.integers(0, len(keys), len(keys))
        vals = [v for j in pick for v in groups[keys[j]]]
        means.append(np.mean(vals))
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {'status': 'ok', 'ci95': [round(float(lo), 6), round(float(hi), 6)], 'clusters': len(keys)}


def summarize(rows, proto):
    """Cell metrics for one group of scored rows at one horizon."""
    n = len(rows)
    k = sum(r['hit'] for r in rows)
    out = {'n': n, 'hits': k, 'hit_rate': round(k / n, 4) if n else None, 'hit_rate_wilson95': wilson(k, n),
           'mean_signed_excess': round(float(np.mean([r['signed_excess'] for r in rows])), 6) if n else None,
           'runs': len({r['run_id'] for r in rows})}
    if n < proto['min_n_per_group']:
        out['note'] = f"n < {proto['min_n_per_group']}: descriptive only"
    return out


def calibration(rows, proto):
    with_p = [r for r in rows if r['forecast_p'] is not None]
    if not with_p:
        return {'n': 0, 'note': 'no signal carries a forecast probability'}
    brier = float(np.mean([(r['forecast_p'] - (1.0 if r['hit'] else 0.0)) ** 2 for r in with_p]))
    edges = proto['calibration_bins']
    table = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        cell = [r for r in with_p if lo <= r['forecast_p'] < hi or (hi == edges[-1] and r['forecast_p'] == hi)]
        if cell:
            table.append({'bin': [lo, hi], 'n': len(cell),
                          'mean_forecast': round(float(np.mean([r['forecast_p'] for r in cell])), 4),
                          'hit_rate': round(sum(r['hit'] for r in cell) / len(cell), 4)})
    base = sum(r['hit'] for r in with_p) / len(with_p)
    return {'n': len(with_p), 'brier': round(brier, 4),
            'brier_climatology': round(base * (1 - base), 4), 'reliability': table}


def track_record_blocks(report, roles=('macro', 'micro', 'crowd'), worst=3):
    """Compact per-role text for round 1's track-record slot of the debate, from a scored
    report as ``signal_eval/signal_eval_run.py score`` writes it (``header``, ``by_horizon``,
    ``own_horizon``, ``rows``).

    Returns ``{role: text}`` for each role whose ``debate.r1.<role>`` signals have at least one
    scored call at its own horizon; a role with none is left out and keeps an empty slot. Each
    analyst gets only its own record. Pure: the same report gives the same text.
    """
    header = report.get('header') or {}
    own = (report.get('own_horizon') or {}).get('signal_type') or {}
    blocks = {}
    for role in roles:
        st = f'debate.r1.{role}'
        cell = own.get(st)
        if not cell or not cell.get('n'):
            continue
        lo, hi = cell['hit_rate_wilson95']
        lines = [
            f"=== YOUR TRACK RECORD ({role} analyst; round-1 calls scored as of {header.get('as_of', '?')}, "
            f"{header.get('mode', 'exploratory')}) ===",
            f"Own horizon: {cell['hits']}/{cell['n']} calls beat the benchmark (hit rate {cell['hit_rate']:.2f}, "
            f"95% interval {lo:.2f}-{hi:.2f}), mean excess return {cell['mean_signed_excess']:+.4f}, "
            f"{cell['runs']} run(s)" + (f". {cell['note']}" if cell.get('note') else ''),
        ]
        per_h = []
        for h, block in (report.get('by_horizon') or {}).items():
            c = (block.get('signal_type') or {}).get(st)
            if c and c.get('n'):
                per_h.append(f"{h}d {c['hits']}/{c['n']} ({c['hit_rate']:.2f}, mean excess {c['mean_signed_excess']:+.4f})")
        if per_h:
            lines.append('By horizon: ' + ' | '.join(per_h))
        misses = sorted((r for r in report.get('rows') or []
                         if r.get('signal_type') == st and r.get('status') == 'scored'
                         and r.get('horizon') == r.get('own_horizon') and not r.get('hit')),
                        key=lambda r: (r['signed_excess'], r['symbol'], r['signal_id']))[:worst]
        if misses:
            lines.append('Largest misses: ' + '; '.join(
                f"{r['symbol']} {r['direction']} {r['signed_excess']:+.4f} ({r['entry_date']} to {r['exit_date']})"
                for r in misses))
        blocks[role] = '\n'.join(lines)
    return blocks


def build_report(signals, rows, proto, *, confirmatory_ids=frozenset()):
    """Grouped scores. ``confirmatory_ids``: signals made after the protocol froze; only
    they count toward the confirmatory test, everything else is exploratory."""
    scored = [r for r in rows if r['status'] == 'scored']
    report = {
        'counts': {
            'signals': len(signals),
            'runs': len({s['run_id'] for s in signals}),
            'rows_by_status': {s: sum(r['status'] == s for r in rows) for s in ('scored', 'pending', 'no_price')},
            'no_price_symbols': sorted({r['symbol'] for r in rows if r['status'] == 'no_price'}),
        },
        'by_horizon': {}, 'own_horizon': {}, 'calibration_own_horizon': None, 'confirmatory': [],
    }
    for h in proto['horizons_trading_days']:
        cell = [r for r in scored if r['horizon'] == h]
        block = {'all': summarize(cell, proto)}
        for g in proto['groups']:
            vals = sorted({str(r.get(g)) for r in cell})
            block[g] = {v: summarize([r for r in cell if str(r.get(g)) == v], proto) for v in vals}
        block['all']['mean_signed_excess_cluster_bootstrap'] = cluster_bootstrap_mean(
            [r['signed_excess'] for r in cell], [r['run_id'] for r in cell],
            seed=proto['block_bootstrap']['seed'], n_boot=proto['block_bootstrap']['n'])
        report['by_horizon'][str(h)] = block
    own = [r for r in scored if r['horizon'] == r['own_horizon']]
    report['own_horizon']['all'] = summarize(own, proto)
    for g in proto['groups']:
        vals = sorted({str(r.get(g)) for r in own})
        report['own_horizon'][g] = {v: summarize([r for r in own if str(r.get(g)) == v], proto) for v in vals}
    report['calibration_own_horizon'] = calibration(own, proto)
    for test in proto['confirmatory_tests']['items']:
        cell = [r for r in own if r['signal_id'] in confirmatory_ids]
        n, k = len(cell), sum(r['hit'] for r in cell)
        res = {'id': test['id'], 'statement': test['statement'], 'n': n, 'hits': k}
        if n < test['min_n']:
            res.update(status='not_evaluable', reason=f"{n} forward signals scored; protocol needs >= {test['min_n']}")
        else:
            p = binom_sf(k, n)
            res.update(status='evaluated', p_value=round(p, 6), reject_h0=p < test['alpha'])
        report['confirmatory'].append(res)
    return report
