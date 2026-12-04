"""A wake belongs to the next shift, not a failure of the parked shift."""
import pytest

from test_watcher_reconciler import _create_goal
from ancor.watcher import GoalWatcher


def _start(goals):
    return goals.start_shift('g_watch', backend='codex', backend_args=[],
                            session_id='test', reused_session=True, rotation_reason=None)


@pytest.mark.parametrize('wake', ['child', 'timer', 'signal'])
def test_parked_shift_can_exit_after_wake(tmp_path, wake):
    now = [1000.0]
    store, goals, goal = _create_goal(tmp_path, now)
    shift = _start(goals)
    goals.wait_goal('g_watch', wake_after_seconds=10, reason='external job')
    now[0] += 11
    if wake == 'child':
        goals.spawn_goal({
            'goal_id': 'child', 'request_ref': {'id': goal['request_id'], 'generation': 1},
            'objective': 'test', 'done_criteria': 'test',
            'scope': {'readable_requests': [goal['request_id']], 'can_ask_human': False},
            'budget': {'limits': {}, 'allowed': {}, 'constraints': []},
        }, caller_goal_id='g_watch')
        goals.report_result('child', {'goal_id': 'child', 'request_generation': 1,
                                     'status': 'completed', 'summary': 'done'})
    elif wake == 'timer':
        GoalWatcher(goals, clock=lambda: now[0]).poll()
    else:
        goals.signal_goal('g_watch', 'steer', {'message': 'continue'})
    before = goals.get_goal('g_watch')
    assert before['status'] == 'running' and before['needs_wake']
    after = goals.finish_run('g_watch', [], error=None)
    assert after['pending_signals'] == before['pending_signals']
    assert after['needs_wake']
    with store._transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM goal_run_failures').fetchone()[0] == 0
    goals.finish_shift(shift['id'], goal_id='g_watch', exit_code=0, outcome=after['status'])
    assert goals.list_shifts('g_watch')[-1]['outcome'] == 'waiting_external'

    # The old receipt must not excuse a later shift that forgets to report/wait.
    _start(goals)
    signals = goals.consume_signals('g_watch')
    goals.finish_run('g_watch', signals)
    with store._transaction() as db:
        assert db.execute('SELECT attempts FROM goal_run_failures').fetchone()[0] == 1


@pytest.mark.parametrize('error,interrupted', [('process exited with code 1', False), (None, True)])
def test_wait_receipt_does_not_hide_failed_exit(tmp_path, error, interrupted):
    now = [1000.0]
    store, goals, _ = _create_goal(tmp_path, now)
    _start(goals)
    goals.wait_goal('g_watch', wake_after_seconds=10)
    goals.signal_goal('g_watch', 'steer', {'message': 'continue'})
    goals.finish_run('g_watch', [], error=error, interrupted=interrupted)
    with store._transaction() as db:
        row = db.execute('SELECT error FROM goal_run_failures').fetchone()
    assert row[0] == (error or 'host interrupted execution')
