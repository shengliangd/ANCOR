"""Warm persistent CLI Harness SessionPool with Idle TTL and Live Turn Re-attach.

Inspired by Happy Coder / ACP:
  - Keeps persistent bidirectional sessions warm per (thread_id, harness_key)
    for Codex (`codex app-server`) and AGY (`agy --input-format stream-json`).
  - Reaps idle sessions automatically after `idle_ttl_seconds` (default 15 min),
    transparently resuming via persisted `native_session_id` on the next message.
  - Buffers live turn events in `LiveTurnBuffer` so browser refreshes or PC <-> Mobile
    switches can re-attach to an in-progress turn without losing output.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, AsyncIterator, Awaitable, Callable

from ..backends import AgyBackend, CodexBackend, ExecutionBackend, LaunchSpec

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
    ) -> tuple[str | None, str | None]:
        raise NotImplementedError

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
    ):
        super().__init__(key, backend)
        self.extra_args = list(extra_args)
        self.mcp_url = mcp_url
        self.mcp_command = list(mcp_command)
        self.env = dict(env)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._rpc_id = 0
        self._pending_rpc: dict[int, asyncio.Future[Any]] = {}
        self._turn_done: asyncio.Future[tuple[str | None, str | None]] | None = None
        self._turn_cb: EventCallback | None = None
        self._active_turn_id: str | None = None
        self._initialized = False
        self._thread_ready = False

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def _ensure_started(self) -> None:
        if self.is_alive() and self._initialized:
            return
        await self.close()

        spec = LaunchSpec(
            role='interactor',
            prompt='',
            extra_args=self.extra_args,
            mcp_command=self.mcp_command,
            mcp_url=self.mcp_url,
            env=self.env,
            mcp_auto_approve=True,
        )
        assert isinstance(self.backend, CodexBackend)
        mcp_args = self.backend._mcp_config_args(spec)
        merged_env = self.backend._base_env(spec)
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
        elif method in {'item/started', 'item/completed'}:
            item = params.get('item') if isinstance(params.get('item'), dict) else {}
            itype = str(item.get('type') or '').lower()
            if itype == 'agentmessage' and method == 'item/completed':
                text = item.get('text')
                if isinstance(text, str) and text and cb:
                    await cb({'kind': 'message', 'text': text})
            elif itype in {'mcptoolcall', 'commandexecution', 'toolcall'}:
                name = str(item.get('tool') or item.get('name') or item.get('command') or itype)
                tid = str(item.get('id') or '')
                if method == 'item/started' and cb:
                    await cb({'kind': 'tool_start', 'tool_name': name, 'tool_id': tid})
                elif method == 'item/completed' and cb:
                    await cb({
                        'kind': 'tool_end',
                        'tool_name': name,
                        'tool_id': tid,
                        'tool_result': item.get('result') or item.get('error'),
                    })
        elif method == 'turn/completed':
            turn = params.get('turn') if isinstance(params.get('turn'), dict) else {}
            err = turn.get('error')
            err_text = (err.get('message') if isinstance(err, dict) else str(err)) if err else None
            if self._turn_done and not self._turn_done.done():
                self._turn_done.set_result((self.native_session_id, err_text))

    async def run_turn(
        self,
        prompt: str,
        *,
        resume_session_id: str | None,
        system_prompt: str,
        on_event: EventCallback,
    ) -> tuple[str | None, str | None]:
        self.busy = True
        self.touch()
        try:
            await self._ensure_started()
            if not self._thread_ready:
                target_sid = resume_session_id or self.native_session_id
                if target_sid:
                    try:
                        res = await self._rpc(
                            'thread/resume',
                            {
                                'threadId': target_sid,
                                'sandbox': 'read-only',
                                'approvalPolicy': 'never',
                                'developerInstructions': system_prompt,
                            },
                        )
                        tid = (res or {}).get('thread', {}).get('id') or target_sid
                        self.native_session_id = str(tid)
                        self._thread_ready = True
                    except Exception:
                        target_sid = None
                if not self._thread_ready:
                    res = await self._rpc(
                        'thread/start',
                        {
                            'sandbox': 'read-only',
                            'approvalPolicy': 'never',
                            'developerInstructions': system_prompt,
                        },
                    )
                    tid = (res or {}).get('thread', {}).get('id')
                    if not tid:
                        raise RuntimeError('codex app-server thread/start returned no thread id')
                    self.native_session_id = str(tid)
                    self._thread_ready = True

            self._turn_cb = on_event
            self._turn_done = asyncio.get_running_loop().create_future()
            turn_res = await self._rpc(
                'turn/start',
                {
                    'threadId': self.native_session_id,
                    'input': [{'type': 'text', 'text': prompt}],
                },
            )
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


class AgyStreamSession(WarmSession):
    """Persistent bidirectional NDJSON session over `agy --input-format stream-json --output-format stream-json`."""

    def __init__(
        self,
        key: tuple[str, str],
        backend: AgyBackend,
        *,
        extra_args: list[str],
        mcp_url: str | None,
        mcp_command: list[str],
        env: dict[str, str],
    ):
        super().__init__(key, backend)
        self.extra_args = list(extra_args)
        self.mcp_url = mcp_url
        self.mcp_command = list(mcp_command)
        self.env = dict(env)
        self._proc: asyncio.subprocess.Process | None = None
        self._temp_files: list[Path] = []
        self._sent_system = False

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def _ensure_started(self, resume_session_id: str | None) -> None:
        if self.is_alive():
            return
        await self.close()
        assert isinstance(self.backend, AgyBackend)
        spec = LaunchSpec(
            role='interactor',
            prompt='',
            session_id=resume_session_id,
            extra_args=self.extra_args,
            mcp_command=self.mcp_command,
            mcp_url=self.mcp_url,
            env=self.env,
        )
        merged_env = self.backend._base_env(spec)
        _mcp_file, self._temp_files = self.backend._write_mcp_config(spec)
        cmd = [
            self.backend.command,
            '--input-format', 'stream-json',
            '--output-format', 'stream-json',
            '--mode', 'plan',
            '--sandbox',
        ]
        if resume_session_id:
            cmd.extend(['--resume', resume_session_id])
        cmd.extend(self.backend.default_args)
        cmd.extend(self.extra_args)

        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=merged_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024,
            start_new_session=True,
        )
        self._sent_system = bool(resume_session_id)

    async def run_turn(
        self,
        prompt: str,
        *,
        resume_session_id: str | None,
        system_prompt: str,
        on_event: EventCallback,
    ) -> tuple[str | None, str | None]:
        self.busy = True
        self.touch()
        try:
            await self._ensure_started(resume_session_id or self.native_session_id)
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            full_prompt = prompt
            if system_prompt and not self._sent_system:
                full_prompt = f'{system_prompt.strip()}\n\n---\n\n{prompt}'
                self._sent_system = True
            payload = {
                'type': 'user',
                'message': {'role': 'user', 'content': [{'type': 'text', 'text': full_prompt}]},
            }
            self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8'))
            await self._proc.stdin.drain()

            err_text: str | None = None
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode('utf-8', errors='replace')
                done = False
                for ev in self.backend.parse_chat_event(line, is_stderr=False):
                    if ev.kind == 'session' and ev.session_id:
                        self.native_session_id = ev.session_id
                    elif ev.kind == 'model' and ev.model:
                        await on_event({'kind': 'model', 'model': ev.model, 'provider': ev.provider})
                    elif ev.kind == 'delta' and ev.text:
                        await on_event({'kind': 'delta', 'text': ev.text})
                    elif ev.kind == 'message' and ev.text:
                        await on_event({'kind': 'message', 'text': ev.text})
                    elif ev.kind == 'tool_start' and ev.tool_name:
                        await on_event({'kind': 'tool_start', 'tool_name': ev.tool_name, 'tool_id': ev.tool_id or ''})
                    elif ev.kind == 'tool_end':
                        await on_event({
                            'kind': 'tool_end',
                            'tool_name': ev.tool_name,
                            'tool_id': ev.tool_id,
                            'tool_result': ev.tool_result,
                        })
                    elif ev.kind == 'error' and ev.error:
                        err_text = ev.error
                        await on_event({'kind': 'error', 'error': ev.error})
                        done = True
                    elif ev.kind == 'done':
                        done = True
                if done:
                    break
            return self.native_session_id, err_text
        finally:
            self.busy = False
            self.touch()

    async def interrupt(self) -> bool:
        await self.close()
        return True

    async def close(self) -> None:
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
        for p in self._temp_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self._temp_files = []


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
        cmd_name = Path(backend.command).name
        if isinstance(backend, CodexBackend):
            if backend.extra.get('use_app_server') is False:
                return False
            return cmd_name == 'codex' or bool(backend.extra.get('force_app_server'))
        if isinstance(backend, AgyBackend):
            if backend.extra.get('use_stream_session') is False:
                return False
            return cmd_name == 'agy' or bool(backend.extra.get('force_stream_session'))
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
    ) -> WarmSession | None:
        if not self.supports_warm_session(backend):
            return None
        self.start_reaper()
        key = (thread_id, harness_key)
        existing = self._sessions.get(key)
        if existing is not None and existing.is_alive():
            existing.touch()
            return existing
        if isinstance(backend, CodexBackend):
            sess: WarmSession = CodexAppServerSession(
                key, backend, extra_args=extra_args, mcp_url=mcp_url, mcp_command=mcp_command, env=env,
            )
        elif isinstance(backend, AgyBackend):
            sess = AgyStreamSession(
                key, backend, extra_args=extra_args, mcp_url=mcp_url, mcp_command=mcp_command, env=env,
            )
        else:
            return None
        self._sessions[key] = sess
        return sess

    async def drop_session(self, thread_id: str, harness_key: str) -> None:
        sess = self._sessions.pop((thread_id, harness_key), None)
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
