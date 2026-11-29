"""Entry APIs persist intent; only daemon scans reconcile execution and events."""
import pytest
from fastapi.testclient import TestClient

from ancor.daemon import AncorDaemon
from ancor.serve_app import create_serve_app
from test_entry_points import make_core


def setup_work(tmp_path):
    core = make_core(tmp_path)
    rid = core.request_create(title='Work', fields={'outcome': ['Result']})['request']['id']
    gid = core.goal_spawn({'request_ref': {'id': rid, 'generation': 1},
                           'objective': 'Work', 'done_criteria': 'Done'})['goal_id']
    return core, rid, gid


def commit(core, rid, operations):
    request = core.store.get_request(rid)
    proposal = core.store.propose_change(rid, operations, actor='default',
        source={'kind': 'interactor_proposal', 'input': 'Confirmed control'},
        base={'generation': request['generation'], 'control_version': request['control_version']})
    core.store.commit_change(proposal['id'], 'human:' + proposal['id'])


@pytest.mark.parametrize('action', ['pause', 'stop'])
def test_goal_api_leaves_execution_to_restarted_daemon(tmp_path, action):
    core, rid, gid = setup_work(tmp_path)
    core.goal_store.set_process(gid, 98765)
    result = core.goal_pause(gid) if action == 'pause' else core.goal_stop(gid)
    assert not result['stop_confirmed']
    assert core.goal_store.get_goal(gid)['pid'] == 98765
    attempts = []
    failed = AncorDaemon(core.config, process_killer=lambda pid: attempts.append(pid) or False)
    failed.scan()
    assert attempts == [98765]
    assert core.goal_store.get_goal(gid)['pid'] == 98765
    recovered = AncorDaemon(core.config, process_killer=lambda pid: attempts.append(pid) or True)
    recovered.scan()
    assert attempts == [98765, 98765]
    assert core.goal_store.get_goal(gid)['pid'] is None
    assert core.goal_get(gid)['execution_control']['stop_confirmed']


def test_real_process_survives_api_pause_until_daemon_scan(tmp_path):
    import subprocess
    import sys
    core, rid, gid = setup_work(tmp_path)
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        core.goal_store.set_process(gid, process.pid)
        core.goal_pause(gid)
        assert process.poll() is None
        AncorDaemon(core.config).scan()
        process.wait(timeout=5)
        assert core.goal_get(gid)['execution_control']['stop_confirmed']
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_failed_external_cancellation_retains_handle_and_request_target(tmp_path):
    from ancor.watcher import FileClusterBackend
    core, rid, gid = setup_work(tmp_path)
    cluster = FileClusterBackend(core.config.cluster_state_path)
    cluster.submit_handle(handle_id='job', usage={}, tags={}, goal_id=gid)
    core.goal_store.register_resource_usage(gid, handle_id='job')
    commit(core, rid, [{'op': 'cancel', 'reason': 'Cancel job'}])
    assert core.request_advance(rid)['outcome'] == 'queued'
    assert cluster.query_handle('job')['status'] == 'running'
    failed = AncorDaemon(core.config)
    failed.cluster.cancel_handle = lambda *args: False
    failed.scan()
    assert core.store.get_request(rid)['target_status'] == 'cancelled'
    assert core.goal_store.get_goal(gid)['external_job_ids'][0]['status'] == 'running'
    AncorDaemon(core.config).scan()
    assert cluster.query_handle('job')['status'] == 'cancelled'
    assert core.store.get_request(rid)['target_status'] is None


def test_daemon_automatically_converges_confirmed_request_controls(tmp_path):
    core, rid, gid = setup_work(tmp_path)
    for operation, expected in [('pause', 'paused'), ('resume', 'active'), ('cancel', 'cancelled')]:
        commit(core, rid, [{'op': operation, 'reason': 'Human request'}])
        assert core.request_advance(rid)['outcome'] == 'queued'
        assert core.store.get_request(rid)['target_status'] == expected
        AncorDaemon(core.config).scan()
        request = core.store.get_request(rid)
        assert request['status'] == expected
        assert request['target_status'] is None
    assert core.goal_store.get_goal(gid)['status'] == 'cancelled'


def test_inflight_launch_blocks_transition_until_runner_finishes(tmp_path):
    core, rid, gid = setup_work(tmp_path)
    commit(core, rid, [{'op': 'cancel', 'reason': 'Stop during launch'}])
    daemon = AncorDaemon(core.config)

    class Task:
        finished = False

        def done(self):
            return self.finished

    task = Task()
    daemon.runner.tasks[gid] = task
    daemon.scan()
    assert core.store.get_request(rid)['target_status'] == 'cancelled'
    assert not core.goal_get(gid)['execution_control']['stop_confirmed']
    task.finished = True
    daemon.scan()
    assert core.store.get_request(rid)['status'] == 'cancelled'
    assert core.store.get_request(rid)['target_status'] is None


def test_stop_escalation_is_not_lost_while_daemon_settles_drain(tmp_path):
    core, rid, gid = setup_work(tmp_path)
    core.goal_store.set_process(gid, 98765)
    core.goal_pause(gid)

    def kill(pid):
        core.goal_stop(gid)
        return True

    result = core.goal_store.settle_stops(process_killer=kill)
    assert not result['stop_confirmed']
    with core.store._transaction() as db:
        assert db.execute('SELECT mode FROM goal_stop_intents WHERE goal_id=?', (gid,)).fetchone()['mode'] == 'preempt'
    AncorDaemon(core.config).scan()
    assert core.goal_get(gid)['execution_control']['stop_confirmed']


def test_notification_reads_are_pure_and_daemon_recovers_response_once(tmp_path):
    core, rid, gid = setup_work(tmp_path)
    core.question_create(request_id=rid, question_id='format', body='Format?', reason='Need choice')
    core.store.sync_questions(core.outbox())
    commit(core, rid, [{'op': 'reply', 'question_id': 'format', 'revision': 1, 'body': 'Markdown'}])
    core.store.sync_questions(core.outbox())

    def responses():
        return [e for e in core.store.pending_events() if e['kind'] == 'notification.response']

    assert responses() == []
    core.overview()
    core.request_get(rid)
    core.notification_list()
    with TestClient(create_serve_app(core.config)) as client:
        assert client.get(f'/api/web/requests/{rid}').status_code == 200
    assert responses() == []
    AncorDaemon(core.config).scan()
    assert len(responses()) == 1
    assert responses()[0]['payload']['confirmed']
    AncorDaemon(core.config).scan()
    assert len(responses()) == 1
