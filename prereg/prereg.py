"""Pre-registration of analysis protocols (design 5.5).

A protocol is one Markdown file under ``prereg/registry/`` with exactly one fenced block whose
info string is ``json prereg``; that block holds the machine-readable fields of 5.5. The
file is frozen when its sha256 is entered in ``prereg/registry/REGISTRY.md`` with status
``frozen`` and that registry line, together with those exact file bytes, is on the main
branch. A ``draft`` row may still change; frozen files are never edited: a change is a new
protocol file that names the one it ``amends``. A draft it amends turns ``superseded``; a
frozen one stays ``frozen`` (its bytes cannot change), and when only the data snapshot
changed both stay runnable, each bound to its own ``pinned.snapshot_digest``
(prereg/registry/README.md).

A distribution protocol cannot be frozen until its first outer months are pinned from a
count-only run (design 5.4): ``first_outer_test_day.pinned`` names the data snapshot and
the month per run variant and class, and the executor refuses any other snapshot.

Every result generator calls ``require_frozen`` before it computes anything and embeds
``result_stamp`` in its output, so a result cannot exist without a frozen protocol, and
the result names the exact bytes it was run under. The freeze shows when the protocol was
fixed; it does not show the history was unseen before (5.5), and reports say so.
"""
import json
import re
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_REL = Path('prereg') / 'registry' / 'REGISTRY.md'     # relative to the repository root
PREREG_DIR = ROOT / REGISTRY_REL.parent
REGISTRY = ROOT / REGISTRY_REL
STATUSES = {'draft', 'frozen', 'superseded'}

# 5.5 field list. Common to both kinds, then per kind.
COMMON_FIELDS = (
    'protocol_id', 'kind', 'title', 'design_ref', 'task', 'information_cutoff', 'event_classes',
    'replay', 'price_assumption_rules', 'delay_sensitivity_rule', 'return_measure',
    'block_bootstrap', 'multiplicity', 'conclusion_wording', 'status',
)
KIND_FIELDS = {
    'distribution': (
        'windows', 'metrics', 'quantiles', 'ordinary_day', 'walk_forward', 'min_training_releases',
        'min_ordinary_days', 'first_outer_test_day', 'confirmatory_tests', 'exploratory',
    ),
    'portfolio': (
        'rule', 'strategies', 'universe', 'execution_clock', 'ledger', 'deferral_ticket',
        'confirmatory_tests', 'descriptive', 'adoption_condition', 'run_location', 'ledger_acceptance',
    ),
    # Signal-vs-outcome scoring of the LLM analysis layer (signal_eval/).
    'signal_scoring': (
        'signal_sources', 'extraction_rules', 'entry_rule', 'horizons_trading_days', 'horizon_label_map',
        'default_horizon', 'confidence_map', 'calibration_bins', 'groups', 'min_n_per_group',
        'confirmatory_scope', 'confirmatory_tests', 'exploratory',
    ),
}
# Event-study kinds share COMMON_FIELDS; signal scoring has no events, replay or windows.
SIGNAL_COMMON_FIELDS = (
    'protocol_id', 'kind', 'title', 'design_ref', 'task', 'return_measure', 'block_bootstrap',
    'multiplicity', 'conclusion_wording', 'status',
)
KIND_COMMON = {'signal_scoring': SIGNAL_COMMON_FIELDS}

_MONTH = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')
NOT_ESTIMABLE_MONTH = 'not_estimable'
_BLOCK = re.compile(r'^```json prereg[ \t]*\n(.*?)^```[ \t]*$', re.S | re.M)
_SHA = re.compile(r'^[0-9a-f]{64}$')


class PreregError(RuntimeError):
    """A protocol is missing, malformed, not frozen, or its bytes differ from the registry."""


@dataclass(frozen=True)
class Protocol:
    path: Path
    sha256: str
    fields: dict

    @property
    def protocol_id(self):
        return self.fields['protocol_id']


@dataclass(frozen=True)
class RegistryRow:
    protocol_id: str
    file: str
    sha256: str
    status: str
    registered_at: str
    note: str


@dataclass(frozen=True)
class FrozenProtocol:
    protocol: Protocol
    registry: RegistryRow
    registration_commit: str
    registration_time: str


def load_protocol(path):
    path = Path(path)
    data = path.read_bytes()
    blocks = _BLOCK.findall(data.decode('utf-8'))
    if len(blocks) != 1:
        raise PreregError(f'{path.name}: expected exactly one ```json prereg block, found {len(blocks)}')
    try:
        fields = json.loads(blocks[0])
    except json.JSONDecodeError as exc:
        raise PreregError(f'{path.name}: prereg block is not valid JSON: {exc}') from exc
    protocol = Protocol(path, sha256(data).hexdigest(), fields)
    validate(protocol)
    return protocol


def validate(protocol):
    f = protocol.fields
    kind = f.get('kind')
    if kind not in KIND_FIELDS:
        raise PreregError(f'{protocol.path.name}: kind must be one of {sorted(KIND_FIELDS)}')
    missing = [k for k in KIND_COMMON.get(kind, COMMON_FIELDS) + KIND_FIELDS[kind] if k not in f]
    if missing:
        raise PreregError(f'{protocol.path.name}: missing 5.5 fields {missing}')
    if f['status'] not in STATUSES:
        raise PreregError(f'{protocol.path.name}: status must be one of {sorted(STATUSES)}')
    seed = f['block_bootstrap'].get('seed')
    if not isinstance(seed, int):
        raise PreregError(f'{protocol.path.name}: block_bootstrap.seed must be a fixed integer')
    tests = f['confirmatory_tests']
    if len(tests['items']) != tests['count']:
        raise PreregError(f'{protocol.path.name}: confirmatory_tests lists {len(tests["items"])} items, '
                          f'declares {tests["count"]}')
    if kind == 'distribution' and f['status'] == 'frozen':
        validate_pinned(protocol.path.name, f['first_outer_test_day'].get('pinned'))
    return protocol


def validate_pinned(name, pinned):
    """A frozen distribution protocol pins its first outer months from a count-only run."""
    if not isinstance(pinned, dict):
        raise PreregError(f'{name}: frozen protocol has no first_outer_test_day.pinned; run the count-only '
                          'entry, write its months into the protocol, then freeze (design 5.4)')
    digest = pinned.get('snapshot_digest')
    if not (isinstance(digest, str) and digest.startswith('sha256:') and _SHA.match(digest[7:])):
        raise PreregError(f'{name}: pinned.snapshot_digest must be sha256:<64 hex>')
    months = pinned.get('months')
    if not isinstance(months, dict) or not months:
        raise PreregError(f'{name}: pinned.months must map run variant -> class -> month')
    for variant, per_class in months.items():
        if not isinstance(per_class, dict):
            raise PreregError(f'{name}: pinned.months[{variant}] must map class -> month')
        for code, month in per_class.items():
            if month != NOT_ESTIMABLE_MONTH and not (isinstance(month, str) and _MONTH.match(month)):
                raise PreregError(f'{name}: pinned month {variant}/{code} = {month!r}; '
                                  f'expected YYYY-MM or {NOT_ESTIMABLE_MONTH!r}, never an estimate')


def _cells(line):
    return [c.strip().strip('`') for c in line.strip().strip('|').split('|')]


def load_registry(path=REGISTRY):
    """Rows of the protocol table (first table whose header starts with protocol_id)."""
    if not Path(path).is_file():
        raise PreregError(f'no registry at {path}')
    return parse_registry(Path(path).read_text(encoding='utf-8'))


def parse_registry(text):
    rows, in_table = [], False
    for line in text.splitlines():
        if not line.startswith('|'):
            if in_table:
                break
            continue
        cells = _cells(line)
        if cells[0] == 'protocol_id':
            in_table = True
            continue
        if in_table and not set(cells[0]) <= {'-', ':', ''}:
            if len(cells) != 6:
                raise PreregError(f'registry row has {len(cells)} cells, expected 6: {line}')
            row = RegistryRow(*cells)
            if row.status not in STATUSES or not _SHA.match(row.sha256):
                raise PreregError(f'bad registry row: {line}')
            rows.append(row)
    ids = [r.protocol_id for r in rows]
    if len(ids) != len(set(ids)):
        raise PreregError('registry lists a protocol_id twice')
    return rows


def load_attempts(path=REGISTRY):
    """Rows of the attempts table (header starts with attempt): every analysis tried, counted (5.4)."""
    rows, in_table = [], False
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        if not line.startswith('|'):
            if in_table:
                break
            continue
        cells = _cells(line)
        if cells[0] == 'attempt':
            in_table = True
            continue
        if in_table and not set(cells[0]) <= {'-', ':', ''}:
            rows.append(cells)
    numbers = [int(r[0]) for r in rows]
    if numbers != list(range(1, len(numbers) + 1)):
        raise PreregError('attempt numbers must run 1, 2, 3, ... without gaps')
    return rows


def _git(root, *args):
    out = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise PreregError(f'git {" ".join(args)} failed: {out.stderr.strip()}')
    return out.stdout.strip()


def _show(root, ref, rel):
    """File bytes at ``ref``, or None if the file is not there."""
    out = subprocess.run(['git', '-C', str(root), 'show', f'{ref}:{rel}'], capture_output=True)
    return out.stdout if out.returncode == 0 else None


def _frozen_row_at(root, ref, registry_rel, protocol_id, digest):
    text = _show(root, ref, registry_rel)
    if text is None:
        return None
    try:
        rows = {r.protocol_id: r for r in parse_registry(text.decode('utf-8'))}
    except PreregError:
        return None
    row = rows.get(protocol_id)
    return row if row is not None and row.status == 'frozen' and row.sha256 == digest else None


def registration_commit(root, registry_rel, protocol_id, digest, ref='HEAD'):
    """Oldest commit in ``ref``'s history whose registry has this protocol frozen at this
    sha256, and its committer time. A draft row with the same digest does not count."""
    log = _git(root, 'log', '--reverse', '--format=%H%x09%cI', '-G', digest, ref, '--', registry_rel)
    for line in log.splitlines():
        commit, when = line.split('\t')
        if _frozen_row_at(root, commit, registry_rel, protocol_id, digest) is not None:
            return commit, when
    raise PreregError(f'{protocol_id} sha256 {digest[:12]}… was never committed as frozen to {registry_rel} on {ref}')


def _current(protocol_id, root):
    root = Path(root)
    registry_path = root / REGISTRY_REL
    rows = {r.protocol_id: r for r in load_registry(registry_path)}
    row = rows.get(protocol_id)
    if row is None:
        raise PreregError(f'{protocol_id} is not registered')
    protocol = load_protocol(root / row.file)
    if protocol.protocol_id != protocol_id:
        raise PreregError(f'{row.file} declares {protocol.protocol_id}, registry says {protocol_id}')
    if protocol.sha256 != row.sha256:
        raise PreregError(f'{row.file} sha256 {protocol.sha256[:12]}… differs from registry {row.sha256[:12]}…')
    if protocol.fields['status'] != row.status:
        raise PreregError(f'{row.file} says status {protocol.fields["status"]}, registry says {row.status}')
    registry_rel = str(registry_path.relative_to(root))
    dirty = _git(root, 'status', '--porcelain', '--', row.file, registry_rel)
    if dirty:
        raise PreregError(f'uncommitted changes to the protocol or registry:\n{dirty}')
    return protocol, row, registry_rel


def require_registered(protocol_id, *, root=ROOT):
    """The registered protocol in the current checkout, draft or frozen, for steps that
    produce no result (the count-only run that pins first outer months). Superseded
    protocols are refused."""
    protocol, row, _ = _current(protocol_id, root)
    if row.status == 'superseded':
        raise PreregError(f'{protocol_id} is superseded')
    return protocol


def require_frozen(protocol_id, *, root=ROOT, main_ref='origin/main'):
    """The frozen protocol, or PreregError. Call before computing any result.

    Current checkout: registry row exists with status frozen; the file's bytes hash to the
    registered sha256 and say frozen; neither file nor registry has uncommitted changes.
    On ``main_ref``: the registry has the same row frozen with the same sha256, and the
    protocol file there has the same bytes, so a freeze that exists only on a branch, or a
    row main has since superseded, is refused. The registration commit is the oldest commit
    on ``main_ref`` with that frozen row. ``main_ref=None`` skips the main checks and takes
    the commit from HEAD; it is for tests on throwaway repositories."""
    root = Path(root)
    protocol, row, registry_rel = _current(protocol_id, root)
    if row.status != 'frozen':
        raise PreregError(f'{protocol_id} has registry status {row.status}; only frozen protocols may run')
    if main_ref is None:
        commit, when = registration_commit(root, registry_rel, protocol_id, row.sha256)
        return FrozenProtocol(protocol, row, commit, when)
    main_text = _show(root, main_ref, registry_rel)
    if main_text is None:
        raise PreregError(f'no registry on {main_ref}: the protocol is frozen only once it is merged')
    main_rows = {r.protocol_id: r for r in parse_registry(main_text.decode('utf-8'))}
    main_row = main_rows.get(protocol_id)
    if main_row is None:
        raise PreregError(f'{protocol_id} is not registered on {main_ref}: the protocol is frozen only once it is merged')
    if main_row.status != 'frozen':
        raise PreregError(f'{protocol_id} has status {main_row.status} on {main_ref}; only a freeze merged '
                          'to main counts, and a row main has superseded never runs again')
    if main_row.sha256 != row.sha256 or main_row.file != row.file:
        raise PreregError(f'{protocol_id} on {main_ref} is {main_row.file} {main_row.sha256[:12]}…, '
                          f'checkout has {row.file} {row.sha256[:12]}…')
    main_bytes = _show(root, main_ref, row.file)
    if main_bytes is None or sha256(main_bytes).hexdigest() != row.sha256:
        raise PreregError(f'{row.file} on {main_ref} does not hash to the registered sha256')
    commit, when = registration_commit(root, registry_rel, protocol_id, row.sha256, ref=main_ref)
    return FrozenProtocol(protocol, row, commit, when)


def result_stamp(frozen, *, code_commit, data_snapshot):
    """Header every result carries: which protocol bytes, frozen when, run on what."""
    return {
        'protocol_id': frozen.protocol.protocol_id,
        'protocol_file': frozen.registry.file,
        'protocol_sha256': frozen.protocol.sha256,
        'registration_commit': frozen.registration_commit,
        'registration_time': frozen.registration_time,
        'code_commit': code_commit,
        'data_snapshot': data_snapshot,
        'label': 'retrospective study (pre-registered protocol, research-assumption basis)',
        'caveat': ('pre-registration shows only when the protocol was frozen; it does not prove the '
                   'historical sample was unseen before (design 5.5)'),
    }
