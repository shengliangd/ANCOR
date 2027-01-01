import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.daemon import AncorDaemon
from ancor.goals import AttenuationError
from ancor.mcp_server import build_role_tools, execute_role_tool
from test_config_and_backends import _write_config
from test_watcher_reconciler import _create_goal


@pytest.fixture
def case(tmp_path):
    now = [1000.]
    store, goals, goal = _create_goal(tmp_path, now)
    cfg = load_config(_write_config(tmp_path))
    d = AncorDaemon(cfg, store=store, clock=lambda: now[0])
    core = AncorCore(cfg, store=store, clock=d.clock)
    rid = goal['request_id']
    packet = d.judge.build_judge_packet(rid, summary='Done ' + '长'*50000,
        artifacts=[{'path': 'private-artifact'}], eval_evidence='e'*20000+'end')
    event = store.add_event('delivery.submitted', {'request_id': rid, 'judge_packet': packet})
    return d, core, event, rid, now


def test_short_launch_scoped_lookup(case):
    d, core, event, rid, _ = case
    eid = event['id']
    with patch.object(d, '_run_judge', AsyncMock(return_value=0)) as launch:
        asyncio.run(d.dispatch_judges())
    prompt = launch.call_args.args[0]
    assert rid in prompt and 'Done' in prompt and len(prompt.encode()) < 4000
    assert 'private-artifact' not in prompt and 'Run cluster job' not in prompt
    assert launch.call_args.kwargs['delivery_id'] == eid
    defs, handlers = build_role_tools(core, role='judge', delivery_id=eid)
    def read(section, offset=0):
        return json.loads(execute_role_tool(defs, handlers, 'ancor_delivery_read',
                                          {'section':section, 'offset':offset}))
    assert 'private-artifact' in read('artifacts')['text']
    assert read('eval_evidence', 20000)['text'] == 'end'
    assert read('summary')['next_offset'] == 2000
    assert 'error' in json.loads(execute_role_tool(defs, handlers, 'ancor_request_read', {'request_id':'other'}))
    core.store.ack_events([eid])
    assert 'error' in read('summary')


@pytest.mark.parametrize('expired', [True, False])
def test_failed_delivery_closes_once(case, expired):
    d, _, event, _, now = case
    for i in range(1, 4):
        assert d._claim_judge(event) == i
        if i < 3 or not expired:
            d._finish_judge(event, i, 'fail')
        now[0] += 61
    assert d._claim_judge(event) is None
    assert event['id'] not in [e['id'] for e in d.store.pending_events()]
    assert sum(e['kind']=='judge.failed' for e in d.store.pending_events()) == 1
    with d.store._transaction() as db:
        db.execute('UPDATE events SET acknowledged=0 WHERE id=?', (event['id'],))
    assert d._claim_judge(event) is None
    assert event['id'] not in [e['id'] for e in d.store.pending_events()]


def test_timeout_releases_next_review(case):
    d, _, event, _, _ = case
    second = d.store.add_event('delivery.submitted',event['payload'])
    async def launch(packet, route):
        if packet['delivery_event_id'] == event['id']:
            await asyncio.sleep(3)
        return 1
    with patch('ancor.daemon.FINAL_JUDGE_TIMEOUT', 0.05), patch.object(d,'_launch_judge_process',launch):
        assert asyncio.run(d.dispatch_judges()) == [event['id'], second['id']]
    with d.store._readonly() as db:
        assert 'timed out' in db.execute('SELECT error FROM judge_deliveries WHERE event_id=?',(event['id'],)).fetchone()[0]


def test_child_budget_update(case):
    d, _, _, rid, _ = case
    for child in ('a','b'):
        d.goals.spawn_goal(dict(goal_id=child, parent_goal_id='g_watch', request_ref=dict(id=rid,generation=1),
            objective='review',done_criteria='reviewed',scope=dict(readable_requests=[rid]),
            budget={'limits':{'gpu.alaya':1}}),caller_goal_id='g_watch')
    def update(n):
        return d.goals.update_goal_budget('a', {'limits':{'gpu.alaya':n}}, caller_goal_id='g_watch')
    assert update(1)['budget']['allowed']['clusters'] == ['alaya']
    with pytest.raises(AttenuationError):
        update(2)


def test_final_judge_stdio(case):
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    d, core, event, rid, _ = case
    server = StdioServerParameters(command=sys.executable, args=[
        '-m', 'ancor.cli.main', '--config', str(d.config.config_path), 'mcp', '--role', 'judge',
        '--db', str(d.store.path), '--delivery-id', str(event['id'])])

    async def run():
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                tools = {t.name for t in (await client.list_tools()).tools}
                assert 'ancor_delivery_read' in tools and 'ancor_judge_patrol' not in tools
                req = await client.call_tool('ancor_request_read', {'request_id': rid})
                assert 'Run cluster job' in req.content[0].text
                ev = await client.call_tool('ancor_delivery_read', {'section':'eval_evidence','offset':20000})
                assert json.loads(ev.content[0].text)['text'] == 'end'
                args = dict(request_id=rid, generation=1, decision='reject', summary='Test',
                            feedback=['Missing evidence'], delivery_event_id=event['id'] + 1)
                bad = await client.call_tool('ancor_judge_verdict', args)
                assert 'outside assigned delivery' in bad.content[0].text
                args['delivery_event_id'] = event['id']
                result = await client.call_tool('ancor_judge_verdict', args)
                assert 'error' not in json.loads(result.content[0].text)
    asyncio.run(run())
    assert len(core.judge_gate.list_verdicts(rid)) == 1
