"""DeepSeek Harness (``dsh headless --json``) execution backend adapter."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

import yaml

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent

_DEFAULT_PROVIDER = 'deepseek-official'
_DEFAULT_PROFILE = 'headless'
_DEFAULT_TOOL_CALL_TIMEOUT_MS = 120_000


def _extract_model_flags(args: list[str]) -> tuple[str | None, str | None, str | None, list[str]]:
    """Extract ``-m/--model``, ``--provider``, and ``--reasoning/--reasoning-effort`` flags."""
    model: str | None = None
    provider: str | None = None
    reasoning_effort: str | None = None
    passthrough: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in {'-m', '--model'} and i + 1 < len(args):
            model = args[i + 1].strip() or None
            i += 2
            continue
        if tok.startswith('--model='):
            model = tok.split('=', 1)[1].strip() or None
            i += 1
            continue
        if tok == '--provider' and i + 1 < len(args):
            provider = args[i + 1].strip() or None
            i += 2
            continue
        if tok.startswith('--provider='):
            provider = tok.split('=', 1)[1].strip() or None
            i += 1
            continue
        if tok in {'--reasoning', '--reasoning-effort'} and i + 1 < len(args):
            reasoning_effort = args[i + 1].strip() or None
            i += 2
            continue
        if tok.startswith('--reasoning='):
            reasoning_effort = tok.split('=', 1)[1].strip() or None
            i += 1
            continue
        if tok.startswith('--reasoning-effort='):
            reasoning_effort = tok.split('=', 1)[1].strip() or None
            i += 1
            continue
        passthrough.append(tok)
        i += 1
    return model, provider, reasoning_effort, passthrough


class DshBackend(ExecutionBackend):
    """DeepSeek Harness adapter using ``dsh headless --json --patch <tmp.yml>``."""

    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=True,
        supports_managed_interactor=True,
    )

    def _build_patch_entries(
        self,
        spec: LaunchSpec,
        *,
        model: str | None,
        provider: str,
        reasoning_effort: str | None = None,
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        if model:
            model_cfg: dict[str, Any] = {
                'provider': provider,
                'model': model,
            }
            if reasoning_effort:
                model_cfg['reasoningEffort'] = reasoning_effort
            entries.append({
                'id': 'agent-default-model',
                'config': model_cfg,
            })
        if spec.system_prompt and spec.system_prompt.strip():
            entries.append({
                'id': 'system-prompt',
                'config': {
                    'personaPrefix': spec.system_prompt.strip(),
                },
            })

        mcp_cfg: dict[str, Any] | None = None
        if spec.mcp_url:
            mcp_cfg = {
                'serverName': 'ancor',
                'transport': 'streamable-http',
                'url': spec.mcp_url,
                'toolCallTimeoutMs': int(self.extra.get('tool_call_timeout_ms') or _DEFAULT_TOOL_CALL_TIMEOUT_MS),
            }
        elif spec.mcp_command:
            mcp_env = {
                k: v for k, v in spec.env.items()
                if k in {'ANCOR_STORE_PATH', 'ANCOR_CONFIG', 'ANCOR_MEMORY_DIR', 'PYTHONPATH'} and v
            }
            mcp_cfg = {
                'serverName': 'ancor',
                'transport': 'stdio',
                'command': spec.mcp_command[0],
                'args': list(spec.mcp_command[1:]),
                'toolCallTimeoutMs': int(self.extra.get('tool_call_timeout_ms') or _DEFAULT_TOOL_CALL_TIMEOUT_MS),
            }
            if mcp_env:
                mcp_cfg['env'] = mcp_env
            if spec.cwd is not None:
                mcp_cfg['cwd'] = str(spec.cwd)

        if mcp_cfg is not None:
            entries.append({
                'insert': [
                    {
                        'id': 'mcp-ancor',
                        'name': '@deepseek-ai/dsh-mcp-client',
                        'config': mcp_cfg,
                    },
                ],
            })
        return entries

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self._base_env(spec)
        profile = str(self.extra.get('profile') or _DEFAULT_PROFILE).strip() or _DEFAULT_PROFILE

        def_model, def_provider, def_effort, def_pass = _extract_model_flags(self.default_args)
        ext_model, ext_provider, ext_effort, ext_pass = _extract_model_flags(spec.extra_args)
        model = ext_model or def_model or (str(self.extra['model']).strip() if self.extra.get('model') else None)
        provider = (
            ext_provider
            or def_provider
            or (str(self.extra['provider']).strip() if self.extra.get('provider') else '')
            or _DEFAULT_PROVIDER
        )
        reasoning_effort = (
            ext_effort
            or def_effort
            or (str(self.extra['reasoning_effort']).strip() if self.extra.get('reasoning_effort') else None)
        )

        patch_entries = self._build_patch_entries(
            spec, model=model, provider=provider, reasoning_effort=reasoning_effort,
        )
        cleanup: list[Path] = []
        patch_args: list[str] = []
        if patch_entries:
            fd, tmp_name = tempfile.mkstemp(prefix='ancor-dsh-patch-', suffix='.yml')
            patch_path = Path(tmp_name)
            with open(fd, 'w', encoding='utf-8') as fh:
                yaml.safe_dump(patch_entries, fh, sort_keys=False, allow_unicode=True)
            cleanup.append(patch_path)
            patch_args = ['--patch', str(patch_path)]

        if spec.role in {'root', 'judge', 'interactor'}:
            perm_mode = 'read-only'
        else:
            perm_mode = str(self.extra.get('permission_mode') or 'danger-full-access').strip() or 'danger-full-access'

        cmd = [
            self.command,
            profile,
            *patch_args,
            '--json',
            '--permission-mode', perm_mode,
            '--approval-policy', 'never',
        ]
        if spec.session_id:
            cmd.extend(['--session-id', spec.session_id])

        if perm_mode == 'workspace-write' and spec.writable_dirs:
            cwd_resolved = spec.cwd.resolve() if spec.cwd is not None else None
            seen_dirs: set[Path] = {cwd_resolved} if cwd_resolved is not None else set()
            for extra_dir in spec.writable_dirs:
                resolved = extra_dir.resolve()
                if resolved not in seen_dirs:
                    seen_dirs.add(resolved)
                    cmd.extend(['--add-dir', str(extra_dir)])

        cmd.extend(def_pass)
        cmd.extend(ext_pass)
        cmd.append(spec.prompt)
        return cmd, env, cleanup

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
        phase = str(event.get('phase') or '').lower()
        if 'compact' in ev_type or 'compact' in phase:
            return OutputEvent(kind='compaction')
        if ev_type in {'session', 'final'}:
            sid = event.get('sessionId') or event.get('session_id')
            if ev_type == 'final':
                reason = event.get('reason')
                if isinstance(reason, dict) and str(reason.get('kind') or '').lower() in {'error', 'failed'}:
                    msg = reason.get('message') or reason.get('error') or str(reason)
                    return OutputEvent(kind='error', error=str(msg))
            if isinstance(sid, str) and sid.strip():
                return OutputEvent(kind='session', session_id=sid.strip())
        if ev_type == 'error':
            err = event.get('error')
            msg = (err.get('message') if isinstance(err, dict) else err) or event.get('message')
            if msg:
                return OutputEvent(kind='error', error=str(msg))
        model = event.get('model')
        if isinstance(model, str) and model.strip():
            provider = event.get('provider')
            return OutputEvent(
                kind='model',
                model=model.strip(),
                provider=str(provider).strip() if isinstance(provider, str) and provider.strip() else 'deepseek',
            )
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
        if ev_type == 'session':
            sid = event.get('sessionId') or event.get('session_id')
            if isinstance(sid, str) and sid.strip():
                events.append(ChatStreamEvent(kind='session', session_id=sid.strip()))
        elif ev_type == 'thinking':
            r_text = event.get('text')
            if isinstance(r_text, str) and r_text:
                events.append(ChatStreamEvent(kind='thinking', text=r_text))
        elif ev_type == 'text':
            t_text = event.get('text')
            if isinstance(t_text, str) and t_text:
                events.append(ChatStreamEvent(kind='delta', text=t_text))
        elif ev_type == 'tool_call':
            events.append(ChatStreamEvent(
                kind='tool_start',
                tool_name=str(event.get('tool') or event.get('name') or 'tool'),
                tool_id=str(event.get('callId') or event.get('id') or ''),
                tool_args=event.get('input'),
            ))
        elif ev_type == 'tool_result':
            events.append(ChatStreamEvent(
                kind='tool_end',
                tool_name=str(event.get('tool') or event.get('name') or 'tool'),
                tool_id=str(event.get('callId') or event.get('id') or ''),
                tool_result=event.get('result') if event.get('result') is not None else event.get('error'),
            ))
        elif ev_type == 'final':
            sid = event.get('sessionId') or event.get('session_id')
            if isinstance(sid, str) and sid.strip():
                events.append(ChatStreamEvent(kind='session', session_id=sid.strip()))
            reason = event.get('reason')
            if isinstance(reason, dict) and str(reason.get('kind') or '').lower() in {'error', 'failed'}:
                msg = reason.get('message') or reason.get('error') or str(reason)
                events.append(ChatStreamEvent(kind='error', error=str(msg)))
            events.append(ChatStreamEvent(kind='done'))
        elif ev_type == 'error':
            err = event.get('error')
            msg = (err.get('message') if isinstance(err, dict) else err) or event.get('message')
            if msg:
                events.append(ChatStreamEvent(kind='error', error=str(msg)))
        return events
