import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.daemon import AncorDaemon
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.prompt_loader import load_execution_prompt
from test_config_and_backends import _write_config
from test_watcher_reconciler import _create_goal


@pytest.fixture
def ctx(tmp_path):
    now = [1000.]
    store, _, goal = _create_goal(tmp_path, now)
    config = load_config(_write_config(tmp_path))
    core = AncorCore(config, store=store, clock=lambda: now[0])
    daemon = AncorDaemon(config, store=store, clock=core.clock)
    return daemon, core, goal['request_id'], now


def report(core, token, **args):
    defs, handlers = build_role_tools(core, role='judge', patrol_token=token)
    assert set(defs) == {'ancor_request_read', 'ancor_judge_patrol'}
    return json.loads(execute_role_tool(defs, handlers, 'ancor_judge_patrol', args))


ISSUE = dict(issue='proxy-metric', evidence='Only format pass rate is being evaluated',
             impact='No evidence about spatial accuracy', concern='The proxy replaced the user outcome')


def test_patrol_timing_progress_and_silence(ctx):
    d, core, rid, now = ctx
    before = d.store.pending_events()
    assert d.patrol.claim() is None
    now[0] += 1800
    packet = d.patrol.claim()
    assert packet['request_id'] == rid and packet['goals'][0]['objective'] == 'Train & eval'
    assert d.patrol.claim() is None
    assert report(core, packet['token'], decision='quiet')['status'] == 'quiet'
    assert d.store.pending_events() == before
    with d.store._transaction() as db:
        db.execute('UPDATE active_goals SET updated_at=updated_at+1, pid=333')
    now[0] += 1800
    assert d.patrol.claim() is None
    with d.store._transaction() as db:
        db.execute("UPDATE active_goals SET checklist_json='[\"new experiment\"]'")
    assert d.patrol.claim()['token'] != packet['token']


def test_advisory_is_scoped_deduplicated_and_never_a_verdict(ctx):
    d, core, rid, now = ctx
    now[0] += 1800
    goal = d.goals.get_goal('g_watch')
    token = d.patrol.claim()['token']
    defs, handlers = build_role_tools(core, role='judge', patrol_token=token)
    assert 'error' in json.loads(execute_role_tool(defs, handlers, 'ancor_request_read', {'request_id':'other'}))
    assert 'error' in report(core, token, decision='advise', issue='missing-impact')
    assert report(core, token, decision='advise', **ISSUE)['status'] == 'advised'
    assert 'error' in report(core, token, decision='advise', **ISSUE)
    assert d.goals.get_goal('g_watch') == goal
    assert d.judge.list_verdicts(rid) == []
    assert 'ancor_judge_patrol' not in build_role_tools(core, role='judge')[0]
    for i in range(2):
        now[0] += 1800
        with d.store._transaction() as db:
            db.execute('UPDATE active_goals SET objective=?', (f'new objective {i}',))
        packet = d.patrol.claim()
        assert packet['previous']
        result = report(core, packet['token'], decision='advise', **ISSUE)
        assert result['status'] == 'duplicate'
    events = [e for e in d.pending(50) if e['kind'] == 'judge.advisory']
    assert len(events) == 1 and events[0]['payload']['impact'] == ISSUE['impact']


@pytest.mark.parametrize('change', ['delivery', 'generation', 'pause', 'progress', 'expired'])
def test_stale_patrol_does_not_emit(ctx, change):
    d, core, rid, now = ctx
    now[0] += 1800
    token = d.patrol.claim()['token']
    if change == 'delivery':
        d.store.add_event('delivery.submitted', {'request_id':rid, 'generation':1})
    elif change == 'expired':
        now[0] += 360
    else:
        with d.store._transaction() as db:
            db.execute({'generation':'UPDATE requests SET generation=2',
                        'pause':"UPDATE requests SET target_status='paused'",
                        'progress':"UPDATE active_goals SET objective='different'"}[change])
    assert 'error' in report(core, token, decision='advise', **ISSUE)
    assert not any(e['kind']=='judge.advisory' for e in d.store.pending_events())


def test_patrol_readonly_failure_and_priority(ctx):
    d, core, rid, now = ctx
    now[0] += 1800
    backend = d.router.resolve(role='judge').backend
    cmd = [sys.executable, '-c', 'import sys;print("invalid response");sys.exit(1)']
    with patch.object(type(backend), 'build_command', return_value=(cmd, os.environ.copy(), [])) as build:
        asyncio.run(d.dispatch_patrol())
        spec = build.call_args.args[0]
        assert spec.role == 'judge' and spec.read_only and not spec.session_id
        assert '--patrol-token' in spec.mcp_command and 'ancor_judge_patrol' in spec.prompt
        assert not d.router.is_backend_in_cooldown(backend.name)
        assert 'error' in report(core, spec.mcp_command[-1], decision='quiet')
        now[0] += 1800
        d.store.add_event('delivery.submitted', {'request_id':rid, 'generation':1, 'judge_packet':{'ok':1}})
        asyncio.run(d.dispatch_patrol())
        assert build.call_count == 1
    with patch.object(d, '_launch_judge_process', AsyncMock(return_value=1)) as launch:
        asyncio.run(d.dispatch_judges())
        launch.assert_awaited_once()
    assert 'judge.advisory' in load_execution_prompt('root')
    assert 'material' in load_execution_prompt('judge')

def test_paused_only_and_disabled_are_not_reviewed(ctx):
    d, core, rid, now = ctx
    now[0] += 1800
    assert d.patrol.claim(0) is None
    with d.store._transaction() as db:
        db.execute("UPDATE active_goals SET status='paused'")
        db.execute("INSERT INTO active_goals SELECT 'done',parent_goal_id,request_id,generation,objective,"
                   "done_criteria,scope,budget,session_id,NULL,'completed',NULL,0,'[]',NULL,created_at,updated_at,"
                   "NULL,NULL,'[]',NULL,'[]',NULL,'[]',0,0,'{}' FROM active_goals WHERE goal_id='g_watch'")
    assert d.patrol.claim() is None


def test_third_live_review_has_priority_but_exhausted_delivery_does_not(ctx):
    d, core, rid, now = ctx
    now[0] += 1800
    event = d.store.add_event('delivery.submitted', {'request_id': 'another', 'generation':1})
    for delay in (0,10,20):
        now[0] += delay
        n = d._claim_judge(event)
        assert d.patrol.claim() is None
        d._finish_judge(event, n, 'failed')
    assert d.patrol.claim()


def test_patrol_real_stdio_isolation(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    import time
    from ancor.patrol import Patrol
    store, _, goal = _create_goal(tmp_path, [time.time()-1900])
    packet = Patrol(store, time.time).claim()
    server = StdioServerParameters(command=sys.executable, args=[
        '-m', 'ancor.cli.main', '--config', str(_write_config(tmp_path)), '--db', str(tmp_path/'requests.db'),
        'mcp', '--role', 'judge', '--patrol-token', packet['token']])

    async def run():
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                tools = await client.list_tools()
                assert {t.name for t in tools.tools} == {'ancor_request_read', 'ancor_judge_patrol'}
                req = await client.call_tool('ancor_request_read', {'request_id':goal['request_id']})
                assert 'Run cluster job' in req.content[0].text
                result = await client.call_tool('ancor_judge_patrol', {'decision':'advise', **ISSUE})
                assert 'advised' in result.content[0].text
    asyncio.run(run())
    assert sum(e['kind']=='judge.advisory' for e in store.pending_events()) == 1

def test_review_exposes_delegated_constraints_and_bounds_prompt(ctx):
    from ancor.patrol import patrol_prompt
    d, _, rid, now = ctx
    now[0] += 1800
    with d.store._transaction() as db:
        db.execute('UPDATE active_goals SET budget=?,objective=?',
                   (json.dumps({'constraints': ['Only count files with manifests']}), '长' * 50000))
    packet = d.patrol.claim()
    assert packet is not None
    token = packet.pop('token')
    prompt = patrol_prompt(packet)
    assert 'Only count files with manifests' in prompt and rid in prompt
    assert len(prompt.encode()) < 50000 and token not in prompt
    d.patrol.close(token)

def test_lightweight_judge_contract():
    prompt = load_execution_prompt('judge')
    assert 'direction only' in prompt and 'do not inspect artifacts' in prompt
    assert 'risk-based spot checks' in prompt and 'do not rerun' in prompt


def test_multiple_eligible_requests_release_reader(ctx):
    d, _, rid, now = ctx
    proposal = d.store.propose_change(None, [{'op': 'create', 'title': 'Second',
        'fields': {'outcome': ['Check results']}}], actor='default',
        source={'kind': 'interactor_proposal', 'input': 'check results'})
    other = d.store.commit_change(proposal['id'], 'confirm-2')['request_id']
    d.goals.spawn_goal({'goal_id': 'g_other', 'request_ref': {'id': other, 'generation': 1},
        'objective': 'Check results', 'done_criteria': 'Checked',
        'scope': {'readable_requests': [other], 'can_ask_human': False},
        'budget': {'limits': {'wall_hours': 2}}})
    now[0] += 1800
    assert {d.patrol.claim()['request_id'] for _ in range(2)} == {rid, other}


def test_patrol_quota_uses_fallback_without_delivery_attempt(ctx):
    d, _, _, now = ctx
    now[0] += 1800
    from test_backend_wait import failing
    with patch.object(type(d.registry.get('codex')), 'build_command', side_effect=[
            failing('HTTP 429 Too Many Requests'), ([sys.executable, '-c', 'pass'], os.environ.copy(), [])
    ]) as launch:
        asyncio.run(d.dispatch_patrol())
    assert d.router.is_backend_in_cooldown('codex')
    assert launch.call_count == 2 and d.router.resolve(role='judge').backend.name == 'secondary'
    with d.store._readonly() as db:
        assert not db.execute('SELECT 1 FROM judge_deliveries').fetchone()

def test_patrol_prioritizes_current_work_over_long_history():
    from ancor.patrol import patrol_prompt
    long = '长' * 500
    prompt = patrol_prompt(dict(request_id='r', generation=1,
        goals=[dict(objective='Train & eval', progress='training started', delegated_constraints=['only CPU'])],
        recent_notes=[long] * 3, previous=[dict(ISSUE, evidence=long, concern=long, impact=long)] * 5))
    assert len(prompt.encode()) <= 16000
    assert 'training started' in prompt and 'only CPU' in prompt and 'proxy-metric' in prompt
