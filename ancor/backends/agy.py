"""Antigravity CLI (``agy``) execution backend adapter."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent

_DEFAULT_MCP_TIMEOUT_SECONDS = 180
_MCP_PASSTHROUGH_ENV_KEYS = ('ANCOR_STORE_PATH', 'ANCOR_CONFIG', 'ANCOR_MEMORY_DIR', 'PYTHONPATH')
_READONLY_ROLES = frozenset({'root', 'judge', 'interactor'})


class AgyBackend(ExecutionBackend):
    """Launches headless Antigravity CLI (``agy -p=... --output-format stream-json``) sessions."""

    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=True,
        supports_managed_interactor=True,
    )

    @staticmethod
    def _load_native_ancor_mcp(env: dict[str, str]) -> dict[str, Any] | None:
        home = Path(env.get('HOME') or Path.home()).expanduser()
        cfg_path = home / '.gemini' / 'config' / 'mcp_config.json'
        try:
            raw = json.loads(cfg_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        servers = raw.get('mcpServers')
        if not isinstance(servers, dict):
            return None
        entry = servers.get('ancor')
        return dict(entry) if isinstance(entry, dict) else None

    def _build_mcp_servers(self, spec: LaunchSpec, env: dict[str, str]) -> tuple[str | None, dict[str, Any]]:
        namespace = 'ancor_managed' if spec.entry_point else 'ancor'
        timeout_s = int(self.extra.get('mcp_timeout_seconds') or _DEFAULT_MCP_TIMEOUT_SECONDS)

        server_cfg: dict[str, Any] | None = None
        if spec.mcp_url:
            server_cfg = {
                'serverUrl': spec.mcp_url,
                'timeoutSeconds': timeout_s,
            }
        elif spec.mcp_command:
            mcp_env = {
                k: v for k, v in spec.env.items()
                if k in _MCP_PASSTHROUGH_ENV_KEYS and v
            }
            server_cfg = {
                'command': spec.mcp_command[0],
                'args': list(spec.mcp_command[1:]),
                'timeoutSeconds': timeout_s,
            }
            if mcp_env:
                server_cfg['env'] = mcp_env
            if spec.cwd is not None:
                server_cfg['cwd'] = str(spec.cwd)

        if server_cfg is None:
            return None, {}

        servers: dict[str, Any] = {namespace: server_cfg}
        if spec.entry_point:
            native_ancor = self._load_native_ancor_mcp(env)
            if native_ancor is not None:
                native_ancor['disabled'] = True
                servers['ancor'] = native_ancor
        return namespace, servers

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self._base_env(spec)
        cmd: list[str] = [
            self.command,
            *self.default_args,
            '--output-format',
            'stream-json',
            '--disable-slash-commands',
        ]
        cleanup: list[Path] = []
        session_dir: Path | None = None

        def _ensure_session_dir() -> Path:
            nonlocal session_dir
            if session_dir is None:
                session_dir = Path(tempfile.mkdtemp(prefix='ancor-agy-'))
                cleanup.append(session_dir)
            return session_dir

        mcp_namespace, mcp_servers = self._build_mcp_servers(spec, env)
        if mcp_servers:
            overlay_dir = _ensure_session_dir()
            agents_dir = overlay_dir / '.agents'
            agents_dir.mkdir(parents=True, exist_ok=True)
            mcp_path = agents_dir / 'mcp_config.json'
            mcp_path.write_text(
                json.dumps({'mcpServers': mcp_servers}, ensure_ascii=False, indent=2),
                encoding='utf-8',
            )
            cmd.extend(['--add-dir', str(overlay_dir)])

        permissions: dict[str, list[str]] = {}
        effective_readonly = spec.read_only if spec.read_only is not None else (spec.role in _READONLY_ROLES)
        cwd_resolved = spec.cwd.resolve() if spec.cwd is not None else None
        seen_dirs: set[Path] = {cwd_resolved} if cwd_resolved is not None else set()

        def _add_dir_once(path: Path) -> None:
            resolved = path.resolve()
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                cmd.extend(['--add-dir', str(path)])

        if effective_readonly:
            cmd.append('--sandbox')
            permissions['deny'] = ['write_file(*)', 'command(*)']
        else:
            mode = str(self.extra.get('mode') or ('auto' if spec.entry_point == 'web' else '')).strip()
            if mode:
                cmd.extend(['--mode', mode])
            if self.extra.get('dangerously_skip_permissions'):
                cmd.append('--dangerously-skip-permissions')
            if spec.writable_dirs:
                for writable_dir in spec.writable_dirs:
                    _add_dir_once(writable_dir)

        if spec.images:
            for img_path in spec.images:
                img_dir = Path(img_path).expanduser().resolve().parent
                if img_dir.is_dir():
                    _add_dir_once(img_dir)

        if mcp_namespace and spec.mcp_auto_approve:
            permissions['allow'] = [f'mcp({mcp_namespace}/*)']

        if permissions:
            settings_dir = _ensure_session_dir()
            settings_path = settings_dir / 'settings.json'
            settings_path.write_text(
                json.dumps({'permissions': permissions}, ensure_ascii=False, indent=2),
                encoding='utf-8',
            )
            cmd.extend(['--settings', str(settings_path)])

        # Guard headless print turns against indefinite hangs unless explicitly disabled.
        has_timeout_arg = any(
            a == '--print-timeout' or a.startswith('--print-timeout=')
            for a in (*self.default_args, *spec.extra_args)
        )
        if not has_timeout_arg:
            raw_timeout = self.extra.get('print_timeout')
            if raw_timeout is None and spec.entry_point == 'web':
                raw_timeout = '600s'
            if raw_timeout is not None and str(raw_timeout).strip() not in {'', '0', '0s', 'false', 'False'}:
                cmd.extend(['--print-timeout', str(raw_timeout).strip()])

        if spec.session_id:
            cmd.extend(['-r', spec.session_id])

        if spec.extra_args:
            cmd.extend(spec.extra_args)

        if spec.model and spec.model.strip():
            cmd.extend(['--model', spec.model.strip()])
        if spec.reasoning_effort and spec.reasoning_effort.strip():
            cmd.extend(['--effort', spec.reasoning_effort.strip()])

        prompt = spec.prompt
        if spec.images:
            img_lines = '\n'.join(f'[Attached Image File: {Path(p).expanduser().resolve()}]' for p in spec.images)
            prompt = f'{img_lines}\n\n{prompt}' if prompt else img_lines
        if not spec.session_id and spec.system_prompt and spec.system_prompt.strip():
            prompt = f'{spec.system_prompt.strip()}\n\n{prompt}'
        cmd.append(f'-p={prompt}')

        return cmd, env, cleanup

    @staticmethod
    def _parse_json_line(line: str) -> dict | None:
        stripped = line.strip()
        if not stripped.startswith('{'):
            return None
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def parse_output_line(self, line: str, *, is_stderr: bool = False) -> OutputEvent | None:
        if is_stderr:
            return None
        data = self._parse_json_line(line)
        if data is None:
            return None

        event = data.get('event')
        if event == 'init':
            conv_id = data.get('conversation_id')
            if isinstance(conv_id, str) and conv_id:
                return OutputEvent(kind='session', session_id=conv_id)
            init_info = data.get('init')
            if isinstance(init_info, dict):
                model = init_info.get('model')
                if isinstance(model, str) and model.strip():
                    return OutputEvent(kind='model', model=model.strip(), provider='google')
        elif event == 'result':
            result = data.get('result')
            if isinstance(result, dict) and result.get('status') not in (None, 'SUCCESS'):
                err = result.get('error') or result.get('response') or f"agy exited with status {result.get('status')}"
                return OutputEvent(kind='error', error=str(err))
        elif event == 'error':
            err = data.get('error') or data.get('message') or 'agy error'
            return OutputEvent(kind='error', error=str(err))
        return None

    def parse_chat_event(self, line: str, *, is_stderr: bool = False) -> list[ChatStreamEvent]:
        if is_stderr:
            return []
        data = self._parse_json_line(line)
        if data is None:
            return super().parse_chat_event(line, is_stderr=is_stderr)

        event = data.get('event')
        if event == 'init':
            events: list[ChatStreamEvent] = []
            conv_id = data.get('conversation_id')
            if isinstance(conv_id, str) and conv_id:
                events.append(ChatStreamEvent(kind='session', session_id=conv_id))
            init_info = data.get('init')
            if isinstance(init_info, dict):
                model = init_info.get('model')
                if isinstance(model, str) and model.strip():
                    events.append(ChatStreamEvent(kind='model', model=model.strip(), provider='google'))
            return events

        if event == 'step_update':
            update = data.get('step_update')
            if not isinstance(update, dict):
                return []
            step_type = update.get('step_type')
            if step_type == 'agent_response':
                delta = update.get('text_delta')
                if isinstance(delta, str) and delta:
                    return [ChatStreamEvent(kind='delta', text=delta)]
                return []
            if step_type in {'thinking', 'reasoning', 'thought'}:
                delta = update.get('text_delta') or update.get('text')
                if isinstance(delta, str) and delta:
                    return [ChatStreamEvent(kind='thinking', text=delta)]
                return []
            if step_type == 'tool':
                state = update.get('state')
                tool_name = update.get('tool_name')
                step_index = update.get('step_index')
                tool_id = str(step_index) if step_index is not None else None
                tool_info = update.get('tool_info') if isinstance(update.get('tool_info'), dict) else {}
                if state == 'ACTIVE':
                    return [
                        ChatStreamEvent(
                            kind='tool_start',
                            tool_name=tool_name,
                            tool_id=tool_id,
                            tool_args=tool_info.get('parameters'),
                        )
                    ]
                if state == 'DONE':
                    tool_result = (
                        tool_info.get('output')
                        if tool_info.get('output') is not None
                        else tool_info.get('error')
                    )
                    if tool_result is None:
                        tool_result = tool_info
                    return [
                        ChatStreamEvent(
                            kind='tool_end',
                            tool_name=tool_name,
                            tool_id=tool_id,
                            tool_result=tool_result,
                        )
                    ]
            return []

        if event == 'result':
            result = data.get('result')
            if isinstance(result, dict) and result.get('status') not in (None, 'SUCCESS'):
                err = result.get('error') or result.get('response') or f"agy exited with status {result.get('status')}"
                return [ChatStreamEvent(kind='error', error=str(err))]
            usage = (result.get('usage') if isinstance(result, dict) else None) or data.get('usage')
            return [ChatStreamEvent(kind='done', usage=usage if isinstance(usage, dict) else None)]

        if event == 'error':
            err = data.get('error') or data.get('message') or 'agy error'
            return [ChatStreamEvent(kind='error', error=str(err))]

        return []
