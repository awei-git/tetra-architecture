"""Persist analysis outputs as signals and log the attempt that produced them."""
from . import attempts, ledger
from .extract import EXTRACTION_VERSION, signals_from_debate, signals_from_meta


def _record(entrypoint, payload, signals, excluded, run_id, signal_path, attempt_path):
    written = ledger.append(str(signal_path or attempts.signals_path()), signals) if signals else []
    att = attempts.log_attempt(
        entrypoint=entrypoint, mode='record',
        inputs={'payload_sha256': ledger.digest(payload)},
        params={'run_id': run_id, 'extraction_version': EXTRACTION_VERSION},
        outputs={'signal_ids': [s['signal_id'] for s in written],
                 'signal_ledger_hashes': [s['hash'] for s in written]},
        conclusion={'signals': len(written), 'excluded': len(excluded),
                    'excluded_detail': excluded},
        path=attempt_path)
    return written, att


def record_debate(payload, *, run_id, data_as_of, known_at, source_ref,
                  signal_path=None, attempt_path=None):
    signals, excluded = signals_from_debate(payload, run_id=run_id, data_as_of=data_as_of,
                                            known_at=known_at, source_ref=source_ref)
    return _record('llm.debate.run_debate', payload, signals, excluded, run_id,
                   signal_path, attempt_path)


def record_meta(assessment, *, run_id, data_as_of, known_at, source_ref, model=None,
                signal_path=None, attempt_path=None):
    signals, excluded = signals_from_meta(assessment, run_id=run_id, data_as_of=data_as_of,
                                          known_at=known_at, source_ref=source_ref, model=model)
    return _record('meta_signal.run_meta_signal', assessment, signals, excluded,
                   run_id, signal_path, attempt_path)
