"""Tests for P0/P1/P2 Web Chat Workbench upgrades:
- P0: Chat mode (ancor readonly vs workspace rw+cwd), recall/edit + native & fallback rollback
- P1: Thinking streaming, rich tool cards, real image uploads, model & reasoning_effort switching, PWA manifest
- P2: agy --print-timeout & watchdog, CODEX_HOME auth.json symlink sync, token usage passthrough
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import stat
import sys

from fastapi.testclient import TestClient
import pytest

from ancor.backends.agy import AgyBackend
from ancor.backends.base import LaunchSpec
from ancor.backends.codex import CodexBackend, _sync_isolated_codex_home
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.serve_app import create_serve_app
from ancor.web.session_pool import CodexAppServerSession


def _write_cfg(tmp_path: Path, *, codex_cmd: str = 'codex', agy_cmd: str = 'agy') -> Path:
    cfg = tmp_path / 'config.yaml'
    cfg.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
workspace: {tmp_path}
default_backend: codex
backends:
  codex:
    adapter: codex
    command: {codex_cmd}
    extra:
      use_app_server: false
  agy:
    adapter: agy
    command: {agy_cmd}
categories:
  interactor:
    backend: codex
    args: []
''',
        encoding='utf-8',
    )
    return cfg


def test_p0_chat_mode_unlocks_agy_and_codex_permissions_and_passes_model_effort(tmp_path):
    img = tmp_path / 'shot.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\n')

    agy = AgyBackend(name='agy', command='agy')
    ro_cmd, _, ro_tmp = agy.build_command(LaunchSpec(
        role='interactor', entry_point='web', prompt='hi', cwd=tmp_path, read_only=True,
    ))
    assert '--sandbox' in ro_cmd
    assert '--print-timeout' in ro_cmd
    assert '600s' in ro_cmd
    settings_idx = ro_cmd.index('--settings') + 1
    ro_settings = json.loads(Path(ro_cmd[settings_idx]).read_text(encoding='utf-8'))
    assert 'write_file(*)' in ro_settings['permissions']['deny']
    for p in ro_tmp:
        if p.is_dir():
            import shutil
            shutil.rmtree(p, ignore_errors=True)

    rw_cmd, _, rw_tmp = agy.build_command(LaunchSpec(
        role='interactor', entry_point='web', prompt='edit file', cwd=tmp_path,
        read_only=False, images=[img], model='gemini-4-neon-high', reasoning_effort='xhigh',
    ))
    assert '--sandbox' not in rw_cmd
    assert '--mode' in rw_cmd and 'auto' in rw_cmd
    assert '--model' in rw_cmd and 'gemini-4-neon-high' in rw_cmd
    assert '--effort' in rw_cmd and 'xhigh' in rw_cmd
    assert any(str(img.resolve()) in arg for arg in rw_cmd)
    for p in rw_tmp:
        if p.is_dir():
            import shutil
            shutil.rmtree(p, ignore_errors=True)

    codex = CodexBackend(name='codex', command='codex', extra={'isolate_codex_home': False})
    c_ro, _, _ = codex.build_command(LaunchSpec(
        role='interactor', entry_point='web', prompt='hi', cwd=tmp_path, read_only=True,
    ))
    assert '-s' in c_ro and 'read-only' in c_ro

    c_rw, _, _ = codex.build_command(LaunchSpec(
        role='interactor', entry_point='web', prompt='fix bug', cwd=tmp_path,
        read_only=False, images=[img], model='gpt-6.1-sol', reasoning_effort='high',
    ))
    assert '-s' in c_rw and 'workspace-write' in c_rw
    assert '-i' in c_rw and str(img.resolve()) in c_rw
    assert 'model="gpt-6.1-sol"' in c_rw
    assert 'model_reasoning_effort="high"' in c_rw


def test_p0_thread_mode_cwd_model_effort_persistence_and_validation(tmp_path):
    work_dir = tmp_path / 'my_project'
    work_dir.mkdir()
    cfg = load_config(_write_cfg(tmp_path))
    with TestClient(create_serve_app(cfg)) as client:
        th = client.post('/api/web/chat/threads', json={'title': 'Dev Chat'}).json()
        tid = th['id']
        assert th['mode'] == 'ancor'

        # Invalid cwd rejected
        bad = client.patch(f'/api/web/chat/threads/{tid}', json={'mode': 'workspace', 'cwd': str(tmp_path / 'nope')})
        assert bad.status_code == 400

        # Valid workspace mode + cwd + model + reasoning_effort
        upd = client.patch(
            f'/api/web/chat/threads/{tid}',
            json={'mode': 'workspace', 'cwd': str(work_dir), 'model': 'gpt-6.1-sol', 'reasoning_effort': 'high'},
        )
        assert upd.status_code == 200
        body = upd.json()
        assert body['mode'] == 'workspace'
        assert body['cwd'] == str(work_dir.resolve())
        assert body['model'] == 'gpt-6.1-sol'
        assert body['reasoning_effort'] == 'high'

        # Clear model back to default
        cleared = client.patch(f'/api/web/chat/threads/{tid}', json={'model': None, 'reasoning_effort': None}).json()
        assert cleared['model'] is None
        assert cleared['reasoning_effort'] is None


def test_p0_recall_and_edit_message_with_proposal_cleanup_and_handoff(tmp_path):
    fake_codex = tmp_path / 'fake_codex.py'
    fake_codex.write_text(
        f'''#!{sys.executable}
import json, sys
prompt = sys.argv[-1]
print(json.dumps({{"type": "thread.started", "thread_id": "sess-1"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"type": "reasoning", "text": "thinking step"}}}}), flush=True)
print(json.dumps({{"type": "item.started", "item": {{"id": "tc1", "type": "command_execution", "command": "ls -la"}}}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "tc1", "type": "command_execution", "command": "ls -la", "aggregated_output": "README.md"}}}}), flush=True)
reply = "ECHO:" + prompt.splitlines()[-1]
if "[Prior Conversation Handoff]" in prompt:
    reply += "|HAS_HANDOFF"
print(json.dumps({{"type": "item.completed", "item": {{"id": "msg-1", "type": "agent_message", "text": reply}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "model": "gpt-6.1-sol", "usage": {{"input_tokens": 1200, "output_tokens": 300}}}}), flush=True)
''',
        encoding='utf-8',
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)
    cfg = load_config(_write_cfg(tmp_path, codex_cmd=str(fake_codex)))
    core = AncorCore(cfg)
    uncommitted = core.change_propose(
        operations=[{'op': 'create', 'title': 'Draft Proposal', 'fields': {'outcome': ['Ship']}}],
        input_text='create draft',
    )

    with TestClient(create_serve_app(cfg)) as client:
        tid = client.post('/api/web/chat/threads', json={}).json()['id']

        # Turn 1
        r1 = client.post(
            f'/api/web/chat/threads/{tid}/messages',
            json={'content': 'first message', 'client_message_id': 'c1'},
        )
        assert r1.status_code == 200
        msgs1 = client.get(f'/api/web/chat/threads/{tid}/messages').json()['messages']
        assert len(msgs1) == 2
        assistant1 = msgs1[1]
        assert assistant1['thinking'] == 'thinking step'
        assert assistant1['native_item_id'] == 'msg-1'
        assert assistant1['usage'] == {'input_tokens': 1200, 'output_tokens': 300}
        assert assistant1['tools'][0]['args_summary'] == 'ls -la'
        assert assistant1['tools'][0]['result_summary'] == 'README.md'
        assert 'duration_ms' in assistant1['tools'][0]

        # Turn 2
        r2 = client.post(
            f'/api/web/chat/threads/{tid}/messages',
            json={'content': 'second message', 'client_message_id': 'c2'},
        )
        assert r2.status_code == 200
        msgs2 = client.get(f'/api/web/chat/threads/{tid}/messages').json()['messages']
        assert len(msgs2) == 4
        second_user_id = msgs2[2]['id']

        # Attach uncommitted proposal to second assistant message in web_chat.db
        from ancor.web.chat_store import ChatStore
        cstore = ChatStore(cfg.runtime_dir / 'web_chat.db')
        with cstore._tx() as db:
            db.execute(
                'UPDATE chat_messages SET proposal_ids_json=? WHERE id=?',
                (json.dumps([uncommitted['id']]), msgs2[3]['id']),
            )

        # Recall Turn 2
        rec = client.post(f'/api/web/chat/threads/{tid}/messages/{second_user_id}/recall')
        assert rec.status_code == 200
        rec_body = rec.json()
        assert rec_body['turns_removed'] == 1
        assert uncommitted['id'] in rec_body['discarded_proposal_ids']
        with pytest.raises(KeyError):
            core.change_get(uncommitted['id'])

        msgs_after_recall = client.get(f'/api/web/chat/threads/{tid}/messages').json()['messages']
        assert len(msgs_after_recall) == 2

        # Edit Turn 1 and regenerate
        first_user_id = msgs_after_recall[0]['id']
        ed = client.post(
            f'/api/web/chat/threads/{tid}/messages/{first_user_id}/edit',
            json={'content': 'edited first', 'client_message_id': 'c1-edit'},
        )
        assert ed.status_code == 200
        events = [json.loads(line[6:]) for line in ed.text.splitlines() if line.startswith('data: ')]
        assert any(ev.get('type') == 'rolled_back' for ev in events)
        msgs_after_edit = client.get(f'/api/web/chat/threads/{tid}/messages').json()['messages']
        assert len(msgs_after_edit) == 2
        assert msgs_after_edit[0]['content'] == 'edited first'
        assert 'ECHO:edited first' in msgs_after_edit[1]['content']


def test_p1_codex_app_server_notifications_and_native_rollback():
    backend = CodexBackend(name='codex', command='codex')
    sess = CodexAppServerSession(
        ('t1', 'k1'), backend, extra_args=[], mcp_url=None, mcp_command=[], env={},
        sandbox_mode='workspace-write', cwd='/tmp',
    )
    collected: list[dict] = []

    async def _run():
        async def cb(ev):
            collected.append(ev)

        sess._turn_cb = cb
        await sess._handle_notification('item/reasoning/summaryTextDelta', {'delta': 'plan A'})
        await sess._handle_notification('item/started', {
            'item': {'id': 'c1', 'type': 'commandExecution', 'command': 'pytest -q'},
        })
        await sess._handle_notification('item/completed', {
            'item': {'id': 'c1', 'type': 'commandExecution', 'command': 'pytest -q', 'aggregatedOutput': 'ok'},
        })
        await sess._handle_notification('item/completed', {
            'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'All green'},
        })
        await sess._handle_notification('turn/completed', {
            'turn': {'model': 'gpt-6.1-sol', 'usage': {'input_tokens': 500, 'output_tokens': 50}},
        })

        # Verify native rollback RPC call
        rpc_calls: list[tuple[str, dict]] = []

        async def fake_ensure_started():
            sess._initialized = True

        async def fake_rpc(method, params, *, timeout=30.0):
            rpc_calls.append((method, params))
            return {'thread': {'id': 'thr-42'}}

        sess._ensure_started = fake_ensure_started  # type: ignore[method-assign]
        sess._rpc = fake_rpc  # type: ignore[method-assign]
        sess.native_session_id = 'thr-42'
        sess._thread_ready = True
        ok = await sess.rollback(2)
        assert ok is True
        assert ('thread/rollback', {'threadId': 'thr-42', 'numTurns': 2}) in rpc_calls

    asyncio.run(_run())
    assert any(e['kind'] == 'thinking' and e['text'] == 'plan A' for e in collected)
    assert any(e['kind'] == 'tool_start' and e['tool_args'] == 'pytest -q' for e in collected)
    assert any(e['kind'] == 'tool_end' and e['tool_result'] == 'ok' for e in collected)
    assert any(e['kind'] == 'message' and e['item_id'] == 'm1' for e in collected)
    assert any(e['kind'] == 'model' and e['model'] == 'gpt-6.1-sol' for e in collected)
    assert any(e['kind'] == 'usage' and e['usage']['input_tokens'] == 500 for e in collected)


def test_p1_image_upload_model_discovery_and_pwa_manifest(tmp_path, monkeypatch):
    # Fake CODEX_HOME with models_cache.json and config.toml
    codex_home = tmp_path / 'codex_home'
    codex_home.mkdir()
    (codex_home / 'config.toml').write_text('model = "gpt-6.1-sol"\nmodel_reasoning_effort = "medium"\n', encoding='utf-8')
    (codex_home / 'models_cache.json').write_text(json.dumps({
        'models': [
            {
                'slug': 'gpt-6.1-sol',
                'display_name': 'GPT-6.1-Sol',
                'default_reasoning_level': 'medium',
                'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'medium'}, {'effort': 'high'}],
            }
        ]
    }), encoding='utf-8')
    monkeypatch.setenv('CODEX_HOME', str(codex_home))

    cfg = load_config(_write_cfg(tmp_path))
    with TestClient(create_serve_app(cfg)) as client:
        # Model discovery endpoint
        m_resp = client.get('/api/web/chat/models?refresh=true')
        assert m_resp.status_code == 200
        m_body = m_resp.json()
        assert m_body['default_model'] == 'gpt-6.1-sol'
        assert m_body['models'][0]['id'] == 'gpt-6.1-sol'
        assert m_body['models'][0]['efforts'] == ['low', 'medium', 'high']

        # Real image upload & serving
        tid = client.post('/api/web/chat/threads', json={}).json()['id']
        png_bytes = b'\x89PNG\r\n\x1a\nfakeimg'
        up = client.post(
            f'/api/web/chat/threads/{tid}/uploads',
            json={
                'filename': 'screen.png',
                'mime': 'image/png',
                'data_base64': 'data:image/png;base64,' + base64.b64encode(png_bytes).decode(),
            },
        )
        assert up.status_code == 200
        att = up.json()
        assert Path(att['path']).read_bytes() == png_bytes
        fetched = client.get(att['url'])
        assert fetched.status_code == 200
        assert fetched.content == png_bytes

        # PWA manifest endpoint
        manifest = client.get('/manifest.webmanifest')
        assert manifest.status_code == 200
        assert manifest.json()['display'] == 'standalone'


def test_p2_codex_home_auth_json_symlink_sync(tmp_path):
    src = tmp_path / 'src_codex'
    dst = tmp_path / 'dst_codex'
    src.mkdir()
    (src / 'auth.json').write_text('{"token":"v1"}', encoding='utf-8')
    (src / 'config.toml').write_text('model = "gpt-6.1-sol"\n', encoding='utf-8')

    _sync_isolated_codex_home(src, dst)
    dst_auth = dst / 'auth.json'
    assert dst_auth.is_symlink()
    assert dst_auth.resolve() == (src / 'auth.json').resolve()

    # Rotating token in dst updates src directly through the shared symlink
    dst_auth.write_text('{"token":"v2-rotated"}', encoding='utf-8')
    assert (src / 'auth.json').read_text(encoding='utf-8') == '{"token":"v2-rotated"}'


def test_replying_question_in_web_does_not_flash_pending_notification(tmp_path):
    cfg = load_config(_write_cfg(tmp_path))
    core = AncorCore(cfg)
    rid = core.request_create(title='Clarify spec', fields={'outcome': ['Deliver output']})['request']['id']
    q = core.question_create(request_id=rid, question_id='q-flash-1', body='Which format?', reason='need choice')
    # Forward question into NotificationOutbox as daemon would
    core.store.sync_questions(core.outbox())

    with TestClient(create_serve_app(cfg)) as client:
        inbox_before = client.get('/api/web/inbox').json()
        assert [item['id'] for item in inbox_before['questions']] == ['q-flash-1']
        assert inbox_before['notifications'] == []

        prop = client.post('/api/web/changes/propose', json={
            'request_id': rid,
            'input': 'Use JSON',
            'operations': [
                {'op': 'reply', 'question_id': 'q-flash-1', 'revision': q['revision'], 'body': 'Use JSON'},
                {'op': 'resolve_question', 'question_id': 'q-flash-1', 'revision': q['revision'], 'reason': 'answered'},
            ],
        }).json()
        commit_resp = client.post(f"/api/web/changes/{prop['id']}/commit", json={})
        assert commit_resp.status_code == 200

        # Immediately after commit (without daemon tick), inbox must not show a ghost "待回复通知"
        inbox_after = client.get('/api/web/inbox').json()
        assert inbox_after['questions'] == []
        assert inbox_after['notifications'] == []
        assert inbox_after['total'] == 0

        # Even if outbox row were somehow still open/unanswered, known resolved question must stay hidden
        outbox_row = core.outbox().get('q-flash-1')
        assert outbox_row['answer'] == 'Use JSON'

