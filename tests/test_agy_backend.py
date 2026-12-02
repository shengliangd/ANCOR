from __future__ import annotations

import json
from pathlib import Path

from ancor.backends import AgyBackend, BackendRouter, LaunchSpec
from ancor.backends.base import cleanup_launch_files
from ancor.backends.registry import ADAPTER_CLASSES
from ancor.config import load_config
from ancor.installer import TARGETS, check_target, install_target, uninstall_target


def test_agy_registered_and_routable(tmp_path: Path):
    assert 'agy' in ADAPTER_CLASSES
    assert ADAPTER_CLASSES['agy'] is AgyBackend

    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'store_path: {tmp_path / "requests.db"}\n'
        'default_backend: agy\n'
        'backends:\n'
        '  agy:\n'
        '    adapter: agy\n'
        '    command: agy\n',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    router = BackendRouter(cfg)
    for role in ('root', 'judge', 'goal', 'interactor'):
        route = router.resolve(role=role)
        assert isinstance(route.backend, AgyBackend)


def test_build_command_readonly_and_goal(tmp_path: Path):
    backend = AgyBackend(name='agy', command='agy', default_args=['--model', 'gemini-4'])

    ro_cmd, _, cleanup = backend.build_command(
        LaunchSpec(
            role='judge',
            prompt='check status',
            system_prompt='Be strict.',
            writable_dirs=[tmp_path / 'ignored'],
        )
    )
    try:
        assert len(cleanup) == 1
        assert ro_cmd[:5] == ['agy', '--model', 'gemini-4', '--output-format', 'stream-json']
        assert '--disable-slash-commands' in ro_cmd
        assert '--sandbox' in ro_cmd
        assert '--mode' not in ro_cmd
        assert '--add-dir' not in ro_cmd
        settings_path = Path(ro_cmd[ro_cmd.index('--settings') + 1])
        settings = json.loads(settings_path.read_text(encoding='utf-8'))
        assert settings == {'permissions': {'deny': ['write_file(*)', 'command(*)']}}
        assert ro_cmd[-1] == '-p=Be strict.\n\ncheck status'
    finally:
        cleanup_launch_files(cleanup)
    assert not cleanup[0].exists()

    cwd_dir = tmp_path / 'cwd'
    goal_dir = tmp_path / 'work'
    cwd_dir.mkdir()
    goal_dir.mkdir()
    goal_cmd, _, goal_cleanup = backend.build_command(
        LaunchSpec(
            role='goal',
            prompt='fix bug',
            system_prompt='Should not repeat on resume.',
            session_id='conv-123',
            cwd=cwd_dir,
            writable_dirs=[cwd_dir, goal_dir, goal_dir],
            extra_args=['--effort', 'high'],
        )
    )
    assert goal_cleanup == []
    assert '--mode' not in goal_cmd
    add_dirs = [goal_cmd[i + 1] for i, tok in enumerate(goal_cmd) if tok == '--add-dir']
    assert add_dirs == [str(goal_dir)]
    assert '-r' in goal_cmd and 'conv-123' in goal_cmd
    assert '--effort' in goal_cmd and 'high' in goal_cmd
    assert goal_cmd[-1] == '-p=fix bug'

    mode_backend = AgyBackend(
        name='agy',
        command='agy',
        extra={'mode': 'accept-edits', 'dangerously_skip_permissions': True},
    )
    mode_cmd, _, _ = mode_backend.build_command(LaunchSpec(role='goal', prompt='run'))
    assert mode_cmd[mode_cmd.index('--mode') + 1] == 'accept-edits'
    assert '--dangerously-skip-permissions' in mode_cmd


def test_session_mcp_injection_stdio_http_and_native_isolation(tmp_path: Path):
    fake_home = tmp_path / 'home'
    global_cfg_dir = fake_home / '.gemini' / 'config'
    global_cfg_dir.mkdir(parents=True)
    (global_cfg_dir / 'mcp_config.json').write_text(
        json.dumps({'mcpServers': {'ancor': {'command': 'ancor', 'args': ['mcp']}}}),
        encoding='utf-8',
    )

    backend = AgyBackend(name='agy', command='agy', env={'HOME': str(fake_home)})
    cwd = tmp_path / 'workspace'
    cwd.mkdir()

    # Managed stdio launch with auto-approve + native ancor isolation
    cmd, _, cleanup = backend.build_command(
        LaunchSpec(
            role='judge',
            entry_point='runtime',
            prompt='verify',
            cwd=cwd,
            mcp_command=['python3', '-m', 'ancor.cli.main', 'mcp', '--role', 'judge'],
            env={'ANCOR_STORE_PATH': str(tmp_path / 'requests.db'), 'UNRELATED': 'skip'},
            mcp_auto_approve=True,
        )
    )
    try:
        assert len(cleanup) == 1
        overlay_dir = Path(cmd[cmd.index('--add-dir') + 1])
        mcp_cfg = json.loads((overlay_dir / '.agents' / 'mcp_config.json').read_text(encoding='utf-8'))
        servers = mcp_cfg['mcpServers']
        assert servers['ancor_managed']['command'] == 'python3'
        assert servers['ancor_managed']['args'] == ['-m', 'ancor.cli.main', 'mcp', '--role', 'judge']
        assert servers['ancor_managed']['env'] == {'ANCOR_STORE_PATH': str(tmp_path / 'requests.db')}
        assert servers['ancor_managed']['cwd'] == str(cwd)
        assert servers['ancor']['disabled'] is True

        settings = json.loads(Path(cmd[cmd.index('--settings') + 1]).read_text(encoding='utf-8'))
        assert settings['permissions']['deny'] == ['write_file(*)', 'command(*)']
        assert settings['permissions']['allow'] == ['mcp(ancor_managed/*)']
    finally:
        cleanup_launch_files(cleanup)
    assert not cleanup[0].exists()

    # Managed HTTP launch without native ancor entry must not create transport-less native entry
    (global_cfg_dir / 'mcp_config.json').write_text(json.dumps({'mcpServers': {}}), encoding='utf-8')
    http_cmd, _, http_cleanup = backend.build_command(
        LaunchSpec(
            role='interactor',
            entry_point='web',
            prompt='hello',
            mcp_url='http://127.0.0.1:8765/mcp/web_interactor/',
            mcp_auto_approve=True,
        )
    )
    try:
        overlay_dir = Path(http_cmd[http_cmd.index('--add-dir') + 1])
        mcp_cfg = json.loads((overlay_dir / '.agents' / 'mcp_config.json').read_text(encoding='utf-8'))
        assert set(mcp_cfg['mcpServers']) == {'ancor_managed'}
        assert mcp_cfg['mcpServers']['ancor_managed']['serverUrl'] == 'http://127.0.0.1:8765/mcp/web_interactor/'
    finally:
        cleanup_launch_files(http_cleanup)


def test_agy_installer_uses_gemini_config_skills_dir(tmp_path: Path, monkeypatch):
    monkeypatch.delenv('ANCOR_AGY_SKILLS_DIR', raising=False)
    expected = (tmp_path / '.gemini' / 'config' / 'skills' / 'ancor').resolve()
    assert TARGETS['agy'].skills_dir(home=tmp_path) == expected

    res = install_target('agy', home=tmp_path)
    assert Path(res['destination']) == expected
    assert (expected / 'SKILL.md').is_file()
    assert check_target('agy', home=tmp_path)['up_to_date'] is True

    un = uninstall_target('agy', home=tmp_path)
    assert un['removed'] is True
    assert not expected.exists()


def test_parse_output_and_chat_events():
    backend = AgyBackend(name='agy', command='agy')

    init_line = json.dumps({
        'event': 'init',
        'conversation_id': 'conv-abc',
        'init': {'model': 'gemini-4-neon-medium'},
    })
    ev = backend.parse_output_line(init_line)
    assert ev is not None and ev.kind == 'session' and ev.session_id == 'conv-abc'
    assert backend.parse_output_line(init_line, is_stderr=True) is None

    chat_ev = backend.parse_chat_event(init_line)
    assert len(chat_ev) == 2
    assert chat_ev[0].kind == 'session' and chat_ev[0].session_id == 'conv-abc'
    assert chat_ev[1].kind == 'model' and chat_ev[1].model == 'gemini-4-neon-medium' and chat_ev[1].provider == 'google'
    assert backend.parse_chat_event('warning: something\n', is_stderr=True) == []

    tool_start = json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_index': 2,
            'state': 'ACTIVE',
            'step_type': 'tool',
            'tool_name': 'write_file',
            'tool_info': {'name': 'write_file', 'parameters': {'Path': '/tmp/a.py'}},
        },
    })
    start_events = backend.parse_chat_event(tool_start)
    assert len(start_events) == 1
    assert start_events[0].kind == 'tool_start'
    assert start_events[0].tool_name == 'write_file'
    assert start_events[0].tool_id == '2'
    assert start_events[0].tool_args == {'Path': '/tmp/a.py'}

    tool_end = json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_index': 2,
            'state': 'DONE',
            'step_type': 'tool',
            'tool_name': 'write_file',
            'tool_info': {'name': 'write_file', 'output': 'ok'},
        },
    })
    end_events = backend.parse_chat_event(tool_end)
    assert len(end_events) == 1 and end_events[0].kind == 'tool_end' and end_events[0].tool_result == 'ok'

    delta_line = json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_index': 3,
            'state': 'ACTIVE',
            'step_type': 'agent_response',
            'text_delta': 'Hello',
        },
    })
    delta_events = backend.parse_chat_event(delta_line)
    assert len(delta_events) == 1 and delta_events[0].kind == 'delta' and delta_events[0].text == 'Hello'

    result_ok = json.dumps({'event': 'result', 'result': {'status': 'SUCCESS'}})
    assert backend.parse_output_line(result_ok) is None
    assert backend.parse_chat_event(result_ok)[0].kind == 'done'

    result_err = json.dumps({'event': 'result', 'result': {'status': 'FAILED', 'error': 'boom'}})
    out_err = backend.parse_output_line(result_err)
    assert out_err is not None and out_err.kind == 'error' and out_err.error == 'boom'
    chat_err = backend.parse_chat_event(result_err)
    assert len(chat_err) == 1 and chat_err[0].kind == 'error' and chat_err[0].error == 'boom'


def test_web_update_categories_persists_and_validates(tmp_path: Path):
    from fastapi.testclient import TestClient
    from ancor.serve_app import create_serve_app

    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'store_path: {tmp_path / "requests.db"}\n'
        'default_backend: agy\n'
        'backends:\n'
        '  agy:\n'
        '    adapter: agy\n'
        '    command: agy\n'
        '  codex:\n'
        '    adapter: codex\n'
        '    command: codex\n'
        'categories:\n'
        '  lead:\n'
        '    backend: agy\n'
        '    args: ["--model", "gemini-4-neon-medium"]\n'
        '    fallbacks:\n'
        '      - backend: codex\n'
        '        args: ["-m", "gpt-6.1-sol"]\n',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    client = TestClient(create_serve_app(cfg))

    st = client.get('/api/web/system/status')
    assert st.status_code == 200
    body = st.json()
    assert body['backends'] == ['agy', 'codex']
    assert body['categories']['lead']['backend'] == 'agy'

    upd = client.put('/api/web/system/categories', json={
        'categories': {
            'lead': {
                'backend': 'codex',
                'args': ['-m', 'gpt-6.1-sol'],
                'fallbacks': [{'backend': 'agy', 'args': ['--model', 'gemini-4-neon-medium']}],
            },
        },
    })
    assert upd.status_code == 200
    assert upd.json()['persisted'] is True
    assert upd.json()['categories']['lead']['backend'] == 'codex'

    reloaded = load_config(cfg_path)
    assert reloaded.categories['lead'].backend == 'codex'
    assert reloaded.categories['lead'].fallbacks[0].backend == 'agy'

    bad = client.put('/api/web/system/categories', json={
        'categories': {'lead': {'backend': 'nonexistent', 'args': [], 'fallbacks': []}},
    })
    assert bad.status_code == 400
