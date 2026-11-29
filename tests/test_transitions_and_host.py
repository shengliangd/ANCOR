"""Backend-neutral request transitions, watchdogs and visualizer tests."""
import json
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.daemon import AncorDaemon
from ancor.goals import GoalStore
from ancor.host import STALLED_COOLDOWN_SECONDS
from ancor.store import Store
from ancor.transitions import advance_request
from ancor.visualizer import render_html, render_text_tree
from ancor.watcher import FileClusterBackend


def daemon_for(store, *, clock=None):
    from pathlib import Path
    config = Path(store.path).parent / 'config.yaml'
    config.write_text('{}')
    kwargs = {'clock': clock} if clock else {}
    return AncorDaemon(load_config(config, store_path_override=store.path), store=store, **kwargs)


def _create_req(store: Store) -> dict:
    p = store.propose_change(
        None,
        [{'op': 'create', 'title': 'Toy Research', 'fields': {
            'outcome': ['Complete toy experiment'],
            'constraint': ['Stay within budget'],
        }}],
        actor='default',
        source={'kind': 'interactor_proposal', 'input': 'toy'},
    )
    rid = store.commit_change(p['id'], 'confirm-1')['request_id']
    return store.get_request(rid)


def test_request_transitions_cascade_down_goal_tree(tmp_path):
    store = Store(tmp_path / 'requests.db')
    req = _create_req(store)
    goals = GoalStore(store)
    backend = FileClusterBackend(tmp_path / 'cluster.json')

    goals.spawn_goal({
        'goal_id': 'l1', 'request_ref': {'id': req['id'], 'generation': 1},
        'objective': 'L1', 'done_criteria': 'Done',
        'scope': {'readable_requests': [req['id']], 'can_ask_human': False},
        'budget': {'limits': {'gpu.alaya': 2, 'wall_hours': 4}, 'allowed': {'clusters': ['alaya']}},
    })
    goals.register_resource_usage('l1', handle_id='job_x', usage={'gpu.alaya': 1}, tags={'clusters': 'alaya'})
    backend.submit_handle(handle_id='job_x', usage={'gpu.alaya': 1}, tags={'clusters': 'alaya'}, goal_id='l1')

    r = store.get_request(req['id'])
    p = store.propose_change(req['id'], [{'op': 'pause', 'reason': 'hold'}],
                             actor='default', source={'kind': 'interactor_proposal', 'input': 'pause'},
                             base={'generation': r['generation'], 'control_version': r['control_version']})
    store.commit_change(p['id'], 'c-pause')
    adv = advance_request(store, goals, req['id'],
                          process_killer=lambda _: True,
                          job_canceller=lambda h: backend.cancel_handle(h['handle_id'], h.get('tags')))
    assert adv['status'] == 'paused'
    assert backend.query_handle('job_x')['status'] == 'running'

    r = store.get_request(req['id'])
    p = store.propose_change(req['id'], [{'op': 'cancel', 'reason': 'abort'}],
                             actor='default', source={'kind': 'interactor_proposal', 'input': 'cancel'},
                             base={'generation': r['generation'], 'control_version': r['control_version']})
    store.commit_change(p['id'], 'c-cancel')
    adv = advance_request(store, goals, req['id'],
                          process_killer=lambda _: True,
                          job_canceller=lambda h: backend.cancel_handle(h['handle_id'], h.get('tags')))
    assert adv['status'] == 'cancelled'
    assert backend.query_handle('job_x')['status'] == 'cancelled'


def test_daemon_scan_and_visualizer(tmp_path):
    store_path = tmp_path / 'requests.db'
    store = Store(store_path)
    req = _create_req(store)
    host = daemon_for(store)
    host.goals.spawn_goal({
        'goal_id': 'g_dash', 'request_ref': {'id': req['id'], 'generation': 1},
        'objective': 'Dashboard test', 'done_criteria': 'Done',
        'scope': {'readable_requests': [req['id']], 'can_ask_human': False},
        'budget': {'limits': {'gpu.alaya': 1, 'wall_hours': 2}, 'constraints': ['Low priority']},
    })
    host.scan()
    packet = host.wake_packet()
    assert packet['active_goals']['count'] == 1
    assert 'active_usage' in packet['resources']

    assert 'g_dash' in render_text_tree(store_path)
    html = render_html(store_path)
    assert 'Low priority' in html
    assert 'id="ancor-data"' in html
    assert 'id="treeContainer"' in html
    assert 'id="detailPane"' in html


def test_request_transition_waits_for_confirmed_stop(tmp_path):
    store = Store(tmp_path / 'requests.db')
    req = _create_req(store)
    goals = GoalStore(store)
    from test_goals import _repair_spec
    goals.spawn_goal(_repair_spec(req, 'pending'))
    goals.set_process('pending', 98765)
    proposal = store.propose_change(req['id'], [{'op': 'cancel', 'reason': 'stop'}],
        actor='default', source={'kind': 'interactor_proposal', 'input': 'stop'},
        base={'generation': req['generation'], 'control_version': req['control_version']})
    store.commit_change(proposal['id'], 'cancel-confirm')
    result = advance_request(store, goals, req['id'], process_killer=lambda _: False)
    assert result['outcome'] == 'blocked'
    assert result['target_status'] == 'cancelled' and result['status'] == 'active'
    assert goals.get_goal('pending')['pid'] == 98765
    result = advance_request(store, GoalStore(Store(store.path)), req['id'], process_killer=lambda _: True)
    assert result['outcome'] == 'completed' and result['status'] == 'cancelled'


def test_stalled_active_request_warns_on_ack_and_emits_stalled_event_with_cooldown(tmp_path, monkeypatch):
    now = [10000.0]
    store = Store(tmp_path / 'requests.db')
    req = _create_req(store)
    config = tmp_path / 'config.yaml'
    config.write_text('{}')
    core = AncorCore(load_config(config, store_path_override=store.path))
    pending_ids = [e['id'] for e in store.pending_events()]
    ack_res = core.event_ack(pending_ids)
    assert ack_res['acked'] == pending_ids
    assert len(ack_res.get('stalled_requests', [])) == 1
    assert ack_res['stalled_requests'][0]['request_id'] == req['id']

    # Daemon.scan() emits request.stalled once and respects cooldown
    host = daemon_for(store, clock=lambda: now[0])
    host.scan()
    assert host.last_stalled == [req['id']]
    stalled_events = [e for e in store.pending_events() if e['kind'] == 'request.stalled']
    assert len(stalled_events) == 1

    # Ack stalled event without spawning -> within cooldown, scan does not spam
    store.ack_events([e['id'] for e in stalled_events])
    now[0] += 60.0
    host.scan()
    assert host.last_stalled == []

    # After cooldown expires, scan re-emits request.stalled
    now[0] += STALLED_COOLDOWN_SECONDS
    host.scan()
    assert host.last_stalled == [req['id']]


def test_shared_execution_tools_have_matching_schemas():
    from collections import defaultdict
    from ancor.tool_surface import build_surface

    class _Dummy(dict):
        def __getitem__(self, k):
            return lambda args: None

    by_name = defaultdict(dict)
    for role in ('root', 'goal', 'judge'):
        defs, _ = build_surface(role=role, methods=_Dummy(), change_properties={})
        for name, (_desc, props, req) in defs.items():
            by_name[name][role] = (sorted(props.keys()), sorted(req))
    for name, role_schemas in by_name.items():
        if len(role_schemas) > 1:
            unique = {tuple(tuple(x) for x in v) for v in role_schemas.values()}
            assert len(unique) == 1, f'Schema mismatch across roles for {name}: {role_schemas}'


def test_stalled_detection_handles_early_vs_blocking_open_questions(tmp_path):
    from test_goals import _repair_spec
    now = [20000.0]
    store = Store(tmp_path / 'requests.db')
    req = _create_req(store)
    store.ack_events([e['id'] for e in store.pending_events()])
    host = daemon_for(store, clock=lambda: now[0])

    # Case 1: Early open question created BEFORE a parallel goal stops -> one-shot request.stalled
    store.create_question(req['id'], identifier='q-early', body='Early check?', reason='early', actor='root')
    host.goals.spawn_goal(_repair_spec(req, 'g_early'))
    # Ensure goal terminal update timestamp is strictly newer than question created_at
    with store._transaction() as db:
        q_ts = db.execute('SELECT created_at FROM questions WHERE id=?', ('q-early',)).fetchone()['created_at']
    host.goals.report_result('g_early', {'request_generation': 1, 'status': 'blocked', 'summary': 'hit issue', 'open_issues': ['transient']})
    with store._transaction() as db:
        db.execute('UPDATE active_goals SET updated_at=? WHERE goal_id=?', (q_ts + 10.0, 'g_early'))
    store.ack_events([e['id'] for e in store.pending_events()])

    host.scan()
    assert host.last_stalled == [req['id']]
    stalled_evs = [e for e in store.pending_events() if e['kind'] == 'request.stalled']
    assert len(stalled_evs) == 1
    assert stalled_evs[0]['payload']['reason'] == 'active_request_goals_stopped_with_earlier_open_question'

    # Root inspects and acks without spawning -> stays quiet even after cooldown
    store.ack_events([e['id'] for e in stalled_evs])
    now[0] += STALLED_COOLDOWN_SECONDS * 2
    host.scan()
    assert host.last_stalled == []

    # Case 2: Blocking question created AFTER the goal stopped -> never emits request.stalled
    req2 = _create_req(store)
    store.ack_events([e['id'] for e in store.pending_events()])
    host.goals.spawn_goal(_repair_spec(req2, 'g_blk'))
    host.goals.report_result('g_blk', {'request_generation': 1, 'status': 'blocked', 'summary': 'blocked', 'open_issues': ['need human']})
    store.ack_events([e['id'] for e in store.pending_events()])
    store.create_question(req2['id'], identifier='q-after', body='Need input', reason='blocked', actor='root')
    with store._transaction() as db:
        g_ts = db.execute('SELECT updated_at FROM active_goals WHERE goal_id=?', ('g_blk',)).fetchone()['updated_at']
        db.execute('UPDATE questions SET created_at=? WHERE id=?', (g_ts + 10.0, 'q-after'))

    host.scan()
    assert host.last_stalled == []
