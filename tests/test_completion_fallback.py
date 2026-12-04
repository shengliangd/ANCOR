"""Completion fallback waits for Root and respects stable verification IDs."""
import json

from ancor.daemon import AncorDaemon
from ancor.views import completion_id
from test_entry_points import make_core


def awaiting(core):
    req = core.request_create(title='Deliver report', fields={'outcome': ['Report ready']})['request']
    point = core.store.content(req['id'])['fields']['outcome'][0]
    core.store.submit_acceptance(req['id'], json.dumps({
        'generation': 1,
        'coverage': [{'version_id': point['version_id'], 'satisfied': True, 'evidence': 'checked'}],
        'verification': ['checked'],
    }), generation=1)
    return core.store.get_request(req['id'])


def test_fallback_waits_then_enqueues_once_without_accepting(tmp_path):
    core = make_core(tmp_path)
    req = awaiting(core)
    now = [100.0]
    daemon = AncorDaemon(core.config, clock=lambda: now[0])
    daemon.scan()
    assert daemon.notification_outbox().list() == []
    now[0] += daemon.COMPLETION_FALLBACK_GRACE - 1
    daemon.scan()
    assert daemon.notification_outbox().list() == []
    now[0] += 1
    daemon.scan()
    notices = daemon.notification_outbox().list()
    assert len(notices) == 1
    assert notices[0]['id'] == completion_id(req)
    assert notices[0]['kind'] == 'completion'
    assert core.store.get_request(req['id'])['status'] == 'awaiting_acceptance'
    daemon.scan()
    assert daemon.notification_outbox().list() == notices


def test_existing_root_notice_is_not_replaced(tmp_path):
    core = make_core(tmp_path)
    req = awaiting(core)
    now = [100.0]
    daemon = AncorDaemon(core.config, clock=lambda: now[0])
    box = daemon.notification_outbox()
    box.enqueue(completion_id(req), 'completion', 'Detailed Root report', actor='root', request_id=req['id'])
    daemon.scan()
    now[0] += 1000
    daemon.scan()
    assert len(box.list()) == 1
    assert box.get(completion_id(req))['message'] == 'Detailed Root report'


def test_no_fallback_when_request_leaves_awaiting_acceptance(tmp_path):
    core = make_core(tmp_path)
    req = awaiting(core)
    now = [100.0]
    daemon = AncorDaemon(core.config, clock=lambda: now[0])
    daemon.scan()
    core.request_accept(req['id'])
    now[0] += 1000
    daemon.scan()
    assert daemon.notification_outbox().list() == []
    assert daemon._awaiting_first_seen == {}
