"""Turn analysis outputs into scorable signal records.

A signal is one directional call on one symbol: ``direction`` is ``long`` or ``short``.
Anything the output does not state as a direction is excluded with a reason, never
guessed. The rules are versioned; a scoring protocol names the version it was written
against and the scorer refuses a mismatch (the protocol's ``extraction_rules.version``).

Debate payload (what ``llm.debate.run_debate`` hands to its sink):
  round1.<role>.trades[]   symbol + direction long/short + confidence high/medium/low
                           + time_horizon days/weeks/months -> debate.r1.<role>
  synthesis.portfolio_actions[]  add -> long, reduce/exit -> short; hold/hedge state
                           no direction -> excluded                 -> debate.portfolio_action
  synthesis.trade_plans[]  only plans with no hedge instrument: buy_leg.symbol -> long,
                           each sell_leg symbol -> short; a plan carrying an option or
                           other hedge structure is excluded (a "buy_leg" of HYG put
                           spreads is a short, the payload cannot say)  -> debate.trade_plan
meta_signal assessment (a single-model summary; its producer is not part of this repository):
  top_signals[]            direction long/add -> long, short/reduce -> short, hold -> excluded
                                                                     -> meta_signal
"""
import re

from .ledger import digest

EXTRACTION_VERSION = 'sig-extract-v1'

_TICKER = re.compile(r'^[A-Z][A-Z0-9.\-^=]{0,9}$')
_ACTION_DIR = {'add': 'long', 'reduce': 'short', 'exit': 'short', 'trim': 'short'}
_META_DIR = {'long': 'long', 'add': 'long', 'buy': 'long', 'short': 'short', 'reduce': 'short', 'sell': 'short'}


def _symbols(raw):
    if not isinstance(raw, str):
        return []
    return [s.strip().upper() for s in re.split(r'[/,&]| and ', raw) if s.strip()]


def _conf(raw):
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw), None
    if isinstance(raw, str):
        try:
            return float(raw), None
        except ValueError:
            return None, raw.strip().lower()
    return None, None


class _Collector:
    def __init__(self, base):
        self.base = base
        self.signals, self.excluded = [], []

    def add(self, signal_type, symbol, direction, *, confidence=None, horizon=None, ref):
        symbol = (symbol or '').strip().upper()
        if not _TICKER.match(symbol):
            self.excluded.append({'signal_type': signal_type, 'ref': ref, 'symbol': symbol or None,
                                  'reason': 'symbol is not a ticker'})
            return
        conf_p, conf_label = _conf(confidence)
        rec = {
            **self.base, 'kind': 'signal', 'signal_type': signal_type, 'ref': ref,
            'symbol': symbol, 'direction': direction,
            'confidence_p': conf_p, 'confidence_label': conf_label,
            'horizon_label': horizon.strip().lower() if isinstance(horizon, str) else None,
        }
        rec['signal_id'] = digest({k: rec[k] for k in ('run_id', 'signal_type', 'ref', 'symbol', 'direction')})[:16]
        self.signals.append(rec)

    def skip(self, signal_type, ref, symbol, reason):
        self.excluded.append({'signal_type': signal_type, 'ref': ref, 'symbol': symbol, 'reason': reason})


def _base(source, payload, run_id, data_as_of, known_at, source_ref, models):
    return {
        'source': source, 'run_id': run_id, 'data_as_of': str(data_as_of), 'known_at': known_at,
        'source_ref': source_ref, 'payload_sha256': digest(payload), 'models': models or {},
        'extraction_version': EXTRACTION_VERSION,
    }


def signals_from_debate(payload, *, run_id, data_as_of, known_at, source_ref):
    """(signals, excluded) from one stored debate payload.

    ``known_at`` is the earliest time the payload provably existed (ISO 8601 with offset):
    the store time for live runs, or the commit time for a payload recovered from git.
    """
    models = {k: (v or {}).get('model') for k, v in (payload.get('llm_stats') or {}).items()}
    c = _Collector(_base('debate', payload, run_id, data_as_of, known_at, source_ref, models))

    for role, view in sorted((payload.get('round1') or {}).items()):
        st = f'debate.r1.{role}'
        for i, t in enumerate((view or {}).get('trades') or []):
            ref = f'round1.{role}.trades[{i}]'
            d = str(t.get('direction', '')).lower()
            if d not in ('long', 'short'):
                c.skip(st, ref, t.get('symbol'), f'direction {d!r} is not long/short')
                continue
            c.add(st, t.get('symbol'), d, confidence=t.get('confidence'), horizon=t.get('time_horizon'), ref=ref)

    syn = payload.get('synthesis') or {}
    for i, a in enumerate(syn.get('portfolio_actions') or []):
        ref = f'synthesis.portfolio_actions[{i}]'
        act = str(a.get('action', '')).lower()
        d = _ACTION_DIR.get(act)
        if d is None:
            c.skip('debate.portfolio_action', ref, a.get('symbol'), f'action {act!r} states no direction')
            continue
        c.add('debate.portfolio_action', a.get('symbol'), d, ref=ref)

    for i, p in enumerate(syn.get('trade_plans') or []):
        ref = f'synthesis.trade_plans[{i}]'
        hedge = str(((p.get('hedge') or {}).get('instrument')) or 'none').lower()
        legs = [('long', (p.get('buy_leg') or {}).get('symbol'))]
        legs += [('short', s) for s in _symbols((p.get('sell_leg') or {}).get('symbol'))]
        legs = [(d, s) for d, s in legs if s]
        if hedge not in ('none', 'null', ''):
            for _, s in legs or [(None, None)]:
                c.skip('debate.trade_plan', ref, s, f'plan carries hedge instrument {hedge!r}; leg direction not parseable')
            continue
        for d, s in legs:
            c.add('debate.trade_plan', s, d, confidence=p.get('confidence'), horizon=p.get('time_horizon'), ref=ref)
    return c.signals, c.excluded


def signals_from_meta(assessment, *, run_id, data_as_of, known_at, source_ref, model=None):
    """(signals, excluded) from one meta_signal LLM assessment."""
    c = _Collector(_base('meta_signal', assessment, run_id, data_as_of, known_at, source_ref,
                         {'meta': model} if model else {}))
    for i, s in enumerate(assessment.get('top_signals') or []):
        ref = f'top_signals[{i}]'
        raw = str(s.get('direction', '')).lower()
        d = _META_DIR.get(raw)
        if d is None:
            c.skip('meta_signal', ref, s.get('symbol'), f'direction {raw!r} states no direction')
            continue
        c.add('meta_signal', s.get('symbol'), d, confidence=s.get('confidence'), horizon=s.get('time_horizon'), ref=ref)
    return c.signals, c.excluded
