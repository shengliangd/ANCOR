"""Tests for max_compactions_per_session=2 and explicit handoff session rotation on main."""
from __future__ import annotations

import json
import sqlite3
import sys

import pytest

from ancor.goals import GoalStore, init_goal_tables, validate_handoff
from ancor.store import Store
from ancor.tool_surface import build_surface
from ancor.watcher import (
    GoalRunner,
    default_goal_command,
    inspect_hermes_session_compactions,
    strip_archive_list_from_summary,
)


def _make_goal(tmp_path, *, goal_id='g_rot'):
    now = [1000.0]
    store = Store(tmp_path / 'requirements.db')
    prop = store.propose_change(
        None,
        [{'op': 'create', 'title': 'Rotation test', 'fields': {'outcome': ['Test rotation']}}],
        actor='default',
        source={'kind': 'interactor_proposal', 'input': 'test rotation'},
    )
    rid = store.commit_change(prop['id'], 'confirm-1')['request_id']
    req = {'id': rid, 'generation': 1}
    goals = GoalStore(store, clock=lambda: now[0])
    goal = goals.spawn_goal({
        'goal_id': goal_id,
        'request_ref': req,
        'objective': 'Run long experiment',
        'done_criteria': 'Report verified metrics',
        'budget': {'limits': {'gpu': 1}},
    })
    return store, goals, req, goal, now


def _seed_hermes_state_db(db_path, session_id: str, summaries: list[str]):
    conn = sqlite3.connect(db_path)
    conn.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            _compressed_summary INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        )
    ''')
    for idx, text in enumerate(summaries):
        active = 1 if idx == len(summaries) - 1 else 0
        conn.execute(
            'INSERT INTO messages(session_id, role, content, _compressed_summary, active) VALUES (?, ?, ?, 1, ?)',
            (session_id, 'user', text, active),
        )
    conn.commit()
    conn.close()


def test_validate_handoff_rules():
    ok = validate_handoff({
        'verified_progress': ['step 1 done', 'step 2 verified'],
        'next_step': 'launch eval',
        'dead_ends': ['lr=1e-2 diverged'],
        'artifact_refs': ['/tmp/run1/metrics.json'],
    })
    assert ok['next_step'] == 'launch eval'
    assert ok['dead_ends'] == ['lr=1e-2 diverged']

    with pytest.raises(ValueError):
        validate_handoff({'verified_progress': 'done'})  # missing next_step
    with pytest.raises(ValueError):
        validate_handoff({'verified_progress': 'done', 'next_step': 'go', 'unknown': 1})
    with pytest.raises(ValueError):
        validate_handoff({'verified_progress': 'x' * 5000, 'next_step': 'go'})


def test_strip_archive_list_from_summary_removes_bloated_paths():
    bloated_paths = '\n'.join(
        f'- /mnt/nas/user/.hermes/cache/pruned/local-abc_20261130T040000Z_terminal_{i:08x}.json'
        for i in range(1500)
    )
    raw = (
        '[CONTEXT COMPACTION — REFERENCE ONLY]\n\n'
        '## Goal\nFinish 3D coding benchmark.\n\n'
        '## Active State\nTraining job running on GPU 0.\n\n'
        'Archived tool output (exact originals; read_file a path to recover one):\n'
        f'{bloated_paths}\n\n'
        '## Skill Safety Rule\nReload pruned skills if needed.\n'
    )
    cleaned = strip_archive_list_from_summary(raw)
    assert 'Finish 3D coding benchmark.' in cleaned
    assert 'Training job running on GPU 0.' in cleaned
    assert 'Archived tool output' not in cleaned
    assert 'cache/pruned/' not in cleaned
    assert '## Skill Safety Rule' in cleaned
    assert len(cleaned) < 500


def test_explicit_handoff_rotates_session_without_failure_penalty(tmp_path):
    _, goals, req, _, _ = _make_goal(tmp_path)
    goals.bind_session('g_rot', 'sess-old-1')

    res = goals.handoff_goal('g_rot', handoff={
        'verified_progress': 'Prepared dataset and verified checksums',
        'next_step': 'Run training script train.py',
        'artifact_refs': ['/work/data.parquet'],
    })
    assert res['handoff_requested'] is True

    # Exiting cleanly after handoff_goal must NOT record a run failure.
    after_finish = goals.finish_run('g_rot', [], error=None, interrupted=False)
    assert after_finish['status'] == 'running'
    assert after_finish['needs_wake'] is True
    assert after_finish['handoff_requested'] is True

    launched = []

    def fake_cmd(profile, session_id, prompt, *, resume, model_args=()):
        launched.append({'session_id': session_id, 'resume': resume, 'prompt': prompt})
        default_cmd = default_goal_command(profile, session_id, prompt, resume=resume, model_args=model_args)
        launched[-1]['default_cmd'] = default_cmd
        return [
            sys.executable, '-c',
            'import json; print(json.dumps({"type": "system", "session_id": "sess-fresh-2"}))',
        ]

    runner = GoalRunner(goals, command_builder=fake_cmd, state_db_path=tmp_path / 'missing_state.db')
    rc = runner.run_goal_sync('g_rot')
    assert rc == 0
    assert len(launched) == 1
    assert launched[0]['resume'] is False
    assert launched[0]['session_id'] == ''

    # Fresh session title must advance to -s1 so `-c <title> --create-if-missing` never reopens old session.
    packet = json.loads(launched[0]['prompt'].split('\n', 1)[1])
    assert packet['session_title'] == f"ancor-{req['id']}-g_rot-s1"
    assert packet['session_rotated'] == {'reason': 'explicit_handoff', 'shift': 1}
    assert packet['handoff']['next_step'] == 'Run training script train.py'
    assert '-c' in launched[0]['default_cmd']
    assert f"ancor-{req['id']}-g_rot-s1" in launched[0]['default_cmd']
    assert '--resume' not in launched[0]['default_cmd']

    updated = goals.get_goal('g_rot')
    assert updated['session_id'] == 'sess-fresh-2'
    assert updated['session_shift'] == 1
    assert updated['handoff_requested'] is False


def test_compaction_limit_reads_hermes_state_db_and_rotates_with_clean_summary(tmp_path):
    _, goals, req, _, _ = _make_goal(tmp_path)
    state_db = tmp_path / 'hermes_state.db'
    goals.bind_session('g_rot', 'sess-bloated')

    # 1 compaction (< limit 2): should reuse existing session
    _seed_hermes_state_db(state_db, 'sess-bloated', ['## Goal\nFirst summary'])
    count, cleaned = inspect_hermes_session_compactions(state_db, 'sess-bloated')
    assert count == 1
    assert 'First summary' in (cleaned or '')

    launched = []

    def fake_cmd(profile, session_id, prompt, *, resume, model_args=()):
        launched.append({'session_id': session_id, 'resume': resume, 'prompt': prompt})
        new_sid = session_id or 'sess-rotated-new'
        return [
            sys.executable, '-c',
            f'import json; print(json.dumps({{"type": "system", "session_id": "{new_sid}"}}))',
        ]

    runner = GoalRunner(goals, command_builder=fake_cmd, max_compactions_per_session=2, state_db_path=state_db)
    runner.run_goal_sync('g_rot')
    assert launched[-1]['resume'] is True
    assert launched[-1]['session_id'] == 'sess-bloated'
    assert goals.get_goal('g_rot')['session_compactions'] == 1
    assert goals.get_goal('g_rot')['session_shift'] == 0

    # Add 2nd compaction with bloated Archived tool output -> reaches limit 2 -> must rotate!
    bloated = (
        '## Goal\nKeep optimizing model.\n## Active State\nBest checkpoint at /work/ckpt_5.pt.\n\n'
        'Archived tool output (exact originals; read_file a path to recover one):\n'
        + '\n'.join(f'- /mnt/nas/.hermes/cache/pruned/sess-bloated_{i}.json' for i in range(200))
    )
    _seed_hermes_state_db(state_db, 'sess-bloated', [bloated])
    # Mark ready to wake again
    goals.signal_goal('g_rot', 'steer', {'message': 'continue'})

    runner.run_goal_sync('g_rot')
    assert launched[-1]['resume'] is False
    assert launched[-1]['session_id'] == ''
    packet = json.loads(launched[-1]['prompt'].split('\n', 1)[1])
    assert packet['session_title'] == f"ancor-{req['id']}-g_rot-s1"
    assert packet['session_rotated'] == {'reason': 'compaction_limit', 'shift': 1}
    assert 'Best checkpoint at /work/ckpt_5.pt.' in packet['prior_session_summary']
    assert 'Archived tool output' not in packet['prior_session_summary']
    assert 'cache/pruned/' not in packet['prior_session_summary']

    rotated = goals.get_goal('g_rot')
    assert rotated['session_id'] == 'sess-rotated-new'
    assert rotated['session_shift'] == 1
    assert rotated['session_compactions'] == 0


def test_consumed_handoff_is_not_reused_as_stale_on_later_compaction_rotation(tmp_path):
    """Shift 0 explicit handoff must not shadow Shift 1's clean summary when Shift 1 rotates on compaction."""
    _, goals, _, _, _ = _make_goal(tmp_path)
    state_db = tmp_path / 'hermes_state.db'
    goals.bind_session('g_rot', 'sess-0')
    goals.handoff_goal('g_rot', handoff={
        'verified_progress': 'Shift 0 done',
        'next_step': 'Start Shift 1',
    })

    launched = []
    next_sids = ['sess-1', 'sess-2']

    def fake_cmd(profile, session_id, prompt, *, resume, model_args=()):
        launched.append({'resume': resume, 'prompt': prompt})
        sid = session_id or next_sids.pop(0)
        return [sys.executable, '-c', f'import json; print(json.dumps({{"type": "system", "session_id": "{sid}"}}))']

    runner = GoalRunner(goals, command_builder=fake_cmd, max_compactions_per_session=2, state_db_path=state_db)
    # Shift 0 -> Shift 1 via explicit handoff
    runner.run_goal_sync('g_rot')
    p1 = json.loads(launched[-1]['prompt'].split('\n', 1)[1])
    assert p1['handoff']['next_step'] == 'Start Shift 1'
    # Once sess-1 bound, handoff_json must be cleared so it cannot go stale.
    assert goals.get_goal('g_rot')['handoff'] is None

    # Shift 1 compacts twice without writing a new handoff -> Shift 2 must get Shift 1's summary.
    _seed_hermes_state_db(state_db, 'sess-1', ['## Goal\nShift 1 first', '## Goal\nShift 1 finished step 5'])
    goals.signal_goal('g_rot', 'steer', {'message': 'next'})
    runner.run_goal_sync('g_rot')
    p2 = json.loads(launched[-1]['prompt'].split('\n', 1)[1])
    assert 'handoff' not in p2
    assert 'Shift 1 finished step 5' in p2['prior_session_summary']
    assert p2['session_rotated'] == {'reason': 'compaction_limit', 'shift': 2}


def test_wait_goal_handoff_used_on_compaction_rotation(tmp_path):
    _, goals, _, _, _ = _make_goal(tmp_path)
    state_db = tmp_path / 'hermes_state.db'
    goals.bind_session('g_rot', 'sess-w')
    _seed_hermes_state_db(state_db, 'sess-w', ['## Goal\nsum1', '## Goal\nsum2'])

    res = goals.wait_goal(
        'g_rot',
        wake_after_seconds=60,
        reason='job running',
        handoff={'verified_progress': 'Job submitted', 'next_step': 'Collect job output'},
    )
    assert res['handoff_saved'] is True
    goals.signal_goal('g_rot', 'steer', {'message': 'job done'})

    launched = []

    def fake_cmd(profile, session_id, prompt, *, resume, model_args=()):
        launched.append({'resume': resume, 'prompt': prompt})
        return [sys.executable, '-c', 'import json; print(json.dumps({"type": "system", "session_id": "sess-w2"}))']

    runner = GoalRunner(goals, command_builder=fake_cmd, max_compactions_per_session=2, state_db_path=state_db)
    runner.run_goal_sync('g_rot')
    assert launched[0]['resume'] is False
    packet = json.loads(launched[0]['prompt'].split('\n', 1)[1])
    assert packet['handoff']['next_step'] == 'Collect job output'
    assert 'prior_session_summary' not in packet


def test_goal_handoff_tool_surface_role_gating():
    dummy = lambda _args: {}
    methods = {k: dummy for k in (
        'goal_read_request', 'goal_self', 'goal_spawn', 'goal_signal', 'goal_pause',
        'goal_resume', 'goal_stop', 'goal_report', 'goal_wait', 'goal_handoff',
        'goal_update_budget', 'resource_acquire', 'resource_release',
        'judge_read_request', 'judge_verdict',
        'get_context', 'visualize', 'change', 'question', 'notify', 'note',
        'advance', 'complete', 'goal_list', 'goal_get', 'cluster_status',
        'delivery_submit', 'get_events', 'ack_events',
    )}
    goal_defs, _ = build_surface(role='goal', methods=methods, change_properties={})
    root_defs, _ = build_surface(role='root', methods=methods, change_properties={})
    judge_defs, _ = build_surface(role='judge', methods=methods, change_properties={})
    assert 'ancor_goal_handoff' in goal_defs
    assert 'handoff' in goal_defs['ancor_goal_wait'][1]
    assert 'ancor_goal_handoff' not in root_defs
    assert 'ancor_goal_handoff' not in judge_defs


def test_init_goal_tables_migrates_legacy_active_goals_schema(tmp_path):
    db_path = tmp_path / 'legacy.db'
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute('''
        CREATE TABLE active_goals (
            goal_id TEXT PRIMARY KEY,
            parent_goal_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            objective TEXT NOT NULL,
            done_criteria TEXT NOT NULL,
            scope TEXT NOT NULL,
            budget TEXT NOT NULL,
            session_id TEXT NOT NULL,
            pid INTEGER,
            external_job_ids TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            paused_by_ancestor TEXT,
            needs_wake INTEGER NOT NULL DEFAULT 1,
            pending_signals TEXT NOT NULL DEFAULT '[]',
            result_json TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            deadline_at REAL,
            category TEXT,
            observed_models TEXT NOT NULL DEFAULT '[]'
        )
    ''')
    init_goal_tables(conn)
    cols = {row['name'] for row in conn.execute('PRAGMA table_info(active_goals)').fetchall()}
    assert {'handoff_json', 'handoff_requested', 'session_compactions', 'session_shift'} <= cols
    conn.close()
