"""Low-cost coordinator: callbacks own persistence; successful exits never ack events."""
import asyncio
import fcntl
import json
import os
import signal
import time
from contextlib import ExitStack
from pathlib import Path
from dataclasses import dataclass, field

from .model_routing import BackendUnavailable, backend_error
from .views import event_summaries


@dataclass
class ProcessLaunch:
    command: list[str]
    env: dict[str, str]
    temp_files: list[Path] = field(default_factory=list)
    backend_name: str | None = None
    stdin_data: bytes | None = field(default=None, repr=False)


class Coordinator:
    def __init__(self, lock_path, *, pending, snapshot, scan, batch_size=32,
                 command=None, clock=time.monotonic, retry_base=5, retry_max=300,
                 started=lambda: None, output_path=None, on_failure=None, on_defer=None):
        self.started = started
        self.on_failure = on_failure
        self.on_defer = on_defer
        if retry_base <= 0 or retry_max < retry_base:
            raise ValueError('invalid retry bounds')
        self.clock, self.retry_base, self.retry_max = clock, retry_base, retry_max
        self.next_attempt, self.failures, self.last_error = 0, 0, None
        if batch_size < 1:
            raise ValueError('batch_size must be positive')
        self.lock_path = Path(lock_path)
        self.output_path = Path(output_path) if output_path is not None else None
        self.pending, self.snapshot, self.scan = pending, snapshot, scan
        self.batch_size = batch_size
        if command is None:
            raise ValueError('Coordinator requires an execution command builder')
        self.command = command

    async def tick(self):
        """One wake/poll; callbacks are synchronous and called under the global lock.

        Retry state is process-local. Caller schedules ticks; no idle model calls.
        Ack belongs to the coordinator's explicit store tool, never exit-code inference.
        """
        if self.clock() < self.next_attempt:
            return 'backoff'
        try:
            result = await self._tick()
        except BackendUnavailable:
            return 'backoff'
        except Exception as exc:
            self.failures += 1
            self.last_error = str(exc)
            self.next_attempt = self.clock() + min(self.retry_max, self.retry_base * 2 ** min(self.failures - 1, 20))
            return 'failed'
        if result == 'ran':
            self.failures, self.last_error = 0, None
            # Unacknowledged batches must not produce a tight successful-run loop.
            self.next_attempt = self.clock() + self.retry_base
        return result

    async def _tick(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open('a') as lock, ExitStack() as outputs:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 'busy'
            # Native board/SQLite adapters are synchronous. Keep them off the
            # Gateway/plugin event loop; the coordinator subprocess is already
            # awaited separately below.
            if self.scan is not None:
                await asyncio.to_thread(self.scan)
            events = list(await asyncio.to_thread(self.pending, self.batch_size))[:self.batch_size]
            if not events:
                return 'idle'
            snapshot = await asyncio.to_thread(self.snapshot)
            prompt = ('Process these ANCOR events as Root Agent; inspect the compact snapshot '
                      '(requests, active_goals, cluster GPU status), spawn/steer/pause/stop L1 '
                      'goals or submit delivery to the independent Judge, and explicitly '
                      'acknowledge only handled event IDs.\n'
                      + json.dumps({'events': event_summaries(events, self.batch_size),
                                    'snapshot': snapshot},
                                   separators=(',', ':'), ensure_ascii=False))
            # flock follows the shared open-file description: a surviving coordinator
            # must retain ownership after a host crash. Close, never LOCK_UN, here.
            output = (outputs.enter_context(self.output_path.open('a+b'))
                      if self.output_path is not None else asyncio.subprocess.DEVNULL)
            start = output.tell() if self.output_path is not None else 0
            try:
                launch = self.command(prompt)
            except BackendUnavailable:
                if self.on_defer:
                    await asyncio.to_thread(self.on_defer, events)
                raise
            stdin_data = None
            if isinstance(launch, ProcessLaunch):
                stdin_data = launch.stdin_data
                from .backends.base import cleanup_launch_files
                outputs.callback(cleanup_launch_files, launch.temp_files)
                command, env = launch.command, launch.env
            else:
                command, env = launch, None
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *command, env=env, cwd=(env or {}).get('ANCOR_LAUNCH_CWD'),
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
                stdout=output, stderr=output,
                close_fds=True, pass_fds=(lock.fileno(),), start_new_session=True,
            ))
            try:
                proc = await asyncio.shield(spawn)
                if stdin_data is None:
                    await proc.wait()
                else:
                    await proc.communicate(input=stdin_data)
            except asyncio.CancelledError:
                # Also cover cancellation while subprocess creation is in flight.
                # Keep the lock until reaping finishes, even on repeated cancels.
                async def reap():
                    child = await spawn
                    # Descendants share this session's process group. Kill it even
                    # if the coordinator has already exited, then reap our direct child.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await child.wait()
                cleanup = asyncio.create_task(reap())
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                cleanup.result()
                raise
            if proc.returncode:
                if self.on_failure is not None and self.output_path is not None:
                    output.seek(max(start, output.seek(0, os.SEEK_END) - 16384))
                    if backend_error(output.read(16384).decode(errors='replace')):
                        self.on_failure(launch, proc.returncode)
                        if self.on_defer:
                            await asyncio.to_thread(self.on_defer, events)
                        return 'backoff'
                raise RuntimeError(f'coordinator exited {proc.returncode}')
            # A successful command is the generic runtime's readiness fallback.
            # Production records readiness from the child's first business tool,
            # not this callback or subprocess creation.
            self.started()
            return 'ran'
