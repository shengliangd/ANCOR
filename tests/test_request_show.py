"""Tests for compact `request show` progress view and deduplicated `goal get`."""
from __future__ import annotations

import json
import subprocess
import sys

from ancor.config import AncorConfig
from ancor.core_api import AncorCore


def _make_core(tmp_path) -> AncorCore:
    cfg = AncorConfig(
        config_path=None,
        store_path=tmp_path / 'requests.db',
        cluster_state_path=tmp_path / 'cluster.json',
        memory_dir=tmp_path / 'memory',
    )
    return AncorCore(cfg)


def test_request_show_compact_progress_and_goal_get_dedup(tmp_path):
    core = _make_core(tmp_path)
    created = core.request_create(
        title='Camera pose capability',
        fields={'outcome': ['Improve 4B camera pose accuracy']},
        input_text='Improve camera pose',
    )
    req_id = created['request_id']

    # Spawn two historical terminal goals with large budget constraints and one active goal with handoff.
    long_constraints = ['Very long constraint ' + ('x' * 200), 'Another long constraint ' + ('y' * 200)]
    for idx in (1, 2):
        gid = f'goal-hist-{idx}'
        core.goal_spawn({
            'goal_id': gid,
            'request_ref': {'id': req_id, 'generation': 1},
            'objective': f'Historical round {idx} objective',
            'done_criteria': 'done',
            'scope': {'readable_requests': [req_id]},
            'budget': {'limits': {'gpu': 2}, 'allowed': {}, 'constraints': long_constraints},
        })
        core.goal_report(gid, {
            'request_generation': 1,
            'status': 'completed',
            'summary': f'Round {idx} finished with median error {10 - idx} deg.',
            'artifacts': [{'path': f'/tmp/r{idx}.json', 'desc': f'round {idx} result'}],
            'metrics': {},
            'open_issues': [],
        })

    core.goal_spawn({
        'goal_id': 'goal-active-3',
        'request_ref': {'id': req_id, 'generation': 1},
        'objective': 'Active round 3 training',
        'done_criteria': 'done',
        'scope': {'readable_requests': [req_id]},
        'budget': {'limits': {'gpu': 2}, 'allowed': {}, 'constraints': long_constraints},
    })
    core.goal_handoff(
        'goal-active-3',
        handoff={
            'verified_progress': ['training at 3466/4000, ~3h remaining'],
            'dead_ends': ['do not restart'],
            'next_step': 'Wait for step 4000 and summarize eval',
            'artifact_refs': ['logs/train.log'],
        },
        checklist=[{'id': 'c1', 'item': 'Finish training', 'status': 'in_progress'}],
    )
    core.note_add(req_id, 'Latest note about round 3', actor='root')

    show = core.request_show(req_id, recent_goal_limit=1)
    assert show['request']['id'] == req_id
    assert show['counts']['goals'] == {'total': 3, 'active': 1, 'terminal': 2}

    assert show['active_goals']['count'] == 1
    active = show['active_goals']['items'][0]
    assert active['goal_id'] == 'goal-active-3'
    assert active['budget_limits'] == {'gpu': 2}
    assert 'budget' not in active
    assert active['handoff']['verified_progress'] == ['training at 3466/4000, ~3h remaining']
    assert active['handoff']['next_step'] == 'Wait for step 4000 and summarize eval'
    assert active['checklist'][0]['id'] == 'c1'

    assert show['recent_goals']['count'] == 2
    assert show['recent_goals']['returned'] == 1
    assert show['recent_goals']['truncated'] is True
    recent = show['recent_goals']['items'][0]
    assert recent['goal_id'] == 'goal-hist-2'
    assert 'median error 8 deg' in recent['result_summary']
    assert 'budget' not in recent

    assert show['recent_notes']['count'] == 1
    assert 'Latest note about round 3' in show['recent_notes']['items'][0]['body_preview']

    # goal_get and goal_list omit raw *_json string duplicates while keeping structured fields.
    detail = core.goal_get('goal-active-3')
    for redundant in ('handoff_json', 'checklist_json', 'result_json'):
        assert redundant not in detail['goal']
    assert detail['goal']['handoff']['verified_progress'] == ['training at 3466/4000, ~3h remaining']
    assert detail['goal']['checklist'][0]['id'] == 'c1'

    listed = core.goal_list(request_id=req_id, include_terminal=True)
    for item in listed['items']:
        for redundant in ('handoff_json', 'checklist_json', 'result_json'):
            assert redundant not in item


def test_cli_request_show_subcommand(tmp_path):
    core = _make_core(tmp_path)
    created = core.request_create(
        title='CLI show test',
        fields={'outcome': ['Verify CLI show output']},
        input_text='Verify CLI show',
    )
    short_id = created['request_id'][:8]

    proc = subprocess.run(
        [sys.executable, '-m', 'ancor.cli.main', '--db', str(tmp_path / 'requests.db'),
         'core', 'request', 'show', short_id],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload['request']['short_id'] == short_id
    assert 'active_goals' in payload
    assert 'recent_goals' in payload
    assert 'recent_notifications' in payload
    assert 'recent_notes' in payload


def test_mcp_roles_share_readonly_progress_surface(tmp_path):
    from ancor.mcp_server import build_role_tools

    core = _make_core(tmp_path)
    created = core.request_create(
        title='Unified MCP surface test',
        fields={'outcome': ['Verify unified read surface']},
        input_text='Verify unified surface',
    )
    req_id = created['request_id']
    short_id = req_id[:8]
    core.goal_spawn({
        'goal_id': 'goal-mcp-1',
        'request_ref': {'id': req_id, 'generation': 1},
        'objective': 'Run step',
        'done_criteria': 'done',
        'scope': {'readable_requests': [req_id]},
        'budget': {'limits': {'gpu': 1}, 'allowed': {}, 'constraints': []},
    })
    note = core.note_add(req_id, 'Working note for MCP test', actor='root')

    expected_shared = {
        'ancor_request_show',
        'ancor_goal_list',
        'ancor_goal_get',
        'ancor_note_list',
        'ancor_note_get',
        'ancor_cluster_status',
    }
    for role in ('interactor', 'web_interactor', 'root'):
        defs, handlers = build_role_tools(core, role=role)
        assert expected_shared.issubset(set(defs))
        shown = handlers['request_show']({'request_id': short_id})
        assert shown['request']['id'] == req_id
        assert shown['active_goals']['count'] == 1
        assert shown['recent_notes']['count'] == 1
        got_goal = handlers['goal_get']({'goal_id': 'goal-mcp-1'})
        assert got_goal['goal']['goal_id'] == 'goal-mcp-1'
        assert 'handoff_json' not in got_goal['goal']
        got_note = handlers['note_get']({'request_id': short_id, 'note_id': note['id']})
        assert got_note['body'] == 'Working note for MCP test'
        # Interactors must remain read-only for notes/goals (no mutation tools leaked).
        if role in {'interactor', 'web_interactor'}:
            assert 'ancor_note_add' not in defs
            assert 'ancor_goal_spawn' not in defs

