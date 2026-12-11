"""Persist analysis outputs as signals and log the attempt that produced them."""
from . import attempts, ledger
from .extract import EXTRACTION_VERSION, signals_from_debate, signals_from_meta

# What a debate payload says about its own run (llm.debate.run_debate), copied into
# the attempt entry so the durable log can tell which client, vendor and model played each
# role and wrote the synthesis, and what failed. Signal records and the extraction rules are
# untouched (EXTRACTION_VERSION stays): a signal is joined to its attempt through run_id, and
# its signal_type names the role (debate.r1.<role>; portfolio_action and trade_plan come from
# the synthesis). Payloads written before these fields existed add nothing here.
_RUN_KEYS = ('status', 'attribution', 'independence', 'track_record', 'deadline')
_FAILURE_KEYS = ('round', 'role', 'client', 'error_class')   # not the message: provider text
_RULING_KEYS = ('conflicts', 'ruled', 'unruled')             # stays out of an append-only log


def debate_run(payload):
    run = {k: payload[k] for k in _RUN_KEYS if k in payload}
    if 'failures' in payload:
        run['failures'] = [{k: f.get(k) for k in _FAILURE_KEYS} for f in payload['failures']]
    if 'conflict_rulings' in payload:
        run['conflict_rulings'] = {k: payload['conflict_rulings'].get(k) for k in _RULING_KEYS}
    return run


def _read_back(path, written):
    """Re-read a ledger after an append: the whole chain verifies and its tail is exactly the
    events just written. Raises ledger.LedgerError otherwise."""
    events = ledger.verify(ledger.read(str(path)))
    tail = events[len(events) - len(written):]
    if [e['hash'] for e in tail] != [e['hash'] for e in written]:
        raise ledger.LedgerError(f'read-back of {path}: tail is not the {len(written)} event(s) just appended')


def _record(entrypoint, payload, signals, excluded, run_id, signal_path, attempt_path, run=None):
    signal_path = signal_path or attempts.signals_path()
    attempt_path = attempt_path or attempts.attempts_path()
    written = ledger.append(str(signal_path), signals) if signals else []
    if written:
        _read_back(signal_path, written)      # before the attempt entry that cites these signals
    params = {'run_id': run_id, 'extraction_version': EXTRACTION_VERSION}
    if run:
        params['debate_run'] = run
    att = attempts.log_attempt(
        entrypoint=entrypoint, mode='record',
        inputs={'payload_sha256': ledger.digest(payload)},
        params=params,
        outputs={'signal_ids': [s['signal_id'] for s in written],
                 'signal_ledger_hashes': [s['hash'] for s in written]},
        conclusion={'signals': len(written), 'excluded': len(excluded),
                    'excluded_detail': excluded},
        path=attempt_path)
    _read_back(attempt_path, [att])
    return written, att


def record_debate(payload, *, run_id, data_as_of, known_at, source_ref,
                  signal_path=None, attempt_path=None):
    signals, excluded = signals_from_debate(payload, run_id=run_id, data_as_of=data_as_of,
                                            known_at=known_at, source_ref=source_ref)
    return _record('llm.debate.run_debate', payload, signals, excluded, run_id,
                   signal_path, attempt_path, run=debate_run(payload))


def record_meta(assessment, *, run_id, data_as_of, known_at, source_ref, model=None,
                signal_path=None, attempt_path=None):
    signals, excluded = signals_from_meta(assessment, run_id=run_id, data_as_of=data_as_of,
                                          known_at=known_at, source_ref=source_ref, model=model)
    return _record('meta_signal.run_meta_signal', assessment, signals, excluded,
                   run_id, signal_path, attempt_path)
