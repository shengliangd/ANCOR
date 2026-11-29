"""Codex CLI execution backend adapter (``codex exec --json`` + dynamic MCP injection)."""
from __future__ import annotations

import json
from pathlib import Path
import tomllib

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_str_list(values: list[str]) -> str:
    return '[' + ', '.join(_toml_str(v) for v in values) + ']'


class CodexBackend(ExecutionBackend):
    """Launches headless Codex CLI sessions with per-role ANCOR MCP tool injection."""

    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=True,
    )

    def _mcp_config_args(self, spec: LaunchSpec) -> list[str]:
        namespace = 'ancor_managed' if spec.entry_point else 'ancor'
        disabled_native = []
        if spec.entry_point:
            env = self._base_env(spec)
            codex_home = Path(env.get('CODEX_HOME') or (Path(env.get('HOME') or Path.home()) / '.codex'))
            try:
                with (codex_home / 'config.toml').open('rb') as config_file:
                    native_servers = tomllib.load(config_file).get('mcp_servers', {})
            except (OSError, ValueError):
                native_servers = {}
            # An override for an absent server creates a transport-less entry,
            # which Codex rejects even when enabled=false.
            if 'ancor' in native_servers:
                disabled_native = ['-c', 'mcp_servers.ancor.enabled=false']
        # Web Interactor mutations are proposals guarded by the Web confirmation
        # card. Headless clients cannot answer a second MCP approval prompt.
        approval_args = (
            ['-c', f'mcp_servers.{namespace}.default_tools_approval_mode="approve"']
            if spec.mcp_auto_approve else []
        )
        if spec.mcp_url:
            return [*disabled_native, '-c', f'mcp_servers.{namespace}.url={_toml_str(spec.mcp_url)}', *approval_args]
        if not spec.mcp_command:
            return []
        exe = spec.mcp_command[0]
        mcp_args = spec.mcp_command[1:]
        out = [
            '-c', f'mcp_servers.{namespace}.command={_toml_str(exe)}',
            '-c', f'mcp_servers.{namespace}.args={_toml_str_list(mcp_args)}',
        ]
        # Pass through critical env vars to the MCP server subprocess (Codex strips inherited env).
        mcp_env = {
            k: v for k, v in spec.env.items()
            if k in {'ANCOR_STORE_PATH', 'ANCOR_CONFIG', 'ANCOR_MEMORY_DIR', 'PYTHONPATH'} and v
        }
        if mcp_env:
            pairs = ', '.join(f'{k} = {_toml_str(v)}' for k, v in sorted(mcp_env.items()))
            out.extend(['-c', f'mcp_servers.{namespace}.env={{{pairs}}}'])
        return [*disabled_native, *out, *approval_args]

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self._base_env(spec)
        mcp_args = self._mcp_config_args(spec)
        prompt = spec.prompt
        if spec.system_prompt and (not spec.session_id or spec.entry_point):
            prompt = f'{spec.system_prompt.strip()}\n\n---\n\n{spec.prompt}'

        if spec.session_id:
            cmd = [
                self.command,
                'exec', 'resume',
                '--json',
                '--skip-git-repo-check',
                *mcp_args,
                *self.default_args,
                *spec.extra_args,
            ]
            if spec.role == 'goal' and '--dangerously-bypass-approvals-and-sandbox' not in cmd:
                if self.extra.get('bypass_sandbox', True):
                    cmd.append('--dangerously-bypass-approvals-and-sandbox')
            cmd.extend([spec.session_id, prompt])
            return cmd, env, []

        cmd = [
            self.command,
            'exec',
            '--json',
            '--skip-git-repo-check',
        ]
        if spec.role in {'root', 'judge', 'interactor'}:
            cmd.extend(['-s', 'read-only'])
        elif self.extra.get('sandbox'):
            cmd.extend(['-s', str(self.extra['sandbox'])])
        elif self.extra.get('bypass_sandbox', True):
            cmd.append('--dangerously-bypass-approvals-and-sandbox')
        else:
            cmd.extend(['-s', 'workspace-write'])

        if spec.cwd is not None:
            cmd.extend(['-C', str(spec.cwd)])

        cmd.extend(self.default_args)
        cmd.extend(spec.extra_args)
        cmd.extend(mcp_args)
        cmd.append(prompt)
        return cmd, env, []

    def parse_output_line(self, line: str, *, is_stderr: bool = False) -> OutputEvent | None:
        if is_stderr:
            return None
        text = line.strip()
        if not text or not text.startswith('{'):
            return None
        try:
            event = json.loads(text)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        ev_type = str(event.get('type') or '').lower()
        if 'compact' in ev_type:
            return OutputEvent(kind='compaction')
        if ev_type == 'thread.started':
            tid = event.get('thread_id')
            if isinstance(tid, str) and tid.strip():
                return OutputEvent(kind='session', session_id=tid.strip())
        if ev_type in {'turn.completed', 'response.completed'}:
            model = event.get('model')
            if isinstance(model, str) and model.strip():
                return OutputEvent(kind='model', model=model.strip(), provider='openai')
        if ev_type == 'error':
            msg = event.get('message') or event.get('error')
            if msg:
                return OutputEvent(kind='error', error=str(msg))
        return None

    def parse_chat_event(self, line: str, *, is_stderr: bool = False) -> list[ChatStreamEvent]:
        if is_stderr:
            return []
        text = line.strip()
        if not text:
            return []
        if not text.startswith('{'):
            return [ChatStreamEvent(kind='delta', text=line)]
        try:
            event = json.loads(text)
        except ValueError:
            return []
        if not isinstance(event, dict):
            return []

        events: list[ChatStreamEvent] = []
        ev_type = str(event.get('type') or '').lower()
        if ev_type == 'thread.started':
            tid = event.get('thread_id')
            if isinstance(tid, str) and tid.strip():
                events.append(ChatStreamEvent(kind='session', session_id=tid.strip()))
        elif ev_type in {'item.started', 'item.updated', 'item.completed'}:
            item = event.get('item')
            if isinstance(item, dict):
                item_type = str(item.get('type') or '').lower()
                if item_type == 'agent_message':
                    msg_text = item.get('text')
                    if isinstance(msg_text, str) and msg_text:
                        events.append(ChatStreamEvent(kind='message', text=msg_text))
                elif item_type == 'reasoning':
                    r_text = item.get('text')
                    if isinstance(r_text, str) and r_text:
                        events.append(ChatStreamEvent(kind='thinking', text=r_text))
                elif item_type in {'mcp_tool_call', 'command_execution', 'tool_call'}:
                    t_name = str(item.get('tool') or item.get('name') or item.get('command') or item_type)
                    t_id = str(item.get('id') or '')
                    if ev_type == 'item.started':
                        events.append(ChatStreamEvent(
                            kind='tool_start',
                            tool_name=t_name,
                            tool_id=t_id,
                            tool_args=item.get('arguments') or item.get('command'),
                        ))
                    elif ev_type == 'item.completed':
                        events.append(ChatStreamEvent(
                            kind='tool_end',
                            tool_name=t_name,
                            tool_id=t_id,
                            tool_result=item.get('result') or item.get('aggregated_output') or item.get('error'),
                        ))
        elif ev_type in {'turn.completed', 'response.completed'}:
            model = event.get('model')
            if isinstance(model, str) and model.strip():
                events.append(ChatStreamEvent(kind='model', model=model.strip(), provider='openai'))
            events.append(ChatStreamEvent(kind='done'))
        elif ev_type in {'turn.failed', 'error'}:
            err_obj = event.get('error')
            msg = (err_obj.get('message') if isinstance(err_obj, dict) else err_obj) or event.get('message')
            if msg:
                events.append(ChatStreamEvent(kind='error', error=str(msg)))
        return events
