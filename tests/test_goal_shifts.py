"""Tests for simplified Shift-Based Goal Execution (max_compactions_per_session=2 + explicit handoff)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import stat
import sys

from fastapi.testclient import TestClient
import pytest

from ancor.backends import AgyBackend, BackendRouter, CodexBackend, DshBackend, HermesBackend
from ancor.cli.main import main as cli_main
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.goals import HANDOFF_MAX_BYTES, validate_checklist, validate_handoff
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.serve_app import create_serve_app
from ancor.watcher import GoalRunner, SessionRotationPolicy, decide_session_reuse


def test_decide_session_reuse_simple_rules():
    policy = SessionRotationPolicy(max_compactions_per_session=2, max_shifts_per_goal=20)
    base_goal = {
        'session_id': 'sess-1',
        'backend': 'codex',
        'session_compactions': 0,
        'handoff_requested': False,
    }

    # Normal wake with 0 or 1 compactions -> reuse
    assert decide_session_reuse(base_goal, policy, selected_backend='codex') == (True, None)
    assert decide_session_reuse({**base_goal, 'session_compactions': 1}, policy, selected_backend='codex') == (True, None)

    # 1. first_run
    assert decide_session_reuse({**base_goal, 'session_id': ''}, policy) == (False, 'first_run')
    # 2. agent_handoff
    assert decide_session_reuse({**base_goal, 'handoff_requested': True}, policy) == (False, 'agent_handoff')
    # 3. backend_fallback
    assert decide_session_reuse(base_goal, policy, selected_backend='hermes') == (False, 'backend_fallback')
    # 4. compaction_limit (N=2)
    assert decide_session_reuse({**base_goal, 'session_compactions': 2}, policy, selected_backend='codex') == (False, 'compaction_limit')


def test_backend_compaction_event_parsing():
    assert CodexBackend(name='codex', command='codex').parse_output_line(
        json.dumps({'type': 'context_compacted'})
    ).kind == 'compaction'
    assert HermesBackend(name='hermes', command='hermes').parse_output_line(
        json.dumps({'type': 'session.compacted'})
    ).kind == 'compaction'
    assert AgyBackend(name='agy', command='agy').parse_output_line(
        json.dumps({'event': 'step_update', 'step_update': {'step_type': 'compaction'}})
    ).kind == 'compaction'
    assert DshBackend(name='dsh', command='dsh').parse_output_line(
        json.dumps({'type': 'compaction'})
    ).kind == 'compaction'


def test_handoff_size_limit_and_checklist_validation():
    h = validate_handoff({
        'verified_progress': ['step 1 passed'],
        'dead_ends': ['do not use /tmp'],
        'next_step': 'run eval on full dev set',
        'artifact_refs': ['/work/out.json'],
    }, now=100.0, shift_seq=2)
    assert h['shift_seq'] == 2
    assert h['dead_ends'] == ['do not use /tmp']

    with pytest.raises(ValueError, match=f'{HANDOFF_MAX_BYTES} byte limit'):
        validate_handoff({'verified_progress': ['x' * 3100], 'next_step': 'too big'}, now=100.0)

    cl = validate_checklist([
        {'id': 'c1', 'item': 'Prepare data', 'status': 'done', 'evidence': '12 files clean'},
        {'id': 'c2', 'item': 'Run eval', 'status': 'pending', 'verify_hint': 'check accuracy > 0.9'},
    ])
    assert len(cl) == 2 and cl[0]['status'] == 'done'


def test_compaction_count_reuses_at_1_and_rotates_at_2(tmp_path):
    repo_root = str(Path(__file__).resolve().parents[1])
    db = tmp_path / 'requests.db'
    cfg_path = tmp_path / 'config.yaml'
    seen = tmp_path / 'seen.jsonl'

    # Shift 1: emits 1 compaction + parks in wait -> next wake REUSES session.
    # Shift 2: emits 1 more compaction (total=2) + parks in wait -> next wake ROTATES (compaction_limit).
    # Shift 3: fresh session (no 'resume' in argv) -> completes.
    fake_cli = tmp_path / 'fake_compact_cli.py'
    fake_cli.write_text(
        f'''#!{sys.executable}
import json, os, sys
sys.path.insert(0, {repo_root!r})
from ancor.config import load_config
from ancor.core_api import AncorCore

with open({str(seen)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:-1], "prompt": sys.argv[-1]}}) + "\\n")

core = AncorCore(load_config(store_path_override=os.environ["ANCOR_STORE_PATH"]))
gid = os.environ["GOAL_ID"]
shifts = core.goal_store.list_shifts(gid)
seq = len(shifts)
if seq == 1:
    print(json.dumps({{"type": "thread.started", "thread_id": "sess-A"}}), flush=True)
    print(json.dumps({{"type": "context_compacted"}}), flush=True)
    core.goal_wait(gid, wake_after_seconds=1, reason="step1", handoff={{"verified_progress": ["p1"], "next_step": "p2"}})
elif seq == 2:
    print(json.dumps({{"type": "context_compacted"}}), flush=True)
    core.goal_wait(gid, wake_after_seconds=1, reason="step2", handoff={{"verified_progress": ["p1", "p2"], "next_step": "p3"}})
else:
    print(json.dumps({{"type": "thread.started", "thread_id": "sess-B"}}), flush=True)
    core.goal_report(gid, {{"request_generation": 1, "status": "completed", "summary": "done on fresh shift"}})
''',
        encoding='utf-8',
    )
    fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IEXEC)

    cfg_path.write_text(
        f'''
store_path: {db}
default_backend: codex
max_compactions_per_session: 2
max_shifts_per_goal: 20
backends:
  codex:
    adapter: codex
    command: {fake_cli}
categories:
  coding:
    backend: codex
    args: []
''',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    core = AncorCore(cfg)
    req_id = core.request_create(title='Compaction Test', fields={'outcome': ['rotate at 2 compactions']})['request']['id']
    gid = core.goal_spawn({
        'request_ref': {'id': req_id, 'generation': 1},
        'objective': 'Test compaction limit',
        'done_criteria': 'completed',
        'category': 'coding',
    })['goal_id']

    runner = GoalRunner(
        core.goal_store,
        backend_router=BackendRouter(cfg),
        rotation_policy=SessionRotationPolicy(max_compactions_per_session=2, max_shifts_per_goal=20),
    )

    # Shift 1: first_run, 1 compaction -> waiting_external
    assert asyncio.run(runner.run_goal(gid)) == 0
    g1 = core.goal_store.get_goal(gid)
    assert g1['session_id'] == 'sess-A' and g1['session_compactions'] == 1

    # Wake for Shift 2: compactions=1 < 2 -> REUSES sess-A, then hits compaction #2
    with core.store._transaction() as db_conn:
        db_conn.execute("UPDATE active_goals SET status='running', needs_wake=1 WHERE goal_id=?", (gid,))
    assert asyncio.run(runner.run_goal(gid)) == 0
    g2 = core.goal_store.get_goal(gid)
    assert g2['session_id'] == 'sess-A' and g2['session_compactions'] == 2

    # Wake for Shift 3: compactions=2 >= 2 -> ROTATES with rotation_reason='compaction_limit'
    with core.store._transaction() as db_conn:
        db_conn.execute("UPDATE active_goals SET status='running', needs_wake=1 WHERE goal_id=?", (gid,))
    assert asyncio.run(runner.run_goal(gid)) == 0
    g3 = core.goal_store.get_goal(gid)
    assert g3['status'] == 'completed'
    assert g3['session_id'] == 'sess-B'
    assert g3['session_compactions'] == 0

    shifts = core.goal_store.list_shifts(gid)
    assert [(s['shift_seq'], s['reused_session'], s['rotation_reason']) for s in shifts] == [
        (1, False, 'first_run'),
        (2, True, None),
        (3, False, 'compaction_limit'),
    ]
    logs = [json.loads(line) for line in seen.read_text(encoding='utf-8').splitlines()]
    assert 'resume' not in logs[0]['argv']
    assert 'resume' in logs[1]['argv']
    assert 'resume' not in logs[2]['argv']
    assert '"rotation_reason":"compaction_limit"' in logs[2]['prompt']


def test_handoff_dashboard_cli_and_anti_loop(tmp_path, capsys):
    cfg = load_config(store_path_override=tmp_path / 'requests.db')
    core = AncorCore(cfg)
    req_id = core.request_create(title='Guard Test', fields={'outcome': ['test guards']})['request']['id']
    gid = core.goal_spawn({
        'request_ref': {'id': req_id, 'generation': 1},
        'objective': 'Test wait & handoff guards',
        'done_criteria': 'done',
    })['goal_id']

    # MCP ancor_goal_wait persists handoff & checklist atomically
    goal_defs, goal_handlers = build_role_tools(core, role='goal', goal_id=gid)
    assert 'ancor_goal_handoff' in goal_defs
    wres = json.loads(execute_role_tool(goal_defs, goal_handlers, 'ancor_goal_wait', {
        'wake_after_seconds': 60,
        'reason': 'waiting for job',
        'handoff': {'verified_progress': ['job submitted'], 'next_step': 'check job'},
        'checklist': [{'id': 'j1', 'item': 'submit', 'status': 'done'}],
    }))
    assert wres['status'] == 'waiting_external'
    assert wres['handoff']['next_step'] == 'check job'

    # Anti-loop guard: 3 consecutive stagnant agent_handoffs transition goal to blocked
    gid2 = core.goal_spawn({
        'request_ref': {'id': req_id, 'generation': 1},
        'objective': 'Looping goal',
        'done_criteria': 'done',
    })['goal_id']
    same_handoff = {'verified_progress': ['stuck at step 1'], 'next_step': 'retry step 1'}
    s1 = core.goal_store.start_shift(gid2, backend='codex', backend_args=[], session_id='', reused_session=False, rotation_reason='first_run')
    core.goal_store.handoff_goal(gid2, handoff=same_handoff)
    core.goal_store.finish_shift(s1['id'], goal_id=gid2, exit_code=0, outcome='handoff')
    s2 = core.goal_store.start_shift(gid2, backend='codex', backend_args=[], session_id='', reused_session=False, rotation_reason='agent_handoff')
    core.goal_store.handoff_goal(gid2, handoff=same_handoff)
    core.goal_store.finish_shift(s2['id'], goal_id=gid2, exit_code=0, outcome='handoff')
    s3 = core.goal_store.start_shift(gid2, backend='codex', backend_args=[], session_id='', reused_session=False, rotation_reason='agent_handoff')
    guard_res = core.goal_store.handoff_goal(gid2, handoff=same_handoff)
    assert guard_res['status'] == 'blocked'
    assert guard_res['blocked_by_guard'] == 'stagnant_handoff_loop'

    # Dashboard & CLI expose shifts and handoff
    app = create_serve_app(cfg)
    client = TestClient(app)
    resp = client.get(f'/goals/{gid2}')
    assert resp.status_code == 200
    assert len(resp.json()['shifts']) == 3
    assert resp.json()['handoff']['next_step'] == 'retry step 1'

    rc = cli_main(['--db', str(tmp_path / 'requests.db'), 'core', 'goal', 'shifts', gid2])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)['count'] == 3
