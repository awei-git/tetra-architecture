"""Signal ledger, attempt log, extraction and scoring. Offline."""
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from prereg.prereg import PREREG_DIR, PreregError, load_protocol, require_frozen, require_registered
from signal_eval import attempts, ledger
from signal_eval.extract import EXTRACTION_VERSION, signals_from_debate, signals_from_meta
from signal_eval.record import record_debate
from signal_eval.score import binom_sf, build_report, entry_index, score_signals, track_record_blocks, wilson

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SAMPLE = json.loads((HERE / 'fixtures' / 'sample_debate.json').read_text(encoding='utf-8'))   # synthetic
PROTO = load_protocol(PREREG_DIR / 'DEMO-SIG-1.md').fields
KW = dict(run_id='r1', data_as_of='2026-03-18', known_at='2026-03-24T23:08:37-04:00', source_ref='git:abc1234')


def _in_git_checkout():
    out = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    return out.returncode == 0 and Path(out.stdout.strip()).resolve() == ROOT.resolve()


# require_registered / require_frozen read the committed registry through git (clean-tree check).
needs_checkout = pytest.mark.skipif(not _in_git_checkout(), reason='the repository is not a git checkout')


def test_debate_extraction_follows_the_rules():
    sigs, excl = signals_from_debate(SAMPLE, **KW)
    types = pd.Series([s['signal_type'] for s in sigs]).value_counts().to_dict()
    assert types['debate.r1.macro'] == 5 and types['debate.r1.micro'] == 5 and types['debate.r1.crowd'] == 5
    # T1: buy_leg -> long, each sell_leg symbol ("XLU/XLP") -> short
    plans = {(s['symbol'], s['direction']) for s in sigs if s['signal_type'] == 'debate.trade_plan'}
    assert plans == {('XLI', 'long'), ('XLU', 'short'), ('XLP', 'short')}
    reasons = {e['reason'] for e in excl}
    assert any('hedge instrument' in r for r in reasons)  # T2 HYG "buy_leg" is a put spread
    assert any("direction 'avoid'" in r for r in reasons)  # micro XLB "avoid" is not a direction
    assert not any(s['signal_type'] == 'debate.trade_plan' and s['symbol'] == 'HYG' for s in sigs)
    assert all(s['extraction_version'] == EXTRACTION_VERSION for s in sigs)
    assert len({s['signal_id'] for s in sigs}) == len(sigs)


def test_meta_extraction_skips_hold():
    sigs, excl = signals_from_meta({'top_signals': [
        {'symbol': 'SPY', 'direction': 'long', 'confidence': 'high', 'time_horizon': 'weeks'},
        {'symbol': 'TLT', 'direction': 'hold'}]}, **KW)
    assert [(s['symbol'], s['direction'], s['confidence_label']) for s in sigs] == [('SPY', 'long', 'high')]
    assert excl[0]['symbol'] == 'TLT'


def test_ledger_chain_detects_edits(tmp_path):
    p = tmp_path / 'l.jsonl'
    ledger.append(str(p), [{'a': 1}, {'a': 2}])
    ledger.append(str(p), [{'a': 3}])
    ev = ledger.verify(ledger.read(str(p)))
    assert [e['seq'] for e in ev] == [1, 2, 3]
    lines = p.read_text().splitlines()
    lines[1] = lines[1].replace('"a":2', '"a":9')
    p.write_text('\n'.join(lines) + '\n')
    with pytest.raises(ledger.LedgerError):
        ledger.verify(ledger.read(str(p)))
    with pytest.raises(ledger.LedgerError):
        ledger.append(str(p), [{'a': 4}])


def test_record_writes_signals_and_one_attempt(tmp_path):
    written, att = record_debate(SAMPLE, signal_path=tmp_path / 's.jsonl', attempt_path=tmp_path / 'a.jsonl', **KW)
    assert att['seq'] == 1 and att['conclusion']['signals'] == len(written) > 0
    assert att['outputs']['signal_ids'] == [s['signal_id'] for s in written]
    assert att['inputs']['payload_sha256'] == ledger.digest(SAMPLE)


def test_record_keeps_the_plain_attempt_shape_and_adds_the_run_account_when_present(tmp_path):
    # a payload without a run account
    _, att = record_debate(SAMPLE, signal_path=tmp_path / 's.jsonl', attempt_path=tmp_path / 'a.jsonl', **KW)
    assert att['params'] == {'run_id': KW['run_id'], 'extraction_version': EXTRACTION_VERSION}

    account = {'status': 'degraded',
               'failures': [{'round': 'round2', 'role': 'crowd', 'client': 'gemini',
                             'error_class': 'TimeoutError', 'message': 'provider text'}],
               'attribution': {'roles': {'macro': {'client': 'claude', 'provider': 'anthropic', 'model': 'm'}}},
               'conflict_rulings': {'conflicts': 1, 'ruled': 0, 'unruled': 1, 'items': [{'topic': 't'}]}}
    kw = {**KW, 'run_id': KW['run_id'] + ':2'}
    written, att2 = record_debate({**SAMPLE, **account}, signal_path=tmp_path / 's.jsonl',
                                  attempt_path=tmp_path / 'a.jsonl', **kw)
    run = att2['params']['debate_run']
    assert run['status'] == 'degraded' and run['attribution'] == account['attribution']
    assert run['failures'] == [{'round': 'round2', 'role': 'crowd', 'client': 'gemini', 'error_class': 'TimeoutError'}]
    assert run['conflict_rulings'] == {'conflicts': 1, 'ruled': 0, 'unruled': 1}
    # same extraction rules: the signals of both runs have the same fields, and both chains verify
    sigs = ledger.verify(ledger.read(str(tmp_path / 's.jsonl')))
    assert {frozenset(s) for s in sigs} == {frozenset(sigs[0])}
    assert all(s['extraction_version'] == EXTRACTION_VERSION for s in sigs)
    assert [a['seq'] for a in ledger.verify(ledger.read(str(tmp_path / 'a.jsonl')))] == [1, 2]


def test_record_reads_back_what_it_appended(tmp_path, monkeypatch):
    from signal_eval import record

    real_append = ledger.append
    signal_path = tmp_path / 's.jsonl'

    def lossy_append(path, records):
        out = real_append(path, records)
        if path == str(signal_path):      # the last line is gone by the time the append returns
            lines = signal_path.read_text().splitlines()
            signal_path.write_text('\n'.join(lines[:-1]) + '\n')
        return out

    monkeypatch.setattr(record.ledger, 'append', lossy_append)
    with pytest.raises(ledger.LedgerError, match='read-back'):
        record_debate(SAMPLE, signal_path=signal_path, attempt_path=tmp_path / 'a.jsonl', **KW)
    assert not (tmp_path / 'a.jsonl').exists()      # no attempt entry cites signals that did not land


def test_entry_is_first_close_after_known_at():
    dates = list(pd.bdate_range('2026-03-23', periods=5).date)
    assert dates[entry_index(dates, '2026-03-24T23:08:37-04:00')] == pd.Timestamp('2026-03-25').date()
    assert dates[entry_index(dates, '2026-03-24T15:59:00-04:00')] == pd.Timestamp('2026-03-24').date()
    with pytest.raises(ValueError):
        entry_index(dates, '2026-03-24T10:00:00')


def _closes(n=80):
    idx = list(pd.bdate_range('2026-03-23', periods=n).date)
    return pd.DataFrame({'SPY': [100 + 0.1 * i for i in range(n)],     # +0.1/day
                         'UP': [100 + 0.5 * i for i in range(n)],      # beats SPY
                         'DN': [100 - 0.2 * i for i in range(n)]}, index=idx)


def _sig(sym, d, label='high', horizon='weeks'):
    return {'kind': 'signal', 'signal_id': f'{sym}{d}', 'run_id': 'r1', 'source': 'debate', 'signal_type': 'debate.r1.macro',
            'symbol': sym, 'direction': d, 'confidence_p': None, 'confidence_label': label,
            'horizon_label': horizon, 'data_as_of': '2026-03-18', 'known_at': '2026-03-24T23:08:37-04:00'}


def test_scoring_hits_excess_pending_and_missing():
    sigs = [_sig('UP', 'long'), _sig('DN', 'short'), _sig('DN', 'long'), _sig('ZZZ', 'long')]
    rows = score_signals(sigs, _closes(), PROTO)
    by = {(r['signal_id'], r['horizon']): r for r in rows}
    assert by[('UPlong', 20)]['hit'] and by[('DNshort', 20)]['hit'] and not by[('DNlong', 20)]['hit']
    assert by[('UPlong', 20)]['entry_date'] == '2026-03-25'
    assert by[('ZZZlong', 5)]['status'] == 'no_price'
    short = score_signals(sigs[:1], _closes(30), PROTO)
    assert {r['horizon']: r['status'] for r in short} == {5: 'scored', 20: 'scored', 60: 'pending'}
    rep = build_report(sigs, rows, PROTO)
    assert rep['own_horizon']['all']['n'] == 3 and rep['own_horizon']['all']['hits'] == 2
    assert rep['calibration_own_horizon']['n'] == 3   # high -> 0.70 from the protocol map
    assert rep['confirmatory'][0]['status'] == 'not_evaluable'   # nothing is forward
    assert rep['by_horizon']['20']['all']['mean_signed_excess_cluster_bootstrap']['status'] == 'not_estimable'


def test_track_record_blocks_give_each_role_its_own_scored_calls():
    sigs = [_sig('UP', 'long'), _sig('DN', 'short'), _sig('DN', 'long'), _sig('ZZZ', 'long'),
            {**_sig('UP', 'short'), 'signal_type': 'debate.r1.crowd'}]
    rows = score_signals(sigs, _closes(), PROTO)
    # the shape signal_eval_run.py score writes: a header, the report body, the scored rows
    report = {'header': {'as_of': '2026-07-10', 'mode': 'exploratory'}, **build_report(sigs, rows, PROTO),
              'rows': rows}
    blocks = track_record_blocks(report)

    assert set(blocks) == {'macro', 'crowd'}      # micro has no scored call: no block, the slot stays empty
    macro = blocks['macro'].splitlines()
    assert macro[0] == ('=== YOUR TRACK RECORD (macro analyst; round-1 calls scored as of 2026-07-10, '
                        'exploratory) ===')
    assert macro[1].startswith('Own horizon: 2/3 calls beat the benchmark (hit rate 0.67, 95% interval 0.21-0.94), '
                               'mean excess return +0.0263, 1 run(s)')
    assert macro[2] == ('By horizon: 5d 2/3 (0.67, mean excess +0.0066) | 20d 2/3 (0.67, mean excess +0.0263) | '
                        '60d 2/3 (0.67, mean excess +0.0790)')
    assert macro[3] == 'Largest misses: DN long -0.0601 (2026-03-25 to 2026-04-22)'
    assert 'UP short' in blocks['crowd'] and 'UP short' not in blocks['macro']      # each role: its own calls only
    assert track_record_blocks(report) == blocks      # pure
    assert track_record_blocks({}) == {} and track_record_blocks({'own_horizon': {'signal_type': {}}}) == {}


def test_stats_helpers():
    assert binom_sf(0, 10) == pytest.approx(1.0)
    assert binom_sf(10, 10) == pytest.approx(0.5 ** 10)
    lo, hi = wilson(5, 10)
    assert lo < 0.5 < hi


@needs_checkout
def test_protocol_is_registered_draft_and_cannot_score_confirmatory():
    p = require_registered('DEMO-SIG-1', root=ROOT)
    assert p.fields['kind'] == 'signal_scoring' and p.fields['status'] == 'draft'
    assert p.fields['extraction_rules']['version'] == EXTRACTION_VERSION
    with pytest.raises(PreregError):
        require_frozen('DEMO-SIG-1', root=ROOT, main_ref=None)


@needs_checkout
def test_score_cli_refuses_draft_without_flag_and_logs_attempt(tmp_path):
    s, a = tmp_path / 's.jsonl', tmp_path / 'a.jsonl'
    ledger.append(str(s), [_sig('UP', 'long')])
    closes = _closes()
    closes.index.name = 'date'
    closes.to_csv(tmp_path / 'closes.csv')
    base = [sys.executable, str(ROOT / 'signal_eval' / 'signal_eval_run.py'), '--signals', str(s), '--attempts', str(a),
            'score', '--out', str(tmp_path / 'out'), '--prices', str(tmp_path / 'closes.csv'), '--as-of', '2026-07-10']
    refused = subprocess.run(base, capture_output=True, text=True, cwd=ROOT)
    assert refused.returncode != 0 and 'refused' in refused.stderr
    assert not a.exists()
    ok = subprocess.run(base + ['--allow-draft'], capture_output=True, text=True, cwd=ROOT)
    assert ok.returncode == 0, ok.stderr
    rep = json.loads((tmp_path / 'out' / 'signal_report_2026-07-10.json').read_text())
    assert rep['header']['mode'] == 'exploratory' and rep['header']['attempt'] == 1
    att = ledger.verify(ledger.read(str(a)))
    assert len(att) == 1 and att[0]['protocol_id'] == 'DEMO-SIG-1'
    assert att[0]['outputs']['report_sha256'] == ledger.digest(rep)
