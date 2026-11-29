"""Antigravity CLI (``agy``) execution backend adapter."""
from __future__ import annotations

import json
from pathlib import Path

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent


class AgyBackend(ExecutionBackend):
    """Launches headless Antigravity CLI sessions (``agy --print --output-format stream-json``)."""

    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=True,
    )

    def _write_mcp_config(self, spec: LaunchSpec) -> tuple[Path | None, list[Path]]:
        """Write workspace ``.agents/mcp_config.json`` so ``agy`` auto-discovers ``ancor`` MCP."""
        if spec.mcp_url:
            server_entry: dict = {'url': spec.mcp_url}
        elif spec.mcp_command:
            mcp_env = {
                k: v for k, v in spec.env.items()
                if k in {'ANCOR_STORE_PATH', 'ANCOR_CONFIG', 'ANCOR_MEMORY_DIR', 'PYTHONPATH'} and v
            }
            server_entry = {
                'command': spec.mcp_command[0],
                'args': spec.mcp_command[1:],
            }
            if mcp_env:
                server_entry['env'] = mcp_env
        else:
            return None, []
        payload = {'mcpServers': {'ancor': server_entry}}

        base = spec.cwd if spec.cwd is not None else Path.cwd()
        agents_dir = base / '.agents'
        cfg_file = agents_dir / 'mcp_config.json'
        if cfg_file.exists():
            # Avoid clobbering a user's existing workspace mcp_config.json.
            return None, []
        agents_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        return cfg_file, [cfg_file]

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self._base_env(spec)
        prompt = spec.prompt
        if spec.system_prompt and not spec.session_id:
            prompt = f'{spec.system_prompt.strip()}\n\n---\n\n{spec.prompt}'

        cmd = [
            self.command,
            '--output-format', 'stream-json',
        ]
        if spec.role in {'root', 'judge', 'interactor'}:
            # Note: --disable-slash-commands disables --mode plan in agy, so omit it here.
            cmd.extend(['--mode', 'plan', '--sandbox'])
        else:
            cmd.append('--disable-slash-commands')
            if self.extra.get('skip_permissions', True):
                cmd.append('--dangerously-skip-permissions')
            mode = self.extra.get('mode')
            if mode:
                cmd.extend(['--mode', str(mode)])

        if spec.cwd is not None:
            cmd.extend(['--add-dir', str(spec.cwd)])

        _mcp_file, temp_files = self._write_mcp_config(spec)

        if spec.session_id:
            cmd.extend(['--resume', spec.session_id])

        cmd.extend(self.default_args)
        cmd.extend(spec.extra_args)
        # In agy, --print takes the prompt string as its argument value.
        cmd.extend(['--print', prompt])
        return cmd, env, temp_files

    def parse_output_line(self, line: str, *, is_stderr: bool = False) -> OutputEvent | None:
        text = line.strip()
        if not text:
            return None
        if is_stderr:
            if text.startswith('AGY_ERROR:'):
                return OutputEvent(kind='error', error=text.removeprefix('AGY_ERROR:').strip())
            for prefix in ('Conversation: ', 'Session: '):
                if text.startswith(prefix):
                    sid = text.removeprefix(prefix).strip()
                    if sid:
                        return OutputEvent(kind='session', session_id=sid)
            return None
        if not text.startswith('{'):
            return None
        try:
            event = json.loads(text)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None

        ev_name = str(event.get('event') or event.get('type') or '').lower()
        step_type = str((event.get('step_update') or {}).get('step_type') or '').lower() if isinstance(event.get('step_update'), dict) else ''
        if 'compact' in ev_name or 'compact' in step_type:
            return OutputEvent(kind='compaction')
        if ev_name == 'result' and isinstance(event.get('result'), dict):
            res = event['result']
            if res.get('error'):
                return OutputEvent(kind='error', error=str(res['error']))
            cid = res.get('conversation_id')
            if isinstance(cid, str) and cid.strip():
                return OutputEvent(kind='session', session_id=cid.strip())

        for key in ('conversation_id', 'conversationId', 'session_id', 'sessionId'):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                return OutputEvent(kind='session', session_id=val.strip())

        model = event.get('model') or event.get('response_model')
        if isinstance(model, str) and model.strip():
            provider = event.get('provider') or 'antigravity'
            return OutputEvent(kind='model', model=model.strip(), provider=str(provider))

        if ev_name == 'error' or event.get('error'):
            msg = event.get('message') or event.get('error')
            if msg:
                return OutputEvent(kind='error', error=str(msg))
        return None

    def parse_chat_event(self, line: str, *, is_stderr: bool = False) -> list[ChatStreamEvent]:
        text = line.strip()
        if not text:
            return []
        if is_stderr:
            if text.startswith('AGY_ERROR:'):
                return [ChatStreamEvent(kind='error', error=text.removeprefix('AGY_ERROR:').strip())]
            for prefix in ('Conversation: ', 'Session: '):
                if text.startswith(prefix):
                    sid = text.removeprefix(prefix).strip()
                    if sid:
                        return [ChatStreamEvent(kind='session', session_id=sid)]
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
        for key in ('conversation_id', 'conversationId', 'session_id', 'sessionId'):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                events.append(ChatStreamEvent(kind='session', session_id=val.strip()))
                break
        model = event.get('model') or event.get('response_model')
        if isinstance(model, str) and model.strip():
            provider = event.get('provider') or 'antigravity'
            events.append(ChatStreamEvent(kind='model', model=model.strip(), provider=str(provider)))

        ev_name = str(event.get('event') or event.get('type') or '').lower()
        if ev_name == 'result' and isinstance(event.get('result'), dict):
            res = event['result']
            cid = res.get('conversation_id')
            if isinstance(cid, str) and cid.strip():
                events.append(ChatStreamEvent(kind='session', session_id=cid.strip()))
            if res.get('error'):
                events.append(ChatStreamEvent(kind='error', error=str(res['error'])))
            else:
                out_text = res.get('response') or res.get('text') or res.get('content')
                if isinstance(out_text, str) and out_text.strip():
                    events.append(ChatStreamEvent(kind='message', text=out_text))
                events.append(ChatStreamEvent(kind='done'))
            return events

        step = event.get('step_update')
        if isinstance(step, dict):
            s_type = str(step.get('step_type') or '').lower()
            s_status = str(step.get('status') or '').lower()
            if 'tool' in s_type or 'mcp' in s_type or step.get('tool_name'):
                t_name = str(step.get('tool_name') or step.get('name') or s_type)
                t_id = str(step.get('step_id') or step.get('id') or '')
                if s_status in {'done', 'completed', 'finished', 'error'}:
                    events.append(ChatStreamEvent(kind='tool_end', tool_name=t_name, tool_id=t_id, tool_result=step.get('output') or step.get('result')))
                else:
                    events.append(ChatStreamEvent(kind='tool_start', tool_name=t_name, tool_id=t_id, tool_args=step.get('input') or step.get('arguments')))
            elif isinstance(step.get('text'), str) and step['text']:
                events.append(ChatStreamEvent(kind='delta', text=step['text']))
            elif isinstance(step.get('thinking'), str) and step['thinking']:
                events.append(ChatStreamEvent(kind='thinking', text=step['thinking']))

        if ev_name in {'delta', 'text_delta', 'assistant_delta'}:
            chunk = event.get('delta') or event.get('text')
            if isinstance(chunk, str) and chunk:
                events.append(ChatStreamEvent(kind='delta', text=chunk))
        elif ev_name in {'assistant', 'message'}:
            msg = event.get('text') or event.get('content')
            if isinstance(msg, str) and msg:
                events.append(ChatStreamEvent(kind='message', text=msg))
        elif ev_name == 'error' or event.get('error'):
            msg = event.get('message') or event.get('error')
            if msg:
                events.append(ChatStreamEvent(kind='error', error=str(msg)))
        return events
