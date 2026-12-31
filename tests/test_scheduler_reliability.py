import asyncio
import sqlite3
import sys

from unittest import TestCase
from unittest.mock import patch

from ancor.host import find_stalled_active_requests
from test_watcher_reconciler import _create_goal


def test_watchdog_does_not_read_archived_payloads(tmp_path):
    store, goals, goal = _create_goal(tmp_path, [1000.])
    goals.report_result('g_watch', {'goal_id': 'g_watch', 'request_generation': 1,
                                    'status': 'completed', 'summary': 'done'})
    with store._transaction() as db:
        db.execute('UPDATE events SET acknowledged=1')
    with patch('ancor.goals._decode_goal', side_effect=AssertionError('decoded historical goal')):
        stalled = find_stalled_active_requests(store, goals)
    assert stalled[0]['request_id'] == goal['request_id']
    assert stalled[0]['latest_goal_updated_at'] == 1000.
    store.add_event('test', {'request_id': goal['request_id']})
    assert not find_stalled_active_requests(store, goals)


def test_pending_queue_has_index_for_unacknowledged_rows(tmp_path):
    store, _, _ = _create_goal(tmp_path, [1000.])
    with store._readonly() as db:
        plan = db.execute('EXPLAIN QUERY PLAN SELECT * FROM events WHERE acknowledged=0 ORDER BY id')
        assert any('INDEX' in row[3] for row in plan)


def test_daemon_owns_one_scan_per_tick(tmp_path):
    from ancor.daemon import AncorDaemon
    from ancor.config import load_config
    config = tmp_path / 'config.yaml'
    config.write_text('{}')
    daemon = AncorDaemon(load_config(config, store_path_override=tmp_path / 'requests.db'))
    calls = []
    with patch.object(daemon, '_scan', lambda: calls.append(True)):
        asyncio.run(daemon.run_once())
    assert calls == [True]


def test_exit_rolls_back_both_records_on_shift_failure(tmp_path):
    from ancor.watcher import GoalRunner, SessionRotationPolicy
    store, goals, _ = _create_goal(tmp_path, [1000.])
    with store._transaction() as db:
        db.execute("""CREATE TRIGGER fail_exit BEFORE UPDATE OF finished_at ON goal_shifts
                       BEGIN SELECT RAISE(ABORT, 'shift write failed'); END""")
    runner = GoalRunner(goals, command_builder=lambda *a, **kw: [sys.executable, '-c', 'raise SystemExit(1)'],
                        rotation_policy=SessionRotationPolicy())
    with TestCase().assertRaisesRegex(sqlite3.IntegrityError, 'shift write failed'):
        runner.run_goal_sync('g_watch')
    assert goals.get_goal('g_watch')['pid'] is not None
    with store._readonly() as db:
        assert not db.execute('SELECT * FROM goal_run_failures').fetchall()


def test_exit_retries_commit_without_relaunch(tmp_path):
    from ancor.watcher import GoalRunner, SessionRotationPolicy
    store, goals, _ = _create_goal(tmp_path, [1000.])
    finish = goals.finish_run
    calls = []

    def busy_once(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise sqlite3.OperationalError('database is locked')
        return finish(*args, **kwargs)

    runner = GoalRunner(goals, command_builder=lambda *a, **kw: [sys.executable, '-c', 'raise SystemExit(1)'],
                        rotation_policy=SessionRotationPolicy())
    with patch.object(goals, 'finish_run', busy_once):
        assert runner.run_goal_sync('g_watch') == 1
    shift, = goals.list_shifts('g_watch')
    assert shift['exit_code'] == 1 and shift['outcome'] == 'error'
    assert len(calls) == 2


def test_recover_orphan_only_after_owner_and_process_are_gone(tmp_path):
    from ancor.watcher import GoalReconciler
    now = [1000.]
    store, goals, _ = _create_goal(tmp_path, now)
    goals.start_shift('g_watch', backend='codex', backend_args=[], session_id='test',
                      reused_session=True, rotation_reason=None)
    goals.set_process('g_watch', 123)
    goals.report_result('g_watch', {'goal_id': 'g_watch', 'request_generation': 1,
                                    'status': 'completed', 'summary': 'done'})
    rec = GoalReconciler(goals, clock=lambda: now[0], pid_alive=lambda pid: True)
    rec.reconcile()
    rec.pid_alive = lambda pid: False
    rec.reconcile(managed_goal_ids=('g_watch',))
    assert goals.list_shifts('g_watch')[0]['finished_at'] is None
    now[0] += 60
    rec.reconcile()
    shift, = goals.list_shifts('g_watch')
    assert shift['finished_at'] == now[0] and shift['outcome'] == 'recovered_unknown'
    assert shift['exit_code'] is None
    assert goals.get_goal('g_watch')['status'] == 'completed'
    assert goals.get_goal('g_watch')['pid'] is None


def test_judge_renewal_survives_busy_off_loop(tmp_path):
    import threading
    from ancor.daemon import AncorDaemon
    from ancor.store import Store
    daemon = object.__new__(AncorDaemon)
    daemon.store = Store(tmp_path / 'requests.db')
    daemon.clock = lambda: 1000.
    with daemon.store._transaction() as db:
        db.execute('INSERT INTO judge_deliveries(event_id, attempts) VALUES(1, 1)')
    real_tx = daemon.store._transaction
    threads = []

    def busy_once():
        threads.append(threading.get_ident())
        if len(threads) == 1:
            raise sqlite3.OperationalError('database is locked')
        return real_tx()

    async def tick(_):
        if len(threads) >= 2:
            raise asyncio.CancelledError

    with patch.object(daemon.store, '_transaction', busy_once), patch.object(asyncio, 'sleep', tick):
        try:
            asyncio.run(daemon._renew_judge_claim(1))
        except asyncio.CancelledError:
            pass
    assert len(threads) == 2 and threading.get_ident() not in threads
    with daemon.store._readonly() as db:
        assert db.execute('SELECT retry_at FROM judge_deliveries').fetchone()[0] == 1060.


def test_launch_failure_closes_shift_and_keeps_loop_free(tmp_path):
    import threading
    from ancor.watcher import GoalRunner, SessionRotationPolicy
    store, goals, _ = _create_goal(tmp_path, [1000.])
    threads = []

    def failing_command(*args, **kwargs):
        threads.append(threading.get_ident())
        raise ValueError('launch failed')

    runner = GoalRunner(goals, command_builder=failing_command, rotation_policy=SessionRotationPolicy())
    try:
        runner.run_goal_sync('g_watch')
    except ValueError as exc:
        assert str(exc) == 'launch failed'
    shift, = goals.list_shifts('g_watch')
    assert shift['outcome'] == 'error' and shift['finished_at'] is not None
    assert threads and threading.get_ident() not in threads


def test_dashboard_projection_omits_archived_payloads(tmp_path):
    store, goals, goal = _create_goal(tmp_path, [1000.])
    with store.readonly_session():
        row, = goals.dashboard_goals()
        assert row['objective'] == goal['objective']
        assert row['request_id'] == goal['request_id']
    goals.report_result('g_watch', {'goal_id': 'g_watch', 'request_generation': 1,
                                    'status': 'completed', 'summary': 'done'})
    row, = goals.dashboard_goals()
    assert row == {'goal_id': 'g_watch', 'request_id': goal['request_id'], 'status': 'completed',
                   'objective': None}


def test_pid_registration_failure_reaps_spawned_process(tmp_path):
    import os
    from ancor.watcher import GoalRunner, SessionRotationPolicy
    _, goals, _ = _create_goal(tmp_path, [1000.])
    runner = GoalRunner(goals, command_builder=lambda *args, **kwargs: [
        sys.executable, '-c', 'import time; time.sleep(2)'], rotation_policy=SessionRotationPolicy())
    pids = []

    def fail_registration(gid, pid, sid):
        pids.append(pid)
        raise sqlite3.OperationalError('database is locked')

    async def scenario():
        with patch.object(goals, 'set_process', fail_registration):
            with TestCase().assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                await runner.run_goal('g_watch')
        with TestCase().assertRaises(ProcessLookupError):
            os.kill(pids[0], 0)

    asyncio.run(scenario())
    assert goals.list_shifts('g_watch')[0]['outcome'] == 'error'


def test_late_judge_cannot_extend_or_close_new_claim(tmp_path):
    from ancor.daemon import AncorDaemon
    from ancor.store import Store
    daemon = object.__new__(AncorDaemon)
    daemon.store = Store(tmp_path / 'requests.db')
    now = [1000.]
    daemon.clock = lambda: now[0]
    event = daemon.store.add_event('delivery.submitted', {})
    assert daemon._claim_judge(event) == 1
    assert daemon._claim_judge(event) is None
    now[0] += 61
    assert daemon._claim_judge(event) == 2
    assert not daemon._extend_judge_claim(event['id'], 1)
    daemon._finish_judge(event, 1, 'obsolete')
    with daemon.store._readonly() as db:
        row = db.execute('SELECT * FROM judge_deliveries').fetchone()
        assert row['retry_at'] == 1121 and row['error'] is None


def test_duplicate_exit_does_not_clear_successor_pid(tmp_path):
    _, goals, _ = _create_goal(tmp_path, [1000.])
    shift = goals.start_shift('g_watch', backend='codex', backend_args=[], session_id='test',
                              reused_session=True, rotation_reason=None)
    goals.wait_goal('g_watch', wake_after_seconds=10, reason='external')
    goals.signal_goal('g_watch', 'steer', {'message': 'resume'})
    goals.finish_run('g_watch', [], shift_id=shift['id'], exit_code=0)
    assert goals.list_shifts('g_watch')[0]['outcome'] == 'waiting_external'
    goals.set_process('g_watch', 123)
    goals.finish_run('g_watch', [], shift_id=shift['id'], exit_code=0)
    assert goals.get_goal('g_watch')['pid'] == 123


def test_cancelled_store_call_joins_busy_writer_without_retry():
    import threading
    from ancor.sqlite_utils import store_call

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def busy():
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            raise sqlite3.OperationalError('database is locked')

        task = asyncio.create_task(store_call(busy))
        await started.wait()
        try:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with TestCase().assertRaises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
