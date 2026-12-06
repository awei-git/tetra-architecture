#!/usr/bin/env python3
"""Signal-vs-outcome evaluation for the analysis layer.

  record-debate  add one stored debate payload to the signal ledger (and log the attempt);
                 live debates do this through the sink passed to llm.debate.run_debate
  score          reconcile every ledger signal with realized closes under a registered
                 signal_scoring protocol; writes report JSON + Markdown and logs the attempt

Scoring parameters come only from the protocol. A frozen protocol (merged to main) gives a
report whose H1 counts forward signals; without --allow-draft a draft protocol is refused,
with it the whole report is labelled exploratory.

Ledger and attempt log default to .tetra/signal-eval/{signals,attempts}.jsonl under the home
directory (override: --signals/--attempts or TETRA_SIGNAL_LEDGER / TETRA_ATTEMPT_LOG).
"""
import argparse
import datetime as _dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from prereg import prereg  # noqa: E402
from signal_eval import attempts, ledger, prices, record  # noqa: E402
from signal_eval.extract import EXTRACTION_VERSION  # noqa: E402
from signal_eval.score import build_report, score_signals  # noqa: E402


def cmd_record_debate(a):
    payload = json.loads(Path(a.payload).read_text(encoding='utf-8'))
    written, att = record.record_debate(payload, run_id=a.run_id, data_as_of=a.data_as_of, known_at=a.known_at,
                                        source_ref=a.source_ref, signal_path=a.signals, attempt_path=a.attempts)
    print(json.dumps({'signals_written': len(written), 'attempt': att['seq'],
                      'excluded': att['conclusion']['excluded']}, ensure_ascii=False))


def _protocol(a):
    try:
        frozen = prereg.require_frozen(a.protocol, root=ROOT)
        return frozen.protocol, frozen, 'confirmatory'
    except prereg.PreregError as exc:
        if not a.allow_draft:
            sys.exit(f'refused: {exc}\n(--allow-draft runs a registered draft as an exploratory report)')
        protocol = prereg.require_registered(a.protocol, root=ROOT)
        if protocol.fields['status'] != 'draft':
            sys.exit(f'refused: {a.protocol} is {protocol.fields["status"]}')
        return protocol, None, 'exploratory'


def _stamp(protocol, frozen, mode, code_commit, snapshot):
    if frozen is not None:
        return prereg.result_stamp(frozen, code_commit=code_commit, data_snapshot=snapshot)
    return {
        'protocol_id': protocol.protocol_id, 'protocol_file': str(protocol.path.relative_to(ROOT)),
        'protocol_sha256': protocol.sha256, 'registration_commit': None, 'registration_time': None,
        'code_commit': code_commit, 'data_snapshot': snapshot,
        'label': 'exploratory (the protocol is still a draft, not frozen; no confirmatory conclusion)',
        'caveat': ('pre-registration shows only when the protocol was frozen; it does not prove the '
                   'historical sample was unseen before (design 5.5)'),
    }


def cmd_score(a):
    protocol, frozen, mode = _protocol(a)
    proto = protocol.fields
    if proto['extraction_rules']['version'] != EXTRACTION_VERSION:
        sys.exit(f"refused: protocol extraction {proto['extraction_rules']['version']} != code {EXTRACTION_VERSION}")
    sig_path = a.signals or attempts.signals_path()
    events = ledger.verify(ledger.read(str(sig_path)))
    signals = [e for e in events if e.get('kind') == 'signal']
    if not signals:
        sys.exit(f'no signals in {sig_path}')
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    as_of = a.as_of or _dt.date.today().isoformat()
    if a.prices:
        closes, snapshot = prices.load_snapshot(a.prices)
    else:
        start = min(_dt.date.fromisoformat(s['known_at'][:10]) for s in signals) - _dt.timedelta(days=7)
        end = _dt.date.fromisoformat(as_of) + _dt.timedelta(days=1)
        bench = proto['return_measure']['benchmark']
        closes = prices.fetch_closes([s['symbol'] for s in signals] + [bench], start, end)
        snapshot = prices.save_snapshot(closes, out / 'closes.csv')
        closes, _ = prices.load_snapshot(out / 'closes.csv')

    rows = score_signals(signals, closes, proto)
    confirmatory_ids = frozenset()
    if frozen is not None:
        reg = _dt.datetime.fromisoformat(frozen.registration_time)
        confirmatory_ids = frozenset(s['signal_id'] for s in signals
                                     if _dt.datetime.fromisoformat(s['known_at']) >= reg)
    body = build_report(signals, rows, proto, confirmatory_ids=confirmatory_ids)

    att_path = a.attempts or attempts.attempts_path()
    attempt_no = len(ledger.verify(ledger.read(str(att_path)))) + 1
    commit = attempts.code_commit(ROOT)
    report = {
        'header': {**_stamp(protocol, frozen, mode, commit, snapshot), 'mode': mode, 'attempt': attempt_no,
                   'as_of': as_of, 'signal_ledger': str(sig_path), 'signal_ledger_head': events[-1]['hash'],
                   'generated_at': _dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds')},
        **body, 'rows': rows,
    }
    rp = out / f'signal_report_{as_of}.json'
    rp.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + '\n', encoding='utf-8')
    (out / f'signal_report_{as_of}.md').write_text(render_md(report, proto), encoding='utf-8')
    allh = {h: v['all'] for h, v in body['by_horizon'].items()}
    att = attempts.log_attempt(
        entrypoint='signal_eval/signal_eval_run.py score', mode=mode, protocol_id=protocol.protocol_id,
        protocol_sha256=protocol.sha256,
        inputs={'signal_ledger_head': events[-1]['hash'], 'signals': len(signals), 'price_snapshot': snapshot},
        params={'as_of': as_of, 'extraction_version': EXTRACTION_VERSION},
        outputs={'report': str(rp), 'report_sha256': ledger.digest(report)},
        conclusion={'by_horizon_all': allh, 'own_horizon_all': body['own_horizon']['all'],
                    'brier_own_horizon': body['calibration_own_horizon'].get('brier'),
                    'confirmatory': body['confirmatory']},
        path=att_path)
    assert att['seq'] == attempt_no, (att['seq'], attempt_no)
    print(json.dumps({'report': str(rp), 'attempt': attempt_no, 'mode': mode, 'counts': body['counts']},
                     ensure_ascii=False))


def _cell(c):
    if not c or not c.get('n'):
        return 'n=0'
    ci = c['hit_rate_wilson95']
    s = (f"n={c['n']} hits {c['hits']}/{c['n']} = {c['hit_rate']:.2f} [{ci[0]:.2f}, {ci[1]:.2f}] "
         f"mean signed excess {c['mean_signed_excess']:+.4f}")
    return s + (' (descriptive only)' if c.get('note') else '')


def render_md(report, proto):
    h = report['header']
    lines = [f"# Signal-vs-outcome report {h['as_of']} ({h['protocol_id']}, attempt {h['attempt']})", '',
             f"- Basis: {h['label']} (mode = {h['mode']})", f"- Protocol sha256: `{h['protocol_sha256']}`",
             f"- Code commit: `{h['code_commit']}`; price snapshot: `{h['data_snapshot']}`",
             f"- Signal ledger head: `{h['signal_ledger_head']}`", f"- {h['caveat']}", '',
             '## Counts', '', '```', json.dumps(report['counts'], ensure_ascii=False, indent=1), '```', '',
             '## By horizon (all signals, excess over ' + proto['return_measure']['benchmark'] + ')', '']
    for hz, block in report['by_horizon'].items():
        lines.append(f"- {hz} days: {_cell(block['all'])}")
    lines += ['', '## At each signal\'s own horizon, by group', '']
    own = report['own_horizon']
    lines.append(f"- all: {_cell(own['all'])}")
    for g in proto['groups']:
        for v, c in own[g].items():
            lines.append(f"- {g} = {v}: {_cell(c)}")
    cal = report['calibration_own_horizon']
    lines += ['', '## Calibration (own horizon)', '']
    if cal.get('n'):
        lines.append(f"- n={cal['n']}, Brier {cal['brier']} (same-sample climatology {cal['brier_climatology']})")
        for b in cal['reliability']:
            lines.append(f"- confidence [{b['bin'][0]}, {b['bin'][1]}): n={b['n']} mean forecast {b['mean_forecast']} "
                         f"hit rate {b['hit_rate']}")
    else:
        lines.append(f"- {cal.get('note')}")
    lines += ['', '## Confirmatory tests', '']
    for t in report['confirmatory']:
        lines.append(f"- {t['id']} ({t['statement']}): {t['status']} - {t.get('reason') or t.get('p_value')}")
    bench = proto['return_measure']['benchmark']
    lines += ['', '## Per signal (own horizon)', '',
              f'| signal_type | symbol | dir | conf | h | entry | exit | ret | {bench} | signed | hit |',
              '|---|---|---|---|---|---|---|---|---|---|---|']
    for r in report['rows']:
        if r['horizon'] != r['own_horizon']:
            continue
        if r['status'] != 'scored':
            lines.append(f"| {r['signal_type']} | {r['symbol']} | {r['direction']} | {r['forecast_p']} | {r['horizon']} | {r['status']} | | | | | |")
            continue
        lines.append(f"| {r['signal_type']} | {r['symbol']} | {r['direction']} | {r['forecast_p']} | {r['horizon']} | "
                     f"{r['entry_date']} | {r['exit_date']} | {r['return']:+.4f} | {r['benchmark_return']:+.4f} | "
                     f"{r['signed_excess']:+.4f} | {'yes' if r['hit'] else 'no'} |")
    return '\n'.join(lines) + '\n'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--signals', help='signal ledger path')
    ap.add_argument('--attempts', help='attempt log path')
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('record-debate')
    r.add_argument('--payload', required=True)
    r.add_argument('--run-id', required=True)
    r.add_argument('--data-as-of', required=True)
    r.add_argument('--known-at', required=True, help='earliest provable existence, ISO 8601 with offset')
    r.add_argument('--source-ref', required=True)
    s = sub.add_parser('score')
    s.add_argument('--protocol', default='DEMO-SIG-1')
    s.add_argument('--out', required=True)
    s.add_argument('--as-of')
    s.add_argument('--prices', help='closes CSV snapshot (offline); default fetches and saves one')
    s.add_argument('--allow-draft', action='store_true')
    a = ap.parse_args()
    {'record-debate': cmd_record_debate, 'score': cmd_score}[a.cmd](a)


if __name__ == '__main__':
    main()
