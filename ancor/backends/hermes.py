"""Hermes CLI execution backend adapter."""
from __future__ import annotations

import json
from pathlib import Path

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent


def _extract_content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get('type') in {'text', 'output_text'} and isinstance(block.get('text'), str):
                    parts.append(block['text'])
                elif isinstance(block.get('content'), str) and block.get('type') not in {'tool_use', 'tool_result'}:
                    parts.append(block['content'])
        return ''.join(parts)
    return ''


class HermesBackend(ExecutionBackend):
    """Launches headless Hermes sessions (``hermes -p <profile> --cli chat --yolo ...``)."""

    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=True,
    )

    def _profile_name(self) -> str:
        args = self.default_args
        for idx, arg in enumerate(args):
            if arg in {'-p', '--profile'} and idx + 1 < len(args):
                return args[idx + 1]
        return str(self.extra.get('profile') or 'default')

    def _args_for_role(self, role: str) -> list[str]:
        if role != 'interactor':
            return list(self.default_args)
        # Execution-only profile (e.g. `-p ancor-exec`) enforces a hard root/goal/judge fence.
        # For web interactor chat, swap to `interactor_profile` if configured or strip `-p ancor-exec`.
        out: list[str] = []
        i = 0
        args = self.default_args
        interactor_profile = str(self.extra.get('interactor_profile') or '').strip()
        replaced = False
        while i < len(args):
            if args[i] in {'-p', '--profile'} and i + 1 < len(args):
                prof = args[i + 1]
                if interactor_profile:
                    out.extend([args[i], interactor_profile])
                    replaced = True
                elif prof != 'ancor-exec':
                    out.extend([args[i], prof])
                i += 2
                continue
            out.append(args[i])
            i += 1
        if interactor_profile and not replaced:
            out.extend(['-p', interactor_profile])
        return out

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self._base_env(spec)
        if spec.role == 'interactor':
            if spec.system_prompt:
                env['HERMES_EPHEMERAL_SYSTEM_PROMPT'] = spec.system_prompt
        else:
            # Preserve launch identity for Hermes plugin role-fence compatibility.
            from ..session_identity import launch_identity
            env['HERMES_EPHEMERAL_SYSTEM_PROMPT'] = launch_identity(
                spec.role, spec.goal_id, system_prompt=spec.system_prompt or None,
            )

        cmd = [
            self.command,
            *self._args_for_role(spec.role),
            '--cli', 'chat', '--yolo',
            '--format', 'stream-json',
            *spec.extra_args,
        ]
        if spec.session_id:
            cmd.extend(['--resume', spec.session_id])
        elif spec.session_title:
            cmd.extend(['-c', spec.session_title, '--create-if-missing'])
        cmd.extend(['-q', spec.prompt])
        return cmd, env, []

    def parse_output_line(self, line: str, *, is_stderr: bool = False) -> OutputEvent | None:
        text = line.strip()
        if not text:
            return None
        if is_stderr:
            if text.startswith('Session: '):
                sid = text.removeprefix('Session: ').strip()
                if sid:
                    return OutputEvent(kind='session', session_id=sid)
            return None
        try:
            event = json.loads(text)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        ev_type = str(event.get('type') or event.get('event') or '').lower()
        if 'compact' in ev_type:
            return OutputEvent(kind='compaction')
        if ev_type in {'system', 'result'}:
            sid = event.get('session_id')
            if isinstance(sid, str) and sid.strip():
                return OutputEvent(kind='session', session_id=sid.strip())
        model = event.get('model') or event.get('response_model')
        if isinstance(model, str) and model.strip():
            provider = event.get('provider')
            return OutputEvent(
                kind='model',
                model=model.strip(),
                provider=provider.strip() if isinstance(provider, str) and provider.strip() else None,
            )
        return None

    def parse_chat_event(self, line: str, *, is_stderr: bool = False) -> list[ChatStreamEvent]:
        text = line.strip()
        if not text:
            return []
        if is_stderr:
            if text.startswith('Session: '):
                sid = text.removeprefix('Session: ').strip()
                if sid:
                    return [ChatStreamEvent(kind='session', session_id=sid)]
            return []
        if not text.startswith('{'):
            return [ChatStreamEvent(kind='delta', text=line)]
        try:
            event = json.loads(text)
        except ValueError:
            return [ChatStreamEvent(kind='delta', text=line)]
        if not isinstance(event, dict):
            return []

        events: list[ChatStreamEvent] = []
        sid = event.get('session_id')
        if isinstance(sid, str) and sid.strip():
            events.append(ChatStreamEvent(kind='session', session_id=sid.strip()))
        model = event.get('model') or event.get('response_model')
        if isinstance(model, str) and model.strip():
            provider = event.get('provider')
            events.append(ChatStreamEvent(
                kind='model',
                model=model.strip(),
                provider=provider.strip() if isinstance(provider, str) and provider.strip() else None,
            ))

        ev_type = str(event.get('type') or event.get('event') or '').lower()
        if ev_type in {'delta', 'text_delta', 'content_delta', 'assistant_delta'}:
            chunk = event.get('delta') or event.get('text') or event.get('content')
            if isinstance(chunk, str) and chunk:
                events.append(ChatStreamEvent(kind='delta', text=chunk))
        elif ev_type == 'content_block_delta':
            delta = event.get('delta')
            if isinstance(delta, dict) and isinstance(delta.get('text'), str):
                events.append(ChatStreamEvent(kind='delta', text=delta['text']))
        elif ev_type in {'thinking', 'reasoning', 'thinking_delta'}:
            thought = event.get('text') or event.get('delta') or event.get('content')
            if isinstance(thought, str) and thought:
                events.append(ChatStreamEvent(kind='thinking', text=thought))
        elif ev_type in {'tool_use', 'tool_call', 'tool_start'}:
            name = event.get('name') or event.get('tool') or event.get('tool_name')
            if isinstance(name, str) and name:
                events.append(ChatStreamEvent(
                    kind='tool_start',
                    tool_name=name,
                    tool_id=str(event.get('id') or event.get('tool_call_id') or ''),
                    tool_args=event.get('input') if 'input' in event else event.get('arguments'),
                ))
        elif ev_type in {'tool_result', 'tool_end'}:
            events.append(ChatStreamEvent(
                kind='tool_end',
                tool_name=str(event.get('name') or event.get('tool') or event.get('tool_name') or ''),
                tool_id=str(event.get('tool_use_id') or event.get('tool_call_id') or event.get('id') or ''),
                tool_result=event.get('output') if 'output' in event else event.get('content'),
            ))
        elif ev_type == 'assistant':
            msg = event.get('message') if isinstance(event.get('message'), dict) else event
            blocks = msg.get('content') if isinstance(msg, dict) else None
            if isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict) and block.get('type') == 'tool_use':
                        events.append(ChatStreamEvent(
                            kind='tool_start',
                            tool_name=str(block.get('name') or ''),
                            tool_id=str(block.get('id') or ''),
                            tool_args=block.get('input'),
                        ))
            body = _extract_content_text(blocks if blocks is not None else event.get('text'))
            if body:
                events.append(ChatStreamEvent(kind='message', text=body))
        elif ev_type == 'result':
            if event.get('is_error') or event.get('error'):
                err = event.get('error') or event.get('result') or 'Hermes returned an error'
                events.append(ChatStreamEvent(kind='error', error=str(err)))
            else:
                res_text = event.get('result') or event.get('response') or event.get('text')
                if isinstance(res_text, str) and res_text.strip():
                    events.append(ChatStreamEvent(kind='message', text=res_text))
                events.append(ChatStreamEvent(kind='done'))
        elif ev_type == 'error' or event.get('error'):
            err = event.get('message') or event.get('error')
            if err:
                events.append(ChatStreamEvent(kind='error', error=str(err)))
        return events

    async def stop_session(self, pid: int | None, session_id: str | None = None) -> bool:
        stopped_proc = await super().stop_session(pid, session_id)
        if session_id:
            try:
                from ..session_control import stop_native_session
                await stop_native_session(session_id, profile=self._profile_name())
            except Exception:
                pass
        return stopped_proc
