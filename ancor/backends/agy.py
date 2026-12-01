"""Antigravity CLI (``agy``) execution backend adapter."""
from __future__ import annotations

import json
from pathlib import Path

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent


class AgyBackend(ExecutionBackend):
    """Launches headless Antigravity CLI (``agy -p=... --output-format stream-json``) sessions."""

    capabilities = BackendCapabilities(
        supports_mcp=False,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=False,
        supports_managed_interactor=False,
    )

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self._base_env(spec)
        cmd: list[str] = [self.command, *self.default_args, '--output-format', 'stream-json']

        if spec.role in ('root', 'judge', 'interactor'):
            cmd.extend(['--mode', 'plan', '--sandbox'])
        else:
            mode = str(self.extra.get('mode') or 'auto')
            cmd.extend(['--mode', mode])
            if self.extra.get('dangerously_skip_permissions'):
                cmd.append('--dangerously-skip-permissions')
            for writable_dir in spec.writable_dirs:
                cmd.extend(['--add-dir', str(writable_dir)])

        if spec.session_id:
            cmd.extend(['-r', spec.session_id])

        if spec.extra_args:
            cmd.extend(spec.extra_args)

        prompt = spec.prompt
        if spec.system_prompt and spec.system_prompt.strip():
            prompt = f'{spec.system_prompt.strip()}\n\n{spec.prompt}'
        cmd.append(f'-p={prompt}')

        return cmd, env, []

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
        data = self._parse_json_line(line)
        if data is None:
            return None

        event = data.get('event')
        if event == 'init':
            conv_id = data.get('conversation_id')
            if isinstance(conv_id, str) and conv_id:
                return OutputEvent(kind='session', session_id=conv_id)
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
        data = self._parse_json_line(line)
        if data is None:
            return super().parse_chat_event(line, is_stderr=is_stderr)

        event = data.get('event')
        if event == 'init':
            conv_id = data.get('conversation_id')
            if isinstance(conv_id, str) and conv_id:
                return [ChatStreamEvent(kind='session', session_id=conv_id)]
            return []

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
                    return [
                        ChatStreamEvent(
                            kind='tool_end',
                            tool_name=tool_name,
                            tool_id=tool_id,
                            tool_result=tool_info,
                        )
                    ]
            return []

        if event == 'result':
            result = data.get('result')
            if isinstance(result, dict) and result.get('status') not in (None, 'SUCCESS'):
                err = result.get('error') or result.get('response') or f"agy exited with status {result.get('status')}"
                return [ChatStreamEvent(kind='error', error=str(err))]
            return [ChatStreamEvent(kind='done')]

        if event == 'error':
            err = data.get('error') or data.get('message') or 'agy error'
            return [ChatStreamEvent(kind='error', error=str(err))]

        return []
