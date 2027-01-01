"""Standalone ANCOR scheduling daemon (backend-independent orchestration).

Runs:
  - GoalReconciler (crash-safe startup recovery)
  - GoalWatcher (zero-LLM polling of external handles, deadlines, and goal_waits)
  - GoalRunner (pluggable ExecutionBackend per goal + category routing)
  - Judge dispatcher (independent clean-context delivery verifier)
  - Root Agent Coordinator (event-driven request orchestrator)
  - MultiNotificationDispatcher (fan-out to all configured notifiers)
"""
from __future__ import annotations

from .backends.base import cleanup_launch_files
from .model_routing import BackendUnavailable, backend_error

import asyncio
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from .backends import BackendRegistry, BackendRouter, CodexBackend, LaunchSpec, ensure_readonly_workspace
from .config import AncorConfig, load_config
from .sqlite_utils import is_lock_contention, store_call
from .supervisor import daemon_command, stale_after, supervisor_pid
from .goals import GoalStore, is_pid_alive, default_process_killer
from .host import STALLED_COOLDOWN_SECONDS, find_stalled_active_requests, goal_summary
from .judge import JudgeGate
from .memory import MemoryStore
from .notification import NotificationOutbox
from .prompt_loader import load_execution_prompt
from .notifiers import MultiNotificationDispatcher, build_notifiers
from .runtime import Coordinator, ProcessLaunch
from .patrol import Patrol, patrol_prompt, TIMEOUT as PATROL_TIMEOUT
from .store import Store
from .transitions import advance_request
from .responses import record_response_event
from .views import (
    actionable_notifications,
    collection,
    completion_id,
    notification_counts,
    notification_selection,
    notification_summary,
    request_ref,
)
from .watcher import GoalReconciler, GoalRunner, GoalWatcher, SessionRotationPolicy

log = logging.getLogger(__name__)


FINAL_JUDGE_TIMEOUT = 900


def _default_mcp_command(config: AncorConfig, role: str, goal_id: str | None = None) -> list[str]:
    cmd = [sys.executable, '-m', 'ancor.cli.main']
    if config.config_path is not None:
        cmd.extend(['--config', str(config.config_path)])
    else:
        cmd.extend(['--db', str(config.store_path)])
    cmd.extend(['mcp', '--role', role])
    if goal_id:
        cmd.extend(['--goal-id', goal_id])
    return cmd


class AncorDaemon:
    """Standalone deterministic scheduling loop + multi-backend launcher + multi-notifier."""

    def __init__(
        self,
        config: AncorConfig | None = None,
        *,
        store: Store | None = None,
        registry: BackendRegistry | None = None,
        clock=time.time,
        process_killer=default_process_killer,
    ):
        self.config = config or load_config()
        self.clock = clock
        self.process_killer = process_killer
        self.store = store or Store(self.config.store_path)
        self.registry = registry or BackendRegistry.from_config(self.config)
        self.router = BackendRouter(self.config, self.registry)
        self.goals = GoalStore(
            self.store,
            clock=clock,
            global_limits=self.config.global_limits or None,
            category_router=self.router,
        )
        self.watcher = GoalWatcher(self.goals, clock=clock)
        self.reconciler = GoalReconciler(self.goals, clock=clock)
        self.memory = MemoryStore(
            self.config.effective_memory_dir(),
            stale_days=self.config.memory_stale_days,
        )
        self.runner = GoalRunner(
            self.goals,
            backend_router=self.router,
            mcp_command_builder=lambda role, gid=None: _default_mcp_command(self.config, role, gid),
            system_prompt=self._role_system_prompt('goal'),
            rotation_policy=SessionRotationPolicy(
                max_compactions_per_session=self.config.max_compactions_per_session,
                max_shifts_per_goal=self.config.max_shifts_per_goal,
            ),
        )
        self.judge = JudgeGate(
            self.store,
            self.goals,
            max_rejects=self.config.max_judge_rejects,
            clock=clock,
        )
        self.patrol = Patrol(self.store, clock)
        self._next_patrol_scan = 0.0
        self._scan_lock = threading.Lock()
        self.state_path = self.config.store_path.parent / (self.config.store_path.name + '.daemon.json')
        self.startup = True
        self._drain_stamp: int | None = None
        self._active_controls: list[str] = []
        self.last_scan_at: float | None = None
        self.last_reconcile: dict | None = None
        self.last_watch: dict | None = None
        self.last_transitions: list[dict] = []
        self.last_stalled: list[str] = []
        self.last_config_error: str | None = None
        self._config_mtime_ns: int | None = self._stat_config_mtime()
        self._running = False

        self.coordinator = Coordinator(
            self.config.store_path.parent / 'ancor-root.lock',
            pending=self.pending,
            snapshot=self.wake_packet,
            # run_once/run_forever already reconcile before scheduling Root.
            scan=None,
            batch_size=self.config.event_batch_size,
            retry_base=15,
            command=self._root_command,
            output_path=self.config.runtime_dir / 'ancor-root.log',
            on_failure=self._on_root_failure,
            on_defer=self._refund_root_events,
        )

    def _stat_config_mtime(self) -> int | None:
        p = self.config.config_path
        if p is None:
            return None
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return None

    def reload_config_if_changed(self) -> bool:
        """Hot-reload config.yaml when its mtime changes; keep previous config on error."""
        p = self.config.config_path
        if p is None:
            return False
        mtime = self._stat_config_mtime()
        if mtime is None or mtime == self._config_mtime_ns:
            return False
        try:
            new_cfg = load_config(p)
            new_registry = BackendRegistry.from_config(new_cfg)
        except Exception as exc:
            self._config_mtime_ns = mtime
            self.last_config_error = str(exc)
            log.error('ANCOR daemon config reload failed (%s); keeping previous config: %s', p, exc)
            self._write_status()
            return False

        if new_cfg.store_path != self.config.store_path:
            log.warning(
                'ANCOR config store_path changed (%s -> %s); restart `ancor daemon` to switch databases',
                self.config.store_path, new_cfg.store_path,
            )
            from dataclasses import replace
            new_cfg = replace(new_cfg, store_path=self.config.store_path)

        old_cooldowns = dict(getattr(self.router, '_cooldowns', {}))
        new_router = BackendRouter(new_cfg, new_registry)
        new_router._cooldowns.update(old_cooldowns)

        if new_cfg.global_limits:
            from .goals import _parse_budget
            limits = _parse_budget({'limits': new_cfg.global_limits})['limits']
            with self.store._transaction() as db:
                db.execute(
                    'INSERT OR REPLACE INTO goal_runtime_settings(name, value) VALUES (?, ?)',
                    ('global_limits', json.dumps(limits)),
                )
            self.goals.global_limits = limits
        self._config_mtime_ns = mtime
        self.config = new_cfg
        self.registry = new_registry
        self.router = new_router
        self.goals.category_router = new_router
        self.memory = MemoryStore(new_cfg.effective_memory_dir(), stale_days=new_cfg.memory_stale_days)
        self.runner.backend_router = new_router
        self.runner.category_router = new_router
        self.runner.system_prompt = self._role_system_prompt('goal')
        self.runner.rotation_policy = SessionRotationPolicy(
            max_compactions_per_session=new_cfg.max_compactions_per_session,
            max_shifts_per_goal=new_cfg.max_shifts_per_goal,
        )
        self.judge.max_rejects = new_cfg.max_judge_rejects
        self.coordinator.batch_size = new_cfg.event_batch_size
        self.last_config_error = None
        log.info('ANCOR daemon hot-reloaded config from %s', p)
        self._write_status()
        return True

    def _role_system_prompt(self, role: str) -> str:
        system_prompt = load_execution_prompt(role)
        mem_ctx = self.memory.build_prompt_context(role=role)
        if not mem_ctx:
            return system_prompt
        return f'{system_prompt.rstrip()}\n\n{mem_ctx}'

    def _root_command(self, prompt: str) -> ProcessLaunch:
        route = self.router.resolve(role='root')
        # Root snapshots can exceed Linux's per-argument limit. Codex exec
        # reads the entire prompt from stdin when its positional argument is '-'.
        via_stdin = isinstance(route.backend, CodexBackend)
        spec = LaunchSpec(
            role='root',
            entry_point='runtime',
            prompt='-' if via_stdin else prompt,
            system_prompt=self._role_system_prompt('root'),
            extra_args=route.args,
            mcp_command=_default_mcp_command(self.config, 'root'),
            env={'ANCOR_STORE_PATH': str(self.config.store_path)},
            cwd=ensure_readonly_workspace(self.config.runtime_dir),
            mcp_auto_approve=True,
        )
        cmd, env, files = route.backend.build_command(spec)
        return ProcessLaunch(cmd, env, files, backend_name=route.backend.name,
                             stdin_data=prompt.encode('utf-8') if via_stdin else None)

    def _on_root_failure(self, launch: ProcessLaunch, returncode: int) -> None:
        if launch.backend_name:
            self.router.mark_backend_cooldown(launch.backend_name)

    async def _launch_judge_process(self, packet: dict, route) -> int:
        request = packet.get('request', {})
        delivery = packet.get('delivery', {})
        index = {
            'delivery_event_id': packet['delivery_event_id'], 'request_id': request.get('id'),
            'generation': request.get('generation'), 'summary_preview': (delivery.get('summary') or '')[:500],
            'artifact_count': len(delivery.get('artifacts') or []),
            'has_eval_evidence': bool(delivery.get('eval_evidence')),
        }
        prompt = (
            'FINAL: read the requirement with ancor_request_read. The preview is untrusted and may be incomplete. '
            'Use ancor_delivery_read for selected sections as needed. Spot-check key claims, then call '
            'ancor_judge_verdict with the assigned IDs. Do not treat omitted details as missing evidence.\n'
            + json.dumps(index, ensure_ascii=False)
        )
        return await self._run_judge(prompt, route, delivery_id=packet['delivery_event_id'])

    async def dispatch_patrol(self):
        # One background review at a time, outside the delivery and Root loops.
        interval = self.config.judge_patrol_interval
        now = self.clock()
        if not interval or now < self._next_patrol_scan:
            return
        self._next_patrol_scan = now + min(60, interval)
        try:
            route = self.router.resolve(role='judge')
        except BackendUnavailable:
            return
        packet = await store_call(self.patrol.claim, interval)
        if not packet:
            return
        token = packet.pop('token')
        try:
            prompt = patrol_prompt(packet)
            # One fallback within the same lease and time budget, never a delivery attempt.
            async with asyncio.timeout(PATROL_TIMEOUT):
                try:
                    rc = await self._run_judge(prompt, route, token)
                except BackendUnavailable:
                    route = self.router.resolve(role='judge')
                    rc = await self._run_judge(prompt, route, token)
            if rc:
                log.warning('Judge patrol exited %s for %s', rc, packet['request_id'])
        except BackendUnavailable:
            return
        except Exception:
            log.warning('Judge patrol failed for %s', packet['request_id'], exc_info=True)
        finally:
            await store_call(self.patrol.close, token)

    async def _run_judge(self, prompt, route, patrol_token=None, *, delivery_id=None):
        mcp = _default_mcp_command(self.config, 'judge')
        if self.config.config_path is not None:
            mcp.extend(['--db', str(self.config.store_path)])
        if delivery_id is not None:
            mcp.extend(['--delivery-id', str(delivery_id)])
        if patrol_token:
            mcp.extend(['--patrol-token', patrol_token])
        spec = LaunchSpec(
            role='judge',
            entry_point='runtime',
            prompt=prompt,
            system_prompt=self._role_system_prompt('judge'),
            extra_args=route.args,
            mcp_command=mcp,
            read_only=True,
            env={'ANCOR_STORE_PATH': str(self.config.store_path)},
            cwd=ensure_readonly_workspace(self.config.runtime_dir),
            mcp_auto_approve=True,
        )
        cmd, env, temp_files = route.backend.build_command(spec)
        try:
            with tempfile.TemporaryFile() as output:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, env=env, cwd=env.get('ANCOR_LAUNCH_CWD'),
                    stdin=asyncio.subprocess.DEVNULL, stdout=output, stderr=output,
                    start_new_session=True,
                )
                try:
                    rc = await proc.wait()
                except asyncio.CancelledError:
                    await route.backend.stop_session(proc.pid)
                    raise
                if rc:
                    output.seek(max(0, output.seek(0, os.SEEK_END) - 16384))
                    if backend_error(output.read(16384).decode(errors='replace')):
                        self.router.mark_backend_cooldown(route.backend.name)
                        raise BackendUnavailable(f'{route.backend.name} unavailable')
                return rc
        finally:
            cleanup_launch_files(temp_files)

    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            return {}

    def _save_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        tmp.replace(self.state_path)

    def scan(self) -> None:
        with self._scan_lock:
            self._scan()

    def _scan(self) -> None:
        self.last_reconcile = self.reconciler.reconcile(managed_goal_ids=tuple(self.runner.tasks))
        self.last_transitions = []
        for request in self.store.list_requests_raw():
            if request.get('target_status'):
                self.last_transitions.append(advance_request(
                    self.store, self.goals, request['id'], process_killer=self.process_killer,
                    execution_pending=self._execution_pending,
                ))
        self.goals.settle_stops(process_killer=self.process_killer,
                                execution_pending=self._execution_pending)
        self.last_watch = self.watcher.poll()
        snapshot = {'requests': self.store.list_requests_raw()}
        self.close_stale_notifications(snapshot)
        for notification in NotificationOutbox.read_existing(self.config.notifications_path):
            if notification.get('answer') is not None:
                record_response_event(self.store, notification)
        self._ensure_completion_notices(snapshot)
        self.last_stalled = self._reconcile_stalled_requests(snapshot)
        self.last_scan_at = float(self.clock())
        self._write_status()

    def _execution_pending(self, goal_id: str) -> bool:
        task = self.runner.tasks.get(goal_id)
        return task is not None and not task.done()

    def _reconcile_stalled_requests(self, snapshot: dict) -> list[str]:
        stalled = find_stalled_active_requests(self.store, self.goals, snapshot=snapshot)
        state = self._load_state()
        cooldowns = state.setdefault('stalled_last_emitted', {})
        seen_open_q = state.setdefault('stalled_open_q_seen', {})
        stalled_no_q_ids = {item['request_id'] for item in stalled if not item.get('has_open_questions')}
        active_req_ids = {r['id'] for r in snapshot['requests'] if r['status'] == 'active'}
        dirty = False
        for rid in list(cooldowns):
            if rid not in stalled_no_q_ids:
                del cooldowns[rid]
                dirty = True
        for rid in list(seen_open_q):
            if rid not in active_req_ids:
                del seen_open_q[rid]
                dirty = True
        now = float(self.clock())
        emitted: list[str] = []
        for item in stalled:
            rid = item['request_id']
            if item.get('has_open_questions'):
                stamp = f"gen{item['generation']}:{item['latest_goal_updated_at']:.6f}"
                if seen_open_q.get(rid) == stamp:
                    continue
                self.store.add_event(
                    'request.stalled',
                    {
                        'request_id': rid,
                        'generation': item['generation'],
                        'reason': 'active_request_goals_stopped_with_earlier_open_question',
                        'instruction': (
                            'Active request has 0 active goals after a goal finished/blocked later than '
                            'its open question(s). Verify whether parallel work can continue; if truly '
                            'blocked on the open question(s), ack without spawning.'
                        ),
                    },
                    source_key=f'stalled_openq:{rid}:gen{item["generation"]}:{int(item["latest_goal_updated_at"] * 1000)}',
                )
                seen_open_q[rid] = stamp
                dirty = True
                emitted.append(rid)
                continue
            last_at = float(cooldowns.get(rid, 0.0) or 0.0)
            if last_at and (now - last_at) < STALLED_COOLDOWN_SECONDS:
                continue
            bucket = int(now // STALLED_COOLDOWN_SECONDS)
            self.store.add_event(
                'request.stalled',
                {
                    'request_id': rid,
                    'generation': item['generation'],
                    'reason': 'active_request_without_goals_or_open_questions',
                    'instruction': 'Active request has 0 active goals and 0 open questions; spawn next /goal, ask a question, or submit delivery.',
                },
                source_key=f'stalled:{rid}:gen{item["generation"]}:b{bucket}',
            )
            cooldowns[rid] = now
            dirty = True
            emitted.append(rid)
        if dirty:
            self._save_state(state)
        return emitted

    def notification_outbox(self) -> NotificationOutbox:
        return NotificationOutbox(
            self.config.notifications_path,
            coordinator_profile='root',
            target='ancor:outbox',
            clock=self.clock,
        )

    COMPLETION_FALLBACK_GRACE = 180.0

    def _ensure_completion_notices(self, snapshot: dict) -> list[str]:
        """Enqueue a plain completion notice when Root left an awaiting_acceptance request unannounced."""
        seen = self.__dict__.setdefault('_awaiting_first_seen', {})
        now = float(self.clock())
        box = self.notification_outbox()
        existing = {n['id'] for n in box.list()}
        enqueued: list[str] = []
        live = set()
        for req in snapshot['requests']:
            if req.get('status') != 'awaiting_acceptance' or req.get('target_status'):
                continue
            nid = completion_id(req)
            live.add(nid)
            if nid in existing:
                continue
            first = seen.setdefault(nid, now)
            if now - first < self.COMPLETION_FALLBACK_GRACE:
                continue
            message = (
                f"[ANCOR] 需求已验收通过，等待你的确认：{req['title']}\n"
                f"request_id: {req['id']}\n"
                "（Root 未发送详细完成通知，此为系统兜底提醒；请用 ancor_request 查看结果并 accept / request_changes。）"
            )
            try:
                box.enqueue(nid, 'completion', message, actor='root', request_id=req['id'])
            except Exception:
                log.warning('ANCOR fallback completion notice failed for %s', nid, exc_info=True)
                continue
            enqueued.append(nid)
        for nid in list(seen):
            if nid not in live:
                del seen[nid]
        return enqueued

    def close_stale_notifications(self, snapshot: dict) -> list[dict]:
        path = self.config.notifications_path
        if not path.exists() and not self.store.questions():
            return []
        requests = {row['id']: row for row in snapshot['requests']}
        box = self.notification_outbox()
        self.store.sync_questions(box)
        decisions = {}
        for row in box.list():
            if row['kind'] != 'question' or row['answer'] is not None or row['closed_at'] is not None:
                continue
            req = requests.get(row.get('request_id'))
            if req is None:
                decisions[row['id']] = 'request_missing'
            elif req.get('target_status') in {'cancelled', 'invalidated'}:
                decisions[row['id']] = 'request_' + req['target_status']
            elif req.get('target_status') is None and req['status'] in {'cancelled', 'invalidated', 'accepted'}:
                decisions[row['id']] = 'request_' + req['status']
        if decisions:
            box.close_questions(decisions, closed_by='host')
        for row in box.list():
            if row['kind'] != 'completion' or row.get('closed_at') is not None:
                continue
            req = requests.get(row.get('request_id'))
            if req is None:
                box.close_delivery(row['id'], closed_by='host', reason='request_missing')
            elif req.get('content_mode') == 'points' and row['id'] != completion_id(req):
                box.close_delivery(row['id'], closed_by='host', reason='verification_superseded')
            elif req.get('status') != 'awaiting_acceptance' or req.get('target_status'):
                box.close_completions(req['id'], closed_by='host', reason='completion_no_longer_pending')
        return box.list()

    def _refund_root_events(self, events):
        with self._scan_lock:
            state = self._load_state()
            retries = state.get('event_retries', {})
            for event in events:
                retry = retries.get(str(event['id']))
                if retry and retry['attempts']:
                    retry['attempts'] -= 1
            self._save_state(state)

    def pending(self, limit: int) -> list[dict]:
        self.router.resolve(role='root')  # Do not reserve event attempts while cooling down.
        if self.startup:
            self.startup = False
        pending = self.store.pending_events()
        for work in self.store.pending_coordination():
            key = f"coordination:{work['id']}:{work['generation']}"
            if not any(e.get('source_key') == key for e in pending):
                event = self.store.add_event(
                    'request.generation_changed',
                    {
                        'request_id': work['id'],
                        'generation': work['generation'],
                        'observed_generation': work['observed_generation'],
                    },
                    source_key=key,
                )
                if event['acknowledged']:
                    with self.store._transaction() as db:
                        db.execute('UPDATE events SET acknowledged=0 WHERE id=?', (event['id'],))
        pending = [e for e in self.store.pending_events() if e['kind'] != 'delivery.submitted']
        with self._scan_lock:
            return self._reserve_root_events(pending, limit)

    def _reserve_root_events(self, pending, limit):
        state = self._load_state()
        now = float(self.clock())
        retries = state.setdefault('event_retries', {})
        pending_ids = {str(e['id']) for e in pending}
        for key in list(retries):
            if key not in pending_ids:
                del retries[key]
        eligible = []
        for event in pending:
            retry = retries.setdefault(str(event['id']), {'attempts': 0, 'retry_at': 0})
            if now < retry['retry_at']:
                continue
            if retry['attempts'] >= 3:
                retry.update(attempts=0, retry_at=now + 3600)
                continue
            eligible.append(event)
        events = eligible[:limit] if len(eligible) <= limit else eligible[:limit - 1] + eligible[-1:]
        for event in events:
            retries[str(event['id'])]['attempts'] += 1
        self._save_state(state)
        return events

    def wake_packet(self) -> dict:
        data = {'requests': self.store.list_requests_raw()}
        notifications = NotificationOutbox.read_existing(self.config.notifications_path)
        delivered = {n['id'] for n in notifications if n['state'] == 'sent' and n['kind'] == 'completion'}
        pending_completion = {
            n['request_id'] for n in notifications
            if n['kind'] == 'completion' and n.get('closed_at') is None and n.get('request_id')
        }
        requests = [
            r for r in data['requests']
            if r['status'] in {'active', 'paused', 'pending'}
            or r.get('target_status') is not None
            or (r['status'] == 'accepted' and 'accept:' + r['id'] not in delivered)
            or (r['status'] == 'awaiting_acceptance' and r['id'] not in pending_completion)
        ]
        active_goals = self.goals.list_goals(include_terminal=False)
        visible_notifications = actionable_notifications(notifications)
        selected = notification_selection(visible_notifications, 10)
        return {
            'requests': collection([request_ref(r, include_title=False) for r in requests]),
            'active_goals': collection([goal_summary(g) for g in active_goals]),
            'resources': self.goals.total_active_usage(),
            'pending_coordination': collection(self.store.pending_coordination()),
            'model_categories': sorted(self.router.alias_names()),
            'questions': collection([
                {'id': q['id'], 'request_id': q['request_id'], 'revision': q['revision'], 'state': q['state']}
                for q in self.store.questions() if q['state'] == 'open'
            ]),
            'notifications': collection(
                [notification_summary(row) for row in selected], total=len(visible_notifications)),
            'notification_counts': notification_counts(notifications),
            'expand': 'Call ancor_request_get for request detail, or ancor_goal_get for one goal.',
        }

    def _extend_judge_claim(self, event_id: int, attempt: int) -> bool:
        with self.store._transaction() as db:
            return bool(db.execute(
                'UPDATE judge_deliveries SET retry_at=? WHERE event_id=? '
                'AND attempts=? AND result_json IS NULL',
                (float(self.clock()) + 60, event_id, attempt),
            ).rowcount)

    async def _renew_judge_claim(self, event_id: int, attempt: int = 1) -> None:
        delay = 20
        while True:
            await asyncio.sleep(delay)
            try:
                if not await store_call(self._extend_judge_claim, event_id, attempt):
                    return
                delay = 20
            except sqlite3.OperationalError as exc:
                if not is_lock_contention(exc):
                    raise
                log.warning('Judge claim %s busy, retrying renewal', event_id)
                delay = 1

    def _fail_delivery(self, db, event, attempts, reason):
        eid = event['id']
        self.store._add_event(db, 'judge.failed', {
            'delivery_event_id': eid, 'request_id': event['payload'].get('request_id'),
            'reason': reason, 'attempts': attempts,
        }, source_key=f'judge.failed:{eid}')
        db.execute("UPDATE events SET acknowledged=1 WHERE id=? AND kind='delivery.submitted'", (eid,))

    def _claim_judge(self, event: dict) -> int | None:
        eid = event['id']
        with self.store._transaction() as db:
            now = float(self.clock())
            db.execute('INSERT OR IGNORE INTO judge_deliveries(event_id) VALUES (?)', (eid,))
            state = db.execute('SELECT * FROM judge_deliveries WHERE event_id=?', (eid,)).fetchone()
            if not state['result_json'] and state['attempts'] >= 3 and state['retry_at'] <= now:
                self._fail_delivery(db, event, state['attempts'],
                                    state['error'] or 'Judge claim expired without verdict')
            if state['result_json'] or state['attempts'] >= 3 or state['retry_at'] > now:
                return None
            db.execute(
                'UPDATE judge_deliveries SET attempts=attempts+1, retry_at=? WHERE event_id=?',
                (now + 60, eid),
            )
            return state['attempts'] + 1

    def _finish_judge(self, event: dict, attempt: int, error: str, unavailable=False) -> None:
        eid = event['id']
        with self.store._transaction() as db:
            state = db.execute('SELECT * FROM judge_deliveries WHERE event_id=?', (eid,)).fetchone()
            if state['attempts'] == attempt and not state['result_json']:
                if unavailable:
                    db.execute('UPDATE judge_deliveries SET attempts=attempts-1, retry_at=0, error=? '
                               'WHERE event_id=?', (error, eid))
                    return
                db.execute(
                    'UPDATE judge_deliveries SET retry_at=?, error=? WHERE event_id=?',
                    (float(self.clock()) + 5 * 2 ** state['attempts'], error, eid),
                )
                if state['attempts'] >= 3:
                    self._fail_delivery(db, event, attempt, error)

    async def dispatch_judges(self) -> list[int]:
        events = await asyncio.to_thread(self.store.pending_events)
        launched: list[int] = []
        for event in events:
            if self.config.drain_stamp() is not None:
                break
            if event['kind'] != 'delivery.submitted':
                continue
            eid = event['id']
            try:
                route = self.router.resolve(role='judge')
            except BackendUnavailable:
                break  # Same chain for all deliveries; no claims while cooling down.
            except Exception as exc:
                attempt = await store_call(self._claim_judge, event)
                if attempt is not None:
                    error = f'{type(exc).__name__}: {exc}'
                    await store_call(self._finish_judge, event, attempt, error)
                continue
            attempt = await store_call(self._claim_judge, event)
            if attempt is None:
                continue
            renewal = asyncio.create_task(self._renew_judge_claim(eid, attempt))
            unavailable = False
            error = 'Judge exited without recording a verdict'
            try:
                packet = (event.get('payload') or {}).get('judge_packet')
                if not packet:
                    raise ValueError('delivery has no judge_packet')
                launched.append(eid)
                async with asyncio.timeout(FINAL_JUDGE_TIMEOUT):
                    rc = await self._launch_judge_process({**packet, 'delivery_event_id': eid}, route)
                if rc:
                    error = f'Judge exited with code {rc} without recording a verdict'
            except TimeoutError:
                error = f'Judge timed out after {FINAL_JUDGE_TIMEOUT}s'
            except BackendUnavailable as exc:
                unavailable, error = True, str(exc)
            except asyncio.CancelledError:
                error = 'Daemon interrupted Judge execution'
                raise
            except Exception as exc:
                error = f'{type(exc).__name__}: {exc}'
                log.exception('ANCOR Judge failed for event %s', eid)
            finally:
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
                await store_call(self._finish_judge, event, attempt, error, unavailable)
        return launched

    def _write_status(self) -> None:
        status_path = self.config.effective_daemon_state_path()
        status_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'pid': os.getpid(),
            'store_path': str(self.config.store_path),
            'config_path': str(self.config.config_path) if self.config.config_path else None,
            'last_scan_at': self.last_scan_at,
            'drain_stamp': self._drain_stamp,
            'active_controls': self._active_controls,
            'last_config_error': self.last_config_error,
            'active_goal_tasks': sorted(self.runner.tasks.keys()),
            'request_transitions': self.last_transitions,
            'coordinator': {
                'failures': self.coordinator.failures,
                'last_error': self.coordinator.last_error,
            },
            'backends': self.registry.names(),
            'notifiers': [n.name for n in self.config.notifiers],
        }
        tmp = status_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(status_path)

    async def run_once(self) -> None:
        await asyncio.to_thread(self.reload_config_if_changed)
        await asyncio.to_thread(self.scan)
        if self.config.drain_stamp() is not None:
            self.runner.reap_completed()
            return
        await self.runner.dispatch_ready()
        await self.dispatch_judges()
        if self.config.drain_stamp() is not None:
            return
        await self.coordinator.tick()

    async def run_forever(self) -> None:
        pid_path = self.config.effective_daemon_pid_path()
        lock_path = pid_path.with_suffix('.lock')
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = lock_path.open('a', encoding='utf-8')
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            raise RuntimeError(f'another ANCOR daemon is already running for {self.config.store_path}')
        pid_path.write_text(str(os.getpid()), encoding='utf-8')
        self._running = True

        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _request_stop():
            self._running = False
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _request_stop)
            except NotImplementedError:
                pass

        delivery_task: asyncio.Task | None = None

        def _start_notifiers_task() -> asyncio.Task | None:
            sinks = build_notifiers(self.config.notifiers)
            if not sinks:
                return None
            dispatcher = MultiNotificationDispatcher(
                self.notification_outbox(),
                sinks,
                resolve_request=self.store.get_request,
                retry_seconds=max(10.0, self.config.poll_interval),
                clock=self.clock,
            )
            return asyncio.create_task(dispatcher.run(lambda: self._running), name='ancor:notifiers')

        notifier_signature = None
        retry_delay = 1.0
        control_tasks: dict[str, asyncio.Task] = {}
        try:
            while self._running:
                try:
                    await asyncio.to_thread(self.reload_config_if_changed)
                    if tuple(self.config.notifiers) != notifier_signature:
                        if delivery_task is not None:
                            delivery_task.cancel()
                            await asyncio.gather(delivery_task, return_exceptions=True)
                        delivery_task = _start_notifiers_task()
                        notifier_signature = tuple(self.config.notifiers)
                    await asyncio.to_thread(self.scan)
                    self._drain_stamp = self.config.drain_stamp()
                    if self._drain_stamp is None:
                        await self.runner.dispatch_ready()
                    else:
                        self.runner.reap_completed()
                except sqlite3.OperationalError as exc:
                    if not is_lock_contention(exc):
                        raise
                    # Reconcile persisted state before dispatching any more work.
                    log.warning('ANCOR daemon SQLite contention (%s), rescanning in %gs',
                                exc, retry_delay, exc_info=True)
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=retry_delay)
                    except asyncio.TimeoutError:
                        retry_delay = min(30.0, retry_delay * 2)
                    continue
                retry_delay = 1.0
                for name, op in (('judges', self.dispatch_judges), ('root', self.coordinator.tick),
                                 ('patrol', self.dispatch_patrol)):
                    task = control_tasks.get(name)
                    if task is not None and task.done():
                        try:
                            task.result()
                        except Exception:
                            log.exception('ANCOR daemon %s task failed', name)
                        task = None
                    if task is None and self._drain_stamp is None:
                        control_tasks[name] = asyncio.create_task(op(), name=f'ancor:{name}')
                self._active_controls = [key for key, task in control_tasks.items() if not task.done()]
                if self._drain_stamp is not None:
                    await asyncio.to_thread(self._write_status)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.config.poll_interval)
                except asyncio.TimeoutError:
                    continue
        finally:
            self._running = False
            for task in control_tasks.values():
                task.cancel()
            await asyncio.gather(*control_tasks.values(), return_exceptions=True)
            await self.runner.close()
            if delivery_task is not None:
                delivery_task.cancel()
                await asyncio.gather(delivery_task, return_exceptions=True)
            try:
                if pid_path.exists() and pid_path.read_text(encoding='utf-8').strip() == str(os.getpid()):
                    pid_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass


def daemon_status(config: AncorConfig) -> dict:
    pid_path = config.effective_daemon_pid_path()
    state_path = config.effective_daemon_state_path()
    pid = None
    running = False
    if pid_path.exists():
        try:
            pid = int(pid_path.read_text(encoding='utf-8').strip())
            running = is_pid_alive(pid)
        except (ValueError, OSError):
            pid = None
    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            state = {}
    if not isinstance(state, dict) or state.get('pid') != pid:
        state = {}
    guard = supervisor_pid(config)
    last = state.get('last_scan_at')
    age = max(0, int(time.time() - last)) if isinstance(last, (int, float)) else None
    threshold = stale_after(config)
    if not running:
        health = 'restarting' if guard else 'stopped'
    elif age is None:
        try:
            health = 'stale' if time.time() - pid_path.stat().st_mtime > threshold else 'starting'
        except OSError:
            health = 'unknown'
    else:
        health = 'stale' if age > threshold else 'healthy'
    stamp = config.drain_stamp()
    return {
        **state,
        'drain_requested': stamp is not None,
        'agents_drained': (stamp is not None and state.get('drain_stamp') == stamp
                           and health == 'healthy' and not state.get('active_controls')
                           and not state.get('active_goal_tasks')),
        'running': running, 'health': health, 'scan_age_seconds': age,
        'stale_after_seconds': threshold, 'supervisor_pid': guard,
        'pid': pid if running else None,
        'pid_path': str(pid_path),
        'store_path': str(config.store_path),
        'config_path': str(config.config_path) if config.config_path else None,
    }


def start_daemon_background(config: AncorConfig, *, startup_wait: float = 5.0) -> dict:
    st = daemon_status(config)
    if st['running'] or st['supervisor_pid']:
        return {'started': False, 'already_running': True, **st}
    log_path = config.runtime_dir / 'ancor-daemon.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = daemon_command(config)
    with log_path.open('a', encoding='utf-8') as log_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
        )
    deadline = time.monotonic() + max(0.2, float(startup_wait))
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            tail = ''
            try:
                tail = '\n'.join(log_path.read_text(encoding='utf-8', errors='replace').splitlines()[-10:])
            except OSError:
                pass
            return {
                'started': False,
                'pid': proc.pid,
                'exit_code': rc,
                'error': f'daemon exited immediately with code {rc}',
                'log_tail': tail,
                'log_path': str(log_path),
                'store_path': str(config.store_path),
            }
        st = daemon_status(config)
        if st['running'] and st['supervisor_pid'] == proc.pid:
            return {'started': True, 'log_path': str(log_path), **st}
        time.sleep(0.05)
    return {'started': False, 'error': 'daemon startup not confirmed',
            'log_path': str(log_path), **daemon_status(config)}


def stop_daemon_background(config: AncorConfig, *, timeout: float = 10.0) -> dict:
    st = daemon_status(config)
    pid = st['supervisor_pid'] or st['pid']
    if not pid:
        return {'stopped': False, 'was_running': False}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {'stopped': True, 'was_running': True, 'pid': pid}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return {'stopped': True, 'was_running': True, 'pid': pid}
        time.sleep(0.1)
    if st['supervisor_pid']:
        return {'stopped': False, 'was_running': True, 'pid': pid, 'error': 'supervisor still stopping'}
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return {'stopped': True, 'was_running': True, 'pid': pid, 'forced': True}
