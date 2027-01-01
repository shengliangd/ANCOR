"""Proposal confirmation files, commit-by-reference, and read-surface regressions."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from ancor.cli.main import main as cli_main
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.proposals import clean_proposal_files


def _run_cli(db: str, proposals: Path, capsys, *args: str) -> tuple[int, dict]:
    rc = cli_main(['--db', db, 'core', '--proposal-dir', str(proposals), *args])
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out)


def _core(db: str) -> AncorCore:
    return AncorCore(load_config(store_path_override=db))


def test_request_create_is_proposal_only_and_commits_the_frozen_proposal(tmp_path, capsys):
    db = str(tmp_path / 'requests.db')
    proposals = tmp_path / 'proposals'
    core = _core(db)

    rc, proposal = _run_cli(
        db, proposals, capsys,
        'request', 'create', '--json', json.dumps({
            'title': 'Frozen proposal',
            'fields': {'outcome': ['One frozen outcome']},
            'input': 'create a frozen proposal',
        }),
    )
    assert rc == 0
    assert proposal['status'] == 'awaiting_confirmation'
    assert 'operations' not in proposal
    assert core.store.snapshot()['requests'] == []

    confirmation = proposal['confirmation']
    path = Path(confirmation['path'])
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o444
    assert confirmation['file_url'] == path.as_uri()
    assert 'Frozen proposal' in confirmation['summary']
    assert 'web_url' in confirmation
    text = path.read_text(encoding='utf-8')
    assert confirmation['reference'] in text
    assert '确认单' in text
    assert '| 字段 | 内容 |' in text
    assert '## 提案内容' in text
    assert 'One frozen outcome' in text

    rc, committed = _run_cli(db, proposals, capsys, 'change', 'commit', confirmation['reference'])
    assert rc == 0
    request_id = committed['request']['id']
    assert committed['request']['status'] == 'active'
    assert committed['confirmation_reference'] == confirmation['reference']
    assert core.request_get(request_id)['request']['status'] == 'active'
    detail = core.request_read(request_id)
    assert detail['content']['fields']['outcome'][0]['body'] == 'One frozen outcome'

    # Committing the same confirmation again is idempotent.
    again = core.change_commit(confirmation['reference'])
    assert again['request_id'] == request_id

    # Unknown / mismatched references are rejected.
    with pytest.raises(KeyError):
        core.change_commit('deadbeef1234')
    second = core.change_propose(
        operations=[{'op': 'create', 'title': 'Second', 'fields': {'outcome': ['two']}}],
        input_text='second',
    )
    with pytest.raises(ValueError, match='does not match'):
        core.change_commit(second['id'], confirmation_ref='bogus')


def test_flat_create_json_and_short_request_ids(tmp_path, capsys):
    db = str(tmp_path / 'requests.db')
    proposals = tmp_path / 'proposals'
    core = _core(db)

    rc, proposal = _run_cli(
        db, proposals, capsys,
        'request', 'create', '--json', json.dumps({
            'title': 'Flat payload',
            'outcome': ['Flat outcome'],
            'constraint': ['Flat constraint'],
        }),
    )
    assert rc == 0
    rc, committed = _run_cli(db, proposals, capsys, 'change', 'commit', proposal['confirmation']['reference'])
    assert rc == 0
    request_id = committed['request']['id']
    detail = core.request_read(request_id)
    assert detail['content']['fields']['outcome'][0]['body'] == 'Flat outcome'
    assert detail['content']['fields']['constraint'][0]['body'] == 'Flat constraint'

    short = request_id[:8]
    assert core.request_get(short)['request']['id'] == request_id
    assert core.request_read(short)['request']['id'] == request_id
    with pytest.raises(KeyError):
        core.request_get(request_id[:7])
    rc, shown = _run_cli(db, proposals, capsys, 'request', 'show', short)
    assert rc == 0
    assert shown['request']['id'] == request_id


def test_change_file_can_be_regenerated_from_the_database(tmp_path, capsys):
    db = str(tmp_path / 'requests.db')
    proposals = tmp_path / 'proposals'
    core = _core(db)
    rc, proposal = _run_cli(
        db, proposals, capsys,
        'request', 'create', '--json', json.dumps({'title': 'Regenerate', 'outcome': ['x']}),
    )
    assert rc == 0
    confirmation = proposal['confirmation']
    path = Path(confirmation['path'])
    path.unlink()
    assert not path.exists()
    regenerated = core.change_materialize(confirmation['reference'])
    assert Path(regenerated['path']).is_file()
    assert regenerated['hash'] == confirmation['hash']


def test_notification_list_derives_awaiting_acceptance_completion(tmp_path):
    core = _core(str(tmp_path / 'requests.db'))
    request = core.request_create(title='Awaiting acceptance', fields={'outcome': ['done']})['request']
    point = core.store.content(request['id'])['fields']['outcome'][0]
    core.store.submit_acceptance(
        request['id'],
        json.dumps({
            'generation': 1,
            'coverage': [{'version_id': point['version_id'], 'satisfied': True, 'evidence': 'checked'}],
            'verification': ['checked'],
        }),
        generation=1,
    )
    items = core.notification_list()['notifications']['items']
    derived = [item for item in items if item.get('derived')]
    assert derived, items
    item = derived[0]
    assert item['kind'] == 'completion'
    assert item['request_id'] == request['id']
    assert item['verification_id']
    assert item['read_via']['args']['request_id'] == request['id']
    detail = core.notification_list(notification_id=item['id'])['notifications']['items'][0]
    assert detail['derived'] is True
    assert detail['accept_via']['args']['action'] == 'accept'


def test_overview_reports_pending_coordination_until_root_claims(tmp_path):
    core = _core(str(tmp_path / 'requests.db'))
    request = core.request_create(title='Needs coordination', fields={'outcome': ['x']})['request']
    overview = core.overview(include_events=False)
    assert overview['counts']['pending_coordination'] == 1
    assert overview['pending_coordination']['items'][0]['coordination']['pending'] is True

    core.goal_spawn({
        'request_ref': {'id': request['id'], 'generation': 1},
        'objective': 'Claim it',
        'done_criteria': 'claimed',
    })
    overview = core.overview(include_events=False)
    assert overview['counts']['pending_coordination'] == 0
    assert core.request_get(request['id'])['request']['coordination']['pending'] is False


def test_old_proposal_files_can_be_cleaned(tmp_path):
    directory = tmp_path / 'proposals'
    directory.mkdir()
    old = directory / 'old.md'
    new = directory / 'new.md'
    old.write_text('old', encoding='utf-8')
    new.write_text('new', encoding='utf-8')
    stamp = time.time() - 40 * 86400
    os.utime(old, (stamp, stamp))
    result = clean_proposal_files(older_than_days=30, out_dir=directory)
    assert result['removed'] == 1
    assert not old.exists()
    assert new.exists()


def test_default_proposal_dir_uses_home_not_cwd(tmp_path, monkeypatch):
    from ancor.proposals import proposal_dir

    fake_home = tmp_path / 'home'
    fake_home.mkdir()
    monkeypatch.setenv('HOME', str(fake_home))
    monkeypatch.delenv('ANCOR_PROPOSAL_DIR', raising=False)
    monkeypatch.chdir(tmp_path)
    assert proposal_dir() == (fake_home / '.ancor' / 'proposals').resolve()


@pytest.mark.parametrize('platform', ['telegram', 'feishu'])
def test_hermes_messaging_delivers_document_before_approval(tmp_path, capsys, monkeypatch, platform):
    monkeypatch.setenv('HERMES_SESSION_PLATFORM', platform)
    db = str(tmp_path / 'requests.db')
    rc, result = _run_cli(db, tmp_path / 'proposals', capsys, 'signal', 'Review this')
    assert rc == 0 and result['status'] == 'awaiting_confirmation'
    c = result['confirmation']
    assert Path(c['path']).name == c['reference'] + '.md'
    assert c['reference'] in c['display']
    for phrase in ('native document', 'same chat and thread', 'message_id', 'before asking', 'do not ask'):
        assert phrase in c['display']
    assert 'file://' not in c['display'] and '127.0.0.1' not in c['display']
    assert 'fallback' not in c
    assert _core(db).store.pending_events() == []


def test_cli_signal_is_proposal_only_and_commits_frozen_reference(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv('HERMES_SESSION_PLATFORM', raising=False)
    db = str(tmp_path / 'requests.db')
    proposals = tmp_path / 'proposals'
    core = _core(db)

    rc, proposal = _run_cli(
        db, proposals, capsys,
        'signal', 'Heads up: cluster A is under maintenance',
    )
    assert rc == 0
    assert proposal['status'] == 'awaiting_confirmation'
    assert proposal['summary']['kinds'] == ['signal']
    assert 'Heads up' not in json.dumps(proposal)
    assert core.store.pending_events() == []

    confirmation = proposal['confirmation']
    ref = confirmation['reference']
    path = Path(confirmation['path'])
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o444
    assert '发送信号' in confirmation['summary']
    assert f'/review/signals/{proposal["signal_id"]}' in confirmation.get('web_url', '')
    assert f'[{ref}.md]({confirmation["file_url"]})' in confirmation['display']
    assert 'MUST invoke it' in confirmation['display']
    assert 'not a trivial yes/no question' in confirmation['display']
    rendered = path.read_text(encoding='utf-8')
    assert ref in rendered
    assert 'cluster A is under maintenance' in rendered

    # `change file` can regenerate a deleted signal confirmation file, and `change get` resolves it.
    path.unlink()
    rc, regen = _run_cli(db, proposals, capsys, 'change', 'file', ref)
    assert rc == 0
    assert Path(regen['path']).is_file()
    assert regen['hash'] == confirmation['hash']

    rc, fetched = _run_cli(db, proposals, capsys, 'change', 'get', ref)
    assert rc == 0
    assert fetched['id'] == proposal['signal_id']
    assert fetched['committed_at'] is None

    with pytest.raises(ValueError, match='does not match'):
        core.change_commit(ref, confirmation_ref='bogus')
    assert core.store.pending_events() == []

    rc, committed = _run_cli(db, proposals, capsys, 'change', 'commit', ref)
    assert rc == 0
    assert committed['status'] == 'committed'
    assert committed['confirmation_reference'] == ref
    events = core.store.pending_events()
    assert len(events) == 1
    assert events[0]['kind'] == 'interactor.signal'
    assert events[0]['payload']['text'] == 'Heads up: cluster A is under maintenance'
    assert events[0]['payload']['confirmation_reference'] == ref

    # Committing the same reference again is idempotent, and status updates to committed.
    again = core.change_commit(ref)
    assert again['event']['id'] == events[0]['id']
    assert len(core.store.pending_events()) == 1
    assert core.change_get(ref)['committed_at'] is not None
