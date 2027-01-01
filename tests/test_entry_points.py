"""Interaction ownership stays fixed when the agent backend changes."""
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.installer import install_target
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.serve_app import create_serve_app


def make_core(tmp_path):
    config = tmp_path / 'config.yaml'
    config.write_text('web:\n  public_url: https://ancor.example.test\n')
    return AncorCore(load_config(config, store_path_override=tmp_path / 'requests.db'))


@pytest.mark.parametrize('role', ['interactor', 'web_interactor'])
@pytest.mark.parametrize('action', ['pause', 'cancel', 'accept', 'reply', 'signal'])
def test_interactor_mutations_require_entry_confirmation(tmp_path, role, action):
    core = make_core(tmp_path)
    rid = core.request_create(title='Request', fields={'outcome': ['Result']})['request']['id']
    if action == 'accept':
        point = core.store.content(rid)['fields']['outcome'][0]
        core.store.submit_acceptance(rid, json.dumps({
            'generation': 1, 'coverage': [{'version_id': point['version_id'], 'satisfied': True, 'evidence': 'checked'}],
        }), generation=1)
    if action == 'reply':
        core.question_create(request_id=rid, question_id='q1', body='Format?', reason='Need a format')
        core.store.sync_questions(core.outbox())
    tools, handlers = build_role_tools(core, role=role)
    name, args = {
        'pause': ('ancor_request_pause_propose', {'request_id': rid, 'reason': 'wait'}),
        'cancel': ('ancor_request_cancel_propose', {'request_ids': [rid], 'reason': 'withdraw'}),
        'accept': ('ancor_request_accept_propose', {'request_id': rid}),
        'reply': ('ancor_notification_respond', {'id': 'q1', 'answer': 'Markdown'}),
        'signal': ('ancor_signal_propose', {'text': 'Read the appendix'}),
    }[action]
    before = core.store.get_request(rid)
    events = core.store.pending_events()
    result = json.loads(execute_role_tool(tools, handlers, name, args))
    assert result['status'] == ('awaiting_web_confirmation' if role == 'web_interactor' else 'awaiting_confirmation')
    assert core.store.get_request(rid) == before
    assert core.store.pending_events() == events
    if action == 'reply':
        assert core.question_get('q1')['replies'] == []
        core.change_commit(result['change_id'])
        assert core.question_get('q1')['replies'][0]['body'] == 'Markdown'
        assert core.store.pending_events() != events


def test_web_signal_has_a_human_confirmation_page(tmp_path):
    core = make_core(tmp_path)
    tools, handlers = build_role_tools(core, role='web_interactor')
    proposal = json.loads(execute_role_tool(tools, handlers, 'ancor_signal_propose', {'text': '<Read this>'}))
    client = TestClient(create_serve_app(core.config))
    path = urlsplit(proposal['confirmation']['url']).path
    assert core.store.pending_events() == []
    assert client.post(path, data={'token': 'invented'}).status_code == 403
    response = client.get(path)
    assert '&lt;Read this&gt;' in response.text
    import re
    token = re.search(r'name="token" value="([^"]+)"', response.text).group(1)
    assert client.post(path, data={'token': token}).status_code == 200
    assert len(core.store.pending_events()) == 1
    assert client.post(path, data={'token': token}).status_code == 200
    assert len(core.store.pending_events()) == 1


def test_native_install_copies_skill_and_role_without_mcp(tmp_path, monkeypatch):
    core = make_core(tmp_path)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    for target in ('codex', 'hermes'):
        result = install_target(target, config=core.config)
        dest = Path(result['destination'])
        assert (dest / 'SKILL.md').is_file()
        assert (dest / 'references' / 'ROLE.md').is_file()
        assert not (dest / 'references' / 'connection.json').exists()
        if target == 'hermes':
            for path in (dest / 'SKILL.md', dest / 'references' / 'ROLE.md'):
                text = path.read_text()
                for phrase in ('Telegram', 'Feishu', 'hermes send', 'MEDIA:', 'message_id', 'same chat and thread'):
                    assert phrase in text
                assert 'show the new clickable' not in text


def test_native_entry_identity_is_not_a_backend_choice(tmp_path):
    core = make_core(tmp_path)
    tools, handlers = build_role_tools(core, role='interactor', entry_point='codex')
    result = json.loads(execute_role_tool(tools, handlers, 'ancor_change_propose', {
        'input': 'Report', 'operations': [{'op': 'create', 'title': 'Report', 'fields': {'outcome': ['A report']}}],
    }))
    assert result['entry_point'] == 'codex'
    assert core.change_get(result['change_id'])['source']['entry_point'] == 'codex'
    assert core.store.snapshot()['requests'] == []
    with pytest.raises(ValueError):
        build_role_tools(core, role='interactor', entry_point='web')


def test_reply_before_notification_does_not_choose_another_entry_target(tmp_path):
    core = make_core(tmp_path)
    rid = core.request_create(title='Report', fields={'outcome': ['Report']})['request']['id']
    core.question_create(request_id=rid, question_id='q', body='Format?', reason='Need choice')
    core.notification_respond('q', answer='Markdown')
    assert core.question_get('q')['replies'][0]['body'] == 'Markdown'
    from ancor.notification import NotificationOutbox
    native = NotificationOutbox(core.config.notifications_path, coordinator_profile='runtime', target='webhook:configured-inbox')
    core.store.sync_questions(native)
    assert native.get('q')['target'] == 'webhook:configured-inbox'
    assert native.get('q')['answer'] == 'Markdown'


def test_relay_extracts_proposals_from_native_tool_envelopes():
    from ancor.web.chat_relay import _extract_change_ids_from_result
    wrapped = json.dumps({'results': [{'name': 'mcp__ancor__ancor_change_propose',
                                      'result': json.dumps({'change_id': 'owned-proposal'})}]})
    assert _extract_change_ids_from_result(wrapped, 'tool_call') == ['owned-proposal']


def test_root_final_artifact_is_available_across_entries(tmp_path):
    core = make_core(tmp_path)
    rid = core.request_create(title='Report', fields={'outcome': ['Report']})['request']['id']
    artifact = tmp_path / 'final.md'
    artifact.write_text('Final report')
    delivery = core.delivery_submit(request_id=rid, summary='Final report', artifacts=[{'path': str(artifact)}])
    point = core.store.content(rid)['fields']['outcome'][0]
    core.judge_verdict(request_id=rid, delivery_event_id=delivery['event_id'], generation=1,
                       decision='accept', summary='Verified', evidence={
                           'generation': 1, 'coverage': [{'version_id': point['version_id'], 'satisfied': True, 'evidence': 'Checked'}],
                       })
    client = TestClient(create_serve_app(core.config))
    result = client.get(f'/api/web/requests/{rid}').json()
    assert result['artifacts'][0]['path'] == str(artifact)
    assert client.get(f'/api/web/requests/{rid}/artifact', params={'path': str(artifact)}).text == 'Final report'


def test_goal_handoff_creates_a_distinct_recoverable_session_title(tmp_path):
    import sys
    from ancor.watcher import GoalRunner
    core = make_core(tmp_path)
    rid = core.request_create(title='Work', fields={'outcome': ['Work']})['request']['id']
    goal = core.goal_spawn({'request_ref': {'id': rid, 'generation': 1}, 'objective': 'Work', 'done_criteria': 'Done'})
    gid = goal['goal_id']
    core.goal_handoff(gid, handoff={'verified_progress': ['Prepared'], 'next_step': 'Continue'})
    captured = []
    def command(profile, session_id, prompt, *, resume, **kwargs):
        assert not resume
        captured.append(json.loads(prompt.split('\n', 1)[1])['session_title'])
        return [sys.executable, '-c', 'import sys; print("Session: fresh-owned-session", file=sys.stderr)']
    runner = GoalRunner(core.goal_store, command_builder=command)
    assert runner.run_goal_sync(gid) == 0
    assert captured == [f'ancor-{rid}-{gid}-shift-1']
    assert core.goal_store.get_goal(gid)['session_id'] == 'fresh-owned-session'
