"""Tests for standalone config, ExecutionBackend adapters, BackendRouter, and multi-backend GoalRunner."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import stat
import sys

import pytest

from ancor.backends import (
    BackendCapabilities,
    BackendRegistry,
    BackendRouter,
    CodexBackend,
    ExecutionBackend,
    LaunchSpec,
)
from ancor.config import default_config_yaml, load_config
from ancor.core_api import AncorCore
from ancor.watcher import GoalRunner


class _SoftOnlyBackend(ExecutionBackend):
    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=False,
        supports_readonly_fence=False,
        supports_model_telemetry=False,
    )

    def build_command(self, spec: LaunchSpec):
        return [self.command, *self.default_args, *spec.extra_args, spec.prompt], self._base_env(spec), []


def _write_config(tmp_path: Path, extra_yaml: str = '') -> Path:
    db = tmp_path / 'requests.db'
    cfg = tmp_path / 'config.yaml'
    cfg.write_text(
        f'''
store_path: {db}
default_backend: secondary
backends:
  secondary:
    adapter: codex
    command: codex
  codex:
    adapter: codex
    command: codex
categories:
  root:
    backend: secondary
    args: ["-m", "root"]
  judge:
    backend: codex
    args: ["-m", "gpt-5.3-codex"]
    fallbacks:
      - backend: secondary
        args: ["-m", "judge"]
  coding:
    backend: codex
    args: ["-m", "gpt-5.3-codex", "-c", "model_reasoning_effort=high"]
    fallbacks:
      - backend: secondary
        args: ["-m", "coding"]
{extra_yaml}
''',
        encoding='utf-8',
    )
    return cfg


def test_shipped_adapters_and_named_routes_remain_configurable(tmp_path):
    from ancor.backends.registry import ADAPTER_CLASSES
    from ancor.installer import TARGETS

    assert set(ADAPTER_CLASSES) == {'agy', 'codex', 'dsh'}
    assert set(TARGETS) == {'agy', 'codex', 'hermes'}
    path = tmp_path / 'config.yaml'
    path.write_text(default_config_yaml(tmp_path / 'requests.db'))
    config = load_config(path)
    assert set(config.backends) == {'agy', 'codex', 'dsh'}
    assert config.default_backend == 'agy'

    path.write_text('backends:\n  research:\n    adapter: codex\n')
    config = load_config(path)
    route = BackendRouter(config).resolve(role='goal')
    assert route.backend.name == 'research'
    assert route.backend.command == 'codex'


@pytest.mark.parametrize('adapter', ['hermes', 'unknown'])
def test_unregistered_adapters_fail_explicitly(tmp_path, adapter):
    path = tmp_path / 'config.yaml'
    path.write_text(f'backends:\n  old:\n    adapter: {adapter}\n')
    with pytest.raises(ValueError, match='unsupported backend adapter'):
        load_config(path)


def test_adapter_extension_needs_no_router_or_selector_changes(tmp_path, monkeypatch):
    from ancor.backends.registry import ADAPTER_CLASSES
    from ancor.web.chat_relay import list_harnesses

    monkeypatch.setitem(ADAPTER_CLASSES, 'example', _SoftOnlyBackend)
    path = tmp_path / 'config.yaml'
    path.write_text(f'''store_path: {tmp_path / 'requests.db'}
default_backend: experiment
backends:
  experiment:
    adapter: example
    command: {sys.executable}
web:
  chat_presets:
    - id: experimental
      backend: experiment
      args: ["model-option"]
''')
    config = load_config(path)
    route = BackendRouter(config).resolve(role='goal')
    assert type(route.backend) is _SoftOnlyBackend
    assert route.backend.name == 'experiment'
    harnesses = list_harnesses(config)
    assert any(h.id == 'preset:experimental' and h.backend == 'experiment' for h in harnesses)


def test_config_loads_backends_categories_and_notifiers(tmp_path, monkeypatch):
    monkeypatch.setenv('TEST_HOOK_TOKEN', 'secret-123')
    cfg_path = _write_config(
        tmp_path,
        '''
notifiers:
  - name: cli-notify
    type: command
    command: echo
    args: ["{kind}:{message}"]
    input_mode: template_args
    kinds: ["question", "completion"]
  - name: hook
    type: webhook
    url: https://example.invalid/hook
    headers:
      Authorization: "Bearer ${TEST_HOOK_TOKEN}"
    kinds: ["completion"]
''',
    )
    cfg = load_config(cfg_path)
    assert cfg.store_path == (tmp_path / 'requests.db').resolve()
    assert set(cfg.backends) == {'secondary', 'codex'}
    assert cfg.categories['coding'].backend == 'codex'
    assert cfg.categories['coding'].args == ['-m', 'gpt-5.3-codex', '-c', 'model_reasoning_effort=high']
    assert len(cfg.categories['coding'].fallbacks) == 1
    assert cfg.categories['coding'].fallbacks[0].backend == 'secondary'
    assert len(cfg.notifiers) == 2
    assert cfg.notifiers[1].headers['Authorization'] == 'Bearer secret-123'


def test_codex_backend_command_mcp_injection_and_readonly_fence():
    be = CodexBackend(name='codex', command='codex')
    mcp_cmd = [sys.executable, '-m', 'ancor.cli.main', 'mcp', '--role', 'judge']
    cmd, env, _ = be.build_command(LaunchSpec(
        role='judge',
        prompt='verify delivery',
        system_prompt='You are judge',
        extra_args=['-m', 'gpt-5.3-codex'],
        mcp_command=mcp_cmd,
    ))
    assert cmd[:4] == ['codex', 'exec', '--json', '--skip-git-repo-check']
    assert '-s' in cmd and cmd[cmd.index('-s') + 1] == 'read-only'
    assert '--dangerously-bypass-approvals-and-sandbox' not in cmd
    assert any(arg.startswith('mcp_servers.ancor.command=') for arg in cmd)
    assert any(arg.startswith('mcp_servers.ancor.args=') for arg in cmd)
    assert env['ANCOR_ROLE'] == 'judge'

    # Resume mode uses `codex exec resume ... <session_id> <prompt>` and preserves workspace-write + writable_roots
    rcmd, _, _ = be.build_command(LaunchSpec(
        role='goal',
        goal_id='g1',
        session_id='thread-abc',
        prompt='continue work',
        cwd=Path('/tmp/cwd'),
        writable_dirs=[Path('/tmp/cwd'), Path('/tmp/extra')],
        mcp_command=mcp_cmd,
    ))
    assert rcmd[:3] == ['codex', 'exec', 'resume']
    assert 'sandbox_mode="workspace-write"' in rcmd
    assert 'sandbox_workspace_write.writable_roots=["/tmp/extra"]' in rcmd
    assert '--dangerously-bypass-approvals-and-sandbox' not in rcmd
    assert '--approve-for-me' not in rcmd
    assert rcmd[-2:] == ['thread-abc', 'continue work']

    ev = be.parse_output_line(json.dumps({'type': 'thread.started', 'thread_id': 'thread-xyz'}))
    assert ev is not None and ev.kind == 'session' and ev.session_id == 'thread-xyz'


def test_codex_backend_goal_defaults_to_approve_for_me_with_explicit_overrides():
    mcp_cmd = [sys.executable, '-m', 'ancor.cli.main', 'mcp', '--role', 'goal']

    default_be = CodexBackend(name='codex', command='codex')
    cmd, _, _ = default_be.build_command(LaunchSpec(
        role='goal', goal_id='g1', prompt='implement feature', mcp_command=mcp_cmd,
    ))
    assert '--approve-for-me' in cmd
    assert '--dangerously-bypass-approvals-and-sandbox' not in cmd
    assert '-s' not in cmd

    bypass_be = CodexBackend(name='codex', command='codex', extra={'bypass_sandbox': True})
    bcmd, _, _ = bypass_be.build_command(LaunchSpec(
        role='goal', goal_id='g1', prompt='implement feature', mcp_command=mcp_cmd,
    ))
    assert '--dangerously-bypass-approvals-and-sandbox' in bcmd
    assert '--approve-for-me' not in bcmd

    brcmd, _, _ = bypass_be.build_command(LaunchSpec(
        role='goal', goal_id='g1', session_id='thread-1', prompt='continue', mcp_command=mcp_cmd,
    ))
    assert '--dangerously-bypass-approvals-and-sandbox' in brcmd

    sandbox_be = CodexBackend(name='codex', command='codex', extra={'sandbox': 'workspace-write'})
    scmd, _, _ = sandbox_be.build_command(LaunchSpec(
        role='goal', goal_id='g1', prompt='implement feature', mcp_command=mcp_cmd,
    ))
    assert scmd[scmd.index('-s') + 1] == 'workspace-write'
    assert '--approve-for-me' not in scmd
    assert '--dangerously-bypass-approvals-and-sandbox' not in scmd


def test_workspace_resolution_and_codex_add_dir(tmp_path):
    from ancor.backends import ensure_readonly_workspace, resolve_goal_workspace

    runtime_dir = tmp_path / 'runtime'
    ro_dir = ensure_readonly_workspace(runtime_dir)
    assert ro_dir == (runtime_dir / 'workspaces' / '_readonly').resolve()
    assert ro_dir.is_dir()

    # Fallback creates isolated per-goal directory when no writable_paths exist.
    fallback_cwd, fallback_extras = resolve_goal_workspace({'goal_id': 'goal-42'}, runtime_dir)
    assert fallback_cwd == (runtime_dir / 'workspaces' / 'goal-42').resolve()
    assert fallback_cwd.is_dir()
    assert fallback_extras == []

    # Existing writable_paths map first dir to cwd, rest to writable_dirs (files map to parent).
    repo_a = tmp_path / 'repo_a'
    repo_b = tmp_path / 'repo_b'
    repo_a.mkdir()
    repo_b.mkdir()
    file_in_b = repo_b / 'notes.md'
    file_in_b.write_text('hi')
    missing = tmp_path / 'does_not_exist'

    goal = {
        'goal_id': 'goal-99',
        'scope': {'writable_paths': [str(missing), 'relative/path', str(repo_a), str(file_in_b)]},
        'budget': {'allowed': {'writable_paths': [str(repo_a), str(repo_b)]}},
    }
    cwd, extras = resolve_goal_workspace(goal, runtime_dir)
    assert cwd == repo_a.resolve()
    assert extras == [repo_b.resolve()]

    # CodexBackend passes -C, --add-dir, and ANCOR_LAUNCH_CWD for goal; never --add-dir for readonly roles.
    be = CodexBackend(name='codex', command='codex')
    cmd, env, _ = be.build_command(LaunchSpec(
        role='goal', goal_id='goal-99', prompt='work', cwd=cwd, writable_dirs=[cwd, *extras],
    ))
    assert cmd[cmd.index('-C') + 1] == str(cwd)
    add_dirs = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == '--add-dir']
    assert add_dirs == [str(repo_b.resolve())]
    assert env['ANCOR_LAUNCH_CWD'] == str(cwd)

    ro_cmd, ro_env, _ = be.build_command(LaunchSpec(
        role='judge', prompt='review', cwd=ro_dir, writable_dirs=[repo_a],
    ))
    assert ro_cmd[ro_cmd.index('-C') + 1] == str(ro_dir)
    assert '--add-dir' not in ro_cmd
    assert ro_env['ANCOR_LAUNCH_CWD'] == str(ro_dir)


@pytest.mark.parametrize('use_http', [False, True])
@pytest.mark.parametrize('session_id', [None, 'existing-thread'])
def test_codex_web_mcp_approval_is_scoped_and_keeps_readonly_fence(use_http, session_id, tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    (tmp_path / 'config.toml').write_text('[mcp_servers.ancor]\ncommand="ancor"\n')
    be = CodexBackend(name='codex', command='codex')
    transport = (
        {'mcp_url': 'http://127.0.0.1:8765/mcp/web_interactor/'}
        if use_http else
        {'mcp_command': [sys.executable, '-m', 'ancor.cli.main', 'mcp', '--role', 'web_interactor']}
    )
    spec = LaunchSpec(
        role='interactor', entry_point='web', prompt='draft a request', session_id=session_id,
        mcp_auto_approve=True, **transport,
    )
    cmd, _, _ = be.build_command(spec)
    approval = 'mcp_servers.ancor_managed.default_tools_approval_mode="approve"'
    assert approval in cmd
    assert 'mcp_servers.ancor.enabled=false' in cmd
    assert '--dangerously-bypass-approvals-and-sandbox' not in cmd
    if session_id is None:
        assert cmd[cmd.index('-s') + 1] == 'read-only'

    # The opt-in must not change other ANCOR roles or unrelated MCP servers.
    spec.mcp_auto_approve = False
    default_cmd, _, _ = be.build_command(spec)
    assert approval not in default_cmd
    assert not any(arg.startswith('mcp_servers.') and '.ancor.' not in arg and '.ancor_managed.' not in arg for arg in cmd)


@pytest.mark.parametrize('config', [None, 'model="example"\n', '[mcp_servers.other]\ncommand="other"\n'])
def test_codex_managed_launch_does_not_create_native_server_without_transport(tmp_path, config):
    if config is not None:
        (tmp_path / 'config.toml').write_text(config)
    backend = CodexBackend(name='codex', command='codex', env={'CODEX_HOME': str(tmp_path)})
    spec = LaunchSpec(role='interactor', entry_point='web', prompt='Hello',
                      mcp_command=['ancor', 'mcp'], mcp_auto_approve=True)
    command, _, _ = backend.build_command(spec)
    assert 'mcp_servers.ancor.enabled=false' not in command
    assert 'mcp_servers.ancor_managed.command="ancor"' in command


def test_codex_isolated_codex_home_syncs_auth_and_config_and_respects_overrides(tmp_path, monkeypatch):
    import os

    user_codex = tmp_path / 'user_codex'
    user_codex.mkdir()
    src_auth = user_codex / 'auth.json'
    src_auth.write_text('{"token":"v1"}', encoding='utf-8')
    src_cfg = user_codex / 'config.toml'
    src_cfg.write_text('model = "gpt-5.3-codex"\n[mcp_servers.ancor]\ncommand = "ancor"\n', encoding='utf-8')
    (user_codex / 'models.json').write_text('{"models":[]}', encoding='utf-8')
    (user_codex / 'sessions').mkdir()
    (user_codex / 'sessions' / 'user-session.jsonl').write_text('{}\n', encoding='utf-8')
    (user_codex / 'state_5.sqlite').write_text('not-synced', encoding='utf-8')

    monkeypatch.setenv('CODEX_HOME', str(user_codex))
    store_path = tmp_path / 'ancor_runtime' / 'ancor.db'

    be = CodexBackend(name='codex', command='codex')
    spec = LaunchSpec(
        role='interactor',
        entry_point='web',
        prompt='hello',
        mcp_command=['ancor', 'mcp'],
        env={'ANCOR_STORE_PATH': str(store_path)},
        mcp_auto_approve=True,
    )
    cmd, env, _ = be.build_command(spec)

    isolated = (store_path.parent / 'codex-home').resolve()
    assert env['CODEX_HOME'] == str(isolated)
    assert (isolated / 'auth.json').read_text(encoding='utf-8') == '{"token":"v1"}'
    assert (isolated / 'config.toml').read_text(encoding='utf-8') == src_cfg.read_text(encoding='utf-8')
    assert (isolated / 'models.json').read_text(encoding='utf-8') == '{"models":[]}'
    assert not (isolated / 'sessions').exists()
    assert not (isolated / 'state_5.sqlite').exists()
    assert 'mcp_servers.ancor.enabled=false' in cmd

    # A fresher refreshed auth.json inside isolated CODEX_HOME is preserved.
    dst_auth = isolated / 'auth.json'
    dst_auth.write_text('{"token":"refreshed"}', encoding='utf-8')
    src_stat = src_auth.stat()
    os.utime(dst_auth, ns=(src_stat.st_atime_ns + 5_000_000_000, src_stat.st_mtime_ns + 5_000_000_000))
    # User config.toml updates still propagate.
    src_cfg.write_text('model = "gpt-5.4"\n', encoding='utf-8')

    cmd2, env2, _ = be.build_command(spec)
    assert env2['CODEX_HOME'] == str(isolated)
    assert dst_auth.read_text(encoding='utf-8') == '{"token":"refreshed"}'
    assert (isolated / 'config.toml').read_text(encoding='utf-8') == 'model = "gpt-5.4"\n'
    assert 'mcp_servers.ancor.enabled=false' not in cmd2

    # A newer source auth.json (e.g. after `codex login`) overwrites the older isolated copy.
    src_auth.write_text('{"token":"relogin"}', encoding='utf-8')
    dst_stat = dst_auth.stat()
    os.utime(src_auth, ns=(dst_stat.st_atime_ns + 5_000_000_000, dst_stat.st_mtime_ns + 5_000_000_000))
    be.build_command(spec)
    assert dst_auth.read_text(encoding='utf-8') == '{"token":"relogin"}'

    # Opt-out via isolate_codex_home=False keeps user's CODEX_HOME.
    shared_be = CodexBackend(name='codex', command='codex', extra={'isolate_codex_home': False})
    _, shared_env, _ = shared_be.build_command(spec)
    assert shared_env['CODEX_HOME'] == str(user_codex)

    # Custom isolated path via extra.codex_home.
    custom_dir = tmp_path / 'custom_isolated'
    custom_be = CodexBackend(name='codex', command='codex', extra={'codex_home': str(custom_dir)})
    _, custom_env, _ = custom_be.build_command(spec)
    assert custom_env['CODEX_HOME'] == str(custom_dir.resolve())
    assert (custom_dir / 'auth.json').read_text(encoding='utf-8') == '{"token":"relogin"}'

    # Explicit backend env CODEX_HOME is respected without syncing.
    explicit_dir = tmp_path / 'explicit_codex'
    explicit_be = CodexBackend(name='codex', command='codex', env={'CODEX_HOME': str(explicit_dir)})
    _, explicit_env, _ = explicit_be.build_command(spec)
    assert explicit_env['CODEX_HOME'] == str(explicit_dir)
    assert not explicit_dir.exists()


def test_codex_root_large_snapshot_via_stdin(tmp_path):
    from ancor.daemon import AncorDaemon

    probe = tmp_path / 'probe'
    probe.write_text(f'#!{sys.executable}\nimport sys\n'
                     'assert sys.argv[-1] == "-"\n'
                     'sys.stdout.buffer.write(sys.stdin.buffer.read())\n')
    probe.chmod(0o700)
    daemon = AncorDaemon(load_config(_write_config(tmp_path)))
    daemon.router.resolve(role='root').backend.command = str(probe)
    runner = daemon.coordinator
    runner.scan = lambda: None
    runner.pending = lambda n: [{'id': 1, 'kind': 'test.input', 'payload': {}}]
    snapshot = {'text': '评测🚀' * 30000 + '\nEND'}
    runner.snapshot = lambda: snapshot
    runner.output_path = tmp_path / 'received'
    assert asyncio.run(runner.tick()) == 'ran', runner.last_error
    packet = json.loads(runner.output_path.read_text().split('\n', 1)[1])
    assert packet['snapshot'] == snapshot


def test_daemon_root_launch_executes_with_clean_role_environment(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from ancor.daemon import AncorDaemon

    class ProbeBackend(CodexBackend):
        def build_command(self, spec):
            cmd, env, files = super().build_command(spec)
            assert 'mcp_servers.ancor_managed.default_tools_approval_mode="approve"' in cmd
            assert cmd[cmd.index('-s') + 1] == 'read-only'
            assert spec.role == 'root'
            return [sys.executable, '-c', (
                'import json,os; print(json.dumps({key:os.getenv(key) for key in '
                '["ANCOR_ROLE","ANCOR_STORE_PATH","GOAL_ID","ANCOR_GOAL_ID","ANCOR_TEST_BACKEND_ENV"]}))'
            )], env, files

    cfg = load_config(_write_config(tmp_path))
    daemon = AncorDaemon(cfg)
    monkeypatch.setenv('GOAL_ID', 'inherited-goal')
    monkeypatch.setenv('ANCOR_GOAL_ID', 'inherited-goal')
    monkeypatch.setattr(daemon.router, 'resolve', lambda **_: SimpleNamespace(
        backend=ProbeBackend(name='probe', command='codex', env={'ANCOR_TEST_BACKEND_ENV': 'configured'}), args=[],
    ))
    launch = daemon._root_command('coordinate')
    result = subprocess.run(launch.command, env=launch.env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        'ANCOR_ROLE': 'root', 'ANCOR_STORE_PATH': str(cfg.store_path),
        'GOAL_ID': None, 'ANCOR_GOAL_ID': None, 'ANCOR_TEST_BACKEND_ENV': 'configured',
    }


def test_backend_router_cooldown_fallback_and_role_policy(tmp_path):
    cfg = load_config(_write_config(tmp_path))
    now = [100.0]
    router = BackendRouter(cfg, clock=lambda: now[0])

    # Primary route for coding -> codex
    r1 = router.resolve(role='goal', category='coding')
    assert r1.backend.name == 'codex'
    assert r1.fallback_used is False

    # Cooldown codex -> falls back to secondary
    router.mark_backend_cooldown('codex', seconds=60.0)
    r2 = router.resolve(role='goal', category='coding')
    assert r2.backend.name == 'secondary'
    assert r2.fallback_used is True

    # Bound backend must yield to fallback while codex is in cooldown, then resume once cooldown expires
    r3 = router.resolve(role='goal', category='coding', bound_backend='codex', bound_args=['-m', 'gpt-5.3-codex'])
    assert r3.backend.name == 'secondary'
    assert r3.fallback_used is True

    # Role policy blocks non-readonly-fence backend for root/judge
    soft = _SoftOnlyBackend(name='soft', command='echo')
    reg = BackendRegistry({'soft': soft, **router.registry.all()})
    cfg2 = load_config(_write_config(tmp_path))
    from dataclasses import replace
    from ancor.config import CategoryConfig
    cfg2 = replace(cfg2, categories={**cfg2.categories, 'root': CategoryConfig('root', 'soft', [])})
    router2 = BackendRouter(cfg2, reg)
    with pytest.raises(PermissionError, match='readonly fence'):
        router2.resolve(role='root')


def test_goal_runner_with_backend_router_binds_backend_and_session(tmp_path):
    repo_root = str(Path(__file__).resolve().parents[1])
    # Create a tiny executable fake codex script that emits thread.started JSONL and reports completion.
    fake_codex = tmp_path / 'fake_codex.py'
    fake_codex.write_text(
        f'''#!{sys.executable}
import json, os, sys
sys.path.insert(0, {repo_root!r})
from ancor.config import load_config
from ancor.core_api import AncorCore

print(json.dumps({{"type": "thread.started", "thread_id": "codex-thread-001"}}), flush=True)
core = AncorCore(load_config(store_path_override=os.environ["ANCOR_STORE_PATH"]))
gid = os.environ["GOAL_ID"]
core.goal_report(gid, {{
    "request_generation": 1,
    "status": "completed",
    "summary": "done via fake codex",
    "artifacts": [],
}})
''',
        encoding='utf-8',
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)

    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
default_backend: codex
backends:
  codex:
    adapter: codex
    command: {fake_codex}
categories:
  coding:
    backend: codex
    args: ["-m", "test-model"]
''',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path)
    core = AncorCore(cfg)
    created = core.request_create(title='Test multi-backend', fields={'outcome': ['run goal']})
    req_id = created['request']['id']
    goal = core.goal_spawn({
        'request_ref': {'id': req_id, 'generation': 1},
        'objective': 'Run via codex backend',
        'done_criteria': 'completed',
        'category': 'coding',
    })
    router = BackendRouter(cfg)
    runner = GoalRunner(core.goal_store, backend_router=router)
    rc = asyncio.run(runner.run_goal(goal['goal_id']))
    assert rc == 0
    refreshed = core.goal_store.get_goal(goal['goal_id'])
    assert refreshed['status'] == 'completed'
    assert refreshed['backend'] == 'codex'
    assert refreshed['backend_args'] == ['-m', 'test-model']
    assert refreshed['session_id'] == 'codex-thread-001'


def test_daemon_hot_reloads_valid_config_and_survives_invalid_config(tmp_path):
    import os
    from ancor.daemon import AncorDaemon

    cfg_path = _write_config(tmp_path)
    cfg = load_config(cfg_path)
    daemon = AncorDaemon(cfg)
    assert daemon.router.resolve(role='goal', category='coding').backend.name == 'codex'
    assert daemon.runner.rotation_policy.max_compactions_per_session == 2
    assert daemon.reload_config_if_changed() is False

    # Write invalid YAML -> reload returns False, records error, keeps old router
    cfg_path.write_text('categories: [broken', encoding='utf-8')
    os.utime(cfg_path, ns=(cfg_path.stat().st_atime_ns, cfg_path.stat().st_mtime_ns + 1_000_000_000))
    assert daemon.reload_config_if_changed() is False
    assert daemon.last_config_error is not None
    assert daemon.router.resolve(role='goal', category='coding').backend.name == 'codex'

    # Write updated valid config (coding -> secondary, max_compactions_per_session -> 4)
    cfg_path.write_text(
        f'''
store_path: {tmp_path / 'requests.db'}
default_backend: secondary
max_compactions_per_session: 4
backends:
  secondary:
    adapter: codex
    command: codex
  codex:
    adapter: codex
    command: codex
categories:
  coding:
    backend: secondary
    args: ["-m", "coding-v2"]
''',
        encoding='utf-8',
    )
    os.utime(cfg_path, ns=(cfg_path.stat().st_atime_ns, cfg_path.stat().st_mtime_ns + 2_000_000_000))
    assert daemon.reload_config_if_changed() is True
    assert daemon.last_config_error is None
    route = daemon.router.resolve(role='goal', category='coding')
    assert route.backend.name == 'secondary' and route.args == ['-m', 'coding-v2']
    assert daemon.runner.rotation_policy.max_compactions_per_session == 4


def test_daemon_background_start_is_idempotent_and_single_instance(tmp_path):
    from ancor.daemon import daemon_status, start_daemon_background, stop_daemon_background

    cfg = load_config(_write_config(tmp_path))
    r1 = start_daemon_background(cfg)
    try:
        assert r1['started'] is True and r1['pid'] > 0
        st = daemon_status(cfg)
        assert st['running'] is True and st['pid'] == r1['pid']

        # Second start must NOT launch a duplicate daemon
        r2 = start_daemon_background(cfg)
        assert r2['started'] is False and r2['already_running'] is True
        assert r2['pid'] == r1['pid']
    finally:
        stop_daemon_background(cfg)
        assert daemon_status(cfg)['running'] is False
