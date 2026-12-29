import asyncio
from contextlib import closing
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from ancor.daemon import AncorDaemon
from ancor.notification import NotificationOutbox
from ancor.web.chat_store import ChatStore
from test_entry_points import make_core


def test_readers_coexist_with_reserved_writer(tmp_path, monkeypatch):
    core = make_core(tmp_path)
    store = core.store
    store.add_event('test.event', {})
    box = NotificationOutbox(core.config.notifications_path, coordinator_profile='root')
    chat = ChatStore(tmp_path / 'chat.db')
    connect = sqlite3.connect

    def no_wait(*args, **kwargs):
        kwargs['timeout'] = 0
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', no_wait)
    # Reproduce the original commit conflict with a reader holding a snapshot.
    with closing(connect(store.path)) as reader:
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM events').fetchall()
        assert store.pending_events()
        assert store.pending_coordination() == []
    with closing(connect(store.path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        events = store.pending_events()
        assert store.events_by_ids([e['id'] for e in events]) == events
        assert store.pending_coordination() == []
        assert core.goal_store.settle_stops()['pending_stops'] == []
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            store.add_event('test.blocked', {})
    with closing(connect(box.path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        assert box.list() == []
    with closing(connect(chat.path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        assert chat.list_threads() == []


def test_daemon_rescans_after_contention(tmp_path, monkeypatch):
    daemon = AncorDaemon(make_core(tmp_path).config)
    # Extended BUSY codes must be handled even if the message differs.
    busy = sqlite3.OperationalError('busy snapshot')
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
    scan = Mock(side_effect=[busy] * 7 + [None, None, busy, None])
    dispatch = AsyncMock(side_effect=[sqlite3.OperationalError('database is locked'), [], []])
    monkeypatch.setattr(daemon, 'scan', scan)
    monkeypatch.setattr(daemon.runner, 'dispatch_ready', dispatch)
    monkeypatch.setattr(daemon, 'dispatch_judges', AsyncMock())
    monkeypatch.setattr(daemon.coordinator, 'tick', AsyncMock())
    delays = []

    async def advance(wait, timeout):
        wait.close()
        delays.append(timeout)
        if len(delays) >= 11:
            daemon._running = False
        raise asyncio.TimeoutError

    monkeypatch.setattr(asyncio, 'wait_for', advance)
    asyncio.run(daemon.run_forever())
    poll = daemon.config.poll_interval
    assert delays == [1, 2, 4, 8, 16, 30, 30, 30, poll, 1, poll]
    assert scan.call_count == 11
    assert dispatch.await_count == 3
    assert not daemon.config.effective_daemon_pid_path().exists()


def test_daemon_propagates_other_sqlite_errors(tmp_path, monkeypatch):
    daemon = AncorDaemon(make_core(tmp_path).config)
    monkeypatch.setattr(daemon, 'scan', Mock(side_effect=sqlite3.OperationalError('disk I/O error')))
    with pytest.raises(sqlite3.OperationalError, match='disk I/O error'):
        asyncio.run(daemon.run_forever())
    assert not daemon.config.effective_daemon_pid_path().exists()
