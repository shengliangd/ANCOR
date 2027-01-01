"""Deterministic Watcher (zero LLM cost), Crash-Safe Reconciler, and Goal Runner.

Replaces the legacy ``wake.due`` LLM polling loop and backend-specific
``delegate_task`` with:
  - GoalWatcher: polls wall-clock deadlines & goal_waits (wake_at / watch_path) with zero LLM cost;
    wakes a goal session only on real state transitions (and never while paused)
  - GoalReconciler: crash-safe startup recovery for active_goals
  - GoalRunner: launches independent persistent sessions via the backend registry
    with ANCOR_ROLE=goal and GOAL_ID=<goal_id>
"""
from __future__ import annotations

from .backends.base import cleanup_launch_files
from .model_routing import BackendUnavailable, backend_error

import asyncio
from dataclasses import dataclass
import json
import logging
import os
import signal
import sqlite3
from pathlib import Path
import subprocess
import time

from .goals import GoalStore, is_pid_alive
from .sqlite_utils import is_lock_contention, store_call

log = logging.getLogger(__name__)


class GoalWatcher:
    """Zero-LLM deterministic watcher for scheduled wakes, watch paths, and wall-clock deadlines."""

    def __init__(self, goal_store: GoalStore, *, clock=time.time):
        self.goal_store = goal_store
        self.clock = clock

    def poll(self) -> dict:
        now = float(self.clock())
        transitions: list[dict] = []
        timeouts: list[dict] = []
        woken_goals: list[str] = []

        goals = self.goal_store.list_goals(include_terminal=False)
        for goal in goals:
            gid = goal['goal_id']
            changed = False
            wake_this = False
            signals = []

            deadline = goal.get('deadline_at')
            if (goal['status'] != 'paused'
                    and deadline is not None
                    and now >= float(deadline)
                    and not any(
                        s.get('kind') == 'watcher_event'
                        and (s.get('payload') or {}).get('event') == 'wall_clock_timeout'
                        for s in [*goal['pending_signals'], *signals]
                    )):
                changed = True
                wake_this = True
                timeout_payload = {
                    'event': 'wall_clock_timeout',
                    'goal_id': gid,
                    'deadline_at': deadline,
                }
                timeouts.append(timeout_payload)
                signals.append({'kind': 'watcher_event', 'payload': timeout_payload, 'at': now})

            wait_cleared = False
            orphan_recovery = False
            if goal['status'] != 'paused':
                with self.goal_store.store.readonly_session() as db:
                    wait_row = db.execute(
                        'SELECT wake_at, watch_path, reason FROM goal_waits WHERE goal_id=?',
                        (gid,)).fetchone()
                    has_active_child = False
                    if wait_row is None and goal['status'] == 'waiting_external':
                        has_active_child = bool(db.execute(
                            "SELECT 1 FROM active_goals WHERE parent_goal_id=? "
                            "AND status IN ('running', 'waiting_external', 'paused') LIMIT 1",
                            (gid,)).fetchone())
                if wait_row is not None:
                    w_at = wait_row['wake_at']
                    w_path = wait_row['watch_path']
                    w_reason = wait_row['reason'] or ''
                    path_ready = bool(w_path and Path(w_path).exists())
                    time_ready = w_at is not None and now >= float(w_at)
                    if path_ready or time_ready:
                        changed = True
                        wake_this = True
                        wait_cleared = True
                        ev_name = 'watch_path_ready' if path_ready else 'scheduled_wake'
                        wake_payload = {
                            'event': ev_name,
                            'goal_id': gid,
                            'reason': w_reason,
                            **({'watch_path': w_path} if path_ready else {'wake_at': w_at}),
                        }
                        transitions.append(wake_payload)
                        signals.append({'kind': 'watcher_event', 'payload': wake_payload, 'at': now})
                elif (goal['status'] == 'waiting_external'
                      and not wake_this
                      and not has_active_child
                      and not goal.get('pid')
                      and not goal.get('needs_wake')):
                    changed = True
                    wake_this = True
                    orphan_recovery = True
                    wake_payload = {
                        'event': 'orphan_wait_recovered',
                        'goal_id': gid,
                        'reason': 'waiting_external goal had no goal_waits entry or active child goals',
                    }
                    transitions.append(wake_payload)
                    signals.append({'kind': 'watcher_event', 'payload': wake_payload, 'at': now})

            if changed:
                with self.goal_store.store._transaction() as db:
                    current = self.goal_store._get(db, gid)
                    if orphan_recovery and (
                        current['status'] != 'waiting_external'
                        or current.get('pid') or current.get('needs_wake')
                        or db.execute('SELECT 1 FROM goal_waits WHERE goal_id=?', (gid,)).fetchone()
                        or db.execute(
                            "SELECT 1 FROM active_goals WHERE parent_goal_id=? "
                            "AND status IN ('running', 'waiting_external', 'paused') LIMIT 1",
                            (gid,),
                        ).fetchone()
                    ):
                        # Revalidate the orphan observation under the write lock.
                        transitions.pop()
                        continue
                    if current['status'] not in {'running', 'waiting_external', 'paused'}:
                        continue
                    if wait_cleared:
                        db.execute('DELETE FROM goal_waits WHERE goal_id=?', (gid,))
                    signals = [*current['pending_signals'], *signals]
                    new_status = current['status']
                    new_wake = current['needs_wake']
                    if wake_this and current['status'] != 'paused':
                        new_wake = True
                        if current['status'] == 'waiting_external':
                            new_status = 'running'
                    db.execute(
                        'UPDATE active_goals SET pending_signals=?, '
                        'status=?, needs_wake=?, updated_at=? WHERE goal_id=?',
                        (
                            json.dumps(signals, ensure_ascii=False),
                            new_status,
                            int(new_wake),
                            now,
                            gid,
                        ))
                if wake_this and goal['status'] != 'paused':
                    woken_goals.append(gid)

        return {
            'transitions': transitions,
            'timeouts': timeouts,
            'woken_goals': woken_goals,
        }


class GoalReconciler:
    """Crash-safe startup reconciler for active_goals after Gateway/host restart."""

    def __init__(self, goal_store: GoalStore, *, clock=time.time, pid_alive=is_pid_alive):
        self.goal_store = goal_store
        self.clock = clock
        self.pid_alive = pid_alive

    def reconcile(self, *, managed_goal_ids=()) -> dict:
        now = float(self.clock())
        waiting_external: list[str] = []
        recovered_running: list[str] = []
        still_alive: list[str] = []
        self.goal_store.recover_terminal_shifts(managed_goal_ids, self.pid_alive, now)

        goals = self.goal_store.list_goals(include_terminal=False)
        for goal in goals:
            gid = goal['goal_id']
            if gid in managed_goal_ids:
                continue
            if goal['status'] == 'paused':
                continue
            if goal['status'] == 'waiting_external':
                waiting_external.append(gid)
                continue
            pid = goal.get('pid')
            if pid and self.pid_alive(pid):
                still_alive.append(gid)
                continue
            if not pid and goal['needs_wake']:
                continue

            recovery_signal = {
                'kind': 'recovery',
                'payload': {
                    'reason': 'host_restarted_while_running',
                    'resource_usage': goal.get('resource_usage') or {},
                    'instruction': (
                        'Host restarted while this goal was running. Inspect workspace and '
                        'handoff context first; strictly do NOT submit duplicate jobs '
                        'for work already running or completed.'
                    ),
                },
                'at': now,
            }
            with self.goal_store.store._transaction() as db:
                current = self.goal_store._get(db, gid)
                signals = list(current['pending_signals'])
                signals.append(recovery_signal)
                db.execute(
                    'UPDATE active_goals SET pid=NULL, needs_wake=1, pending_signals=?, '
                    'updated_at=? WHERE goal_id=?',
                    (json.dumps(signals, ensure_ascii=False), now, gid))
            recovered_running.append(gid)

        return {
            'waiting_external': waiting_external,
            'recovered_running': recovered_running,
            'still_alive': still_alive,
        }


@dataclass(frozen=True)
class SessionRotationPolicy:
    """Simple, predictable session rotation policy: rotate after N compactions or explicit handoff."""

    max_compactions_per_session: int = 2
    max_shifts_per_goal: int = 20


def decide_session_reuse(
    goal: dict,
    policy: SessionRotationPolicy,
    *,
    selected_backend: str | None = None,
) -> tuple[bool, str | None]:
    """Pure deterministic check: returns ``(reused_session, rotation_reason)``."""
    if goal.get('handoff_requested'):
        return False, 'agent_handoff'
    if not goal.get('session_id'):
        return False, 'first_run'
    if selected_backend and goal.get('backend') and selected_backend != goal['backend']:
        return False, 'backend_fallback'
    if int(goal.get('session_compactions') or 0) >= int(policy.max_compactions_per_session):
        return False, 'compaction_limit'
    return True, None


def build_goal_prompt(
    goal: dict,
    signals: list[dict],
    *,
    model_categories=None,
    shift_seq: int | None = None,
    rotation_reason: str | None = None,
) -> str:
    """Build the structured prompt passed to an ephemeral/shift-based goal session."""
    packet = {
        'goal_id': goal['goal_id'],
        'session_title': (f"ancor-{goal['request_id']}-{goal['goal_id']}"
                          + (f'-shift-{shift_seq}' if shift_seq is not None else '')),
        'parent_goal_id': goal['parent_goal_id'],
        'request_ref': goal['request_ref'],
        'objective': goal['objective'],
        'done_criteria': goal['done_criteria'],
        'scope': goal['scope'],
        'budget': goal['budget'],
        'category': goal.get('category'),
        'model_categories': sorted(model_categories) if model_categories else [],
        'resource_usage': goal.get('resource_usage') or {},
        'signals': signals,
    }
    if goal.get('handoff') is not None:
        packet['handoff'] = goal['handoff']
    if goal.get('checklist'):
        packet['checklist'] = goal['checklist']
    if shift_seq is not None:
        packet['shift_seq'] = shift_seq
    if rotation_reason is not None:
        packet['rotation_reason'] = rotation_reason

    handoff_guidance = (
        'If handoff or checklist is present (especially after a session rotation or relay), verify workspace state '
        'and current authoritative requirements (ancor_request_read) against handoff first. '
        'Revisit listed dead_ends only if new evidence or changed conditions invalidate the reason they failed. '
        'Continue from next_step only if it advances the current objective. If predecessor scaffolding '
        '(locks, gates, thresholds) or the plan rests on obsolete premises, revise the approach within scope '
        'rather than following it mechanically. '
        'Use ancor_goal_handoff(handoff=..., checklist=..., usage=...) to cleanly rotate into a fresh session when context grows '
        'or between phases; you may also pass handoff/checklist/usage to ancor_goal_wait. '
    )
    return (
        'Execute or continue this ANCOR /goal within your authorized scope and budget '
        '(limits, allowed, and natural-language constraints). '
        + handoff_guidance
        + 'Read authoritative requirement text directly with ancor_request_read when needed. '
        'Report your current live external resource count snapshot via usage={...} on ancor_goal_wait / ancor_goal_handoff '
        '(overwrite semantics, e.g. usage={"gpu": 2} while running or usage={} when external work ends). '
        'Use ancor_goal_wait(wake_after_seconds=..., watch_path=..., usage=...) to park and resume across long external jobs instead of sleeping in-session, '
        'ancor_goal_spawn only when parallel/nested sub-goals are needed, and ancor_goal_report when done/blocked/infeasible.\n'
        + json.dumps(packet, ensure_ascii=False, separators=(',', ':'))
    )


class GoalRunner:
    """Launches independent persistent goal sessions via configured execution adapters or an injected test command."""

    def __init__(self, goal_store: GoalStore, *, profile: str = 'execution',
                 command_builder=None, env_builder=None, category_router=None,
                 backend_router=None, mcp_command_builder=None, system_prompt: str = '',
                 rotation_policy: SessionRotationPolicy | None = None):
        self.goal_store = goal_store
        self.profile = profile
        self.command_builder = command_builder
        if backend_router is None and command_builder is None:
            raise ValueError("GoalRunner requires a registered backend router or explicit command builder")
        self.env_builder = env_builder
        self.category_router = category_router if category_router is not None else goal_store.category_router
        self.backend_router = backend_router
        self.mcp_command_builder = mcp_command_builder
        self.system_prompt = system_prompt
        self.rotation_policy = (
            rotation_policy if rotation_policy is not None
            else (SessionRotationPolicy() if backend_router is not None else None)
        )
        self.tasks: dict[str, asyncio.Task] = {}

    def _launch(self, goal: dict, signals: list[dict], *, resume: bool,
                shift_seq: int | None = None, rotation_reason: str | None = None) -> list[str]:
        router = self.category_router
        names = router.alias_names() if router is not None else None
        prompt = build_goal_prompt(
            goal, signals, model_categories=names,
            shift_seq=shift_seq, rotation_reason=rotation_reason,
        )
        category = goal.get('category')
        if category and router is not None and (names is None or category not in names):
            # A category was removed after spawn: fail loud via a
            # recovery-visible signal rather than silently running on another model.
            raise RuntimeError(
                f"goal {goal['goal_id']} category {category!r} no longer exists in configured categories "
                'or routing is unavailable')
        model_args = (router.cli_args(category, resume=resume)
                      if router is not None else (['-m', category] if category else []))
        return self.command_builder(self.profile, goal['session_id'] if resume else '', prompt,
                                    resume=resume, model_args=model_args)

    def _child_env(self, goal: dict) -> dict:
        base = dict(self.env_builder() if self.env_builder else os.environ)
        for key in ('ANCOR_ENTRY_POINT', 'ANCOR_LAUNCH_CWD'):
            base.pop(key, None)
        base['ANCOR_ROLE'] = 'goal'
        base['GOAL_ID'] = goal['goal_id']
        base['ANCOR_GOAL_ID'] = goal['goal_id']
        base['ANCOR_STORE_PATH'] = self.goal_store.store.path
        return base

    def run_goal_sync(self, goal_id: str) -> int:
        return asyncio.run(self.run_goal(goal_id))

    async def _read_session_output(self, goal_id, stream, *, stderr=False, backend=None):
        tail = b''
        while line := await stream.readline():
            text = line.decode('utf-8', errors='replace').strip()
            if backend is not None:
                tail = (tail + line[-16384:])[-16384:]
                ev = backend.parse_output_line(text, is_stderr=stderr)
                if ev is None:
                    continue
                if ev.kind == 'session' and ev.session_id:
                    await store_call(self.goal_store.bind_session, goal_id, ev.session_id)
                elif ev.kind == 'compaction':
                    await store_call(self.goal_store.record_compaction, goal_id)
                elif ev.kind == 'model' and ev.model:
                    try:
                        await store_call(self.goal_store.record_observed_model, goal_id, ev.model, ev.provider)
                    except Exception:
                        pass
                continue
            session_id = None
            if stderr:
                # Native CLI emits this as soon as session.create/resume returns,
                # before the first model call, including in stream-json mode.
                if text.startswith('Session: '):
                    session_id = text.removeprefix('Session: ').strip()
            else:
                try:
                    event = json.loads(text)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') in {'system', 'result'}:
                    session_id = event.get('session_id')
            if isinstance(session_id, str) and session_id.strip():
                await store_call(self.goal_store.bind_session, goal_id, session_id)

        return backend_error(tail.decode(errors='replace'))

    def _goal_route(self, goal):
        router = self.backend_router
        policy = self.rotation_policy or SessionRotationPolicy()
        bound_backend = goal.get('backend')
        bound_args = goal.get('backend_args') or []

        # First peek if we're rotating for non-backend reasons; if so, resolve fresh route!
        pre_reuse, _pre_reason = decide_session_reuse(goal, policy)
        return router.resolve(
            role='goal',
            category=goal.get('category'),
            bound_backend=(bound_backend if pre_reuse else None),
            bound_args=(bound_args if pre_reuse else None),
        )

    def _build_backend_launch(self, goal, signals, start_shift, route):
        from .backends.base import LaunchSpec, resolve_goal_workspace
        router = self.backend_router
        policy = self.rotation_policy or SessionRotationPolicy()
        now = float(self.goal_store.clock())
        bound_backend = goal.get('backend')
        reused_session, rotation_reason = decide_session_reuse(
            goal, policy, selected_backend=route.backend.name,
        )
        if not route.backend.capabilities.supports_resume and reused_session:
            reused_session, rotation_reason = False, 'first_run'

        if bound_backend and route.backend.name != bound_backend and rotation_reason == 'backend_fallback':
            self.goal_store.clear_session_for_fallback(goal['goal_id'])
            signals = [
                *signals,
                {
                    'kind': 'recovery',
                    'payload': {
                        'reason': f'backend {bound_backend!r} unavailable; switched to {route.backend.name!r}',
                        'instruction': 'Inspect workspace and external_handles before acting; do not duplicate work.',
                    },
                    'at': now,
                },
            ]
        if not bound_backend or route.backend.name != bound_backend or not reused_session:
            self.goal_store.bind_backend(goal['goal_id'], route.backend.name, route.args)

        shift = start_shift(
            goal['goal_id'],
            backend=route.backend.name,
            backend_args=route.args,
            session_id=(goal['session_id'] if reused_session else ''),
            reused_session=reused_session,
            rotation_reason=rotation_reason,
        )
        session_id = goal['session_id'] if reused_session else None
        names = router.alias_names()
        prompt = build_goal_prompt(
            goal, signals, model_categories=names,
            shift_seq=shift['shift_seq'], rotation_reason=rotation_reason,
        )
        mcp_cmd = self.mcp_command_builder('goal', goal['goal_id']) if self.mcp_command_builder else []
        runtime_dir = Path(self.goal_store.store.path).expanduser().resolve().parent
        workspace_cwd, extra_dirs = resolve_goal_workspace(goal, runtime_dir)
        spec = LaunchSpec(
            role='goal',
            entry_point='runtime',
            prompt=prompt,
            system_prompt=self.system_prompt,
            goal_id=goal['goal_id'],
            session_id=session_id,
            session_title=f"ancor-{goal['request_id']}-{goal['goal_id']}",
            extra_args=route.args,
            mcp_command=mcp_cmd,
            env={'ANCOR_STORE_PATH': self.goal_store.store.path},
            cwd=workspace_cwd,
            writable_dirs=extra_dirs,
            mcp_auto_approve=True,
        )
        cmd, env, temp_files = route.backend.build_command(spec)
        return route.backend, cmd, env, temp_files, shift

    async def run_goal(self, goal_id: str) -> int:
        goal = await asyncio.to_thread(self.goal_store.get_goal, goal_id)
        if goal['status'] != 'running':
            return 0
        if self.rotation_policy is not None:
            blocked = await store_call(
                self.goal_store.enforce_shift_limit, goal_id, max_shifts_per_goal=self.rotation_policy.max_shifts_per_goal)
            if blocked is not None:
                return 0
        unavailable = False
        waiting = False
        signals = []
        proc = None
        spawn = None
        error = None
        interrupted = False
        readers = []
        active_backend = None
        temp_files: list[Path] = []
        active_shift: dict | None = None
        rc: int | None = None

        def start_shift(*args, **kwargs):
            nonlocal active_shift
            active_shift = self.goal_store.start_shift(*args, **kwargs)
            return active_shift

        def prepare():
            nonlocal signals, active_backend, active_shift, temp_files
            signals = self.goal_store.consume_signals(goal_id)
            if self.backend_router is not None:
                active_backend, cmd, env, temp_files, active_shift = self._build_backend_launch(
                    goal, signals, start_shift, route)
                launch_sid = active_shift['session_id']
            else:
                if self.rotation_policy is not None:
                    reused_session, rotation_reason = decide_session_reuse(goal, self.rotation_policy)
                    active_shift = start_shift(
                        goal_id,
                        backend=None,
                        backend_args=[],
                        session_id=(goal['session_id'] if reused_session else ''),
                        reused_session=reused_session,
                        rotation_reason=rotation_reason,
                    )
                    resume = reused_session
                    launch_sid = active_shift['session_id']
                    cmd = self._launch(
                        goal, signals, resume=resume,
                        shift_seq=active_shift['shift_seq'], rotation_reason=rotation_reason,
                    )
                else:
                    if goal.get('handoff_requested'):
                        active_shift = start_shift(
                            goal_id, backend=None, backend_args=[], session_id='',
                            reused_session=False, rotation_reason='agent_handoff',
                        )
                        launch_sid = ''
                        cmd = self._launch(goal, signals, resume=False,
                                           shift_seq=active_shift['shift_seq'], rotation_reason='agent_handoff')
                    else:
                        resume = bool(goal['session_id'])
                        launch_sid = goal['session_id']
                        cmd = self._launch(goal, signals, resume=resume)
                env = self._child_env(goal)
            return cmd, env, launch_sid

        try:
            try:
                route = self._goal_route(goal) if self.backend_router is not None else None
            except BackendUnavailable:
                waiting = True
                return 0  # Do not consume signals, open a shift or record an exit.
            cmd, env, launch_sid = await store_call(prepare)
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *cmd, env=env, cwd=env.get('ANCOR_LAUNCH_CWD'), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024,
                start_new_session=True))
            proc = await asyncio.shield(spawn)
            registered = await store_call(self.goal_store.set_process, goal_id, proc.pid, launch_sid)
            readers = [
                asyncio.create_task(self._read_session_output(goal_id, proc.stdout, backend=active_backend)),
                asyncio.create_task(self._read_session_output(goal_id, proc.stderr, stderr=True, backend=active_backend)),
            ]
            if registered['status'] != 'running':
                raise asyncio.CancelledError
            rc = await proc.wait()
            diagnostics = await asyncio.gather(*readers)
            if rc:
                error = f'process exited with code {rc}'
                if active_backend is not None and any(diagnostics):
                    unavailable = True
                    self.backend_router.mark_backend_cooldown(active_backend.name)
                    error = f'{active_backend.name} unavailable'
            return rc
        except (asyncio.CancelledError, Exception) as exc:
            interrupted = isinstance(exc, asyncio.CancelledError)
            if not interrupted:
                error = f'{type(exc).__name__}: {exc}'
            if proc is None and spawn is not None and interrupted:
                proc = await asyncio.shield(spawn)
            # A failed PID registration must not leave an untracked worker.
            if proc is not None and proc.returncode is None:
                if active_backend is not None:
                    await active_backend.stop_session(proc.pid, goal.get('session_id'))
                else:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3 if active_backend else 5)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
            raise
        finally:
            cleanup_launch_files(temp_files)
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
            if not waiting and (proc is None or proc.returncode is not None):
                # Retry only the rolled-back receipt, never the external process.
                attempt = 0
                while True:
                    try:
                        final_goal = await store_call(
                            self.goal_store.finish_run, goal_id, signals, error=error,
                            interrupted=interrupted, unavailable=unavailable,
                            shift_id=active_shift['id'] if active_shift else None,
                            exit_code=proc.returncode if proc is not None else rc)
                        break
                    except sqlite3.OperationalError as exc:
                        if attempt == 2 or not is_lock_contention(exc):
                            raise
                        await asyncio.sleep(0.1 * 2 ** attempt)
                        attempt += 1
                if (self.backend_router is None and self.category_router is not None
                        and hasattr(self.category_router, 'mark_provider_cooldown')):
                    try:
                        obs = final_goal.get('observed_models') or []
                        if len(obs) >= 2:
                            first_p = (obs[0].get('provider') or '').strip().lower()
                            last_p = (obs[-1].get('provider') or '').strip().lower()
                            if first_p and last_p and first_p != last_p:
                                self.category_router.mark_provider_cooldown(first_p)
                    except Exception:
                        pass

    def reap_completed(self) -> None:
        # Keep ownership until the completed task has been inspected. A second
        # scan can occur before a newly created task has persisted its PID.
        for gid, task in list(self.tasks.items()):
            if task.done():
                del self.tasks[gid]
                if not task.cancelled() and task.exception() is not None:
                    log.error('ANCOR Goal %s failed: %s', gid, task.exception())

    async def dispatch_ready(self) -> list[str]:
        self.reap_completed()
        ready = await asyncio.to_thread(self.goal_store.goals_needing_wake)
        launched = []
        for goal in ready:
            gid = goal['goal_id']
            if gid not in self.tasks:
                if self.backend_router is not None:
                    try:
                        self._goal_route(goal)
                    except BackendUnavailable:
                        continue
                    except (ValueError, PermissionError, KeyError):
                        pass  # Let run_goal record configuration failures as usual.
                self.tasks[gid] = asyncio.create_task(self.run_goal(gid), name=f'ancor:goal:{gid}')
                launched.append(gid)
        return launched

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
