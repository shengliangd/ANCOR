"""Tests for request-bound 3-level priority (high | medium | low), scheduling order, CLI/MCP, and WebUI."""
from __future__ import annotations

import json
from pathlib import Path
import socket
import sqlite3
import threading
import time

from fastapi.testclient import TestClient
import pytest
import uvicorn

from ancor.cli.main import main as cli_main
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.serve_app import create_serve_app
from ancor.store import Store
from ancor.web.chat_store import ChatStore


def _run_cli(argv: list[str], capsys) -> tuple[int, dict]:
    rc = cli_main(argv)
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out)


def test_schema_without_priority_column_is_rejected_without_auto_migration(tmp_path):
    path = tmp_path / 'legacy_no_priority.db'
    with sqlite3.connect(path) as db:
        db.execute(
            '''
            CREATE TABLE requests (
                id TEXT PRIMARY KEY,
                draft_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                brief TEXT NOT NULL,
                replacement_of TEXT,
                confirmation_reference TEXT NOT NULL,
                status TEXT NOT NULL,
                target_status TEXT,
                content_mode TEXT NOT NULL DEFAULT 'points',
                generation INTEGER NOT NULL DEFAULT 1,
                title_version INTEGER NOT NULL DEFAULT 1,
                control_version INTEGER NOT NULL DEFAULT 1,
                notes_version INTEGER NOT NULL DEFAULT 0,
                observed_generation INTEGER NOT NULL DEFAULT 0,
                verification_id INTEGER
            )
            '''
        )
        db.execute(
            "INSERT INTO requests(id, draft_id, title, brief, confirmation_reference, status) "
            "VALUES ('r1', 'd1', 'Old req', 'brief', 'ref1', 'active')"
        )
        before = list(db.iterdump())

    with pytest.raises(RuntimeError, match='Unsupported ANCOR requests schema; automatic migration is not supported'):
        Store(path)

    with sqlite3.connect(path) as db:
        cols = {row[1] for row in db.execute('PRAGMA table_info(requests)')}
        assert 'priority' not in cols
        assert list(db.iterdump()) == before


def test_default_and_explicit_priority_lifecycle_without_generation_bump(tmp_path):
    cfg = load_config(store_path_override=tmp_path / 'requests.db')
    core = AncorCore(cfg)

    # 1. Default priority is medium
    default_res = core.request_create(title='Default req', fields={'outcome': ['ship v1']})
    rid_default = default_res['request']['id']
    assert default_res['request']['priority'] == 'medium'
    assert core.request_get(rid_default)['request']['priority'] == 'medium'
    assert core.request_show(rid_default)['request']['priority'] == 'medium'
    assert core.request_read(rid_default)['request']['priority'] == 'medium'

    # 2. Explicit priority at creation & presentation text
    prop_high = core.change_propose(
        operations=[{'op': 'create', 'title': 'Urgent req', 'priority': 'high', 'fields': {'outcome': ['fix outage']}}],
        input_text='create high priority request',
        materialize=True,
        out_dir=tmp_path / 'proposals',
    )
    prop_md = Path(prop_high['confirmation']['path']).read_text(encoding='utf-8')
    assert '高优' in prop_md
    high_committed = core.change_commit(prop_high['confirmation']['reference'])
    rid_high = high_committed['request']['id']
    assert high_committed['request']['priority'] == 'high'

    # 3. Invalid priority rejected at proposal time
    for bad in ('urgent', 'p0', '', 1):
        with pytest.raises(ValueError):
            core.change_propose(
                operations=[{'op': 'create', 'title': 'Bad', 'priority': bad, 'fields': {'outcome': ['x']}}],
                input_text='bad',
            )
        with pytest.raises(ValueError):
            core.change_propose(
                request_id=rid_default,
                operations=[{'op': 'priority', 'priority': bad}],
                input_text='bad',
            )

    # 4. Priority change updates control_version, wakes coordinator, keeps generation & awaiting_acceptance intact
    pt = core.store.content(rid_default)['fields']['outcome'][0]
    art = tmp_path / 'out.txt'
    art.write_text('ok', encoding='utf-8')
    sub = core.delivery_submit(
        rid_default,
        summary='done',
        artifacts=[{'path': str(art), 'desc': 'out'}],
    )
    core.judge_verdict(
        request_id=rid_default,
        delivery_event_id=sub['event_id'],
        generation=1,
        decision='accept',
        summary='verified',
        evidence={
            'generation': 1,
            'coverage': [{'version_id': pt['version_id'], 'satisfied': True, 'evidence': 'verified'}],
            'verification': ['checked'],
            'artifacts': [str(art)],
        },
        artifacts=[{'path': str(art), 'desc': 'out'}],
    )
    before_req = core.store.get_request(rid_default)
    assert before_req['status'] == 'awaiting_acceptance'
    assert before_req['generation'] == 1

    # Ack existing pending events first so we isolate the priority change event
    pending_ids = [e['id'] for e in core.store.pending_events()]
    if pending_ids:
        core.event_ack(pending_ids, reason='clear')

    prio_prop = core.change_propose(
        request_id=rid_default,
        operations=[{'op': 'priority', 'priority': 'low'}],
        input_text='lower priority',
        materialize=True,
        out_dir=tmp_path / 'proposals',
    )
    prio_md = Path(prio_prop['confirmation']['path']).read_text(encoding='utf-8')
    assert '调整请求优先级' in prio_md
    assert '中优' in prio_md and '低优' in prio_md

    prio_committed = core.change_commit(prio_prop['confirmation']['reference'])
    assert prio_committed['priority'] == 'low'
    assert prio_committed['priority_changed'] is True
    assert prio_committed['generation'] == 1
    assert prio_committed['status'] == 'awaiting_acceptance'
    after_req = core.store.get_request(rid_default)
    assert after_req['control_version'] == before_req['control_version'] + 1
    assert after_req['generation'] == 1
    assert after_req['status'] == 'awaiting_acceptance'

    new_events = core.store.pending_events()
    assert any(
        e['kind'] == 'request.changed'
        and e['payload'].get('request_id') == rid_default
        and e['payload'].get('priority_changed') is True
        and e['payload'].get('priority') == 'low'
        for e in new_events
    )

    ov = core.overview()
    assert ov['awaiting_acceptance']['items'][0]['priority'] == 'low'


def test_goals_needing_wake_orders_by_request_priority_then_created_at(tmp_path):
    now = [100.0]
    cfg = load_config(store_path_override=tmp_path / 'requests.db')
    core = AncorCore(cfg, clock=lambda: now[0])

    r_low = core.request_create(title='Low work', priority='low', fields={'outcome': ['low']})['request']['id']
    r_med = core.request_create(title='Med work', priority='medium', fields={'outcome': ['med']})['request']['id']
    r_high1 = core.request_create(title='High 1', priority='high', fields={'outcome': ['h1']})['request']['id']
    r_high2 = core.request_create(title='High 2', priority='high', fields={'outcome': ['h2']})['request']['id']

    now[0] = 10.0
    g_low = core.goal_spawn({'request_ref': {'id': r_low, 'generation': 1}, 'objective': 'low', 'done_criteria': 'd'})['goal_id']
    now[0] = 20.0
    g_med = core.goal_spawn({'request_ref': {'id': r_med, 'generation': 1}, 'objective': 'med', 'done_criteria': 'd'})['goal_id']
    now[0] = 30.0
    g_h2 = core.goal_spawn({'request_ref': {'id': r_high2, 'generation': 1}, 'objective': 'h2', 'done_criteria': 'd'})['goal_id']
    now[0] = 25.0
    g_h1 = core.goal_spawn({'request_ref': {'id': r_high1, 'generation': 1}, 'objective': 'h1', 'done_criteria': 'd'})['goal_id']

    order = [g['goal_id'] for g in core.goal_store.goals_needing_wake()]
    assert order == [g_h1, g_h2, g_med, g_low]

    # Promoting r_low to high puts g_low (created_at=10.0) at the very front of high-priority goals
    core.request_priority(r_low, priority='high')
    order_after = [g['goal_id'] for g in core.goal_store.goals_needing_wake()]
    assert order_after == [g_low, g_h1, g_h2, g_med]


def test_cli_and_mcp_priority_operations(tmp_path, capsys):
    db = str(tmp_path / 'requests.db')
    proposals = str(tmp_path / 'proposals')

    rc, prop = _run_cli(
        [
            '--db', db, 'core', '--proposal-dir', proposals, 'request', 'create',
            '--title', 'CLI high req', '--priority', 'high', '--outcome', 'ship fast',
        ],
        capsys,
    )
    assert rc == 0
    rc, committed = _run_cli(['--db', db, 'core', 'change', 'commit', prop['confirmation']['reference']], capsys)
    assert rc == 0
    rid = committed['request']['id']
    assert committed['request']['priority'] == 'high'

    rc, p_prop = _run_cli(
        ['--db', db, 'core', '--proposal-dir', proposals, 'request', 'priority', rid[:8], 'low'],
        capsys,
    )
    assert rc == 0
    rc, p_committed = _run_cli(['--db', db, 'core', 'change', 'commit', p_prop['confirmation']['reference']], capsys)
    assert rc == 0
    assert p_committed['request']['priority'] == 'low'
    assert p_committed['request']['generation'] == 1

    # Verify MCP schema & handler accept priority on create and priority op
    cfg = load_config(store_path_override=Path(db))
    core = AncorCore(cfg)
    defs, handlers = build_role_tools(core, role='web_interactor')
    mcp_res = json.loads(
        execute_role_tool(
            defs,
            handlers,
            'ancor_change_propose',
            {
                'request_id': rid,
                'input': 'promote to medium',
                'operations': [{'op': 'priority', 'priority': 'medium'}],
            },
        )
    )
    assert mcp_res['status'] == 'awaiting_web_confirmation'


def test_web_api_and_browser_priority_badges_and_controls(tmp_path, monkeypatch):
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text('{}\n', encoding='utf-8')
    cfg = load_config(cfg_path, store_path_override=tmp_path / 'requests.db')
    for name in ('ANCOR_STORE_PATH', 'ANCOR_NOTIFICATIONS_PATH'):
        monkeypatch.setenv(name, '')
    app = create_serve_app(cfg)
    core = AncorCore(cfg)
    client = TestClient(app)

    boot = client.get('/api/web/bootstrap').json()
    assert boot['priorities'] == ['high', 'medium', 'low']
    assert boot['priority_labels'] == {'high': '高', 'medium': '中', 'low': '低'}

    # Create medium & low requests directly, plus a pending create proposal in chat
    r_med = core.request_create(title='Medium baseline', fields={'outcome': ['m']})['request']['id']
    r_low = core.request_create(title='Low background', priority='low', fields={'outcome': ['l']})['request']['id']
    core.question_create(request_id=r_low, question_id='q-low', body='Confirm path?', reason='check')

    inbox = client.get('/api/web/inbox').json()
    assert inbox['questions'][0]['request_priority'] == 'low'

    reqs_resp = client.get('/api/web/requests').json()
    by_title = {item['title']: item['priority'] for item in reqs_resp['items']}
    assert by_title == {'Medium baseline': 'medium', 'Low background': 'low'}

    # Optional Playwright end-to-end UI check when built dist & chromium exist
    try:
        playwright = pytest.importorskip('playwright.sync_api')
    except pytest.skip.Exception:
        return
    if not (Path(__file__).parents[1] / 'ancor/web/dist/index.html').exists():
        return

    proposal = core.change_propose(
        operations=[{'op': 'create', 'title': 'Draft priority card', 'fields': {'outcome': ['Deliver report']}}],
        input_text='create draft',
        actor='web-interactor',
        source_kind='web_interactor',
    )
    chats = ChatStore(cfg.runtime_dir / 'web_chat.db')
    thread = chats.create_thread(scope_key='global')
    chats.add_message(thread['id'], role='assistant', content='Confirm card.', proposal_ids=[proposal['id']])

    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            return
        browser = pw.chromium.launch()
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', timeout_graceful_shutdown=1))
        worker = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            page = browser.new_page(viewport={'width': 1280, 'height': 900})
            errors = []
            page.on('pageerror', lambda err: errors.append(str(err)))
            page.goto(f'http://127.0.0.1:{port}')

            # Switch to Chat, pick 高优 on the create ProposalCard, and confirm
            page.locator('.nav-rail').get_by_role('button', name='对话', exact=True).click()
            playwright.expect(page.get_by_text('新建需求确认卡', exact=False)).to_be_visible()
            page.get_by_role('button', name='高优', exact=True).click()
            page.get_by_role('button', name='确认创建并锚定', exact=False).click()
            playwright.expect(page.get_by_text('已确认锚定', exact=False).first).to_be_visible()

            # Switch to Requests tab: all 3 priority badges (高优, 中优, 低优) are visible!
            page.locator('.nav-rail').get_by_role('button', name='需求', exact=True).click()
            roster = page.locator('.roster-col')
            playwright.expect(roster.get_by_text('高优', exact=True)).to_be_visible()
            playwright.expect(roster.get_by_text('中优', exact=True)).to_be_visible()
            playwright.expect(roster.get_by_text('低优', exact=True)).to_be_visible()

            # Select Medium baseline and adjust its priority to 高优 via header badge dialog
            roster.get_by_text('Medium baseline', exact=True).click()
            page.locator('.req-detail-header').get_by_role('button', name='中优 ▾', exact=True).click()
            dialog = page.locator('dialog[open]')
            dialog.get_by_role('button', name='高优', exact=True).click()
            dialog.get_by_role('button', name='确认调整优先级', exact=True).click()
            playwright.expect(page.locator('.req-detail-header').get_by_role('button', name='高优 ▾', exact=True)).to_be_visible()
            assert core.store.get_request(r_med)['priority'] == 'high'
            assert errors == []
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            sock.close()
            browser.close()
