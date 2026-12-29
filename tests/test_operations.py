import asyncio
from contextlib import closing
from dataclasses import replace
import json
import os
import signal
import sqlite3
import subprocess
import time

from fastapi.testclient import TestClient
import pytest

from ancor.config import load_config, NotifierConfig
from ancor.daemon import daemon_status, start_daemon_background, stop_daemon_background
from ancor.notification import NotificationOutbox
from ancor.notifiers.command import CommandNotifier, FEISHU_UNREGISTERED
from ancor.notifiers.dispatcher import MultiNotificationDispatcher, delivery_health
from ancor.serve_app import create_serve_app
from ancor.sqlite_utils import connection


def config(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text(f'store_path: {tmp_path / "requests.db"}\npoll_interval: 1\n')
    return load_config(path)


def wait_for(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail('condition did not converge')


def test_guard_recovers_crash_and_stops_during_backoff(tmp_path):
    cfg = config(tmp_path)
    try:
        initial = start_daemon_background(cfg)
        assert initial['started'] and initial['supervisor_pid'] != initial['pid']
        os.kill(initial['pid'], signal.SIGKILL)
        wait_for(lambda: daemon_status(cfg)['health'] == 'restarting')
        assert start_daemon_background(cfg)['already_running']
        wait_for(lambda: daemon_status(cfg)['health'] == 'healthy')
        restarted = daemon_status(cfg)
        assert restarted['pid'] != initial['pid']
        assert restarted['supervisor_pid'] == initial['supervisor_pid']
        os.kill(restarted['pid'], signal.SIGKILL)
        wait_for(lambda: daemon_status(cfg)['health'] == 'restarting')
        assert stop_daemon_background(cfg)['stopped']
        assert daemon_status(cfg)['health'] == 'stopped'
    finally:
        stop_daemon_background(cfg)


def test_health_independent_of_store_lock_and_old_pid(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    for key in ('ANCOR_STORE_PATH', 'ANCOR_NOTIFICATIONS_PATH'):
        monkeypatch.setenv(key, '')
    client = TestClient(create_serve_app(cfg))
    cfg.effective_daemon_pid_path().write_text(str(os.getpid()))
    state = cfg.effective_daemon_state_path()
    with closing(sqlite3.connect(cfg.store_path)) as db:
        db.execute('BEGIN EXCLUSIVE')
        for pid, age, expected in [(os.getpid()+1, 150, 'starting'),
                                   (os.getpid(), 150, 'stale'), (os.getpid(), 1, 'healthy')]:
            state.write_text(json.dumps({'pid': pid, 'last_scan_at': time.time()-age}))
            assert client.get('/api/web/health').json()['daemon']['health'] == expected


def test_lock_phase_and_slow_diagnostics_no_query_text(tmp_path, caplog, monkeypatch):
    path = tmp_path / 'test.db'
    with connection(path, mode='write'):
        with pytest.raises(sqlite3.OperationalError):
            with connection(path, mode='write', timeout=0):
                pass
    assert 'phase=begin result=SQLITE_BUSY' in caplog.text
    assert 'caller=test_operations.py:' in caplog.text
    monkeypatch.setattr('ancor.sqlite_utils.SLOW_SECONDS', 0)
    with connection(path, mode='read') as db:
        db.execute('SELECT ?', ('never-log-this',)).fetchall()
    assert 'mode=read' in caplog.text and 'never-log-this' not in caplog.text


def test_feishu_preflight_retry_and_health(tmp_path, monkeypatch):
    cfg = replace(config(tmp_path), notifiers=[NotifierConfig(name='fs', type='command')])
    box = NotificationOutbox(cfg.notifications_path, coordinator_profile='root', target='test:inbox')
    sink = CommandNotifier(name='fs', command='/fake/hermes', args=['send', '--to', 'feishu:fake', '-f', '-'],
                           input_mode='stdin_text')
    now = [time.time()]
    dispatcher = MultiNotificationDispatcher(box, [sink], resolve_request=lambda _: {'status': 'active'},
                                             clock=lambda: now[0])
    responses = [subprocess.CompletedProcess([], 1, '', FEISHU_UNREGISTERED + '. Feishu / Lark moved'),
                 subprocess.CompletedProcess([], 0, 'sent', '')]
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: responses.pop(0))
    box.enqueue('q', 'question', 'choose', actor='root', request_id='r')
    assert asyncio.run(dispatcher.deliver_once())
    assert delivery_health(cfg)['channels']['fs']['retrying'] == 1
    assert not asyncio.run(dispatcher.deliver_once())
    now[0] += 301
    assert asyncio.run(dispatcher.deliver_once())
    assert delivery_health(cfg)['channels']['fs']['sent'] == 1
    assert not responses


def test_feishu_backlog_only_recent_known_failures(tmp_path, monkeypatch):
    now = time.time()
    box = NotificationOutbox(tmp_path / 'out.db', coordinator_profile='root', target='test:inbox')
    sink = CommandNotifier(name='fs', command='hermes', args=['send', '--to', 'feishu:fake'])
    dispatcher = MultiNotificationDispatcher(box, [sink], resolve_request=lambda _: {'status': 'active'},
                                             clock=lambda: now)
    sent = []
    monkeypatch.setattr(sink, 'send', lambda p: sent.append(p.id))
    for key in ('old', 'unknown', 'one', 'two'):
        box.enqueue(key, 'question', key, actor='root', request_id='r')
    dispatcher._seed_deliveries()
    for key in ('old', 'unknown', 'one', 'two'):
        error = 'timeout' if key == 'unknown' else f"notifier 'fs' exited 1: {FEISHU_UNREGISTERED}."
        dispatcher._update_delivery(key, 'fs', state='uncertain', error=error)
    with box._db() as db:
        db.execute("UPDATE human_notifications SET queued_at=? WHERE id='old'", (now-90000,))
    assert asyncio.run(dispatcher.deliver_once())
    assert not asyncio.run(dispatcher.deliver_once())
    now += 301
    assert asyncio.run(dispatcher.deliver_once())
    assert sorted(sent) == ['one', 'two']
