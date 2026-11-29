"""Config-driven local CLI Harness relay for ANCOR Web conversations.

Delegates turns to locally installed CLI harnesses (codex / agy / hermes / dsh):
  - Uses Warm SessionPool (codex app-server, agy --input-format stream-json) when supported
    for near-zero TTFT and graceful turn interrupts.
  - Uses in-process Streamable HTTP MCP when mounted in `ancor web`, falling back to stdio MCP.
  - Buffers in-flight turns in LiveTurnBuffer so refreshes or PC <-> Mobile switches re-attach cleanly.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import json
import logging
from pathlib import Path
import sqlite3
import sys
from typing import Any, AsyncIterator

from ..backends import BackendRegistry, ExecutionBackend, LaunchSpec
from ..config import AncorConfig
from .chat_store import ChatStore
from .session_pool import LiveTurnBuffer, SessionPool

log = logging.getLogger(__name__)

_WEB_INTERACTOR_PROMPT = (
    'You are ANCOR Web Interactor collaborating with the human user in the ANCOR Web Workbench. '
    'Use the provided ancor_* MCP tools (web_interactor role) to inspect requests, goals, questions, '
    'and memory before answering. Keep replies concise, human-friendly, and free of internal IDs '
    'unless the user asks. '
    'CRITICAL: All formal mutations (create/revise requests, reply/resolve questions, pause/resume/cancel, '
    'accept/request_changes, grants, signals) use proposal tools that return awaiting_web_confirmation. '
    'Never claim a proposal is already committed; invite the user to review/edit and confirm it on the '
    'Confirmation Card in the Web UI.'
)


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
    ok, detail = default_be.check_available()
    options.append(HarnessOption(
        id='config-default',
        label=f'{default_backend_name}（配置默认）',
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
        p_ok, p_detail = be.check_available()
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
        b_ok, b_detail = be.check_available()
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


def _uncommitted_change_ids(store_path: Path) -> set[str]:
    if not store_path.exists():
        return set()
    try:
        conn = sqlite3.connect(store_path.resolve().as_uri() + '?mode=ro', uri=True)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='changes'").fetchone():
                return set()
            return {
                r[0] for r in conn.execute('SELECT id FROM changes WHERE committed_at IS NULL')
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return set()


def _extract_change_ids_from_result(tool_result: Any, tool_name: str = '') -> list[str]:
    found: list[str] = []
    obj = tool_result
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return found
    if isinstance(obj, dict):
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
        if not resuming:
            ctx_bits = [f"conversation_kind={thread['kind']}"]
            if thread.get('request_id'):
                ctx_bits.append(f"focused_request_id={thread['request_id']}")
            if thread.get('question_id'):
                ctx_bits.append(f"focused_question_id={thread['question_id']}")
            if thread.get('title'):
                ctx_bits.append(f"topic={thread['title']}")
            sections.append('[ANCOR Web Context]\n' + '\n'.join(ctx_bits))

            prior = [m for m in history if m['role'] in {'user', 'assistant'}][-8:]
            if prior:
                lines = [
                    f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content'][:600]}"
                    for m in prior
                ]
                sections.append('[Prior Conversation Handoff]\n' + '\n'.join(lines))
        else:
            delta_msgs = [
                m for m in history
                if m['id'] > last_synced_msg_id and m['role'] in {'user', 'assistant'}
            ][-6:]
            if delta_msgs:
                lines = [
                    f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content'][:500]}"
                    for m in delta_msgs
                ]
                sections.append('[Messages Exchanged on Another Harness Since Last Turn]\n' + '\n'.join(lines))

        sections.append(user_text)
        return '\n\n'.join(sections)

    async def _run_turn_into_buffer(
        self,
        buf: LiveTurnBuffer,
        thread: dict[str, Any],
        user_text: str,
        *,
        preset_id: str | None,
        client_message_id: str,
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
            )
            buf.publish({'type': 'user_message', 'message': user_msg})

            prompt = self._build_prompt(
                thread,
                user_text,
                resuming=bool(native_sid),
                history=prev_messages,
                last_synced_msg_id=last_synced_id,
            )

            before_proposals = _uncommitted_change_ids(self.config.store_path)
            captured_sid = native_sid
            captured_model: str | None = None
            deltas: list[str] = []
            final_message_text: str | None = None
            tools_trace: list[dict[str, Any]] = []
            proposal_ids: list[str] = []
            error_text: str | None = None

            async def _on_norm_event(ev: dict[str, Any]) -> None:
                nonlocal captured_model, final_message_text, error_text
                k = ev.get('kind')
                if k == 'model' and ev.get('model'):
                    captured_model = str(ev['model'])
                    buf.publish({'type': 'model', 'model': captured_model, 'provider': ev.get('provider')})
                elif k == 'thinking' and ev.get('text'):
                    buf.publish({'type': 'thinking', 'text': ev['text']})
                elif k == 'tool_start' and ev.get('tool_name'):
                    entry = {'id': str(ev.get('tool_id') or ''), 'name': str(ev['tool_name']), 'status': 'running'}
                    tools_trace.append(entry)
                    buf.publish({'type': 'tool_start', 'tool': entry})
                elif k == 'tool_end':
                    tid = str(ev.get('tool_id') or '')
                    tname = str(ev.get('tool_name') or '')
                    for entry in reversed(tools_trace):
                        if (tid and entry['id'] == tid) or (not tid and entry['name'] == tname):
                            entry['status'] = 'done'
                            break
                    for cid in _extract_change_ids_from_result(ev.get('tool_result'), tname):
                        if cid not in proposal_ids:
                            proposal_ids.append(cid)
                            buf.publish({'type': 'proposal', 'change_id': cid})
                    buf.publish({'type': 'tool_end', 'tool_name': tname, 'tool_id': tid})
                elif k == 'delta' and ev.get('text'):
                    deltas.append(str(ev['text']))
                    buf.publish({'type': 'delta', 'text': ev['text']})
                elif k == 'message' and ev.get('text'):
                    final_message_text = str(ev['text'])
                    buf.publish({'type': 'message', 'text': final_message_text})
                elif k == 'error' and ev.get('error'):
                    error_text = str(ev['error'])
                    buf.publish({'type': 'error', 'error': error_text})

            # Try Warm Persistent Session first (Codex app-server / AGY stream-json)
            warm = self.session_pool.get_or_create(
                thread_id,
                harness_key,
                backend,
                extra_args=list(option.args),
                mcp_url=self.mcp_url,
                mcp_command=_mcp_command(self.config, 'web_interactor'),
                env={'ANCOR_STORE_PATH': str(self.config.store_path)},
            )
            used_warm = False
            if warm is not None:
                buf.publish({
                    'type': 'status',
                    'harness_id': option.id,
                    'harness_label': option.label,
                    'backend': option.backend,
                    'resumed': bool(native_sid),
                    'transport': 'warm',
                })
                try:
                    w_sid, w_err = await warm.run_turn(
                        prompt,
                        resume_session_id=native_sid,
                        system_prompt=_WEB_INTERACTOR_PROMPT,
                        on_event=_on_norm_event,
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
                    prompt=prompt,
                    system_prompt=_WEB_INTERACTOR_PROMPT,
                    session_id=native_sid,
                    session_title=f'ancor-web-{thread_id}',
                    extra_args=list(option.args),
                    mcp_command=_mcp_command(self.config, 'web_interactor'),
                    mcp_url=self.mcp_url,
                    env={'ANCOR_STORE_PATH': str(self.config.store_path)},
                    mcp_auto_approve=True,
                )
                cmd, env, temp_files = backend.build_command(spec)
                buf.publish({
                    'type': 'status',
                    'harness_id': option.id,
                    'harness_label': option.label,
                    'backend': option.backend,
                    'resumed': bool(native_sid),
                    'transport': 'oneshot',
                })
                proc: asyncio.subprocess.Process | None = None
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        env=env,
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
                    while eof_count < 2:
                        is_stderr, line = await queue.get()
                        if line is None:
                            eof_count += 1
                            continue
                        for ev in backend.parse_chat_event(line, is_stderr=is_stderr):
                            if ev.kind == 'session' and ev.session_id:
                                captured_sid = ev.session_id
                                self._active_oneshot[thread_id] = (proc, backend, captured_sid)
                            elif ev.kind == 'model' and ev.model:
                                await _on_norm_event({'kind': 'model', 'model': ev.model, 'provider': ev.provider})
                            elif ev.kind == 'thinking' and ev.text:
                                await _on_norm_event({'kind': 'thinking', 'text': ev.text})
                            elif ev.kind == 'tool_start' and ev.tool_name:
                                await _on_norm_event({'kind': 'tool_start', 'tool_name': ev.tool_name, 'tool_id': ev.tool_id})
                            elif ev.kind == 'tool_end':
                                await _on_norm_event({'kind': 'tool_end', 'tool_name': ev.tool_name, 'tool_id': ev.tool_id, 'tool_result': ev.tool_result})
                            elif ev.kind == 'delta' and ev.text:
                                await _on_norm_event({'kind': 'delta', 'text': ev.text})
                            elif ev.kind == 'message' and ev.text:
                                await _on_norm_event({'kind': 'message', 'text': ev.text})
                            elif ev.kind == 'error' and ev.error:
                                await _on_norm_event({'kind': 'error', 'error': ev.error})

                    await asyncio.gather(t_out, t_err, return_exceptions=True)
                    rc = await proc.wait()
                    if rc != 0 and not error_text and not final_message_text and not deltas:
                        error_text = f'{option.backend} 进程异常退出 (code={rc})'
                        buf.publish({'type': 'error', 'error': error_text})
                except FileNotFoundError:
                    error_text = f'未找到本地命令 {backend.command!r}'
                    buf.publish({'type': 'error', 'error': error_text})
                finally:
                    self._active_oneshot.pop(thread_id, None)
                    for p in temp_files:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass

            after_proposals = _uncommitted_change_ids(self.config.store_path)
            for cid in sorted(after_proposals - before_proposals):
                if cid not in proposal_ids:
                    proposal_ids.append(cid)
                    buf.publish({'type': 'proposal', 'change_id': cid})

            assistant_text = (final_message_text or ''.join(deltas)).strip()
            if not assistant_text and error_text:
                assistant_text = f'执行出错：{error_text}'
            if not assistant_text and proposal_ids:
                assistant_text = '已为你准备好待确认提案，请在下方确认卡中核对并确认锚定。'

            if assistant_text or proposal_ids:
                saved = self.chat_store.add_message(
                    thread_id,
                    role='assistant',
                    content=assistant_text,
                    harness_id=option.id,
                    backend=option.backend,
                    model=captured_model,
                    tools=tools_trace,
                    proposal_ids=proposal_ids,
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

            buf.publish({'type': 'done'})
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
        asyncio.create_task(
            self._run_turn_into_buffer(buf, thread, user_text, preset_id=preset_id, client_message_id=client_message_id),
            name=f'ancor:chat-turn:{thread_id}',
        )
        async for ev in buf.subscribe():
            yield ev
