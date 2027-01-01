import asyncio
import os
import sys
from unittest.mock import patch

from ancor.config import load_config
from ancor.daemon import AncorDaemon
from test_config_and_backends import _write_config
from test_watcher_reconciler import _create_goal


def failing(message):
    return ([sys.executable, '-c', f'import sys; print({message!r}, file=sys.stderr); sys.exit(1)'],
            os.environ.copy(), [])


def test_judge_waits_and_resumes_without_spending_attempts(tmp_path):
    now = [100.]
    d = AncorDaemon(load_config(_write_config(tmp_path)), clock=lambda: now[0])
    d.router._clock = lambda: now[0]
    d.store.add_event('delivery.submitted', {'judge_packet': {'test': True}})
    backend = type(d.registry.get('codex'))
    with patch.object(backend, 'build_command', return_value=failing('Individual quota reached')) as launch:
        assert asyncio.run(d.dispatch_judges())
        assert d.router.is_backend_in_cooldown('codex')
        now[0] += 10
        assert asyncio.run(d.dispatch_judges())
        assert d.router.is_backend_in_cooldown('secondary')
        assert not asyncio.run(d.dispatch_judges())
        assert launch.call_count == 2
        with d.store._readonly() as db:
            assert db.execute('SELECT attempts FROM judge_deliveries').fetchone()[0] == 0
        now[0] += 590
        assert d.router.is_backend_in_cooldown('secondary')
        launch.return_value = failing('ordinary error')
        assert asyncio.run(d.dispatch_judges())
        with d.store._readonly() as db:
            assert db.execute('SELECT attempts FROM judge_deliveries').fetchone()[0] == 1
        assert not d.router.is_backend_in_cooldown('codex')
        for delay in (10, 20):
            now[0] += delay
            assert asyncio.run(d.dispatch_judges())
        assert not asyncio.run(d.dispatch_judges())
        assert sum(e['kind'] == 'judge.failed' for e in d.store.pending_events()) == 1


def test_judge_route_errors_are_bounded_per_delivery(tmp_path):
    now = [100.]
    d = AncorDaemon(load_config(_write_config(tmp_path)), clock=lambda: now[0])
    ids = {d.store.add_event('delivery.submitted', {'judge_packet': {'test': i}})['id'] for i in range(2)}
    with patch.object(d.router, 'resolve', side_effect=PermissionError('judge denied')), \
            patch.object(d, '_launch_judge_process') as launch:
        for delay in (0, 10, 20, 40):
            now[0] += delay
            assert asyncio.run(d.dispatch_judges()) == []
        launch.assert_not_called()
    failures = [e['payload'] for e in d.store.pending_events() if e['kind'] == 'judge.failed']
    assert len(failures) == len(ids)
    assert {f['delivery_event_id'] for f in failures} == ids
    assert all(f['attempts'] == 3 and 'judge denied' in f['reason'] for f in failures)


def test_backend_error_scans_past_generic_error():
    from ancor.model_routing import backend_error
    assert backend_error('HTTP 429 Too Many Requests\nERROR: process terminated')


def test_goal_wait_keeps_wake_and_shift_budget(tmp_path):
    store, _, _ = _create_goal(tmp_path, [1000.])
    d = AncorDaemon(load_config(_write_config(tmp_path)), store=store)
    with patch.object(type(d.registry.get('secondary')), 'build_command', return_value=failing('HTTP 429 Too Many Requests')) as launch:
        assert d.runner.run_goal_sync('g_watch') == 1
        before = d.goals.get_goal('g_watch')
        assert asyncio.run(d.runner.dispatch_ready()) == []
        assert d.runner.run_goal_sync('g_watch') == 0
        assert launch.call_count == 1
        assert before == d.goals.get_goal('g_watch')
        assert d.goals.goals_needing_wake()
        assert d.goals.enforce_shift_limit('g_watch', max_shifts_per_goal=1) is None


def test_root_backoff_does_not_increment_failures(tmp_path):
    d = AncorDaemon(load_config(_write_config(tmp_path)))
    c = d.coordinator
    event = d.store.add_event('test', {})
    c.snapshot = dict
    with patch.object(type(d.registry.get('secondary')), 'build_command', return_value=failing('503 Service Unavailable')) as launch:
        assert asyncio.run(c.tick()) == 'backoff'
        assert asyncio.run(c.tick()) == 'backoff'
        assert launch.call_count == 1
        assert c.failures == 0
        assert d._load_state()['event_retries'][str(event['id'])]['attempts'] == 0

def test_only_provider_errors_trigger_cooldown():
    from ancor.model_routing import backend_error
    assert backend_error('{"event":"result","result":{"status":"FAILED","error":"Individual quota reached"}}')
    assert backend_error('{"event":"error","message":"HTTP 429"}')
    assert backend_error('{"type":"turn.failed","error":{"message":"401 Unauthorized"}}')
    assert not backend_error('{"event":"result","result":{"status":"SUCCESS","response":"HTTP 429"}}')
    assert not backend_error('{"type":"item.completed","item":{"text":"HTTP 503"}}')
    assert not backend_error('ERROR: failed to parse rate limit config')
    assert not backend_error('ERROR: invalid argument')