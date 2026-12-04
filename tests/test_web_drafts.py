"""Exercise automatic drafts against real browser storage and network failures."""
import json
from pathlib import Path
import re
import socket
import sys
import threading
import time

import pytest
import uvicorn

from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.serve_app import create_serve_app
from ancor.web.chat_store import ChatStore


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    pw_api = pytest.importorskip('playwright.sync_api')
    config = tmp_path / 'config.yaml'
    config.write_text(f'backends:\n  codex:\n    adapter: codex\n    command: {sys.executable}\n')
    cfg = load_config(config, store_path_override=tmp_path / 'requests.db')
    for name in ('ANCOR_STORE_PATH', 'ANCOR_NOTIFICATIONS_PATH'):
        monkeypatch.setenv(name, '')
    app = create_serve_app(cfg)
    core = AncorCore(cfg)
    chats = ChatStore(cfg.runtime_dir / 'web_chat.db')
    with pw_api.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip('Install the browser with python -m playwright install chromium')
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={'width': 1280, 'height': 950})
        page = context.new_page()
        page.add_init_script("localStorage.setItem('ancor.uiMode','advanced')")
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', timeout_graceful_shutdown=1))
        worker = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        worker.start()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield page, context, core, chats, f'http://127.0.0.1:{sock.getsockname()[1]}', pw_api.expect
            assert errors == []
        finally:
            browser.close()
            server.should_exit = True
            worker.join(timeout=5)
            sock.close()


def navigate(page, tab):
    page.locator('.nav-rail').get_by_role('button', name=tab, exact=True).click()


def composer(page):
    return page.get_by_placeholder(re.compile('直接说你的想法'))


def test_chat_and_proposal_drafts_restore_without_crossing_scopes(workbench):
    page, context, core, chats, url, expect = workbench
    proposal = core.change_propose(
        operations=[{'op': 'create', 'title': 'Original title', 'fields': {'outcome': ['Original goal']}}],
        input_text='draft a request', actor='web-interactor', source_kind='web_interactor',
    )
    thread = chats.create_thread(scope_key='global')
    chats.add_message(thread['id'], role='assistant', content='Draft ready', proposal_ids=[proposal['id']])
    page.goto(url)
    navigate(page, '对话')
    composer(page).fill('保留空格和换行\n  未发送的想法  ')
    page.locator('input').fill('Edited locally')
    page.locator('textarea').first.fill('Local proposal goal')
    page.reload()
    navigate(page, '对话')
    expect(composer(page)).to_have_value('保留空格和换行\n  未发送的想法  ')
    expect(page.locator('input')).to_have_value('Edited locally')
    expect(page.locator('textarea').first).to_have_value('Local proposal goal')
    assert core.change_get(proposal['id'])['operations'][0]['title'] == 'Original title'
    navigate(page, '需求')
    page.get_by_role('button', name='新建', exact=True).click()
    expect(composer(page)).to_have_value('')
    composer(page).fill('另一个会话的草稿')
    page.get_by_role('button', name='关闭', exact=True).click()
    navigate(page, '对话')
    expect(composer(page)).to_have_value('保留空格和换行\n  未发送的想法  ')
    navigate(page, '需求')
    page.get_by_role('button', name='新建', exact=True).click()
    expect(composer(page)).to_have_value('另一个会话的草稿')
    assert [m['role'] for m in chats.list_messages(thread['id'])] == ['assistant']
    page.get_by_role('button', name='关闭', exact=True).click()
    navigate(page, '对话')
    page.route('**/changes/*/commit', lambda route: route.abort())
    page.get_by_role('button', name='确认创建并锚定', exact=False).click()
    expect(page.get_by_text(re.compile('提交失败'))).to_be_visible()
    expect(page.locator('input')).to_have_value('Edited locally')
    page.unroute('**/changes/*/commit')
    page.get_by_role('button', name='确认创建并锚定', exact=False).click()
    expect(page.get_by_text('已确认锚定', exact=False).first).to_be_visible()
    assert core.store.snapshot()['requests'][0]['title'] == 'Edited locally'
    expect(composer(page)).to_have_value('保留空格和换行\n  未发送的想法  ')
    assert page.evaluate('(key) => localStorage.getItem(key)', f"ancor.draft.v1:proposal:{proposal['id']}") is None


def test_offline_send_and_delayed_ack_preserve_newer_input(workbench):
    page, context, core, chats, url, expect = workbench
    thread = chats.create_thread(scope_key='global')
    page.goto(url)
    navigate(page, '对话')
    composer(page).fill('断线也不要丢失')
    context.set_offline(True)
    page.locator('.ant-sender').get_by_role('button', name='arrow-up', exact=True).click()
    expect(page.locator('.ant-sender').get_by_role('button', name='arrow-up', exact=True)).to_be_visible()
    expect(composer(page)).to_have_value('断线也不要丢失')
    expect(page.get_by_text('连接中断，草稿已保存在本机', exact=True)).to_be_visible()
    key = f"ancor.draft.v1:chat:{thread['id']}"
    pending_id = page.evaluate('(key) => JSON.parse(localStorage.getItem(key)).value.clientMessageId', key)
    assert pending_id
    context.set_offline(False)
    page.reload()
    navigate(page, '对话')
    expect(composer(page)).to_have_value('断线也不要丢失')
    held = []
    def intercept(route):
        if route.request.method == 'POST':
            held.append(route)
        else:
            route.continue_()
    page.route('**/chat/threads/*/messages', intercept)
    page.locator('.ant-sender').get_by_role('button', name='arrow-up', exact=True).click()
    expect(page.locator('.ant-sender').get_by_role('button', name='Stop loading', exact=True)).to_be_visible()
    composer(page).fill('等待回执期间新输入的内容')
    assert held[0].request.post_data_json['client_message_id'] == pending_id
    message = {'id': 9001, 'role': 'user', 'thread_id': thread['id'], 'content': '断线也不要丢失', 'client_message_id': pending_id}
    held[0].fulfill(content_type='text/event-stream', body='data: ' + json.dumps({'type': 'user_message', 'message': message}) + '\n\ndata: {"type":"done"}\n\n')
    expect(page.locator('.ant-sender').get_by_role('button', name='arrow-up', exact=True)).to_be_visible()
    expect(composer(page)).to_have_value('等待回执期间新输入的内容')
    page.reload()
    navigate(page, '对话')
    expect(composer(page)).to_have_value('等待回执期间新输入的内容')


def test_lost_receipt_is_reconciled_with_persisted_message(workbench):
    page, context, core, chats, url, expect = workbench
    thread = chats.create_thread(scope_key='global')
    page.goto(url)
    navigate(page, '对话')
    composer(page).fill('服务端收到但回执丢失')
    context.set_offline(True)
    page.locator('.ant-sender').get_by_role('button', name='arrow-up', exact=True).click()
    expect(page.locator('.ant-sender').get_by_role('button', name='arrow-up', exact=True)).to_be_visible()
    key = f"ancor.draft.v1:chat:{thread['id']}"
    client_id = page.evaluate('(key) => JSON.parse(localStorage.getItem(key)).value.clientMessageId', key)
    chats.add_message(thread['id'], role='user', content='服务端收到但回执丢失', client_message_id=client_id)
    context.set_offline(False)
    page.reload()
    navigate(page, '对话')
    expect(composer(page)).to_have_value('')
    expect(page.get_by_text('服务端收到但回执丢失', exact=True)).to_be_visible()
    assert page.evaluate('(key) => localStorage.getItem(key)', key) is None


def test_request_edits_restore_and_remain_uncommitted(workbench):
    page, context, core, chats, url, expect = workbench
    first = core.request_create(title='First request', fields={'outcome': ['Original goal']})['request']
    core.request_create(title='Second request', fields={'outcome': ['Second goal']})
    page.goto(url)
    navigate(page, '需求')
    page.locator('.roster-col').get_by_text('First request', exact=True).click()
    page.get_by_role('button', name='补充目标', exact=True).click()
    field = page.get_by_role('textbox', name='补充目标内容', exact=True)
    field.fill('还没暂存的新增目标')
    page.locator('.roster-col').get_by_text('Second request', exact=True).click()
    expect(field).to_have_count(0)
    page.locator('.roster-col').get_by_text('First request', exact=True).click()
    expect(field).to_have_value('还没暂存的新增目标')
    page.reload()
    navigate(page, '需求')
    expect(field).to_have_value('还没暂存的新增目标')
    page.get_by_role('button', name='暂存', exact=True).click()
    page.reload()
    navigate(page, '需求')
    expect(page.get_by_text('已暂存 1 项修改（尚未生效）', exact=False)).to_be_visible()
    page.get_by_role('button', name='编辑', exact=True).click()
    page.locator('textarea').fill('还没确认的条目修订')
    page.reload()
    navigate(page, '需求')
    expect(page.locator('textarea')).to_have_value('还没确认的条目修订')
    assert [p['body'] for p in core.store.content(first['id'])['fields']['outcome']] == ['Original goal']


def test_quick_reply_and_memory_drafts_are_local(workbench):
    page, context, core, chats, url, expect = workbench
    req = core.request_create(title='Needs answer', fields={'outcome': ['Deliver report']})['request']
    core.question_create(request_id=req['id'], question_id='draft-question', body='What format?', reason='Choose output')
    core.memory_write('environment/draft-test.md', 'Original memory')
    original_memory = core.memory_read('environment/draft-test.md')['content']
    page.goto(url)
    page.locator('.disclosure-row').filter(has_text='Needs answer').click()
    page.get_by_role('button', name='直接简短回复', exact=True).click()
    page.get_by_placeholder('输入简短答复…').fill('尚未提交的回复')
    page.reload()
    expect(page.get_by_placeholder('输入简短答复…')).to_have_value('尚未提交的回复')
    assert core.question_get('draft-question')['replies'] == []
    navigate(page, '系统')
    page.get_by_role('button', name='environment/draft-test.md', exact=True).click()
    expect(page.locator('textarea')).to_have_value(original_memory)
    page.locator('textarea').fill('Unsubmitted memory edit')
    page.reload()
    navigate(page, '系统')
    expect(page.locator('textarea')).to_have_value('Unsubmitted memory edit')
    assert core.memory_read('environment/draft-test.md')['content'] == original_memory


def test_unavailable_local_storage_keeps_input_and_reports_failure(workbench):
    page, context, core, chats, url, expect = workbench
    page.add_init_script("Storage.prototype.setItem = function() { throw new DOMException('full', 'QuotaExceededError'); }")
    page.goto(url)
    navigate(page, '对话')
    composer(page).fill('仍保留在当前页面')
    expect(composer(page)).to_have_value('仍保留在当前页面')
    expect(page.get_by_text('本机暂无法保存，草稿仅保留在当前页面', exact=True)).to_be_visible()
    navigate(page, '需求')
    navigate(page, '对话')
    expect(composer(page)).to_have_value('仍保留在当前页面')
