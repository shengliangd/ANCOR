"""Unit tests for the DeepSeek Harness (dsh) ExecutionBackend adapter."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from ancor.backends import BackendRegistry, BackendRouter, DshBackend, LaunchSpec
from ancor.backends.base import cleanup_launch_files
from ancor.config import load_config


def test_dsh_build_command_root_readonly_and_patch(tmp_path):
    be = DshBackend(name='dsh', command='dsh', default_args=['-m', 'deepseek-flash'])
    spec = LaunchSpec(
        role='root',
        prompt='Inspect pending events',
        system_prompt='You are ANCOR root.',
        extra_args=['-m', 'deepseek-v4-pro', '--reasoning', 'high'],
        mcp_command=['/root/.ancor/venv/bin/ancor', 'mcp', '--role', 'root'],
        env={'ANCOR_STORE_PATH': '/root/.ancor/requests.db'},
        cwd=tmp_path,
    )
    cmd, env, cleanup = be.build_command(spec)
    try:
        assert cmd[0] == 'dsh'
        assert cmd[1] == 'headless'
        assert '--json' in cmd
        assert '--permission-mode' in cmd
        assert cmd[cmd.index('--permission-mode') + 1] == 'read-only'
        assert cmd[cmd.index('--approval-policy') + 1] == 'never'
        assert '-m' not in cmd  # consumed into patch YAML
        assert '--reasoning' not in cmd  # consumed into patch YAML
        assert cmd[-1] == 'Inspect pending events'
        assert env['ANCOR_ROLE'] == 'root'

        assert len(cleanup) == 1
        patch_path = cleanup[0]
        assert patch_path.is_file()
        assert cmd[cmd.index('--patch') + 1] == str(patch_path)

        patch = yaml.safe_load(patch_path.read_text(encoding='utf-8'))
        by_id = {e['id']: e for e in patch if 'id' in e}
        assert by_id['agent-default-model']['config'] == {
            'provider': 'deepseek-official',
            'model': 'deepseek-v4-pro',
            'reasoningEffort': 'high',
        }
        assert by_id['system-prompt']['config']['personaPrefix'] == 'You are ANCOR root.'
        inserts = [item for e in patch if 'insert' in e for item in e['insert']]
        assert len(inserts) == 1
        assert inserts[0]['name'] == '@deepseek-ai/dsh-mcp-client'
        assert inserts[0]['config']['serverName'] == 'ancor'
        assert inserts[0]['config']['transport'] == 'stdio'
        assert inserts[0]['config']['command'] == '/root/.ancor/venv/bin/ancor'
        assert inserts[0]['config']['env'] == {'ANCOR_STORE_PATH': '/root/.ancor/requests.db'}
    finally:
        cleanup_launch_files(cleanup)
    assert not patch_path.exists()


def test_dsh_build_command_goal_resume_and_workspace_write(tmp_path):
    extra_dir = tmp_path / 'extra'
    extra_dir.mkdir()
    be = DshBackend(name='dsh', command='dsh', extra={'permission_mode': 'workspace-write'})
    spec = LaunchSpec(
        role='goal',
        goal_id='g_1',
        session_id='session-1234',
        prompt='Continue goal',
        mcp_url='http://127.0.0.1:9090/mcp',
        cwd=tmp_path,
        writable_dirs=[tmp_path, extra_dir],
    )
    cmd, env, cleanup = be.build_command(spec)
    try:
        assert cmd[cmd.index('--permission-mode') + 1] == 'workspace-write'
        assert cmd[cmd.index('--session-id') + 1] == 'session-1234'
        assert '--add-dir' in cmd
        assert str(extra_dir) in cmd
        assert env['GOAL_ID'] == 'g_1'
        patch = yaml.safe_load(cleanup[0].read_text(encoding='utf-8'))
        inserts = [item for e in patch if 'insert' in e for item in e['insert']]
        assert inserts[0]['config']['transport'] == 'streamable-http'
        assert inserts[0]['config']['url'] == 'http://127.0.0.1:9090/mcp'
    finally:
        cleanup_launch_files(cleanup)


def test_dsh_parse_output_line_and_chat_events():
    be = DshBackend(name='dsh', command='dsh')

    ev_sess = be.parse_output_line(json.dumps({'type': 'session', 'sessionId': 'session-abc'}))
    assert ev_sess is not None and ev_sess.kind == 'session' and ev_sess.session_id == 'session-abc'

    ev_cmp = be.parse_output_line(json.dumps({'type': 'status', 'phase': 'compaction_done'}))
    assert ev_cmp is not None and ev_cmp.kind == 'compaction'

    ev_err = be.parse_output_line(json.dumps({
        'type': 'final',
        'sessionId': 'session-abc',
        'reason': {'kind': 'error', 'message': 'rate limited'},
    }))
    assert ev_err is not None and ev_err.kind == 'error' and 'rate limited' in (ev_err.error or '')

    c_think = be.parse_chat_event(json.dumps({'type': 'thinking', 'text': 'checking'}))
    assert len(c_think) == 1 and c_think[0].kind == 'thinking' and c_think[0].text == 'checking'

    c_txt = be.parse_chat_event(json.dumps({'type': 'text', 'text': 'hello'}))
    assert len(c_txt) == 1 and c_txt[0].kind == 'delta' and c_txt[0].text == 'hello'

    c_tc = be.parse_chat_event(json.dumps({
        'type': 'tool_call', 'callId': 'c1', 'tool': 'mcp__ancor__ancor_overview', 'input': {},
    }))
    assert len(c_tc) == 1 and c_tc[0].kind == 'tool_start' and c_tc[0].tool_name == 'mcp__ancor__ancor_overview'

    c_tr = be.parse_chat_event(json.dumps({
        'type': 'tool_result', 'callId': 'c1', 'tool': 'mcp__ancor__ancor_overview', 'result': '{"ok":true}',
    }))
    assert len(c_tr) == 1 and c_tr[0].kind == 'tool_end' and c_tr[0].tool_result == '{"ok":true}'

    c_done = be.parse_chat_event(json.dumps({
        'type': 'final', 'sessionId': 'session-abc', 'reason': {'kind': 'completed'}, 'text': 'hello',
    }))
    assert [e.kind for e in c_done] == ['session', 'done']


def test_dsh_registered_in_config_and_router(tmp_path):
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
default_backend: dsh
backends:
  dsh:
    adapter: dsh
    command: dsh
categories:
  root:
    backend: dsh
    args: ["-m", "deepseek-v4-pro"]
  fast:
    backend: dsh
    args: ["-m", "deepseek-flash"]
role_policy:
  require_readonly_fence_for: ["root", "judge"]
  allow_soft_fence_backends: []
''',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    reg = BackendRegistry.from_config(cfg)
    router = BackendRouter(cfg, reg)
    route = router.resolve(role='root')
    assert isinstance(route.backend, DshBackend)
    assert route.args == ['-m', 'deepseek-v4-pro']


def test_bound_backend_in_cooldown_falls_back_to_dsh(tmp_path):
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
default_backend: codex
backends:
  codex:
    adapter: codex
    command: codex
  dsh:
    adapter: dsh
    command: dsh
categories:
  research:
    backend: codex
    args: ["-m", "gpt-6.1-sol"]
    fallbacks:
      - backend: dsh
        args: ["-m", "deepseek-flash", "--reasoning", "high"]
''',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    router = BackendRouter(cfg, BackendRegistry.from_config(cfg))
    # Before cooldown, bound_backend='codex' stays locked to codex.
    r1 = router.resolve(role='goal', category='research', bound_backend='codex', bound_args=['-m', 'gpt-6.1-sol'])
    assert r1.backend.name == 'codex'
    assert r1.fallback_used is False
    # After cooldown, bound_backend='codex' must fall back to dsh.
    router.mark_backend_cooldown('codex', seconds=600)
    r2 = router.resolve(role='goal', category='research', bound_backend='codex', bound_args=['-m', 'gpt-6.1-sol'])
    assert r2.backend.name == 'dsh'
    assert r2.fallback_used is True
    assert r2.args == ['-m', 'deepseek-flash', '--reasoning', 'high']
