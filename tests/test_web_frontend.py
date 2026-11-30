import re
"""Browser regressions for confirmation cards; requires a built UI and Playwright Chromium."""
from pathlib import Path
import socket
import threading
import time

import pytest
import uvicorn

from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.serve_app import create_serve_app
from ancor.web.chat_store import ChatStore


@pytest.mark.parametrize('action', ['commit', 'edit_commit', 'discard'])
def test_chat_confirmation_keeps_page_visible(tmp_path, monkeypatch, action):
    playwright = pytest.importorskip('playwright.sync_api')
    if not (Path(__file__).parents[1] / 'ancor/web/dist/index.html').exists():
        pytest.skip('Build the Web UI with npm run build first')

    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text('{}\n')
    cfg = load_config(cfg_path, store_path_override=tmp_path / 'requests.db')
    # create_serve_app sets these for subprocesses; restore them after the test.
    for name in ('ANCOR_STORE_PATH', 'ANCOR_NOTIFICATIONS_PATH'):
        monkeypatch.setenv(name, '')
    app = create_serve_app(cfg)
    core = AncorCore(cfg)
    proposal = core.change_propose(
        operations=[{'op': 'create', 'title': 'Browser draft', 'fields': {'outcome': ['Deliver a checklist']}}],
        input_text='create a trial request', actor='web-interactor', source_kind='web_interactor',
    )
    chats = ChatStore(cfg.runtime_dir / 'web_chat.db')
    thread = chats.create_thread(scope_key='global')
    chats.add_message(thread['id'], role='assistant', content='Review the draft.', proposal_ids=[proposal['id']])

    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip('Install the browser with python -m playwright install chromium')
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
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{port}')
            page.locator('.nav-rail').get_by_role('button', name='对话', exact=True).click()
            playwright.expect(page.get_by_text('新建需求确认卡', exact=False)).to_be_visible()
            if action == 'edit_commit':
                page.locator('input').fill('Edited browser draft')
            if action == 'discard':
                page.get_by_role('button', name='取消', exact=True).click()
            else:
                if action == 'commit':
                    page.route('**/api/web/requests/*', lambda route: route.fulfill(status=500, body='Internal Server Error'))
                page.get_by_role('button', name='确认创建并锚定', exact=False).click()
            terminal = '已取消该提案' if action == 'discard' else '已确认锚定'
            playwright.expect(page.get_by_text(terminal, exact=False).first).to_be_visible()
            assert errors == []
            if action != 'discard':
                requests = core.store.snapshot()['requests']
                request_id = requests[0]['id']
                page.get_by_role('button', name='查看需求', exact=True).click()
                if action == 'commit':
                    playwright.expect(page.get_by_role('alert')).to_contain_text('需求详情加载失败')
                    page.unroute('**/api/web/requests/*')
                    page.get_by_role('button', name='重新加载', exact=True).click()
                title = 'Edited browser draft' if action == 'edit_commit' else 'Browser draft'
                playwright.expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()
                playwright.expect(page.get_by_text('Deliver a checklist', exact=True)).to_be_visible()
                assert errors == []
                core.judge_gate.apply_verdict(
                    request_id, generation=1, decision='reject', summary='Verify delivery',
                    feedback=['Check all items'], runtime=[{'model': 'test-model', 'provider': 'test'}],
                )
                page.reload()
                page.locator('.nav-rail').get_by_role('button', name='需求', exact=True).click()
                playwright.expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()
                assert errors == []
            requests = core.store.snapshot()['requests']
            assert len(requests) == (0 if action == 'discard' else 1)
            if action == 'edit_commit':
                assert requests[0]['title'] == 'Edited browser draft'
            # Reloading the historical chat must also render its terminal card.
            page.reload()
            page.locator('.nav-rail').get_by_role('button', name='对话', exact=True).click()
            playwright.expect(page.get_by_text(terminal, exact=False).first).to_be_visible()
            assert errors == []
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            browser.close()
            sock.close()


@pytest.mark.parametrize('entry', ['inbox', 'request'])
def test_delivery_preview_download_and_explicit_acceptance(tmp_path, monkeypatch, entry):
    playwright = pytest.importorskip('playwright.sync_api')
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text('{}\n')
    cfg = load_config(cfg_path, store_path_override=tmp_path / 'requests.db')
    for name in ('ANCOR_STORE_PATH', 'ANCOR_NOTIFICATIONS_PATH'):
        monkeypatch.setenv(name, '')
    app = create_serve_app(cfg)
    core = AncorCore(cfg)
    req = core.request_create(title='验收示例清单', fields={'outcome': ['三项日常任务']})['request']
    file = tmp_path / '今日待办.md'
    file.write_text('今日待办\n1. 整理房间\n2. 购买食材\n3. 散步\n', encoding='utf-8')
    goal = core.goal_spawn({'request_ref': {'id': req['id'], 'generation': 1}, 'objective': 'Write checklist', 'done_criteria': 'Three items'})
    core.goal_report(goal['goal_id'], {'request_generation': 1, 'status': 'completed', 'summary': 'Checklist ready',
                                     'artifacts': [{'path': str(file), 'desc': '三项日常待办'}]})
    content = core.store.content(req['id'])
    core.judge_gate.apply_verdict(
        req['id'], generation=1, decision='accept', summary='清单已核验',
        evidence={'generation': 1, 'coverage': [
            {'version_id': p['version_id'], 'satisfied': True, 'evidence': 'Checked all three items'}
            for points in content['fields'].values() for p in points
        ], 'verification': ['Checked all items'], 'artifacts': [str(file)]},
    )
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip('Install the browser with python -m playwright install chromium')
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
                time.sleep(.01)
            assert server.started
            page = browser.new_page(viewport={'width': 1280, 'height': 900})
            page.add_init_script("localStorage.setItem('ancor.uiMode', 'advanced')")
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{port}')
            nav = page.locator('.nav-rail')
            playwright.expect(nav.get_by_role('button', name=re.compile(r'^待办(?: \d+)?$'))).to_be_visible()
            playwright.expect(nav.get_by_role('button', name='系统', exact=True)).to_be_visible()
            playwright.expect(nav.get_by_role('button', name='ANCOR', exact=True)).to_have_count(0)
            brand = nav.locator('.brand-mark')
            background = brand.evaluate('(el) => getComputedStyle(el).backgroundColor')
            brand.hover()
            assert brand.evaluate('(el) => getComputedStyle(el).cursor') == 'default'
            assert brand.evaluate('(el) => getComputedStyle(el).backgroundColor') == background
            if entry == 'request':
                nav.get_by_role('button', name='需求', exact=True).click()
                playwright.expect(page.get_by_role('heading', name='交付成果', exact=True)).to_be_visible()
            else:
                page.locator('.disclosure-row').first.click()
            playwright.expect(page.get_by_text('今日待办.md', exact=True)).to_be_visible()
            page.get_by_role('button', name='预览内容', exact=True).click()
            preview = page.get_by_role('dialog', name='交付成果预览')
            playwright.expect(preview.locator('pre')).to_contain_text('整理房间')
            preview.get_by_role('button', name='关闭预览').click()
            with page.expect_download() as download_info:
                page.get_by_role('link', name='下载文件', exact=True).click()
            download = download_info.value
            assert download.suggested_filename == file.name
            assert Path(download.path()).read_bytes() == file.read_bytes()
            page.get_by_role('button', name='验收交付', exact=True).click()
            dialog = page.get_by_role('dialog', name='确认验收此需求？', exact=True)
            playwright.expect(dialog).to_be_visible()
            assert core.store.get_request(req['id'])['status'] == 'awaiting_acceptance'
            dialog.get_by_role('button', name='暂不验收').click()
            playwright.expect(dialog).to_have_count(0)
            assert core.store.get_request(req['id'])['status'] == 'awaiting_acceptance'
            page.get_by_role('button', name='验收交付', exact=True).click()
            dialog.get_by_role('button', name='确认验收并结项').click()
            playwright.expect(dialog).to_have_count(0)
            assert core.store.get_request(req['id'])['status'] == 'accepted'
            nav.get_by_role('button', name='需求', exact=True).click()
            playwright.expect(page.get_by_role('heading', name='交付成果', exact=True)).to_be_visible()
            playwright.expect(page.get_by_text('今日待办.md', exact=True)).to_be_visible()
            nav.get_by_role('button', name=re.compile(r'^待办(?: \d+)?$')).click()
            playwright.expect(page.get_by_text('当前暂无进行中的需求', exact=True)).to_be_visible()
            playwright.expect(page.get_by_text('全部平稳推进中', exact=True)).to_have_count(0)
            page.get_by_role('button', name='查看需求', exact=True).click()
            playwright.expect(page.get_by_role('heading', name='交付成果', exact=True)).to_be_visible()
            assert errors == []
        finally:
            browser.close()
            server.should_exit = True
            worker.join(timeout=5)
            sock.close()


def test_paused_request_hidden_from_inbox_and_active_list(tmp_path, monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text('{}\n')
    cfg = load_config(cfg_path, store_path_override=tmp_path / 'requests.db')
    for name in ('ANCOR_STORE_PATH', 'ANCOR_NOTIFICATIONS_PATH'):
        monkeypatch.setenv(name, '')
    app = create_serve_app(cfg)
    core = AncorCore(cfg)
    paused = core.request_create(
        title='Paused request', fields={'outcome': ['parked work']}
    )['request']
    core.request_create(title='Active request', fields={'outcome': ['live work']})
    core.question_create(
        request_id=paused['id'], question_id='q-paused',
        body='Still needed?', reason='clarify',
    )
    core.request_pause(paused['id'], reason='user paused')
    core.store.finalize_transition(paused['id'])
    assert core.store.get_request(paused['id'])['status'] == 'paused'

    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip('Install the browser with python -m playwright install chromium')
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
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{port}')
            playwright.expect(page.get_by_text('当前无需你处理', exact=True)).to_be_visible()
            assert page.get_by_text('Paused request', exact=True).count() == 0

            nav = page.locator('.nav-rail')
            nav.get_by_role('button', name='需求', exact=True).click()
            playwright.expect(page.get_by_text('Active request', exact=True).first).to_be_visible()
            assert page.get_by_text('Paused request', exact=True).count() == 0

            page.get_by_role('button', name='全部', exact=True).click()
            playwright.expect(page.get_by_text('Paused request', exact=True).first).to_be_visible()
            assert errors == []
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            browser.close()
            sock.close()
