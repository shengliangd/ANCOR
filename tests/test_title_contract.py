import json
import pytest
from fastapi.testclient import TestClient

from ancor.cli.main import main as cli_main
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.daemon import AncorDaemon
from ancor.host import find_stalled_active_requests
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.serve_app import create_serve_app
from ancor.store import Store


def _make_config(tmp_path):
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'store_path: {tmp_path / "requests.db"}\n'
        f'workspace: {tmp_path}\n',
        encoding='utf-8',
    )
    return cfg_path, load_config(cfg_path)


def test_title_is_required_single_line_and_copied_on_confirmation(tmp_path):
    store = Store(tmp_path / 'store.db')
    create = Store.create_draft.__wrapped__

    with pytest.raises(TypeError):
        create(store, 'brief')
    for title in ('  ', 'two\nlines', 'x' * 81):
        with pytest.raises(ValueError):
            create(store, 'brief', title=title)

    draft = create(store, 'brief', title='  Stable label  ')
    assert draft['title'] == 'Stable label'
    request = store.confirm(draft['id'], 'human:title')
    assert request['title'] == 'Stable label'


def test_direct_rename_is_presentation_only_and_does_not_affect_runtime(tmp_path):
    _, cfg = _make_config(tmp_path)
    core = AncorCore(cfg)
    created = core.request_create(title='Original label', fields={'outcome': ['Deliver report']})
    rid = created['request']['id']
    before_events = len(core.store.snapshot()['pending_events'])

    # Pending content proposal must not conflict with a direct rename
    pending = core.change_propose(
        request_id=rid,
        operations=[{'op': 'append', 'field': 'advice', 'body': 'Keep it concise'}],
        input_text='add advice',
    )

    res = core.request_rename(rid, title='  Renamed label  ')
    assert res['changed'] is True
    assert res['previous_title'] == 'Original label'
    assert res['title'] == 'Renamed label'
    assert res['title_version'] == 2

    req = core.store.get_request(rid)
    assert req['title'] == 'Renamed label'
    assert req['generation'] == 1
    assert req['control_version'] == 1
    assert len(core.store.snapshot()['pending_events']) == before_events

    # No-op rename does not bump title_version
    noop = core.request_rename(rid, title='Renamed label')
    assert noop['changed'] is False
    assert noop['title_version'] == 2

    # Pending proposal commits cleanly without version conflict
    committed = core.change_commit(pending['id'], actor='human')
    assert committed['generation'] == 2

    # Validation still rejects invalid titles
    for bad in ('   ', 'line1\nline2', 'a' * 81):
        with pytest.raises(ValueError):
            core.request_rename(rid, title=bad)

    # Works even on terminal requests
    with core.store._transaction() as db:
        db.execute("UPDATE requests SET status='cancelled' WHERE id=?", (rid,))
    after_cancel = core.request_rename(rid, title='Archived name')
    assert after_cancel['title'] == 'Archived name'
    assert core.store.get_request(rid)['title'] == 'Archived name'


def test_execution_agents_never_receive_request_title(tmp_path):
    _, cfg = _make_config(tmp_path)
    core = AncorCore(cfg)
    rid = core.request_create(title='Secret UI Title', fields={'outcome': ['Build artifact']})['request']['id']

    # Root daemon wake packet & stalled detection
    daemon = AncorDaemon(cfg)
    packet = daemon.wake_packet()
    assert packet['requests']['items']
    assert all('title' not in item for item in packet['requests']['items'])

    pending_ids = [e['id'] for e in core.store.pending_events()]
    if pending_ids:
        core.event_ack(pending_ids, reason='test')
    stalled = find_stalled_active_requests(core.store, core.goal_store)
    assert stalled and all('title' not in item for item in stalled)

    # Root MCP tools omit title
    root_defs, root_handlers = build_role_tools(core, role='root')
    root_overview = json.loads(execute_role_tool(root_defs, root_handlers, 'ancor_overview', {}))
    assert all('title' not in item for item in root_overview['requests']['items'])
    root_detail = json.loads(
        execute_role_tool(root_defs, root_handlers, 'ancor_request_get', {'request_id': rid, 'include_content': True})
    )
    assert 'title' not in root_detail['request']
    assert 'title_version' not in root_detail['request']
    root_show = json.loads(execute_role_tool(root_defs, root_handlers, 'ancor_request_show', {'request_id': rid}))
    assert 'title' not in root_show['request']

    # Goal agent read omits title
    goal = core.goal_spawn({
        'goal_id': 'g-title-test',
        'request_ref': {'id': rid, 'generation': 1},
        'objective': 'Build artifact',
        'done_criteria': 'Artifact exists',
        'scope': {'readable_requests': [rid]},
        'budget': {'max_wall_seconds': 600},
    }, caller_goal_id='root')
    goal_defs, goal_handlers = build_role_tools(core, role='goal', goal_id=goal['goal_id'])
    goal_req = json.loads(execute_role_tool(goal_defs, goal_handlers, 'ancor_request_read', {'request_id': rid}))
    assert 'title' not in goal_req
    assert goal_req['fields']['outcome'][0]['body'] == 'Build artifact'

    # Judge packet & judge MCP read omit title
    judge_packet = core.judge_gate.build_judge_packet(rid, summary='done', artifacts=[])
    assert 'title' not in judge_packet['request']
    judge_defs, judge_handlers = build_role_tools(core, role='judge')
    judge_req = json.loads(execute_role_tool(judge_defs, judge_handlers, 'ancor_request_read', {'request_id': rid}))
    assert 'title' not in judge_req['request']

    # Interactor MCP still sees title for user presentation
    interactor_defs, interactor_handlers = build_role_tools(core, role='interactor')
    interactor_overview = json.loads(execute_role_tool(interactor_defs, interactor_handlers, 'ancor_overview', {}))
    assert interactor_overview['requests']['items'][0]['title'] == 'Secret UI Title'


def test_web_api_and_cli_direct_rename(tmp_path, capsys):
    cfg_path, cfg = _make_config(tmp_path)
    core = AncorCore(cfg)
    rid = core.request_create(title='Initial Web Name', fields={'outcome': ['Ship feature']})['request']['id']

    # Web API PATCH /api/web/requests/{id}/title
    app = create_serve_app(cfg)
    with TestClient(app) as client:
        resp = client.patch(f'/api/web/requests/{rid}/title', json={'title': 'Updated Web Name'})
        assert resp.status_code == 200
        body = resp.json()
        assert body['title'] == 'Updated Web Name'
        assert body['changed'] is True
        detail = client.get(f'/api/web/requests/{rid}').json()
        assert detail['request']['title'] == 'Updated Web Name'

        bad_resp = client.patch(f'/api/web/requests/{rid}/title', json={'title': '   '})
        assert bad_resp.status_code == 400

    # CLI ancor core request rename
    rc = cli_main(['--config', str(cfg_path), 'core', 'request', 'rename', rid, 'CLI Renamed'])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out['title'] == 'CLI Renamed'
    assert core.store.get_request(rid)['title'] == 'CLI Renamed'
