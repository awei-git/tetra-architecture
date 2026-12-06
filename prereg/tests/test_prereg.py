"""Pre-registration (design 5.5): protocol parsing, registry, freeze guard.

The freeze guard is exercised on throwaway git repositories; no network.
"""
import json
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from prereg.prereg import (
    PREREG_DIR, REGISTRY, PreregError, load_attempts, load_protocol, load_registry, require_frozen,
    require_registered, result_stamp,
)

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ the committed (synthetic) registry

def test_committed_registry_rows_match_their_protocol_files():
    rows = load_registry()
    assert {r.protocol_id for r in rows} == {'DEMO-RS-1', 'DEMO-SIG-1'}
    for row in rows:
        protocol = load_protocol(ROOT / row.file)
        assert protocol.protocol_id == row.protocol_id
        assert protocol.sha256 == row.sha256, f'{row.file}: update the sha256 in REGISTRY.md'
        assert protocol.fields['status'] == row.status


def test_committed_attempts_are_numbered_without_gaps():
    assert [r[0] for r in load_attempts(REGISTRY)] == ['1']


def test_frozen_distribution_protocol_needs_pinned_months(tmp_path):
    p = tmp_path / 'X.md'
    p.write_text(_protocol_text(status='frozen'), encoding='utf-8')
    with pytest.raises(PreregError, match='no first_outer_test_day.pinned'):
        load_protocol(p)
    fod = {'rule': 'r', 'pinned': dict(PINNED, months={'v': {'US_RETAIL_SALES': '2012'}})}
    p.write_text(_protocol_text(status='frozen', first_outer_test_day=fod), encoding='utf-8')
    with pytest.raises(PreregError, match='expected YYYY-MM'):
        load_protocol(p)
    p.write_text(_protocol_text(status='frozen', first_outer_test_day={'rule': 'r', 'pinned': PINNED}), encoding='utf-8')
    assert load_protocol(p).fields['first_outer_test_day']['pinned'] == PINNED


# ------------------------------------------------------------------ parsing

PINNED = {'snapshot_digest': 'sha256:' + 'a' * 64, 'snapshot_at': '2026-01-06T00:00:00+00:00',
          'months': {'market_reconstruction/confirmed/post_release': {'US_RETAIL_SALES': '2012-05'},
                     'market_reconstruction/upper_bound/post_release': {'US_RETAIL_SALES': 'not_estimable'}}}


def _protocol_text(**overrides):
    fields = json.loads(_BLOCK_OF(PREREG_DIR / 'DEMO-RS-1.md'))
    fields.update(overrides)
    for k, v in list(fields.items()):
        if v is None and k in overrides:
            del fields[k]
    return '# test\n\n```json prereg\n' + json.dumps(fields, ensure_ascii=False, indent=1) + '\n```\n'


def _BLOCK_OF(path):
    text = path.read_text(encoding='utf-8')
    return text.split('```json prereg\n', 1)[1].split('\n```', 1)[0]


def test_missing_5_5_field_is_rejected(tmp_path):
    p = tmp_path / 'X.md'
    p.write_text(_protocol_text(first_outer_test_day=None), encoding='utf-8')
    with pytest.raises(PreregError, match='first_outer_test_day'):
        load_protocol(p)


def test_seed_must_be_a_fixed_integer(tmp_path):
    p = tmp_path / 'X.md'
    fields = json.loads(_BLOCK_OF(PREREG_DIR / 'DEMO-RS-1.md'))
    fields['block_bootstrap']['seed'] = 'random'
    p.write_text('```json prereg\n' + json.dumps(fields) + '\n```\n', encoding='utf-8')
    with pytest.raises(PreregError, match='seed'):
        load_protocol(p)


def test_declared_test_count_must_match_items(tmp_path):
    fields = json.loads(_BLOCK_OF(PREREG_DIR / 'DEMO-RS-1.md'))
    fields['confirmatory_tests']['items'].pop()
    p = tmp_path / 'X.md'
    p.write_text('```json prereg\n' + json.dumps(fields) + '\n```\n', encoding='utf-8')
    with pytest.raises(PreregError, match='declares 4'):
        load_protocol(p)


def test_two_prereg_blocks_are_rejected(tmp_path):
    body = _protocol_text()
    p = tmp_path / 'X.md'
    p.write_text(body + body, encoding='utf-8')
    with pytest.raises(PreregError, match='exactly one'):
        load_protocol(p)


def test_template_is_not_a_protocol():
    with pytest.raises(PreregError, match='found 0'):
        load_protocol(PREREG_DIR / 'TEMPLATE.md')


# ------------------------------------------------------------------ freeze guard on a scratch repo

def _git(repo, *args):
    subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True,
                   env={'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
                        'GIT_COMMITTER_EMAIL': 't@t', 'PATH': '/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin'})


def _fixture_protocol(status):
    fod = json.loads(_BLOCK_OF(PREREG_DIR / 'DEMO-RS-1.md'))['first_outer_test_day']
    fod['pinned'] = PINNED if status != 'draft' else None
    return _protocol_text(status=status, first_outer_test_day=fod)


def _registry_text(rows):
    return ('| protocol_id | file | sha256 | status | registered_at | note |\n|---|---|---|---|---|---|\n' + rows
            + '\n| attempt | protocol_id | what | snapshot | run_at |\n|---|---|---|---|---|\n')


def _row(digest, status):
    return f'| DEMO-RS-1 | prereg/registry/DEMO-RS-1.md | {digest} | {status} | 2026-01-05 | test |\n'


def _repo(tmp_path, *, register=True, status='frozen'):
    repo = tmp_path / 'repo'
    (repo / 'prereg' / 'registry').mkdir(parents=True)
    proto = repo / 'prereg' / 'registry' / 'DEMO-RS-1.md'
    proto.write_text(_fixture_protocol(status), encoding='utf-8')
    digest = sha256(proto.read_bytes()).hexdigest()
    (repo / 'prereg' / 'registry' / 'REGISTRY.md').write_text(_registry_text(_row(digest, status) if register else ''),
                                                          encoding='utf-8')
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-q', '-m', 'register')
    return repo, proto, digest


def test_frozen_protocol_on_main_passes_and_stamps(tmp_path):
    repo, _, digest = _repo(tmp_path)
    frozen = require_frozen('DEMO-RS-1', root=repo, main_ref='main')
    stamp = result_stamp(frozen, code_commit='abc', data_snapshot='sha256:x')
    assert stamp['protocol_sha256'] == digest
    assert stamp['registration_commit'] == frozen.registration_commit
    assert 'does not prove the historical sample was unseen' in stamp['caveat']


def test_unregistered_protocol_cannot_run(tmp_path):
    repo, _, _ = _repo(tmp_path, register=False)
    with pytest.raises(PreregError, match='not registered'):
        require_frozen('DEMO-RS-1', root=repo, main_ref=None)


def test_superseded_protocol_cannot_run(tmp_path):
    repo, _, _ = _repo(tmp_path, status='superseded')
    with pytest.raises(PreregError, match='superseded'):
        require_frozen('DEMO-RS-1', root=repo, main_ref=None)


def test_edited_protocol_cannot_run(tmp_path):
    repo, proto, _ = _repo(tmp_path)
    proto.write_text(proto.read_text(encoding='utf-8').replace('"alpha": 0.05', '"alpha": 0.1'), encoding='utf-8')
    with pytest.raises(PreregError, match='differs from registry'):
        require_frozen('DEMO-RS-1', root=repo, main_ref=None)
    _git(repo, 'commit', '-qam', 'sneaky edit')
    with pytest.raises(PreregError, match='differs from registry'):
        require_frozen('DEMO-RS-1', root=repo, main_ref=None)


def test_uncommitted_registry_change_cannot_run(tmp_path):
    repo, _, _ = _repo(tmp_path)
    reg = repo / 'prereg' / 'registry' / 'REGISTRY.md'
    reg.write_text(reg.read_text(encoding='utf-8') + '\n', encoding='utf-8')
    with pytest.raises(PreregError, match='uncommitted'):
        require_frozen('DEMO-RS-1', root=repo, main_ref=None)


def test_registration_only_on_a_branch_is_not_frozen(tmp_path):
    repo, _, _ = _repo(tmp_path, register=False, status='frozen')
    _git(repo, 'checkout', '-q', '-b', 'feature')
    proto = repo / 'prereg' / 'registry' / 'DEMO-RS-1.md'
    digest = sha256(proto.read_bytes()).hexdigest()
    reg = repo / 'prereg' / 'registry' / 'REGISTRY.md'
    reg.write_text(_registry_text(_row(digest, 'frozen')), encoding='utf-8')
    _git(repo, 'commit', '-qam', 'register on branch')
    with pytest.raises(PreregError, match='not registered on main'):
        require_frozen('DEMO-RS-1', root=repo, main_ref='main')
    assert require_frozen('DEMO-RS-1', root=repo, main_ref='feature').registry.sha256 == digest


def test_draft_row_on_main_and_frozen_row_on_branch_is_refused(tmp_path):
    # review counterexample: same digest, main says draft, branch flips only the registry
    repo = tmp_path / 'repo'
    (repo / 'prereg' / 'registry').mkdir(parents=True)
    proto = repo / 'prereg' / 'registry' / 'DEMO-RS-1.md'
    proto.write_text(_fixture_protocol('frozen'), encoding='utf-8')
    digest = sha256(proto.read_bytes()).hexdigest()
    reg = repo / 'prereg' / 'registry' / 'REGISTRY.md'
    reg.write_text(_registry_text(_row(digest, 'draft')), encoding='utf-8')
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-q', '-m', 'draft on main')
    _git(repo, 'checkout', '-q', '-b', 'feature')
    reg.write_text(_registry_text(_row(digest, 'frozen')), encoding='utf-8')
    _git(repo, 'commit', '-qam', 'flip to frozen on branch only')
    with pytest.raises(PreregError, match='status draft on main'):
        require_frozen('DEMO-RS-1', root=repo, main_ref='main')
    # after the freeze is merged, it runs, and the registration commit is the freeze, not the draft
    _git(repo, 'checkout', '-q', 'main')
    _git(repo, 'merge', '-q', '--ff-only', 'feature')
    freeze = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    _git(repo, 'checkout', '-q', 'feature')
    assert require_frozen('DEMO-RS-1', root=repo, main_ref='main').registration_commit == freeze


def test_row_superseded_on_main_is_refused_even_if_branch_says_frozen(tmp_path):
    repo, _, digest = _repo(tmp_path)
    _git(repo, 'checkout', '-q', '-b', 'old-branch')
    _git(repo, 'checkout', '-q', 'main')
    reg = repo / 'prereg' / 'registry' / 'REGISTRY.md'
    reg.write_text(_registry_text(_row(digest, 'superseded')), encoding='utf-8')
    _git(repo, 'commit', '-qam', 'supersede')
    _git(repo, 'checkout', '-q', 'old-branch')
    with pytest.raises(PreregError, match='status superseded on main'):
        require_frozen('DEMO-RS-1', root=repo, main_ref='main')


def test_protocol_bytes_on_main_must_match(tmp_path):
    repo, proto, digest = _repo(tmp_path)
    _git(repo, 'checkout', '-q', '-b', 'feature')
    # branch edits the file and the registry together; main still has the old bytes
    proto.write_text(proto.read_text(encoding='utf-8').replace('"alpha": 0.05', '"alpha": 0.1'), encoding='utf-8')
    new = sha256(proto.read_bytes()).hexdigest()
    (repo / 'prereg' / 'registry' / 'REGISTRY.md').write_text(_registry_text(_row(new, 'frozen')), encoding='utf-8')
    _git(repo, 'commit', '-qam', 'edit frozen protocol on a branch')
    with pytest.raises(PreregError, match='on main is'):
        require_frozen('DEMO-RS-1', root=repo, main_ref='main')


def test_draft_is_registered_but_not_frozen(tmp_path):
    repo, _, digest = _repo(tmp_path, status='draft')
    assert require_registered('DEMO-RS-1', root=repo).sha256 == digest
    with pytest.raises(PreregError, match='registry status draft'):
        require_frozen('DEMO-RS-1', root=repo, main_ref='main')


def test_registry_and_file_status_must_agree(tmp_path):
    repo, proto, _ = _repo(tmp_path, status='draft')
    digest = sha256(proto.read_bytes()).hexdigest()
    (repo / 'prereg' / 'registry' / 'REGISTRY.md').write_text(_registry_text(_row(digest, 'frozen')), encoding='utf-8')
    _git(repo, 'commit', '-qam', 'registry says frozen, file says draft')
    with pytest.raises(PreregError, match='says status draft'):
        require_frozen('DEMO-RS-1', root=repo, main_ref='main')


def test_registry_rejects_duplicate_ids(tmp_path):
    reg = tmp_path / 'REGISTRY.md'
    row = f'| A | a.md | {"0" * 64} | frozen | 2026-11-10 | n |\n'
    reg.write_text('| protocol_id | file | sha256 | status | registered_at | note |\n|---|---|---|---|---|---|\n'
                   + row + row, encoding='utf-8')
    with pytest.raises(PreregError, match='twice'):
        load_registry(reg)


def test_missing_registry_is_a_prereg_error(tmp_path):
    with pytest.raises(PreregError, match='no registry'):
        require_frozen('DEMO-RS-1', root=tmp_path, main_ref=None)
