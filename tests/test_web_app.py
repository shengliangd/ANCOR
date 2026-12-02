"""Tests for the interactive ANCOR Web Workbench, web_interactor Strict Anchor Gate, and CLI ChatRelay."""
from __future__ import annotations

import json
from pathlib import Path
import stat
import sys

from fastapi.testclient import TestClient
import pytest

from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.notification import NotificationOutbox
from ancor.serve_app import create_serve_app


def _write_test_config(tmp_path: Path, *, codex_cmd: str = 'codex', secondary_cmd: str = 'codex') -> Path:
    cfg = tmp_path / 'config.yaml'
    cfg.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
default_backend: secondary
backends:
  secondary:
    adapter: codex
    command: {secondary_cmd}
  codex:
    adapter: codex
    command: {codex_cmd}
categories:
  interactor:
    backend: codex
    args: []
web:
  chat_presets:
    - id: secondary-fast
      label: "Secondary Fast"
      backend: secondary
      args: ["-m", "fast"]
''',
        encoding='utf-8',
    )
    return cfg


def test_web_interactor_mcp_enforces_strict_anchor_gate(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    core = AncorCore(cfg)
    created = core.request_create(title='Initial request', fields={'outcome': ['deliver v1']})
    req_id = created['request']['id']

    defs, handlers = build_role_tools(core, role='web_interactor')
    assert 'ancor_goal_list' in defs
    assert 'ancor_cluster_status' in defs

    # 1. Pause MUST NOT commit directly — only creates an uncommitted proposal
    pause_res = json.loads(
        execute_role_tool(defs, handlers, 'ancor_request_pause_propose', {'request_id': req_id, 'reason': 'wait'})
    )
    assert pause_res['status'] == 'awaiting_web_confirmation'
    assert pause_res['change_id']
    assert core.store.get_request(req_id)['status'] == 'active'
    assert core.store.get_request(req_id)['target_status'] is None

    # 2. Change propose returns awaiting_web_confirmation without mutating generation
    rev_res = json.loads(
        execute_role_tool(
            defs,
            handlers,
            'ancor_change_propose',
            {
                'request_id': req_id,
                'input': 'add constraint',
                'operations': [{'op': 'append', 'field': 'constraint', 'body': 'read-only input'}],
            },
        )
    )
    assert rev_res['status'] == 'awaiting_web_confirmation'
    assert core.store.get_request(req_id)['generation'] == 1

    # 3. Signal propose does NOT confirm the signal
    sig_res = json.loads(execute_role_tool(defs, handlers, 'ancor_signal_propose', {'text': 'heads up'}))
    assert sig_res['status'] == 'awaiting_web_confirmation'
    assert 'signal_proposal' in sig_res


def test_web_workbench_api_proposals_inline_edit_inbox_and_memory(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    app = create_serve_app(cfg)
    client = TestClient(app)

    # Root serves the standalone Web workbench.
    home = client.get('/')
    assert home.status_code == 200
    assert 'ANCOR' in home.text
    assert client.get('/health').status_code == 404
    assert client.get('/api/overview').status_code == 404

    # Bootstrap & harnesses reflect config.yaml
    boot = client.get('/api/web/bootstrap').json()
    assert boot['default_harness_id'] == 'config-default'
    ids = [h['id'] for h in boot['harnesses']]
    assert 'config-default' in ids
    assert 'preset:secondary-fast' in ids

    # Propose a new request -> shows up in Inbox -> commit with inline user edit override
    prop = client.post(
        '/api/web/changes/propose',
        json={
            'input': 'create csv pipeline',
            'operations': [
                {
                    'op': 'create',
                    'title': 'Draft title',
                    'fields': {'outcome': ['Clean CSV files'], 'constraint': ['Read-only raw']},
                }
            ],
        },
    ).json()
    assert prop['status'] == 'pending'

    inbox = client.get('/api/web/inbox').json()
    assert inbox['total'] == 0
    assert inbox['proposals'] == []

    committed = client.post(
        f"/api/web/changes/{prop['id']}/commit",
        json={
            'override_operations': [
                {
                    'op': 'create',
                    'title': 'Edited Final Title',
                    'fields': {'outcome': ['Clean 12 CSV files'], 'constraint': ['Read-only /data/raw']},
                }
            ]
        },
    )
    assert committed.status_code == 200
    req_id = committed.json()['request_id']

    detail = client.get(f'/api/web/requests/{req_id}').json()
    assert detail['request']['title'] == 'Edited Final Title'
    assert detail['fields']['outcome'][0]['body'] == 'Clean 12 CSV files'
    assert client.get('/api/web/inbox').json()['total'] == 0

    # Stale base returns 409 Conflict
    stale = client.post(
        '/api/web/changes/propose',
        json={
            'request_id': req_id,
            'input': 'stale edit',
            'base': {'generation': 99, 'control_version': 99},
            'operations': [{'op': 'append', 'field': 'advice', 'body': 'use duckdb'}],
        },
    )
    assert stale.status_code == 409

    # Create and discard an uncommitted proposal
    p2 = client.post(
        '/api/web/changes/propose',
        json={
            'request_id': req_id,
            'input': 'temp edit',
            'operations': [{'op': 'append', 'field': 'advice', 'body': 'discard me'}],
        },
    ).json()
    assert client.delete(f"/api/web/changes/{p2['id']}").json()['discarded'] is True

    # Memory write & read
    w = client.put(
        '/api/web/memory/doc',
        json={'path': 'environment/test.md', 'content': '# Test Env\n- GPU: 2\n'},
    )
    assert w.status_code == 200
    r = client.get('/api/web/memory/doc', params={'path': 'environment/test.md'}).json()
    assert 'GPU: 2' in r['content']


@pytest.mark.parametrize('runtime', [[], [{'model': 'test-model', 'provider': 'test'}]])
def test_web_request_detail_and_inbox_after_judge_verdict(tmp_path, runtime):
    cfg = load_config(_write_test_config(tmp_path))
    core = AncorCore(cfg)
    req = core.request_create(title='Judged request', fields={'outcome': ['Deliver checklist']})['request']
    content = core.store.content(req['id'])
    core.judge_gate.apply_verdict(
        req['id'], generation=1, decision='accept', summary='Checklist verified', runtime=runtime,
        evidence={
            'generation': 1,
            'coverage': [{'version_id': point['version_id'], 'satisfied': True, 'evidence': 'Checked checklist'}
                         for points in content['fields'].values() for point in points],
            'verification': ['Checked every requested item'], 'artifacts': [],
        },
    )
    client = TestClient(create_serve_app(cfg))
    detail = client.get(f"/api/web/requests/{req['id']}")
    assert detail.status_code == 200
    verdict = detail.json()['judge_verdicts'][0]
    assert verdict['runtime'] == runtime
    assert verdict['shared_models'] == []
    inbox = client.get('/api/web/inbox')
    assert inbox.status_code == 200
    assert inbox.json()['acceptances'][0]['latest_verdict']['runtime'] == runtime


def test_deliverables_from_goal_results_can_be_previewed_and_downloaded(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    core = AncorCore(cfg)
    req = core.request_create(title='Checklist', fields={'outcome': ['Three tasks']})['request']
    file = tmp_path / '今日待办.md'
    file.write_text('今日待办\n1. 整理房间\n2. 购买食材\n3. 散步\n', encoding='utf-8')
    goal = core.goal_spawn({'request_ref': {'id': req['id'], 'generation': 1}, 'objective': 'Write checklist', 'done_criteria': 'Three tasks'})
    core.goal_report(goal['goal_id'], {'request_generation': 1, 'status': 'completed', 'summary': 'Checklist ready',
                                     'artifacts': [{'path': str(file), 'desc': '三项日常待办'}]})
    client = TestClient(create_serve_app(cfg))
    detail = client.get(f"/api/web/requests/{req['id']}").json()
    assert detail['artifacts'] == [{'path': str(file), 'desc': '三项日常待办', 'available': True, 'previewable': True}]
    url = f"/api/web/requests/{req['id']}/artifact"
    preview = client.get(url, params={'path': str(file), 'preview': 'true'})
    assert preview.json() == {'content': file.read_text(), 'truncated': False}
    download = client.get(url, params={'path': str(file)})
    assert download.content == file.read_bytes()
    assert download.headers['content-disposition'].startswith('attachment;')
    unrelated = tmp_path / 'unrelated.txt'
    unrelated.write_text('not a deliverable')
    assert client.get(url, params={'path': str(unrelated)}).status_code == 404
    other = core.request_create(title='Other request', fields={'outcome': ['Other task']})['request']
    assert client.get(f"/api/web/requests/{other['id']}/artifact", params={'path': str(file)}).status_code == 404
    file.write_bytes(b'x' * 70000)
    truncated = client.get(url, params={'path': str(file), 'preview': 'true'}).json()
    assert truncated['truncated'] is True and len(truncated['content']) == 65536
    file.unlink()
    assert client.get(url, params={'path': str(file)}).status_code == 404


def test_chat_startup_failure_exposes_stderr_and_preserves_user_message(tmp_path):
    executable = tmp_path / 'failing_codex.py'
    executable.write_text(f'#!{sys.executable}\nimport sys\nprint("Error loading config.toml: invalid transport", file=sys.stderr)\nsys.exit(1)\n')
    executable.chmod(executable.stat().st_mode | stat.S_IEXEC)
    cfg = load_config(_write_test_config(tmp_path, codex_cmd=str(executable)))
    with TestClient(create_serve_app(cfg)) as client:
        thread = client.post('/api/web/chat/threads', json={}).json()
        tid = thread['id']
        response = client.post(f'/api/web/chat/threads/{tid}/messages',
                               json={'content': 'How is it going?', 'client_message_id': 'startup-failed'})
        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        assert any('invalid transport' in event.get('error', '') for event in events)
        messages = client.get(f'/api/web/chat/threads/{tid}/messages').json()['messages']
        assert messages[0]['content'] == 'How is it going?'
        assert 'invalid transport' in messages[-1]['content']


def test_chat_relay_streams_cli_harness_resumes_and_switches_mid_thread(tmp_path):
    repo_root = str(Path(__file__).resolve().parents[1])
    trace_file = tmp_path / 'cli_trace.jsonl'

    fake_codex = tmp_path / 'fake_codex.py'
    fake_codex.write_text(
        f'''#!{sys.executable}
import json, os, sys
sys.path.insert(0, {repo_root!r})
from ancor.config import load_config
from ancor.core_api import AncorCore

args = sys.argv[1:]
assert 'mcp_servers.ancor_managed.default_tools_approval_mode="approve"' in args
with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"backend": "codex", "args": args}}) + "\\n")

print(json.dumps({{"type": "thread.started", "thread_id": "codex-tid-1"}}), flush=True)
if "resume" not in args:
    core = AncorCore(load_config(store_path_override=os.environ["ANCOR_STORE_PATH"]))
    created = core.change_propose(
        operations=[{{"op": "create", "title": "AI Proposed Task", "fields": {{"outcome": ["Ship web UI"]}}}}],
        input_text="ai intake",
        actor="web-interactor",
        source_kind="web_interactor",
    )
    print(json.dumps({{"type": "item.completed", "item": {{"type": "mcp_tool_call", "tool": "ancor_change_propose", "id": "call-1", "result": {{"change_id": created["id"]}}}}}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Codex reply ready."}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "model": "gpt-5.3-codex"}}), flush=True)
''',
        encoding='utf-8',
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)

    fake_secondary = tmp_path / 'fake_secondary.py'
    fake_secondary.write_text(
        f'''#!{sys.executable}
import json, sys
args = sys.argv[1:]
with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"backend": "secondary", "args": args}}) + "\\n")

print(json.dumps({{"type": "thread.started", "thread_id": "secondary-tid-9"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Secondary switched reply."}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "model": "fast"}}), flush=True)
''',
        encoding='utf-8',
    )
    fake_secondary.chmod(fake_secondary.stat().st_mode | stat.S_IEXEC)

    cfg = load_config(_write_test_config(tmp_path, codex_cmd=str(fake_codex), secondary_cmd=str(fake_secondary)))
    app = create_serve_app(cfg)
    client = TestClient(app)

    th = client.post('/api/web/chat/threads', json={'kind': 'create', 'title': '新建需求'}).json()
    tid = th['id']

    # Turn 1 on config-default (codex): streams reply & detects uncommitted proposal!
    r1 = client.post(f'/api/web/chat/threads/{tid}/messages', json={'content': '帮我起草一个需求', 'client_message_id': 'retryable-turn-1'})
    assert r1.status_code == 200
    events1 = [json.loads(line[6:]) for line in r1.text.splitlines() if line.startswith('data: ')]
    assert any(e.get('type') == 'proposal' for e in events1)
    assert any(e.get('type') == 'assistant_message' and 'Codex reply ready.' in e['message']['content'] for e in events1)

    # A retry after losing the response must acknowledge the saved message,
    # without starting another model turn (even in a fresh relay instance).
    retry = client.post(f'/api/web/chat/threads/{tid}/messages', json={'content': '帮我起草一个需求', 'client_message_id': 'retryable-turn-1'})
    assert retry.status_code == 200
    assert 'retryable-turn-1' in retry.text
    from ancor.web.chat_relay import ChatRelay
    from ancor.web.chat_store import ChatStore
    import asyncio
    fresh_relay = ChatRelay(cfg, ChatStore(cfg.runtime_dir / 'web_chat.db'))
    async def replay():
        return [event async for event in fresh_relay.stream_turn(tid, '帮我起草一个需求', client_message_id='retryable-turn-1')]
    replayed = asyncio.run(replay())
    assert replayed[0]['type'] == 'user_message'
    assert replayed[0]['message']['client_message_id'] == 'retryable-turn-1'
    saved = client.get(f'/api/web/chat/threads/{tid}/messages').json()['messages']
    assert len([m for m in saved if m['role'] == 'user']) == 1

    # Turn 2 on same harness (codex): must pass `resume` + `codex-tid-1`
    r2 = client.post(f'/api/web/chat/threads/{tid}/messages', json={'content': '继续聊聊', 'client_message_id': 'turn-2'})
    assert r2.status_code == 200

    # Turn 3 switches temporarily to preset:secondary-fast -> inserts system divider & passes handoff
    r3 = client.post(
        f'/api/web/chat/threads/{tid}/messages',
        json={'content': '换 secondary 帮我看看', 'preset_id': 'preset:secondary-fast', 'client_message_id': 'turn-3'},
    )
    assert r3.status_code == 200
    events3 = [json.loads(line[6:]) for line in r3.text.splitlines() if line.startswith('data: ')]
    assert any(e.get('type') == 'system' and 'Secondary Fast' in e['message']['content'] for e in events3)
    assert any(
        e.get('type') == 'assistant_message' and 'Secondary switched reply.' in e['message']['content']
        for e in events3
    )

    traces = [json.loads(line) for line in trace_file.read_text(encoding='utf-8').splitlines()]
    assert len(traces) == 3
    assert 'resume' not in traces[0]['args']
    assert 'resume' in traces[1]['args'] and 'codex-tid-1' in traces[1]['args']
    assert traces[2]['backend'] == 'secondary'
    assert '-m' in traces[2]['args'] and 'fast' in traces[2]['args']
    assert any('Prior Conversation Handoff' in a for a in traces[2]['args'])


def test_warm_codex_app_server_reuses_single_process_and_streams_deltas(tmp_path):
    import asyncio
    from ancor.web.session_pool import LiveTurnBuffer, SessionPool

    trace_file = tmp_path / 'app_server_trace.jsonl'
    fake_app_server = tmp_path / 'fake_codex_app.py'
    fake_app_server.write_text(
        f'''#!{sys.executable}
import json, os, sys

with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"pid": os.getpid(), "argv": sys.argv[1:], "codex_home": os.environ.get("CODEX_HOME")}}) + "\\n")

turn_no = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": rid, "result": {{"userAgent": "fake-codex"}}}}), flush=True)
    elif method == "thread/start":
        assert msg["params"]["sandbox"] == "read-only"
        assert msg["params"]["approvalPolicy"] == "never"
        print(json.dumps({{"id": rid, "result": {{"thread": {{"id": "warm-tid-42"}}}}}}), flush=True)
    elif method == "turn/start":
        turn_no += 1
        tid = msg["params"]["threadId"]
        turn_id = f"turn-{{turn_no}}"
        print(json.dumps({{"id": rid, "result": {{"turn": {{"id": turn_id}}}}}}), flush=True)
        print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": tid, "turnId": turn_id, "itemId": "i1", "delta": f"Warm #{{turn_no}} "}}}}), flush=True)
        print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": tid, "turnId": turn_id, "itemId": "i1", "delta": f"pid={{os.getpid()}}"}}}}), flush=True)
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed"}}}}}}), flush=True)
''',
        encoding='utf-8',
    )
    fake_app_server.chmod(fake_app_server.stat().st_mode | stat.S_IEXEC)

    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
default_backend: codex
backends:
  codex:
    adapter: codex
    command: {fake_app_server}
    force_app_server: true
''',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    app = create_serve_app(cfg, web_base_url='http://127.0.0.1:8765')
    with TestClient(app) as client:
        th = client.post('/api/web/chat/threads', json={'kind': 'global', 'title': 'Warm test'}).json()
        tid = th['id']

        r1 = client.post(f'/api/web/chat/threads/{tid}/messages', json={'content': 'first turn', 'client_message_id': 'warm-1'})
        assert r1.status_code == 200
        ev1 = [json.loads(line[6:]) for line in r1.text.splitlines() if line.startswith('data: ')]
        assert any(e.get('type') == 'status' and e.get('transport') == 'warm' for e in ev1)
        msg1 = next(e['message']['content'] for e in ev1 if e.get('type') == 'assistant_message')
        assert msg1.startswith('Warm #1 pid=')

        r2 = client.post(f'/api/web/chat/threads/{tid}/messages', json={'content': 'second turn', 'client_message_id': 'warm-2'})
        assert r2.status_code == 200
        ev2 = [json.loads(line[6:]) for line in r2.text.splitlines() if line.startswith('data: ')]
        msg2 = next(e['message']['content'] for e in ev2 if e.get('type') == 'assistant_message')
        assert msg2.startswith('Warm #2 pid=')
        # Same persistent PID reused across turns!
        assert msg1.split('pid=')[1] == msg2.split('pid=')[1]

    # Process was spawned only ONCE
    spawns = [json.loads(line) for line in trace_file.read_text(encoding='utf-8').splitlines()]
    assert len(spawns) == 1
    assert spawns[0]['argv'][0] == 'app-server'
    assert spawns[0]['codex_home'] == str((tmp_path / 'codex-home').resolve())
    assert 'mcp_servers.ancor_managed.default_tools_approval_mode="approve"' in spawns[0]['argv']

    # LiveTurnBuffer replays buffered events to late subscribers
    async def _check_live_buf():
        buf = LiveTurnBuffer('t1')
        buf.publish({'type': 'delta', 'text': 'hello '})
        buf.publish({'type': 'delta', 'text': 'world'})
        buf.finish()
        seen = [ev async for ev in buf.subscribe()]
        assert [e['text'] for e in seen] == ['hello ', 'world']

    asyncio.run(_check_live_buf())


def test_scoped_threads_reopen_latest_force_new_and_filter_sessions(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    app = create_serve_app(cfg)
    client = TestClient(app)

    # Opening 'create' scope twice returns the SAME thread (sticky close/reopen)
    t1 = client.post('/api/web/chat/threads', json={'scope_key': 'create', 'kind': 'create', 'title': '新建需求'}).json()
    t1_again = client.post('/api/web/chat/threads', json={'scope_key': 'create', 'kind': 'create', 'title': '新建需求'}).json()
    assert t1_again['id'] == t1['id']

    # /new (force_new=True) creates a fresh thread in the same scope
    t2 = client.post('/api/web/chat/threads', json={'scope_key': 'create', 'kind': 'create', 'title': '新建需求', 'force_new': True}).json()
    assert t2['id'] != t1['id']

    # Another scope ('global') is completely isolated
    tg = client.post('/api/web/chat/threads', json={'scope_key': 'global', 'kind': 'global', 'title': 'AI 对话'}).json()
    create_list = client.get('/api/web/chat/threads', params={'scope_key': 'create'}).json()['items']
    global_list = client.get('/api/web/chat/threads', params={'scope_key': 'global'}).json()['items']
    assert {x['id'] for x in create_list} == {t1['id'], t2['id']}
    assert {x['id'] for x in global_list} == {tg['id']}


def test_set_active_harness_persists_to_config_yaml(tmp_path):
    cfg_path = _write_test_config(tmp_path, codex_cmd=sys.executable, secondary_cmd=sys.executable)
    cfg = load_config(cfg_path)
    app = create_serve_app(cfg)
    client = TestClient(app)

    res = client.put('/api/web/chat/harness', json={'preset_id': 'preset:secondary-fast'})
    assert res.status_code == 200
    assert res.json() == {'preset_id': 'preset:secondary-fast', 'persisted': True}

    # Reload config from disk -> active_preset is persisted in config.yaml
    reloaded = load_config(cfg_path)
    assert reloaded.web.active_preset == 'preset:secondary-fast'
    app2 = create_serve_app(reloaded)
    boot2 = TestClient(app2).get('/api/web/bootstrap').json()
    assert boot2['default_harness_id'] == 'preset:secondary-fast'


def test_inbox_dimmed_state_is_shared_server_side(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    client = TestClient(create_serve_app(cfg))
    assert client.get('/api/web/inbox').json()['dimmed'] == {}

    res = client.post('/api/web/inbox/dimmed', json={'key': 'q:question-1', 'dimmed': True})
    assert res.status_code == 200
    assert set(res.json()['items']) == {'q:question-1'}
    assert set(client.get('/api/web/inbox').json()['dimmed']) == {'q:question-1'}
    assert set(client.get('/api/web/inbox/dimmed').json()['items']) == {'q:question-1'}

    # A different browser/app instance sharing the store sees the same state.
    other = TestClient(create_serve_app(cfg))
    assert set(other.get('/api/web/inbox').json()['dimmed']) == {'q:question-1'}

    res = client.post('/api/web/inbox/dimmed', json={'key': 'q:question-1', 'dimmed': False})
    assert res.json()['items'] == {}
    assert client.get('/api/web/inbox').json()['dimmed'] == {}

    assert client.post('/api/web/inbox/dimmed', json={'key': 'bogus:1', 'dimmed': True}).status_code == 400
    assert client.post('/api/web/inbox/dimmed', json={'key': 'q:' + 'x' * 400, 'dimmed': True}).status_code == 422


def test_inbox_hides_questions_and_notifications_from_paused_requests(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    core = AncorCore(cfg)
    paused_req = core.request_create(
        title='Paused request', fields={'outcome': ['parked work']}
    )['request']
    active_req = core.request_create(
        title='Active request', fields={'outcome': ['live work']}
    )['request']
    core.question_create(
        request_id=paused_req['id'], question_id='q-paused',
        body='Still needed?', reason='clarify',
    )
    core.question_create(
        request_id=active_req['id'], question_id='q-active',
        body='Which format?', reason='clarify',
    )
    box = NotificationOutbox(
        cfg.notifications_path, coordinator_profile='coordinator', target='test:user'
    )
    box.enqueue(
        'n-paused', 'question', 'Paused notification',
        actor='coordinator', request_id=paused_req['id'],
    )
    box.enqueue(
        'n-active', 'question', 'Active notification',
        actor='coordinator', request_id=active_req['id'],
    )

    client = TestClient(create_serve_app(cfg))
    before = client.get('/api/web/inbox').json()
    assert {q['id'] for q in before['questions']} == {'q-paused', 'q-active'}
    assert {n['id'] for n in before['notifications']} == {'n-paused', 'n-active'}
    assert before['total'] == 4

    core.request_pause(paused_req['id'], reason='user paused')
    core.store.finalize_transition(paused_req['id'])
    assert core.store.get_request(paused_req['id'])['status'] == 'paused'

    after = client.get('/api/web/inbox').json()
    assert [q['id'] for q in after['questions']] == ['q-active']
    assert [n['id'] for n in after['notifications']] == ['n-active']
    assert after['total'] == 2


def test_request_organization_persists_server_side(tmp_path):
    cfg = load_config(_write_test_config(tmp_path))
    client = TestClient(create_serve_app(cfg))

    initial = client.get('/api/web/requests/organization')
    assert initial.status_code == 200
    assert initial.json() == {'groups': [], 'ungroupedOrder': [], 'ungroupedCollapsed': False}

    payload = {
        'groups': [{'id': 'grp-1', 'name': '高优先级', 'collapsed': False, 'requestIds': ['req-1', 'req-2']}],
        'ungroupedOrder': ['req-3'],
        'ungroupedCollapsed': True,
    }
    saved = client.put('/api/web/requests/organization', json=payload)
    assert saved.status_code == 200
    assert saved.json() == payload

    # A fresh TestClient (simulating another device/session) reads the same state
    client2 = TestClient(create_serve_app(cfg))
    loaded = client2.get('/api/web/requests/organization')
    assert loaded.status_code == 200
    assert loaded.json() == payload
