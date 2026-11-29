"""Unsupported databases are rejected, never silently converted."""
import sqlite3

import pytest

from ancor.notification import NotificationOutbox
from ancor.store import Store
from ancor.web.chat_store import ChatStore


@pytest.mark.parametrize('kind', ['requests', 'notifications', 'chat'])
def test_old_schema_is_rejected_without_changes(tmp_path, kind):
    path = tmp_path / 'old.db'
    sql, open_store = {
        'requests': (
            'CREATE TABLE requirements(id TEXT, brief TEXT)', Store,
        ),
        'notifications': (
            'CREATE TABLE human_notifications(id TEXT, message TEXT)',
            lambda path: NotificationOutbox(path, coordinator_profile='root'),
        ),
        'chat': (
            'CREATE TABLE chat_threads(id TEXT, title TEXT)', ChatStore,
        ),
    }[kind]
    with sqlite3.connect(path) as db:
        db.execute(sql)
        before = list(db.iterdump())
    with pytest.raises(RuntimeError, match='automatic migration is not supported'):
        open_store(path)
    with sqlite3.connect(path) as db:
        assert list(db.iterdump()) == before


def test_reopening_store_does_not_reinterpret_accepted_records(tmp_path):
    path = tmp_path / 'requests.db'
    store = Store(path)
    draft = store.create_draft('Recorded request', title='Recorded result')
    request = store.confirm(draft['id'], 'confirmation')
    with store._transaction() as db:
        db.execute("UPDATE requests SET status='accepted' WHERE id=?", (request['id'],))
        store._add_event(db, 'request.accepted', {'request_id': request['id'], 'evidence': 'recorded'})
        before = list(db.iterdump())
    reopened = Store(path)
    assert reopened.get_request(request['id'])['status'] == 'accepted'
    with sqlite3.connect(path) as db:
        assert list(db.iterdump()) == before
