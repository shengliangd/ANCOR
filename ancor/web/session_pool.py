"""Warm persistent CLI Harness SessionPool with Idle TTL and Live Turn Re-attach.

Inspired by Happy Coder / ACP:
  - Keeps persistent bidirectional sessions warm per (thread_id, harness_key)
    using registered adapters (currently Codex `app-server`).
  - Reaps idle sessions automatically after `idle_ttl_seconds` (default 15 min),
    transparently resuming via persisted `native_session_id` on the next message.
  - Buffers live turn events in `LiveTurnBuffer` so browser refreshes or PC <-> Mobile
    switches can re-attach to an in-progress turn without losing output.
"""
from __future__ import annotations

from ..backends.base import cleanup_launch_files

import asyncio
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, AsyncIterator, Awaitable, Callable

from ..backends import CodexBackend, ExecutionBackend, LaunchSpec

log = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


class LiveTurnBuffer:
    """In-memory replayable event buffer for one in-flight assistant turn."""

    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        self.client_message_id: str | None = None
        self.client_message_content: str | None = None
        self.events: list[dict[str, Any]] = []
        self.done: bool = False
        self.created_at: float = time.monotonic()
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()

    def publish(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        for q in list(self._subscribers):
            q.put_nowait(event)

    def finish(self) -> None:
        if self.done:
            return
        self.done = True
        for q in list(self._subscribers):
            q.put_nowait(None)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._subscribers.add(q)
        try:
            # Replay already-buffered events first
            snapshot = list(self.events)
            for ev in snapshot:
                yield ev
            if self.done:
                return
            while True:
                item = await q.get()
                if item is None:
                    break
                yield item
        finally:
            self._subscribers.discard(q)


class WarmSession:
    """Base interface for a persistent warm CLI harness subprocess."""

    def __init__(self, key: tuple[str, str], backend: ExecutionBackend):
        self.key = key
        self.backend = backend
        self.last_used_at: float = time.monotonic()
        self.busy: bool = False
        self.native_session_id: str | None = None

    def touch(self) -> None:
        self.last_used_at = time.monotonic()

    def is_alive(self) -> bool:
        return False

    async def run_turn(
        self,
        prompt: str,
        *,
        resume_session_id: str | None,
        system_prompt: str,
        on_event: EventCallback,
        images: list[Path] | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[str | None, str | None]:
        raise NotImplementedError

    async def rollback(
        self,
        num_turns: int,
        *,
        resume_session_id: str | None = None,
        system_prompt: str = '',
    ) -> bool:
        return False

    async def interrupt(self) -> bool:
        return False

    async def close(self) -> None:
        raise NotImplementedError


class CodexAppServerSession(WarmSession):
    """Persistent bidirectional JSON-RPC session over `codex app-server`."""

    def __init__(
        self,
        key: tuple[str, str],
        backend: CodexBackend,
        *,
        extra_args: list[str],
        mcp_url: str | None,
        mcp_command: list[str],
        env: dict[str, str],
        sandbox_mode: str = 'read-only',
        cwd: str | None = None,
    ):
        super().__init__(key, backend)
        self.extra_args = list(extra_args)
        self.mcp_url = mcp_url
        self.mcp_command = list(mcp_command)
        self.env = dict(env)
        self.sandbox_mode = sandbox_mode
        self.cwd = cwd
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._rpc_id = 0
        self._pending_rpc: dict[int, asyncio.Future[Any]] = {}
        self._turn_done: asyncio.Future[tuple[str | None, str | None]] | None = None
        self._turn_cb: EventCallback | None = None
        self._active_turn_id: str | None = None
        self._initialized = False
        self._thread_ready = False
        self._last_usage: dict[str, Any] | None = None
        self._saw_reasoning_delta = False

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def _ensure_started(self) -> None:
        if self.is_alive() and self._initialized:
            return
        await self.close()

        spec = LaunchSpec(
            role='interactor',
            entry_point='web',
            prompt='',
            extra_args=self.extra_args,
            mcp_command=self.mcp_command,
            mcp_url=self.mcp_url,
            env=self.env,
            cwd=Path(self.cwd) if self.cwd else None,
            read_only=(self.sandbox_mode == 'read-only'),
            mcp_auto_approve=True,
        )
        assert isinstance(self.backend, CodexBackend)
        merged_env = self.backend.prepare_env(spec)
        mcp_args = self.backend._mcp_config_args(spec, env=merged_env)
        cmd = [
            self.backend.command,
            'app-server',
            *mcp_args,
            *self.backend.default_args,
            *self.extra_args,
        ]
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=merged_env,
            cwd=merged_env.get('ANCOR_LAUNCH_CWD'),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024,
            start_new_session=True,
        )
        self._reader_task = asyncio.create_task(self._read_loop(), name=f'ancor:codex-app:{self.key[0]}')
        await self._rpc(
            'initialize',
            {'clientInfo': {'name': 'ancor-web', 'version': '3.1.0'}},
            timeout=15.0,
        )
        await self._notify('initialized', {})
        self._initialized = True
        self._thread_ready = False

    async def _send_json(self, obj: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError('codex app-server stdin is closed')
        data = (json.dumps(obj, ensure_ascii=False) + '\n').encode('utf-8')
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send_json({'jsonrpc': '2.0', 'method': method, 'params': params})

    async def _rpc(self, method: str, params: dict[str, Any], *, timeout: float = 30.0) -> Any:
        self._rpc_id += 1
        rid = self._rpc_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending_rpc[rid] = fut
        await self._send_json({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_rpc.pop(rid, None)

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode('utf-8', errors='replace').strip()
                if not line or not line.startswith('{'):
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if 'id' in msg and msg['id'] in self._pending_rpc:
                    fut = self._pending_rpc[msg['id']]
                    if not fut.done():
                        if 'error' in msg and msg['error'] is not None:
                            err = msg['error']
                            err_msg = err.get('message', str(err)) if isinstance(err, dict) else str(err)
                            fut.set_exception(RuntimeError(err_msg))
                        else:
                            fut.set_result(msg.get('result'))
                    continue
                method = str(msg.get('method') or '')
                params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
                await self._handle_notification(method, params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug('codex app-server read loop ended: %s', exc)
        finally:
            for fut in list(self._pending_rpc.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError('codex app-server process exited'))
            if self._turn_done and not self._turn_done.done():
                self._turn_done.set_result((self.native_session_id, 'codex app-server exited unexpectedly'))

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        cb = self._turn_cb
        if method == 'item/agentMessage/delta':
            delta = params.get('delta')
            if isinstance(delta, str) and delta and cb:
                await cb({'kind': 'delta', 'text': delta})
        elif method in {
            'item/reasoning/summaryTextDelta',
            'item/reasoning/textDelta',
            'item/reasoning/delta',
        }:
            delta = params.get('delta') or params.get('text')
            if isinstance(delta, str) and delta and cb:
                self._saw_reasoning_delta = True
                await cb({'kind': 'thinking', 'text': delta})
        elif method in {'thread/tokenUsage/updated', 'turn/tokenUsage/updated'}:
            usage = params.get('tokenUsage') or params.get('usage') or params
            if isinstance(usage, dict):
                self._last_usage = usage
                if cb:
                    await cb({'kind': 'usage', 'usage': usage})
        elif method in {'thread/started', 'turn/started'}:
            obj = params.get('thread') or params.get('turn') or params
            if isinstance(obj, dict):
                model = obj.get('model') or params.get('model')
                if isinstance(model, str) and model.strip() and cb:
                    await cb({'kind': 'model', 'model': model.strip(), 'provider': 'openai'})
        elif method in {'item/started', 'item/completed'}:
            item = params.get('item') if isinstance(params.get('item'), dict) else {}
            itype = str(item.get('type') or '').lower()
            if itype == 'agentmessage' and method == 'item/completed':
                text = item.get('text')
                if isinstance(text, str) and text and cb:
                    await cb({
                        'kind': 'message',
                        'text': text,
                        'item_id': str(item.get('id') or '') or None,
                    })
            elif itype in {'reasoning', 'thinking'} and method == 'item/completed' and not self._saw_reasoning_delta:
                r_text = item.get('text')
                if not r_text and isinstance(item.get('summary'), list):
                    r_text = '\n'.join(str(s) for s in item['summary'] if s)
                if isinstance(r_text, str) and r_text.strip() and cb:
                    await cb({'kind': 'thinking', 'text': r_text})
            elif itype in {'mcptoolcall', 'commandexecution', 'toolcall', 'filechange'}:
                name = str(item.get('tool') or item.get('name') or item.get('command') or itype)
                tid = str(item.get('id') or '')
                if method == 'item/started' and cb:
                    await cb({
                        'kind': 'tool_start',
                        'tool_name': name,
                        'tool_id': tid,
                        'tool_args': item.get('arguments') or item.get('command') or item.get('input') or item.get('changes'),
                    })
                elif method == 'item/completed' and cb:
                    err_val = item.get('error')
                    res_val = (
                        item.get('result')
                        or item.get('aggregatedOutput')
                        or item.get('aggregated_output')
                        or item.get('output')
                        or err_val
                    )
                    await cb({
                        'kind': 'tool_end',
                        'tool_name': name,
                        'tool_id': tid,
                        'tool_result': res_val,
                        'tool_error': bool(err_val or str(item.get('status') or '').lower() == 'failed'),
                    })
        elif method == 'turn/completed':
            turn = params.get('turn') if isinstance(params.get('turn'), dict) else {}
            model = turn.get('model') or params.get('model')
            if isinstance(model, str) and model.strip() and cb:
                await cb({'kind': 'model', 'model': model.strip(), 'provider': 'openai'})
            usage = turn.get('usage') or params.get('usage') or self._last_usage
            if isinstance(usage, dict) and cb:
                await cb({'kind': 'usage', 'usage': usage})
            err = turn.get('error')
            err_text = (err.get('message') if isinstance(err, dict) else str(err)) if err else None
            if self._turn_done and not self._turn_done.done():
                self._turn_done.set_result((self.native_session_id, err_text))

    async def _ensure_thread(self, *, resume_session_id: str | None, system_prompt: str) -> None:
        if self._thread_ready:
            return
        thread_opts: dict[str, Any] = {
            'sandbox': self.sandbox_mode,
            'approvalPolicy': 'never',
            'developerInstructions': system_prompt,
        }
        if self.cwd:
            thread_opts['cwd'] = self.cwd
        target_sid = resume_session_id or self.native_session_id
        if target_sid:
            try:
                res = await self._rpc('thread/resume', {'threadId': target_sid, **thread_opts})
                tid = (res or {}).get('thread', {}).get('id') or target_sid
                self.native_session_id = str(tid)
                self._thread_ready = True
                model = (res or {}).get('model') or (res or {}).get('thread', {}).get('model')
                if isinstance(model, str) and model.strip() and self._turn_cb:
                    await self._turn_cb({'kind': 'model', 'model': model.strip(), 'provider': 'openai'})
            except Exception:
                target_sid = None
        if not self._thread_ready:
            res = await self._rpc('thread/start', thread_opts)
            tid = (res or {}).get('thread', {}).get('id')
            if not tid:
                raise RuntimeError('codex app-server thread/start returned no thread id')
            self.native_session_id = str(tid)
            self._thread_ready = True
            model = (res or {}).get('model') or (res or {}).get('thread', {}).get('model')
            if isinstance(model, str) and model.strip() and self._turn_cb:
                await self._turn_cb({'kind': 'model', 'model': model.strip(), 'provider': 'openai'})

    async def rollback(
        self,
        num_turns: int,
        *,
        resume_session_id: str | None = None,
        system_prompt: str = '',
    ) -> bool:
        if num_turns <= 0:
            return True
        target_sid = resume_session_id or self.native_session_id
        if not target_sid:
            return False
        self.busy = True
        self.touch()
        try:
            await self._ensure_started()
            if not self._thread_ready:
                thread_opts: dict[str, Any] = {
                    'threadId': target_sid,
                    'sandbox': self.sandbox_mode,
                    'approvalPolicy': 'never',
                }
                if system_prompt:
                    thread_opts['developerInstructions'] = system_prompt
                if self.cwd:
                    thread_opts['cwd'] = self.cwd
                res = await self._rpc('thread/resume', thread_opts, timeout=15.0)
                tid = (res or {}).get('thread', {}).get('id') or target_sid
                self.native_session_id = str(tid)
                self._thread_ready = True
            await self._rpc(
                'thread/rollback',
                {'threadId': self.native_session_id, 'numTurns': int(num_turns)},
                timeout=15.0,
            )
            return True
        except Exception as exc:
            log.warning('codex app-server thread/rollback failed for %s: %s', self.key[0], exc)
            return False
        finally:
            self.busy = False
            self.touch()

    async def run_turn(
        self,
        prompt: str,
        *,
        resume_session_id: str | None,
        system_prompt: str,
        on_event: EventCallback,
        images: list[Path] | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[str | None, str | None]:
        self.busy = True
        self.touch()
        self._saw_reasoning_delta = False
        self._last_usage = None
        try:
            await self._ensure_started()
            self._turn_cb = on_event
            await self._ensure_thread(resume_session_id=resume_session_id, system_prompt=system_prompt)
            self._turn_done = asyncio.get_running_loop().create_future()
            input_items: list[dict[str, Any]] = []
            for img_path in images or []:
                input_items.append({'type': 'localImage', 'path': str(Path(img_path).expanduser().resolve())})
            input_items.append({'type': 'text', 'text': prompt})
            turn_params: dict[str, Any] = {
                'threadId': self.native_session_id,
                'input': input_items,
            }
            if model and model.strip():
                turn_params['model'] = model.strip()
            if reasoning_effort and reasoning_effort.strip():
                turn_params['effort'] = reasoning_effort.strip()
            turn_res = await self._rpc('turn/start', turn_params)
            self._active_turn_id = (turn_res or {}).get('turn', {}).get('id')
            sid, err = await self._turn_done
            return sid, err
        finally:
            self._turn_cb = None
            self._turn_done = None
            self._active_turn_id = None
            self.busy = False
            self.touch()

    async def interrupt(self) -> bool:
        if self.is_alive() and self.native_session_id and self._active_turn_id:
            try:
                await self._rpc(
                    'turn/interrupt',
                    {'threadId': self.native_session_id, 'turnId': self._active_turn_id},
                    timeout=5.0,
                )
                return True
            except Exception:
                pass
        await self.close()
        return True

    async def close(self) -> None:
        self._initialized = False
        self._thread_ready = False
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
            self._reader_task = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                await self.backend.stop_session(proc.pid, self.native_session_id)
            except Exception:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass




class SessionPool:
    """Manages warm persistent harness sessions with Idle TTL & live turn buffers."""

    def __init__(self, *, idle_ttl_seconds: float = 900.0):
        self.idle_ttl_seconds = float(idle_ttl_seconds)
        self._sessions: dict[tuple[str, str], WarmSession] = {}
        self._live_turns: dict[str, LiveTurnBuffer] = {}
        self._reaper_task: asyncio.Task | None = None

    def start_reaper(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        self._reaper_task = asyncio.create_task(self._reap_loop(), name='ancor:session-reaper')

    async def _reap_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(30.0)
                await self.reap_idle()
        except asyncio.CancelledError:
            raise

    async def reap_idle(self) -> int:
        now = time.monotonic()
        reaped = 0
        for key, sess in list(self._sessions.items()):
            if sess.busy:
                continue
            if not sess.is_alive() or (now - sess.last_used_at) >= self.idle_ttl_seconds:
                self._sessions.pop(key, None)
                await sess.close()
                reaped += 1
        return reaped

    def supports_warm_session(self, backend: ExecutionBackend) -> bool:
        if not backend.capabilities.supports_managed_interactor:
            return False
        cmd_name = Path(backend.command).name
        if isinstance(backend, CodexBackend):
            if backend.extra.get('use_app_server') is False:
                return False
            return cmd_name == 'codex' or bool(backend.extra.get('force_app_server'))
        return False

    def get_or_create(
        self,
        thread_id: str,
        harness_key: str,
        backend: ExecutionBackend,
        *,
        extra_args: list[str],
        mcp_url: str | None,
        mcp_command: list[str],
        env: dict[str, str],
        sandbox_mode: str = 'read-only',
        cwd: str | None = None,
    ) -> WarmSession | None:
        if not self.supports_warm_session(backend):
            return None
        self.start_reaper()
        key = (thread_id, harness_key)
        existing = self._sessions.get(key)
        if existing is not None and existing.is_alive():
            if isinstance(existing, CodexAppServerSession) and (
                existing.sandbox_mode != sandbox_mode or existing.cwd != cwd
            ):
                self._sessions.pop(key, None)
                asyncio.create_task(existing.close())
            else:
                existing.touch()
                return existing
        if isinstance(backend, CodexBackend):
            sess: WarmSession = CodexAppServerSession(
                key,
                backend,
                extra_args=extra_args,
                mcp_url=mcp_url,
                mcp_command=mcp_command,
                env=env,
                sandbox_mode=sandbox_mode,
                cwd=cwd,
            )
        else:
            return None
        self._sessions[key] = sess
        return sess

    async def drop_session(self, thread_id: str, harness_key: str) -> None:
        sess = self._sessions.pop((thread_id, harness_key), None)
        if sess is not None:
            await sess.close()

    async def drop_thread_sessions(self, thread_id: str) -> None:
        for key in [k for k in self._sessions if k[0] == thread_id]:
            sess = self._sessions.pop(key, None)
            if sess is not None:
                await sess.close()

    def begin_live_turn(self, thread_id: str) -> LiveTurnBuffer:
        buf = LiveTurnBuffer(thread_id)
        self._live_turns[thread_id] = buf
        return buf

    def get_live_turn(self, thread_id: str) -> LiveTurnBuffer | None:
        buf = self._live_turns.get(thread_id)
        if buf and buf.done:
            return None
        return buf

    def end_live_turn(self, thread_id: str, buf: LiveTurnBuffer) -> None:
        buf.finish()
        if self._live_turns.get(thread_id) is buf:
            self._live_turns.pop(thread_id, None)

    async def interrupt_thread(self, thread_id: str) -> bool:
        interrupted = False
        for (tid, _hkey), sess in list(self._sessions.items()):
            if tid == thread_id and sess.busy:
                if await sess.interrupt():
                    interrupted = True
        return interrupted

    def status_summary(self) -> dict[str, Any]:
        return {
            'warm_sessions': [
                {
                    'thread_id': tid,
                    'harness_key': hkey,
                    'alive': sess.is_alive(),
                    'busy': sess.busy,
                    'idle_seconds': round(max(0.0, time.monotonic() - sess.last_used_at), 1),
                }
                for (tid, hkey), sess in self._sessions.items()
            ],
            'active_live_turns': sorted(self._live_turns.keys()),
            'idle_ttl_seconds': self.idle_ttl_seconds,
        }

    async def close_all(self) -> None:
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            await asyncio.gather(self._reaper_task, return_exceptions=True)
            self._reaper_task = None
        for sess in list(self._sessions.values()):
            await sess.close()
        self._sessions.clear()
        for buf in list(self._live_turns.values()):
            buf.finish()
        self._live_turns.clear()
