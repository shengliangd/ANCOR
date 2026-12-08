"""Config-driven local CLI Harness relay for ANCOR Web conversations.

Delegates turns to locally installed registered CLI harnesses:
  - Uses Warm SessionPool (currently codex app-server) when supported
    for near-zero TTFT and graceful turn interrupts.
  - Uses in-process Streamable HTTP MCP when mounted in `ancor web`, falling back to stdio MCP.
  - Buffers in-flight turns in LiveTurnBuffer so refreshes or PC <-> Mobile switches re-attach cleanly.
"""
from __future__ import annotations

from ..backends.base import cleanup_launch_files

import asyncio
from collections import deque
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib
from typing import Any, AsyncIterator

from ..backends import AgyBackend, BackendRegistry, CodexBackend, ExecutionBackend, LaunchSpec, ensure_readonly_workspace
from ..config import AncorConfig
from ..prompt_loader import load_interactor_prompt
from .chat_store import ChatStore
from .session_pool import LiveTurnBuffer, SessionPool

log = logging.getLogger(__name__)

_WEB_INTERACTOR_PROMPT = load_interactor_prompt('web')

_WORKSPACE_EXECUTION_PROMPT = (
    'You are a capable AI engineering assistant running in Workspace Execution Mode '
    'inside the ANCOR Web Workbench.\n'
    '- You have direct read/write access and command execution permissions in the active working directory.\n'
    '- Answer questions, inspect the machine, edit files, and run commands directly as requested by the user.\n'
    '- Do NOT force ordinary coding, debugging, or system tasks into ANCOR request proposals unless the user '
    'explicitly asks to create or modify an ANCOR tracked request.\n'
    '- Be concise, accurate, and verify your changes when appropriate.'
)

_MAX_HANDOFF_MESSAGES = 24
_MAX_HANDOFF_MSG_CHARS = 2000
_MAX_HANDOFF_TOTAL_CHARS = 24000
_DEFAULT_ONESHOT_IDLE_TIMEOUT_S = 300.0
_DEFAULT_ONESHOT_TURN_TIMEOUT_S = 660.0


def _summarize_tool_payload(value: Any, max_chars: int = 240) -> str:
    if value is None:
        return ''
    if isinstance(value, str):
        text = value.strip()
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(value)
    text = ' '.join(text.split())
    if len(text) > max_chars:
        return text[: max_chars - 1] + '…'
    return text


@dataclass(frozen=True)
class HarnessOption:
    id: str
    label: str
    backend: str
    adapter: str
    args: list[str]
    is_default: bool
    available: bool
    detail: str
    capabilities: dict[str, bool]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _caps_dict(be: ExecutionBackend) -> dict[str, bool]:
    return {
        'supports_mcp': be.capabilities.supports_mcp,
        'supports_resume': be.capabilities.supports_resume,
        'supports_readonly_fence': be.capabilities.supports_readonly_fence,
        'supports_model_telemetry': be.capabilities.supports_model_telemetry,
        'supports_managed_interactor': be.capabilities.supports_managed_interactor,
    }


def list_harnesses(
    config: AncorConfig,
    registry: BackendRegistry | None = None,
) -> list[HarnessOption]:
    reg = registry or BackendRegistry.from_config(config)
    options: list[HarnessOption] = []

    interactor_cat = config.categories.get('interactor')
    default_backend_name = interactor_cat.backend if interactor_cat else config.default_backend
    default_args = list(interactor_cat.args) if interactor_cat else []
    default_be = reg.get(default_backend_name)
    ok, detail = default_be.check_managed_available()
    options.append(HarnessOption(
        id='config-default',
        label=default_backend_name,
        backend=default_backend_name,
        adapter=config.backends[default_backend_name].adapter,
        args=default_args,
        is_default=True,
        available=ok,
        detail=detail if ok else f'不可用：{detail}',
        capabilities=_caps_dict(default_be),
    ))

    preset_backends_covered: set[tuple[str, tuple[str, ...]]] = {
        (default_backend_name, tuple(default_args))
    }
    for preset in config.web.chat_presets:
        be = reg.get(preset.backend)
        p_ok, p_detail = be.check_managed_available()
        options.append(HarnessOption(
            id=f'preset:{preset.id}',
            label=preset.label,
            backend=preset.backend,
            adapter=config.backends[preset.backend].adapter,
            args=list(preset.args),
            is_default=False,
            available=p_ok,
            detail=p_detail if p_ok else f'不可用：{p_detail}',
            capabilities=_caps_dict(be),
        ))
        preset_backends_covered.add((preset.backend, tuple(preset.args)))

    for name in sorted(config.backends.keys()):
        if (name, ()) in preset_backends_covered:
            continue
        be = reg.get(name)
        b_ok, b_detail = be.check_managed_available()
        options.append(HarnessOption(
            id=f'backend:{name}',
            label=name,
            backend=name,
            adapter=config.backends[name].adapter,
            args=[],
            is_default=False,
            available=b_ok,
            detail=b_detail if b_ok else f'不可用：{b_detail}',
            capabilities=_caps_dict(be),
        ))

    return options


_MODEL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MODEL_CACHE_TTL_S = 120.0
_DEFAULT_CODEX_EFFORTS = ['low', 'medium', 'high', 'xhigh']
_DEFAULT_AGY_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max']


def _load_codex_models(backend: CodexBackend) -> dict[str, Any]:
    codex_home = Path(
        backend.env.get('CODEX_HOME')
        or os.environ.get('CODEX_HOME')
        or (Path.home() / '.codex')
    ).expanduser().resolve()

    default_model: str | None = None
    default_effort: str | None = None
    cfg_path = codex_home / 'config.toml'
    if cfg_path.is_file():
        try:
            with cfg_path.open('rb') as fh:
                parsed = tomllib.load(fh)
            if isinstance(parsed.get('model'), str) and parsed['model'].strip():
                default_model = parsed['model'].strip()
            if isinstance(parsed.get('model_reasoning_effort'), str) and parsed['model_reasoning_effort'].strip():
                default_effort = parsed['model_reasoning_effort'].strip()
        except (OSError, ValueError):
            pass

    models_by_id: dict[str, dict[str, Any]] = {}
    for fname in ('models_cache.json', 'models.json'):
        fpath = codex_home / fname
        if not fpath.is_file():
            continue
        try:
            data = json.loads(fpath.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        raw_list = data.get('models') if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            slug = str(item.get('slug') or item.get('id') or '').strip()
            if not slug or slug in models_by_id:
                continue
            label = str(item.get('display_name') or item.get('name') or slug).strip()
            levels = item.get('supported_reasoning_levels')
            efforts: list[str] = []
            if isinstance(levels, list):
                for lv in levels:
                    eff = lv.get('effort') if isinstance(lv, dict) else lv
                    if isinstance(eff, str) and eff.strip() and eff.strip() not in efforts:
                        efforts.append(eff.strip())
            if not efforts:
                efforts = list(_DEFAULT_CODEX_EFFORTS)
            def_eff = item.get('default_reasoning_level')
            models_by_id[slug] = {
                'id': slug,
                'label': label,
                'efforts': efforts,
                'default_effort': str(def_eff).strip() if isinstance(def_eff, str) and def_eff.strip() else None,
            }

    if default_model and default_model not in models_by_id:
        models_by_id[default_model] = {
            'id': default_model,
            'label': default_model,
            'efforts': list(_DEFAULT_CODEX_EFFORTS),
            'default_effort': default_effort,
        }

    return {
        'default_model': default_model,
        'default_effort': default_effort,
        'models': list(models_by_id.values()),
    }


def _infer_effort_from_model_id(model_id: str | None) -> str | None:
    if not model_id:
        return None
    lower = model_id.strip().lower()
    for eff in ('xhigh', 'medium', 'high', 'low', 'max'):
        if lower.endswith(f'-{eff}') or lower.endswith(f'({eff})') or lower.endswith(f' {eff}'):
            return eff
    return None


def _extract_args_model_effort(args: list[str]) -> tuple[str | None, str | None]:
    model: str | None = None
    effort: str | None = None
    idx = 0
    while idx < len(args):
        tok = str(args[idx]).strip()
        if tok in {'--model', '-m'} and idx + 1 < len(args):
            val = str(args[idx + 1]).strip()
            if val:
                model = val
            idx += 2
            continue
        if tok.startswith('--model='):
            val = tok.split('=', 1)[1].strip()
            if val:
                model = val
        elif tok.startswith('-m='):
            val = tok.split('=', 1)[1].strip()
            if val:
                model = val
        elif tok == '--effort' and idx + 1 < len(args):
            val = str(args[idx + 1]).strip()
            if val:
                effort = val
            idx += 2
            continue
        elif tok.startswith('--effort='):
            val = tok.split('=', 1)[1].strip()
            if val:
                effort = val
        elif tok == '-c' and idx + 1 < len(args):
            kv = str(args[idx + 1]).strip()
            if '=' in kv:
                k, v = kv.split('=', 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == 'model' and v:
                    model = v
                elif k == 'model_reasoning_effort' and v:
                    effort = v
            idx += 2
            continue
        idx += 1
    return model, effort


def _load_agy_models(backend: AgyBackend) -> dict[str, Any]:
    models: list[dict[str, Any]] = []
    try:
        proc = subprocess.run(
            [backend.command, 'models'],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if proc.returncode == 0:
            for raw_line in proc.stdout.splitlines():
                line = raw_line.strip()
                if not line or line.lower().startswith('fetching'):
                    continue
                if '\t' in line:
                    mid, label = line.split('\t', 1)
                else:
                    parts = line.split(None, 1)
                    mid = parts[0]
                    label = parts[1] if len(parts) > 1 else parts[0]
                mid = mid.strip()
                label = label.strip() or mid
                if mid and not any(m['id'] == mid for m in models):
                    models.append({
                        'id': mid,
                        'label': label,
                        'efforts': list(_DEFAULT_AGY_EFFORTS),
                        'default_effort': _infer_effort_from_model_id(mid) or _infer_effort_from_model_id(label),
                    })
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug('Failed to fetch agy models via %s: %s', backend.command, exc)

    raw_default_model: str | None = None
    default_effort: str | None = None
    settings_path = (Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json').expanduser()
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                if isinstance(data.get('model'), str) and data['model'].strip():
                    raw_default_model = data['model'].strip()
                if isinstance(data.get('effort'), str) and data['effort'].strip():
                    default_effort = data['effort'].strip()
        except (OSError, ValueError):
            pass

    default_model: str | None = None
    if raw_default_model:
        low = raw_default_model.lower()
        matched = next(
            (m for m in models if m['id'].lower() == low or m['label'].lower() == low),
            None,
        )
        if matched:
            default_model = matched['id']
            if not default_effort:
                default_effort = matched.get('default_effort')
        else:
            default_model = raw_default_model
            if not default_effort:
                default_effort = _infer_effort_from_model_id(raw_default_model)

    return {
        'default_model': default_model,
        'default_effort': default_effort,
        'models': models,
    }


def list_backend_models(
    config: AncorConfig,
    preset_id: str | None = None,
    registry: BackendRegistry | None = None,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    option, backend = resolve_harness(config, preset_id, registry)
    cache_key = f'{option.backend}::{backend.command}::{" ".join(option.args)}'
    now = time.monotonic()
    if not refresh and cache_key in _MODEL_CACHE:
        cached_at, cached_val = _MODEL_CACHE[cache_key]
        if (now - cached_at) < _MODEL_CACHE_TTL_S:
            return {**cached_val, 'preset_id': option.id}

    if isinstance(backend, CodexBackend):
        info = _load_codex_models(backend)
    elif isinstance(backend, AgyBackend):
        info = _load_agy_models(backend)
    else:
        info = {'default_model': None, 'default_effort': None, 'models': []}

    arg_model, arg_effort = _extract_args_model_effort(list(option.args))
    eff_default_model = arg_model or info.get('default_model')
    models = info.get('models') or []
    matched_default = next(
        (m for m in models if eff_default_model and m['id'].lower() == eff_default_model.lower()),
        None,
    )
    if matched_default:
        eff_default_model = matched_default['id']
    eff_default_effort = (
        arg_effort
        or info.get('default_effort')
        or (matched_default.get('default_effort') if matched_default else None)
        or _infer_effort_from_model_id(eff_default_model)
    )

    payload = {
        'backend': option.backend,
        'adapter': option.adapter,
        'default_model': eff_default_model,
        'default_effort': eff_default_effort,
        'models': models,
    }
    _MODEL_CACHE[cache_key] = (now, payload)
    return {**payload, 'preset_id': option.id}


def resolve_harness(
    config: AncorConfig,
    preset_id: str | None = None,
    registry: BackendRegistry | None = None,
) -> tuple[HarnessOption, ExecutionBackend]:
    reg = registry or BackendRegistry.from_config(config)
    options = list_harnesses(config, reg)
    chosen = options[0]
    if preset_id:
        for opt in options:
            if opt.id == preset_id or opt.backend == preset_id:
                chosen = opt
                break
        else:
            raise ValueError(f'unknown harness preset {preset_id!r}')
    return chosen, reg.get(chosen.backend)


def _mcp_command(config: AncorConfig, role: str = 'web_interactor') -> list[str]:
    cmd = [sys.executable, '-m', 'ancor.cli.main']
    if config.config_path is not None:
        cmd.extend(['--config', str(config.config_path)])
    else:
        cmd.extend(['--db', str(config.store_path)])
    cmd.extend(['mcp', '--role', role])
    return cmd


def _extract_change_ids_from_result(tool_result: Any, tool_name: str = '') -> list[str]:
    found: list[str] = []
    obj = tool_result
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return found
    if isinstance(obj, list):
        for item in obj:
            found.extend(_extract_change_ids_from_result(item, tool_name))
    if isinstance(obj, dict):
        for key in ('results', 'result', 'output', 'data', 'calls', 'tool_result'):
            if key in obj:
                found.extend(_extract_change_ids_from_result(
                    obj[key], str(obj.get('tool') or obj.get('name') or tool_name),
                ))
        if isinstance(obj.get('content'), list):
            for block in obj['content']:
                if isinstance(block, dict) and isinstance(block.get('text'), str):
                    found.extend(_extract_change_ids_from_result(block['text'], tool_name))
        cid = obj.get('change_id')
        if isinstance(cid, str) and cid.strip():
            found.append(cid.strip())
        if not cid and 'propose' in (tool_name or '').lower():
            raw_id = obj.get('id')
            if isinstance(raw_id, str) and len(raw_id.strip()) >= 12:
                found.append(raw_id.strip())
        cids = obj.get('change_ids')
        if isinstance(cids, list):
            for c in cids:
                if isinstance(c, str) and c.strip():
                    found.append(c.strip())
    return found


class ChatRelay:
    """Streams interactive turns through local CLI harnesses with Warm SessionPool & re-attach."""

    def __init__(
        self,
        config: AncorConfig,
        chat_store: ChatStore,
        registry: BackendRegistry | None = None,
        *,
        mcp_url: str | None = None,
        session_pool: SessionPool | None = None,
    ):
        self.config = config
        self.chat_store = chat_store
        self.registry = registry or BackendRegistry.from_config(config)
        self.mcp_url = mcp_url
        self.session_pool = session_pool or SessionPool()
        self._active_oneshot: dict[str, tuple[asyncio.subprocess.Process, ExecutionBackend, str | None]] = {}

    async def cancel_thread(self, thread_id: str) -> bool:
        stopped = await self.session_pool.interrupt_thread(thread_id)
        entry = self._active_oneshot.get(thread_id)
        if entry:
            proc, backend, sid = entry
            try:
                await backend.stop_session(proc.pid, sid)
            except Exception:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            stopped = True
        return stopped

    def get_live_turn(self, thread_id: str) -> LiveTurnBuffer | None:
        return self.session_pool.get_live_turn(thread_id)

    def _resolve_execution_context(self, thread: dict[str, Any]) -> tuple[str, Path, str, bool]:
        """Return (mode, cwd, system_prompt, read_only) for a thread."""
        mode = str(thread.get('mode') or 'ancor').strip().lower()
        if mode == 'workspace':
            raw_cwd = thread.get('cwd')
            candidate = Path(raw_cwd).expanduser().resolve() if isinstance(raw_cwd, str) and raw_cwd.strip() else None
            if candidate is None or not candidate.is_dir():
                ws = getattr(self.config, 'workspace', None)
                candidate = Path(ws).expanduser().resolve() if ws else Path.home().resolve()
                if not candidate.is_dir():
                    candidate = Path.home().resolve()
            return 'workspace', candidate, _WORKSPACE_EXECUTION_PROMPT, False
        readonly_cwd = ensure_readonly_workspace(self.config.runtime_dir)
        return 'ancor', readonly_cwd, _WEB_INTERACTOR_PROMPT, True

    async def reset_thread_sessions(self, thread_id: str) -> None:
        """Drop warm sessions and clear persisted backend mappings (e.g. after mode/cwd switch)."""
        await self.session_pool.drop_thread_sessions(thread_id)
        self.chat_store.clear_backend_sessions(thread_id)

    async def rollback_thread(self, thread_id: str, message_id: int) -> dict[str, Any]:
        """Truncate messages from message_id onward and synchronize backend session context."""
        if self.session_pool.get_live_turn(thread_id) is not None:
            raise RuntimeError('当前对话仍在生成中，请先中断生成后再撤回或编辑')

        thread = self.chat_store.get_thread(thread_id)
        mode, effective_cwd, system_prompt, read_only = self._resolve_execution_context(thread)
        sandbox_mode = 'read-only' if read_only else 'workspace-write'
        sessions = self.chat_store.list_backend_sessions(thread_id)
        trunc = self.chat_store.truncate_from(thread_id, message_id)
        turns_removed = int(trunc.get('turns_removed') or 0)

        strategies: list[str] = []
        for sess_row in sessions:
            hkey = sess_row['harness_key']
            native_sid = sess_row['native_session_id']
            preset_part = hkey.split('::', 1)[0] if '::' in hkey else hkey
            rolled_back_natively = False
            try:
                option, backend = resolve_harness(self.config, preset_part, self.registry)
                if turns_removed > 0 and self.session_pool.supports_warm_session(backend):
                    warm = self.session_pool.get_or_create(
                        thread_id,
                        hkey,
                        backend,
                        extra_args=list(option.args),
                        mcp_url=self.mcp_url,
                        mcp_command=_mcp_command(self.config, 'web_interactor'),
                        env={
                            'ANCOR_STORE_PATH': str(self.config.store_path),
                            'ANCOR_LAUNCH_CWD': str(effective_cwd),
                        },
                        sandbox_mode=sandbox_mode,
                        cwd=str(effective_cwd),
                    )
                    if warm is not None:
                        rolled_back_natively = await warm.rollback(
                            turns_removed,
                            resume_session_id=native_sid,
                            system_prompt=system_prompt,
                        )
            except Exception as exc:
                log.warning('Native rollback failed for thread %s (%s): %s', thread_id, hkey, exc)

            if rolled_back_natively:
                strategies.append('native_thread_rollback')
            else:
                await self.session_pool.drop_session(thread_id, hkey)
                self.chat_store.clear_backend_sessions(thread_id, hkey)
                strategies.append('reset_with_handoff')

        if not sessions:
            await self.session_pool.drop_thread_sessions(thread_id)

        strategy = (
            'native_thread_rollback'
            if strategies and all(s == 'native_thread_rollback' for s in strategies)
            else ('reset_with_handoff' if strategies else 'none')
        )
        return {**trunc, 'rollback_strategy': strategy, 'mode': mode}

    def _build_prompt(
        self,
        thread: dict[str, Any],
        user_text: str,
        *,
        resuming: bool,
        history: list[dict[str, Any]],
        last_synced_msg_id: int,
    ) -> str:
        sections: list[str] = []
        mode = str(thread.get('mode') or 'ancor').strip().lower()
        if not resuming:
            if mode == 'workspace':
                ctx_bits = ['chat_mode=workspace']
                if thread.get('cwd'):
                    ctx_bits.append(f"working_directory={thread['cwd']}")
                if thread.get('title'):
                    ctx_bits.append(f"topic={thread['title']}")
                sections.append('[Workspace Session Context]\n' + '\n'.join(ctx_bits))
            else:
                ctx_bits = [f"conversation_kind={thread['kind']}"]
                if thread.get('request_id'):
                    ctx_bits.append(f"focused_request_id={thread['request_id']}")
                if thread.get('question_id'):
                    ctx_bits.append(f"focused_question_id={thread['question_id']}")
                if thread.get('title'):
                    ctx_bits.append(f"topic={thread['title']}")
                sections.append('[ANCOR Web Context]\n' + '\n'.join(ctx_bits))

            prior = [m for m in history if m['role'] in {'user', 'assistant'}][-_MAX_HANDOFF_MESSAGES:]
            if prior:
                lines: list[str] = []
                total_chars = 0
                for m in reversed(prior):
                    snippet = str(m['content'] or '')[:_MAX_HANDOFF_MSG_CHARS]
                    line = f"{'User' if m['role'] == 'user' else 'Assistant'}: {snippet}"
                    if total_chars + len(line) > _MAX_HANDOFF_TOTAL_CHARS and lines:
                        break
                    lines.append(line)
                    total_chars += len(line)
                lines.reverse()
                sections.append('[Prior Conversation Handoff]\n' + '\n'.join(lines))
        else:
            delta_msgs = [
                m for m in history
                if m['id'] > last_synced_msg_id and m['role'] in {'user', 'assistant'}
            ][-10:]
            if delta_msgs:
                lines = [
                    f"{'User' if m['role'] == 'user' else 'Assistant'}: {str(m['content'] or '')[:1200]}"
                    for m in delta_msgs
                ]
                sections.append('[Messages Exchanged on Another Harness Since Last Turn]\n' + '\n'.join(lines))

        sections.append(user_text)
        return '\n\n'.join(sections)

    def _resolve_attachment_images(self, attachments: list[dict[str, Any]] | None) -> list[Path]:
        if not attachments:
            return []
        uploads_root = (Path(self.config.runtime_dir).expanduser().resolve() / 'chat_uploads').resolve()
        images: list[Path] = []
        for att in attachments:
            if not isinstance(att, dict):
                continue
            raw_path = att.get('path')
            mime = str(att.get('mime') or att.get('type') or '')
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            p = Path(raw_path).expanduser().resolve()
            try:
                p.relative_to(uploads_root)
            except ValueError:
                continue
            if p.is_file() and (mime.startswith('image/') or p.suffix.lower() in {'.png', '.jpg', '.jpeg', '.webp', '.gif'}):
                images.append(p)
        return images

    async def _run_turn_into_buffer(
        self,
        buf: LiveTurnBuffer,
        thread: dict[str, Any],
        user_text: str,
        *,
        preset_id: str | None,
        client_message_id: str,
        attachments: list[dict[str, Any]] | None = None,
        model_override: str | None = None,
        reasoning_effort_override: str | None = None,
    ) -> None:
        thread_id = thread['id']
        try:
            effective_preset = preset_id or thread.get('harness_preset_id') or 'config-default'
            option, backend = resolve_harness(self.config, effective_preset, self.registry)

            if not option.available:
                buf.publish({'type': 'error', 'error': f'本地 Harness「{option.label}」不可用：{option.detail}'})
                buf.publish({'type': 'done'})
                return

            prev_messages = self.chat_store.list_messages(thread_id)
            last_assistant = next((m for m in reversed(prev_messages) if m['role'] == 'assistant'), None)
            if last_assistant and last_assistant.get('harness_id') and last_assistant['harness_id'] != option.id:
                sys_msg = self.chat_store.add_message(
                    thread_id,
                    role='system',
                    content=f'已临时切换至 {option.label}（已延续当前上下文）',
                    harness_id=option.id,
                    backend=option.backend,
                )
                buf.publish({'type': 'system', 'message': sys_msg})

            self.chat_store.update_thread_harness(thread_id, option.id)

            harness_key = f'{option.id}::{option.backend}'
            sess_row = self.chat_store.get_backend_session(thread_id, harness_key)
            native_sid = sess_row['native_session_id'] if (sess_row and backend.capabilities.supports_resume) else None
            last_synced_id = sess_row['last_message_id'] if sess_row else 0

            user_msg = self.chat_store.add_message(
                thread_id,
                role='user',
                content=user_text,
                client_message_id=client_message_id,
                harness_id=option.id,
                backend=option.backend,
                attachments=attachments or [],
            )
            buf.publish({'type': 'user_message', 'message': user_msg})

            prompt = self._build_prompt(
                thread,
                user_text,
                resuming=bool(native_sid),
                history=prev_messages,
                last_synced_msg_id=last_synced_id,
            )
            image_paths = self._resolve_attachment_images(attachments)

            captured_sid = native_sid
            captured_model: str | None = None
            captured_item_id: str | None = None
            captured_usage: dict[str, Any] | None = None
            deltas: list[str] = []
            thinking_chunks: list[str] = []
            final_message_text: str | None = None
            tools_trace: list[dict[str, Any]] = []
            tool_started_at: dict[int, float] = {}
            proposal_ids: list[str] = []
            error_text: str | None = None

            async def _on_norm_event(ev: dict[str, Any]) -> None:
                nonlocal captured_model, captured_item_id, captured_usage, final_message_text, error_text
                k = ev.get('kind')
                if k == 'model' and ev.get('model'):
                    captured_model = str(ev['model'])
                    buf.publish({'type': 'model', 'model': captured_model, 'provider': ev.get('provider')})
                elif k == 'thinking' and ev.get('text'):
                    t_text = str(ev['text'])
                    thinking_chunks.append(t_text)
                    buf.publish({'type': 'thinking', 'text': t_text})
                elif k == 'usage' and isinstance(ev.get('usage'), dict):
                    captured_usage = dict(ev['usage'])
                    buf.publish({'type': 'usage', 'usage': captured_usage})
                elif k == 'tool_start' and ev.get('tool_name'):
                    entry: dict[str, Any] = {
                        'id': str(ev.get('tool_id') or ''),
                        'name': str(ev['tool_name']),
                        'status': 'running',
                    }
                    args_summary = _summarize_tool_payload(ev.get('tool_args'))
                    if args_summary:
                        entry['args_summary'] = args_summary
                    idx = len(tools_trace)
                    tools_trace.append(entry)
                    tool_started_at[idx] = time.monotonic()
                    buf.publish({'type': 'tool_start', 'tool': entry})
                elif k == 'tool_end':
                    tid = str(ev.get('tool_id') or '')
                    tname = str(ev.get('tool_name') or '')
                    matched_entry: dict[str, Any] | None = None
                    for idx in range(len(tools_trace) - 1, -1, -1):
                        entry = tools_trace[idx]
                        if (tid and entry['id'] == tid) or (not tid and entry['name'] == tname):
                            entry['status'] = 'error' if ev.get('tool_error') else 'done'
                            res_summary = _summarize_tool_payload(ev.get('tool_result'))
                            if res_summary:
                                entry['result_summary'] = res_summary
                            if idx in tool_started_at:
                                entry['duration_ms'] = max(0, int((time.monotonic() - tool_started_at[idx]) * 1000))
                            matched_entry = entry
                            break
                    for cid in _extract_change_ids_from_result(ev.get('tool_result'), tname):
                        if cid not in proposal_ids:
                            proposal_ids.append(cid)
                            buf.publish({'type': 'proposal', 'change_id': cid})
                    buf.publish({
                        'type': 'tool_end',
                        'tool_name': tname,
                        'tool_id': tid,
                        'tool': matched_entry,
                    })
                elif k == 'delta' and ev.get('text'):
                    deltas.append(str(ev['text']))
                    buf.publish({'type': 'delta', 'text': ev['text']})
                elif k == 'message' and ev.get('text'):
                    final_message_text = str(ev['text'])
                    if ev.get('item_id'):
                        captured_item_id = str(ev['item_id'])
                    buf.publish({'type': 'message', 'text': final_message_text})
                elif k == 'error' and ev.get('error'):
                    error_text = str(ev['error'])
                    buf.publish({'type': 'error', 'error': error_text})

            mode, effective_cwd, system_prompt, read_only = self._resolve_execution_context(thread)
            sandbox_mode = 'read-only' if read_only else 'workspace-write'
            effective_model = (model_override if model_override is not None else thread.get('model')) or None
            effective_effort = (
                reasoning_effort_override if reasoning_effort_override is not None else thread.get('reasoning_effort')
            ) or None

            # Try Warm Persistent Session first (registered warm-session adapters)
            warm = self.session_pool.get_or_create(
                thread_id,
                harness_key,
                backend,
                extra_args=list(option.args),
                mcp_url=self.mcp_url,
                mcp_command=_mcp_command(self.config, 'web_interactor'),
                env={
                    'ANCOR_STORE_PATH': str(self.config.store_path),
                    'ANCOR_LAUNCH_CWD': str(effective_cwd),
                },
                sandbox_mode=sandbox_mode,
                cwd=str(effective_cwd),
            )
            used_warm = False
            if warm is not None:
                buf.publish({
                    'type': 'status',
                    'harness_id': option.id,
                    'harness_label': option.label,
                    'backend': option.backend,
                    'mode': mode,
                    'cwd': str(effective_cwd),
                    'resumed': bool(native_sid),
                    'transport': 'warm',
                })
                try:
                    w_sid, w_err = await warm.run_turn(
                        prompt,
                        resume_session_id=native_sid,
                        system_prompt=system_prompt,
                        on_event=_on_norm_event,
                        images=image_paths,
                        model=effective_model,
                        reasoning_effort=effective_effort,
                    )
                    if w_sid:
                        captured_sid = w_sid
                    if w_err:
                        error_text = w_err
                        buf.publish({'type': 'error', 'error': w_err})
                    used_warm = True
                except Exception as exc:
                    log.warning('Warm session failed for %s (%s); falling back to one-shot: %s', option.backend, thread_id, exc)
                    await self.session_pool.drop_session(thread_id, harness_key)

            # Fallback: One-Shot + --resume (still uses in-process HTTP MCP when mounted!)
            if not used_warm:
                spec = LaunchSpec(
                    role='interactor',
                    entry_point='web',
                    prompt=prompt,
                    system_prompt=system_prompt,
                    session_id=native_sid,
                    session_title=f'ancor-web-{thread_id}',
                    extra_args=list(option.args),
                    mcp_command=_mcp_command(self.config, 'web_interactor'),
                    mcp_url=self.mcp_url,
                    env={'ANCOR_STORE_PATH': str(self.config.store_path)},
                    cwd=effective_cwd,
                    read_only=read_only,
                    images=image_paths,
                    model=effective_model,
                    reasoning_effort=effective_effort,
                    mcp_auto_approve=True,
                )
                cmd, env, temp_files = backend.build_command(spec)
                buf.publish({
                    'type': 'status',
                    'harness_id': option.id,
                    'harness_label': option.label,
                    'backend': option.backend,
                    'mode': mode,
                    'cwd': str(effective_cwd),
                    'resumed': bool(native_sid),
                    'transport': 'oneshot',
                })
                proc: asyncio.subprocess.Process | None = None
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        env=env,
                        cwd=env.get('ANCOR_LAUNCH_CWD'),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        limit=8 * 1024 * 1024,
                        start_new_session=True,
                    )
                    self._active_oneshot[thread_id] = (proc, backend, captured_sid)
                    queue: asyncio.Queue[tuple[bool, str | None]] = asyncio.Queue()

                    async def _pump(stream: asyncio.StreamReader | None, is_stderr: bool):
                        if stream is None:
                            await queue.put((is_stderr, None))
                            return
                        while True:
                            raw = await stream.readline()
                            if not raw:
                                break
                            await queue.put((is_stderr, raw.decode('utf-8', errors='replace')))
                        await queue.put((is_stderr, None))

                    t_out = asyncio.create_task(_pump(proc.stdout, False))
                    t_err = asyncio.create_task(_pump(proc.stderr, True))
                    eof_count = 0
                    stderr_tail = deque(maxlen=20)
                    idle_timeout_s = float(backend.extra.get('idle_timeout_seconds') or _DEFAULT_ONESHOT_IDLE_TIMEOUT_S)
                    turn_timeout_s = float(backend.extra.get('turn_timeout_seconds') or _DEFAULT_ONESHOT_TURN_TIMEOUT_S)
                    turn_deadline = time.monotonic() + max(10.0, turn_timeout_s)
                    timed_out = False
                    while eof_count < 2:
                        remaining = turn_deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            error_text = f'{option.backend} 执行超过总时长限制（{int(turn_timeout_s)}s），已自动终止以防止卡死'
                            buf.publish({'type': 'error', 'error': error_text})
                            break
                        try:
                            is_stderr, line = await asyncio.wait_for(
                                queue.get(),
                                timeout=min(idle_timeout_s, remaining),
                            )
                        except asyncio.TimeoutError:
                            timed_out = True
                            error_text = f'{option.backend} 长时间无输出（>{int(idle_timeout_s)}s），已自动终止以防止卡死'
                            buf.publish({'type': 'error', 'error': error_text})
                            break
                        if line is None:
                            eof_count += 1
                            continue
                        if is_stderr:
                            stderr_tail.append(line[-1000:])
                        for ev in backend.parse_chat_event(line, is_stderr=is_stderr):
                            if ev.kind == 'session' and ev.session_id:
                                captured_sid = ev.session_id
                                self._active_oneshot[thread_id] = (proc, backend, captured_sid)
                            elif ev.kind == 'model' and ev.model:
                                await _on_norm_event({'kind': 'model', 'model': ev.model, 'provider': ev.provider})
                            elif ev.kind == 'thinking' and ev.text:
                                await _on_norm_event({'kind': 'thinking', 'text': ev.text})
                            elif ev.kind == 'tool_start' and ev.tool_name:
                                await _on_norm_event({
                                    'kind': 'tool_start',
                                    'tool_name': ev.tool_name,
                                    'tool_id': ev.tool_id,
                                    'tool_args': ev.tool_args,
                                })
                            elif ev.kind == 'tool_end':
                                await _on_norm_event({
                                    'kind': 'tool_end',
                                    'tool_name': ev.tool_name,
                                    'tool_id': ev.tool_id,
                                    'tool_result': ev.tool_result,
                                })
                            elif ev.kind == 'delta' and ev.text:
                                await _on_norm_event({'kind': 'delta', 'text': ev.text})
                            elif ev.kind == 'message' and ev.text:
                                await _on_norm_event({'kind': 'message', 'text': ev.text, 'item_id': ev.item_id})
                            elif ev.kind == 'done' and ev.usage:
                                await _on_norm_event({'kind': 'usage', 'usage': ev.usage})
                            elif ev.kind == 'error' and ev.error:
                                await _on_norm_event({'kind': 'error', 'error': ev.error})

                    if timed_out:
                        try:
                            await backend.stop_session(proc.pid, captured_sid)
                        except Exception:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                        t_out.cancel()
                        t_err.cancel()
                    await asyncio.gather(t_out, t_err, return_exceptions=True)
                    rc = await proc.wait()
                    if rc != 0 and not error_text and not final_message_text and not deltas:
                        error_text = f'{option.backend} 进程异常退出 (code={rc})'
                        diagnostic = ''.join(stderr_tail).strip()[-2000:]
                        if diagnostic:
                            error_text += '\n' + diagnostic
                        buf.publish({'type': 'error', 'error': error_text})
                except FileNotFoundError:
                    error_text = f'未找到本地命令 {backend.command!r}'
                    buf.publish({'type': 'error', 'error': error_text})
                finally:
                    self._active_oneshot.pop(thread_id, None)
                    cleanup_launch_files(temp_files)

            assistant_text = (final_message_text or ''.join(deltas)).strip()
            thinking_text = ''.join(thinking_chunks).strip() or None
            if not assistant_text and error_text:
                assistant_text = f'执行出错：{error_text}'
            if not assistant_text and proposal_ids:
                assistant_text = '已为你准备好待确认提案，请在下方确认卡中核对并确认锚定。'

            if assistant_text or proposal_ids or error_text:
                saved = self.chat_store.add_message(
                    thread_id,
                    role='assistant',
                    content=assistant_text,
                    harness_id=option.id,
                    backend=option.backend,
                    model=captured_model,
                    tools=tools_trace,
                    proposal_ids=proposal_ids,
                    native_item_id=captured_item_id,
                    thinking=thinking_text,
                    usage=captured_usage,
                    error_text=error_text,
                )
                if captured_sid:
                    self.chat_store.upsert_backend_session(
                        thread_id, harness_key, captured_sid, saved['id'],
                    )
                buf.publish({'type': 'assistant_message', 'message': saved})
            elif captured_sid:
                self.chat_store.upsert_backend_session(
                    thread_id, harness_key, captured_sid, user_msg['id'],
                )

            buf.publish({'type': 'done', **({'usage': captured_usage} if captured_usage else {})})
        except Exception as exc:
            log.exception('ChatRelay turn failed for thread %s', thread_id)
            buf.publish({'type': 'error', 'error': str(exc)})
            buf.publish({'type': 'done'})
        finally:
            self.session_pool.end_live_turn(thread_id, buf)

    async def stream_turn(
        self,
        thread_id: str,
        user_text: str,
        *,
        preset_id: str | None = None,
        client_message_id: str,
        attachments: list[dict[str, Any]] | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        thread = self.chat_store.get_thread(thread_id)
        existing = self.chat_store.find_client_message(thread_id, client_message_id)
        live = self.session_pool.get_live_turn(thread_id)
        if existing:
            if existing['content'] != user_text:
                yield {'type': 'error', 'error': '此消息标识已用于其他内容，请重新编辑后发送'}
                yield {'type': 'done'}
                return
            yield {'type': 'user_message', 'message': existing}
            if live and live.client_message_id == client_message_id:
                async for event in live.subscribe():
                    yield event
            else:
                yield {'type': 'done'}
            return
        if live:
            if live.client_message_id == client_message_id and live.client_message_content == user_text:
                async for event in live.subscribe():
                    yield event
            else:
                yield {'type': 'error', 'error': '当前对话仍在处理上一条消息，草稿已保留，请稍后发送'}
                yield {'type': 'done'}
            return
        buf = self.session_pool.begin_live_turn(thread_id)
        buf.client_message_id = client_message_id
        buf.client_message_content = user_text
        # Run turn in a decoupled background task so browser disconnect/refresh
        # does NOT abort the in-flight turn; reconnecting tabs can re-attach!
        run_kwargs: dict[str, Any] = {
            'preset_id': preset_id,
            'client_message_id': client_message_id,
        }
        if attachments:
            run_kwargs['attachments'] = attachments
        if model is not None:
            run_kwargs['model_override'] = model
        if reasoning_effort is not None:
            run_kwargs['reasoning_effort_override'] = reasoning_effort
        asyncio.create_task(
            self._run_turn_into_buffer(buf, thread, user_text, **run_kwargs),
            name=f'ancor:chat-turn:{thread_id}',
        )
        async for ev in buf.subscribe():
            yield ev
