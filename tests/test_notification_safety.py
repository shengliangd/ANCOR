"""Unknown delivery outcomes must never become automatic duplicate sends."""
import asyncio

import pytest

from ancor.notification import NotificationOutbox
from ancor.notifiers.base import NotificationSink, SinkError, SinkUnavailable
from ancor.notifiers.dispatcher import MultiNotificationDispatcher


@pytest.mark.parametrize('error', [SinkError('command timed out'), TimeoutError('timed out'), RuntimeError('timed out')])
def test_multisink_timeout_is_uncertain_and_never_retried(tmp_path, error):
    now = [100.0]
    box = NotificationOutbox(tmp_path / 'notifications.db', coordinator_profile='root', target='test:inbox')
    box.enqueue('q', 'question', 'Choose?', actor='root', request_id='r')

    class Sink(NotificationSink):
        calls = 0

        def send(self, payload):
            self.calls += 1
            raise error

    sink = Sink(name='test', kinds=frozenset({'question'}))
    dispatcher = MultiNotificationDispatcher(box, [sink], resolve_request=lambda _: {'status': 'active'}, clock=lambda: now[0])
    assert asyncio.run(dispatcher.deliver_once())
    record = dispatcher.delivery_records('q')[0]
    assert record['state'] == 'uncertain'
    assert record['attempts'] == 1
    now[0] += 1000
    assert not asyncio.run(dispatcher.deliver_once())
    assert sink.calls == 1


def test_multisink_known_unavailability_remains_retryable(tmp_path):
    now = [100.0]
    box = NotificationOutbox(tmp_path / 'notifications.db', coordinator_profile='root', target='test:inbox')
    box.enqueue('q', 'question', 'Choose?', actor='root', request_id='r')

    class Sink(NotificationSink):
        calls = 0

        def send(self, payload):
            self.calls += 1
            if self.calls == 1:
                raise SinkUnavailable('not connected')
            return {'id': payload.id}

    sink = Sink(name='test', kinds=frozenset({'question'}))
    dispatcher = MultiNotificationDispatcher(box, [sink], resolve_request=lambda _: {'status': 'active'}, clock=lambda: now[0])
    assert asyncio.run(dispatcher.deliver_once())
    assert dispatcher.delivery_records('q')[0]['state'] == 'pending'
    now[0] += 1000
    assert asyncio.run(dispatcher.deliver_once())
    assert dispatcher.delivery_records('q')[0]['state'] == 'sent'
    assert sink.calls == 2
