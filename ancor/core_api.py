"""Platform-neutral machine API facade for ANCOR.

Used by:
  - ``ancor core`` CLI (machine-facing control plane; mutations are proposal-first)
  - ``ancor mcp`` server (per-role native tool calls for root / goal / judge / interactor)
  - ``ancor web`` (interactive workbench and confirmation cards)
  - Python callers / tests / host adapters
"""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .atomic_tools import question_ref
from .config import AncorConfig, load_config
from .goals import ACTIVE_GOAL_STATUSES, GoalStore
from .judge import JudgeGate
from .memory import MemoryStore
from .notification import COMPLETION_MAX_CHARS, NotificationOutbox
from .proposals import build_proposal_summary, write_proposal_file
from .store import Store
from .views import (
    TRANSITION_LIMIT,
    actionable_notifications,
    awaiting_acceptances,
    bounded_latest,
    collection,
    completion_id,
    event_counts,
    event_summaries,
    is_open_question,
    note_detail,
    note_summary,
    notification_counts,
    notification_detail,
    notification_selection,
    notification_summary,
    preview,
    request_content,
    request_counts,
    request_detail,
    request_ref,
    transition_summary,
)
from .visualizer import render_html, render_text_tree


class _ConfigCategoryAdapter:
    """Lightweight category validator backed by AncorConfig.categories."""

    def __init__(self, config: AncorConfig):
        self.config = config

    def alias_names(self) -> frozenset[str]:
        return frozenset(self.config.categories.keys())

    def validate(self, category: str | None) -> str | None:
        from .model_routing import CategoryError, normalize_category
        cat = normalize_category(category)
        if cat is None:
            return None
        names = self.alias_names()
        if not names:
            raise CategoryError(
                f'category {cat!r} requested but no categories are defined in ANCOR config')
        if cat not in names:
            raise CategoryError(
                f'unknown category {cat!r}; configured categories are {sorted(names)}')
        return cat


class AncorCore:
    """Confirmation-free, platform-neutral facade over ANCOR's SQLite substrate."""

    def __init__(
        self,
        config: AncorConfig | None = None,
        *,
        store: Store | None = None,
        category_router: Any = None,
        clock=time.time,
    ):
        self.config = config or load_config()
        self.clock = clock
        self.store = store or Store(self.config.store_path)
        self.category_router = (
            category_router if category_router is not None
            else (_ConfigCategoryAdapter(self.config) if self.config.categories else None)
        )
        self.goal_store = GoalStore(
            self.store,
            clock=clock,
            global_limits=self.config.global_limits or None,
            category_router=self.category_router,
        )
        self.judge_gate = JudgeGate(
            self.store,
            self.goal_store,
            max_rejects=self.config.max_judge_rejects,
            clock=clock,
        )
        self.memory = MemoryStore(
            self.config.effective_memory_dir(),
            stale_days=self.config.memory_stale_days,
        )

    def outbox(self, *, actor: str = 'root') -> NotificationOutbox:
        return NotificationOutbox(
            self.config.notifications_path,
            coordinator_profile=actor,
            target='ancor:outbox',
            clock=self.clock,
        )

    def _notifications(self) -> list[dict]:
        path = self.config.notifications_path
        if not path.exists():
            return []
        return NotificationOutbox.read_existing(path)

    def _record_response_event(self, row: dict) -> dict:
        from .responses import record_response_event
        return record_response_event(self.store, row)


    def _base_versions(self, request_id: str) -> dict[str, int]:
        req = self.store.get_request(request_id)
        return {
            'generation': req['generation'],
            'title_version': req['title_version'],
            'control_version': req['control_version'],
            'notes_version': req['notes_version'],
        }

    # --- Overview & Reads ---

    def overview(
        self,
        *,
        include_events: bool = True,
        include_closed_notifications: bool = False,
        notification_limit: int = 10,
        include_title: bool = True,
    ) -> dict:
        from .host import goal_summary
        data = self.store.snapshot()
        notification_rows = self._notifications()
        pending = data['pending_events']
        open_requests = [
            r for r in data['requests']
            if r['status'] in {'active', 'paused', 'pending'} or r.get('target_status') is not None
        ]
        active_goals = self.goal_store.list_goals(include_terminal=False)
        pending_coordination_ids = {row['id'] for row in self.store.pending_coordination()}
        pending_coordination = [
            request_ref(row, include_title=include_title) for row in data['requests']
            if row['id'] in pending_coordination_ids
        ]
        reviews = awaiting_acceptances(data['requests'], notification_rows, include_title=include_title)
        notification_source = (
            notification_rows if include_closed_notifications
            else actionable_notifications(notification_rows)
        )
        selected = notification_selection(notification_source, notification_limit)
        return {
            'requests': collection([request_ref(r, exact_via=True, include_title=include_title) for r in open_requests]),
            'active_goals': collection([goal_summary(g) for g in active_goals]),
            'resources': self.goal_store.total_active_usage(),
            'awaiting_acceptance': collection(reviews),
            'pending_coordination': collection(pending_coordination),
            'counts': {
                'requests': request_counts(data['requests']),
                'active_goals': len(active_goals),
                'pending_coordination': len(pending_coordination),
                'events': event_counts(pending),
                'notifications': notification_counts(notification_rows),
                'awaiting_acceptance': len(reviews),
            },
            'notifications': collection(
                [notification_summary(row, exact_via=True) for row in selected],
                total=len(notification_source),
            ),
            'pending_events': collection(
                event_summaries(pending, 100, exact_via=True) if include_events else [],
                total=len(pending),
            ),
        }

    def request_list(self, *, include_closed: bool = False) -> dict:
        data = self.store.snapshot()
        rows = data['requests']
        if not include_closed:
            rows = [
                r for r in rows
                if r['status'] in {'active', 'paused', 'pending', 'awaiting_acceptance'}
                or r.get('target_status') is not None
            ]
        return collection([request_ref(r) for r in rows])

    def request_get(
        self,
        request_id: str,
        *,
        include_content: bool = False,
        include_history: bool = False,
        include_events: bool = True,
        include_closed_notifications: bool = False,
        notification_limit: int = 10,
        before_id: int | None = None,
        include_title: bool = True,
    ) -> dict:
        from .host import goal_summary
        request_id = self.store.resolve_request_id(request_id)
        request = self.store.get_request(request_id)
        goals = self.goal_store.list_goals(request_id=request_id, include_terminal=True)
        verdicts = self.judge_gate.list_verdicts(request_id)
        notification_rows = self._notifications()
        relevant = [row for row in notification_rows if row.get('request_id') == request_id]
        eligible = relevant if include_closed_notifications else actionable_notifications(relevant)
        selected = notification_selection(eligible, notification_limit)
        content = request_content(
            self.store.content(request_id), request['brief'], expanded=include_content)
        grants = self.store.active_grants(request_id)
        result: dict[str, Any] = {
            'request': request_detail(request, include_text=False, include_audit=include_history, include_title=include_title),
            'content': content,
            'grants': (
                collection([{k: g[k] for k in ('id', 'action', 'target', 'scope')} for g in grants])
                if include_content else {'count': len(grants)}
            ),
            'goals': collection([goal_summary(g) for g in goals]),
            'judge_verdicts': collection(verdicts[-5:], total=len(verdicts)),
            'questions': collection([
                question_ref(q) for q in self.store.questions(request_id) if q['state'] == 'open'
            ]),
            'notifications': collection(
                [notification_summary(row, exact_via=True) for row in selected],
                total=len(eligible),
            ),
            'counts': {'notifications': notification_counts(relevant), 'goals': len(goals)},
        }
        transitions = self.store.request_transitions(request_id)
        if transitions:
            result['transitions'] = (
                bounded_latest([transition_summary(e) for e in transitions], TRANSITION_LIMIT, before_id=before_id)
                if include_history else {'count': len(transitions)}
            )
        if include_events:
            pending = self.store.pending_events()
            req_events = [e for e in pending if (e.get('payload') or {}).get('request_id') == request_id]
            result['pending_events'] = collection(
                event_summaries(req_events, 50, exact_via=True), total=len(req_events))
        return result

    @staticmethod
    def _clean_goal_view(goal: dict) -> dict:
        """Remove redundant raw JSON columns that are already decoded as structured fields."""
        return {
            k: v for k, v in goal.items()
            if k not in {'result_json', 'handoff_json', 'checklist_json'}
        }

    @staticmethod
    def _compact_active_goal(goal: dict) -> dict:
        obj_preview, obj_truncated = preview(goal.get('objective') or '', 240)
        item: dict[str, Any] = {
            'goal_id': goal['goal_id'],
            'parent_goal_id': goal['parent_goal_id'],
            'generation': goal['generation'],
            'status': goal['status'],
            'paused_by_ancestor': goal.get('paused_by_ancestor'),
            'objective_preview': obj_preview,
            'budget_limits': (goal.get('budget') or {}).get('limits') or {},
            'resource_usage': goal.get('resource_usage') or {},
            'needs_wake': goal.get('needs_wake'),
            'pid': goal.get('pid'),
            'updated_at': goal.get('updated_at'),
            'handoff': goal.get('handoff'),
            'exact_via': {'command': f"ancor core goal get {goal['goal_id']}"},
        }
        if obj_truncated:
            item['objective_truncated'] = True
        if goal.get('checklist'):
            item['checklist'] = goal['checklist']
        return item

    @staticmethod
    def _compact_terminal_goal(goal: dict) -> dict:
        obj_preview, _ = preview(goal.get('objective') or '', 140)
        item: dict[str, Any] = {
            'goal_id': goal['goal_id'],
            'parent_goal_id': goal['parent_goal_id'],
            'generation': goal['generation'],
            'status': goal['status'],
            'objective_preview': obj_preview,
            'updated_at': goal.get('updated_at'),
            'exact_via': {'command': f"ancor core goal get {goal['goal_id']}"},
        }
        result = goal.get('result')
        if isinstance(result, dict):
            summary = result.get('summary')
            if summary:
                summary_preview, summary_truncated = preview(str(summary), 240)
                item['result_summary'] = summary_preview
                if summary_truncated:
                    item['result_summary_truncated'] = True
            if result.get('open_issues'):
                item['open_issues_count'] = len(result['open_issues'])
            if result.get('artifacts'):
                item['artifacts_count'] = len(result['artifacts'])
        elif isinstance(goal.get('handoff'), dict) and goal['handoff'].get('next_step'):
            next_preview, _ = preview(str(goal['handoff']['next_step']), 160)
            item['handoff_next_step'] = next_preview
        return item

    def request_show(
        self,
        request_id: str,
        *,
        include_content: bool = False,
        include_history: bool = False,
        recent_goal_limit: int = 5,
        recent_notification_limit: int = 3,
        recent_note_limit: int = 3,
        include_events: bool = True,
        include_title: bool = True,
    ) -> dict:
        """Compact progress-oriented view of one request (avoids historical constraint bloat)."""
        request_id = self.store.resolve_request_id(request_id)
        request = self.store.get_request(request_id)
        goals = self.goal_store.list_goals(request_id=request_id, include_terminal=True)
        active_goals = [g for g in goals if g['status'] in ACTIVE_GOAL_STATUSES]
        terminal_goals = [g for g in goals if g['status'] not in ACTIVE_GOAL_STATUSES]
        terminal_goals.sort(
            key=lambda g: (float(g.get('updated_at') or g.get('created_at') or 0.0), g['goal_id']),
            reverse=True,
        )
        verdicts = self.judge_gate.list_verdicts(request_id)
        notification_rows = self._notifications()
        relevant = [row for row in notification_rows if row.get('request_id') == request_id]
        actionable = actionable_notifications(relevant)
        selected_actionable = notification_selection(actionable, 10)
        recent_notifs = notification_selection(relevant, max(0, int(recent_notification_limit)))
        notes_res = self.store.list_notes(
            request_id, limit=max(0, int(recent_note_limit)), include_deleted=False)
        recent_notes = notes_res['items']
        notes_total = notes_res['count']
        content = request_content(
            self.store.content(request_id), request['brief'], expanded=include_content)
        grants = self.store.active_grants(request_id)
        open_questions = [
            question_ref(q) for q in self.store.questions(request_id) if q['state'] == 'open'
        ]
        result: dict[str, Any] = {
            'request': request_detail(request, include_text=False, include_audit=include_history, include_title=include_title),
            'content': content,
            'grants': (
                collection([{k: g[k] for k in ('id', 'action', 'target', 'scope')} for g in grants])
                if include_content else {'count': len(grants)}
            ),
            'active_goals': collection([self._compact_active_goal(g) for g in active_goals]),
            'recent_goals': collection(
                [self._compact_terminal_goal(g) for g in terminal_goals[:max(0, int(recent_goal_limit))]],
                total=len(terminal_goals),
            ),
            'judge_verdicts': collection(verdicts[-3:], total=len(verdicts)),
            'questions': collection(open_questions),
            'notifications': collection(
                [notification_summary(row, exact_via=True) for row in selected_actionable],
                total=len(actionable),
            ),
            'recent_notifications': collection(
                [notification_summary(row, exact_via=True) for row in recent_notifs],
                total=len(relevant),
            ),
            'recent_notes': collection(
                [note_summary(n) for n in recent_notes],
                total=notes_total,
            ),
            'counts': {
                'goals': {
                    'total': len(goals),
                    'active': len(active_goals),
                    'terminal': len(terminal_goals),
                },
                'notifications': notification_counts(relevant),
                'open_questions': len(open_questions),
                'notes': notes_total,
            },
        }
        if include_history:
            transitions = self.store.request_transitions(request_id)
            if transitions:
                result['transitions'] = bounded_latest(
                    [transition_summary(e) for e in transitions], TRANSITION_LIMIT)
        if include_events:
            pending = self.store.pending_events()
            req_events = [e for e in pending if (e.get('payload') or {}).get('request_id') == request_id]
            result['pending_events'] = collection(
                event_summaries(req_events, 50, exact_via=True), total=len(req_events))
        return result

    def request_read(self, request_id: str, *, goal_id: str | None = None, include_title: bool = True) -> dict:
        if goal_id and goal_id != 'root':
            request_id = self.store.resolve_request_id(request_id)
            return self.goal_store.read_request_for_goal(goal_id, request_id)
        request_id = self.store.resolve_request_id(request_id)
        req = self.store.get_request(request_id)
        content = self.store.content(request_id)
        grants = self.store.active_grants(request_id)
        return {
            'request': request_detail(req, include_text=True, include_audit=False, include_title=include_title),
            'content': content,
            'grants': [{k: g[k] for k in ('id', 'action', 'target', 'scope')} for g in grants],
        }

    # --- Direct (confirmation-free) & Two-Phase Change Mutations ---

    def change_propose(
        self,
        *,
        operations: list[dict],
        input_text: str,
        request_id: str | None = None,
        base: dict | None = None,
        actor: str = 'ancor-core',
        source_kind: str = 'core_api',
        entry_point: str | None = None,
        materialize: bool = False,
        out_dir: str | Path | None = None,
    ) -> dict:
        if request_id:
            request_id = self.store.resolve_request_id(request_id)
        if request_id and base is None:
            base = self._base_versions(request_id)
        proposal = self.store.propose_change(
            request_id,
            operations,
            actor=actor,
            source={'kind': source_kind, 'human_identity': None, 'input': input_text,
                    **({'entry_point': entry_point} if entry_point else {})},
            base=base,
        )
        if materialize:
            return self._with_confirmation(proposal, out_dir=out_dir)
        return proposal

    def _resolve_change(self, value: str) -> str:
        """Resolve a full change ID or its frozen 12-character confirmation reference."""
        if not isinstance(value, str) or not value.strip():
            raise KeyError(value)
        identifier = value.strip()
        try:
            self.store.get_change(identifier)
            return identifier
        except KeyError:
            pass
        try:
            return self.store.change_by_reference(identifier)
        except ValueError:
            raise KeyError(identifier) from None

    def _change_title(self, change: dict) -> str:
        operations = change.get('operations') or []
        if operations and isinstance(operations[0], dict) and operations[0].get('op') == 'create':
            return str(operations[0].get('title') or '')
        request_id = change.get('request_id')
        if request_id:
            try:
                return str(self.store.get_request(request_id)['title'])
            except KeyError:
                pass
        return ''

    def _proposal_web_url(self, change: dict) -> str | None:
        base = (self.config.web.public_url or '').strip().rstrip('/')
        if not base:
            return None
        req_id = str(change.get('request_id') or '').strip()
        return f'{base}/?request={req_id}' if req_id else base

    def _signal_web_url(self, proposal_id: str) -> str | None:
        base = (self.config.web.public_url or '').strip().rstrip('/')
        if not base:
            return None
        return f'{base}/review/signals/{proposal_id}'

    @staticmethod
    def _signal_as_change(proposal: dict) -> dict:
        return {
            'id': proposal['id'],
            'signal_id': proposal['id'],
            'request_id': None,
            'operations': [{'op': 'signal'}],
            'source': {'kind': 'signal', 'source': proposal['source'], 'text': proposal['text']},
            'actor': proposal['source'],
            'created_at': proposal['created_at'],
            'committed_at': proposal.get('committed_at'),
            'confirmation_reference': proposal.get('confirmation_reference'),
        }

    def _with_signal_confirmation(
        self,
        proposal: dict,
        *,
        out_dir: str | Path | None = None,
        write: bool = True,
    ) -> dict:
        from .presentation import signal_confirmation

        change = self._signal_as_change(proposal)
        presentation = signal_confirmation(proposal)
        if write:
            confirmation = write_proposal_file(
                change,
                presentation,
                out_dir=out_dir,
                title='',
                web_url=self._signal_web_url(proposal['id']),
            )
        else:
            confirmation = {
                'reference': proposal['id'][:12],
                'title': '',
                'summary': build_proposal_summary(change, title=''),
            }
        return {**change, 'confirmation': confirmation}

    def _with_confirmation(
        self,
        change: dict,
        *,
        out_dir: str | Path | None = None,
        write: bool = True,
    ) -> dict:
        presentation = self.store.change_presentation_args(change['id'])
        title = self._change_title(change)
        if presentation is None:
            raise ValueError('change has no frozen confirmation presentation')
        if write:
            confirmation = write_proposal_file(
                change,
                presentation,
                out_dir=out_dir,
                title=title,
                web_url=self._proposal_web_url(change),
            )
        else:
            confirmation = {
                'reference': change['id'][:12],
                'title': title,
                'summary': build_proposal_summary(change, title=title),
            }
        return {**change, 'confirmation': confirmation}

    def proposal_view(self, change: dict) -> dict:
        """Compact proposal payload for agents: no full operations, no prose."""
        if 'confirmation' not in change:
            if change.get('signal_id'):
                proposal = self.store.get_signal_proposal(change['signal_id'])
                change = self._with_signal_confirmation(proposal, write=False)
            else:
                change = self._with_confirmation(change, write=False)
        operations = change.get('operations') or []
        kinds = sorted({str(op.get('op')) for op in operations if isinstance(op, dict)})
        status = 'committed' if change.get('committed_at') else 'awaiting_confirmation'
        view = {
            'status': status,
            'change_id': change['id'],
            'request_id': change.get('request_id'),
            'short_id': change['id'][:8],
            'summary': {
                'title': change.get('confirmation', {}).get('title') or self._change_title(change),
                'operation_count': len(operations),
                'kinds': kinds,
            },
            'confirmation': change.get('confirmation') or {},
        }
        if change.get('signal_id'):
            view['signal_id'] = change['signal_id']
        return view

    def change_materialize(
        self,
        reference: str,
        *,
        out_dir: str | Path | None = None,
    ) -> dict:
        try:
            cid = self._resolve_change(reference)
        except KeyError:
            proposal = self.store.get_signal_proposal(reference)
            return self._with_signal_confirmation(proposal, out_dir=out_dir, write=True)['confirmation']
        change = self.store.get_change(cid)
        presentation = self.store.change_presentation_args(cid)
        if presentation is None:
            raise ValueError('change has no frozen confirmation presentation')
        return write_proposal_file(
            change,
            presentation,
            out_dir=out_dir,
            title=self._change_title(change),
            web_url=self._proposal_web_url(change),
        )

    def change_commit(
        self,
        change_id: str,
        *,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        try:
            cid = self._resolve_change(change_id)
        except KeyError:
            return self.signal_commit(change_id, actor=actor, confirmation_ref=confirmation_ref)
        try:
            ref = self.store.change_presentation_reference(cid)
        except ValueError:
            # Legacy proposals predate frozen confirmation presentations.
            ref = cid[:12]
        provided = (confirmation_ref or '').strip()
        if provided and provided != ref:
            raise ValueError('confirmation reference does not match the proposal')
        res = self.store.commit_change(cid, ref)
        if self.config.notifications_path.exists():
            try:
                committed_ops = (self.store.get_change(cid).get('operations') or [])
                if any(op.get('op') in {'reply', 'resolve_question'} for op in committed_ops):
                    # Only the delivery owner may choose a target for a new question.
                    box = NotificationOutbox(self.config.notifications_path,
                                             coordinator_profile='root', clock=self.clock)
                    self.store.sync_questions(box)
            except Exception:
                pass
        req_id = res.get('request_id')
        if req_id:
            try:
                res = {**res, 'request': request_detail(self.store.get_request(req_id), include_text=False)}
            except KeyError:
                pass
        return {**res, 'confirmation_reference': ref, 'short_id': cid[:8]}

    def change_get(self, change_id: str) -> dict:
        try:
            return self.store.get_change(self._resolve_change(change_id))
        except KeyError:
            return self._signal_as_change(self.store.get_signal_proposal(change_id))


    def change_history(
        self,
        request_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
        include_notes: bool = False,
    ) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        return self.store.list_changes(request_id, before=before, limit=limit, include_notes=include_notes)

    def request_create(
        self,
        *,
        title: str,
        fields: dict[str, list[str]],
        priority: str | None = None,
        input_text: str | None = None,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        create_op: dict[str, Any] = {'op': 'create', 'title': title, 'fields': fields}
        if priority is not None:
            create_op['priority'] = priority
        proposal = self.change_propose(
            operations=[create_op],
            input_text=input_text or title,
            actor=actor,
        )
        return self.change_commit(proposal['id'], actor=actor, confirmation_ref=confirmation_ref)

    def request_rename(self, request_id: str, *, title: str) -> dict:
        """Directly update a request's display-only title without affecting runtime state."""
        res = self.store.rename_request(request_id, title)
        req = self.store.get_request(res['request_id'])
        return {**res, 'request': request_detail(req, include_text=False)}

    def request_priority(
        self,
        request_id: str,
        *,
        priority: str,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        return self.request_revise(
            request_id,
            operations=[{'op': 'priority', 'priority': priority}],
            input_text=f'priority:{priority}',
            actor=actor,
            confirmation_ref=confirmation_ref,
        )

    def request_revise(
        self,
        request_id: str,
        *,
        operations: list[dict],
        input_text: str,
        base: dict | None = None,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        proposal = self.change_propose(
            request_id=request_id,
            operations=operations,
            input_text=input_text,
            base=base,
            actor=actor,
        )
        return self.change_commit(proposal['id'], actor=actor, confirmation_ref=confirmation_ref)

    def request_pause(
        self,
        request_id: str,
        *,
        reason: str,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        return self.request_revise(
            request_id,
            operations=[{'op': 'pause', 'reason': reason}],
            input_text=reason,
            actor=actor,
            confirmation_ref=confirmation_ref,
        )

    def request_resume(
        self,
        request_id: str,
        *,
        reason: str,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        return self.request_revise(
            request_id,
            operations=[{'op': 'resume', 'reason': reason}],
            input_text=reason,
            actor=actor,
            confirmation_ref=confirmation_ref,
        )

    def request_cancel(
        self,
        request_id: str,
        *,
        reason: str = 'cancelled',
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        return self.request_revise(
            request_id,
            operations=[{'op': 'cancel', 'reason': reason}],
            input_text=reason,
            actor=actor,
            confirmation_ref=confirmation_ref,
        )

    def request_accept(
        self,
        request_id: str,
        *,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        verification = self.store.latest_verification(request_id)
        if verification is None:
            raise ValueError('verification required before acceptance')
        res = self.request_revise(
            request_id,
            operations=[{'op': 'accept', 'verification_id': verification['id']}],
            input_text='accept',
            actor=actor,
            confirmation_ref=confirmation_ref,
        )
        try:
            self.outbox().close_completions(
                request_id, closed_by=actor, reason='accepted_by_human')
        except Exception:
            pass
        return res

    def request_changes(
        self,
        request_id: str,
        *,
        feedback: str,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        res = self.request_revise(
            request_id,
            operations=[{'op': 'request_changes', 'feedback': feedback}],
            input_text=feedback,
            actor=actor,
            confirmation_ref=confirmation_ref,
        )
        try:
            self.outbox().close_completions(
                request_id, closed_by=actor, reason='changes_requested_by_human')
        except Exception:
            pass
        return res

    def request_advance(self, request_id: str) -> dict:
        # The committed target_status is already the durable execution intent.
        request_id = self.store.resolve_request_id(request_id)
        request = self.store.get_request(request_id)
        return {'request_id': request_id, 'status': request['status'],
                'target_status': request.get('target_status'),
                'outcome': 'queued' if request.get('target_status') else 'completed'}

    # --- Signals ---

    def signal_propose(
        self,
        text: str,
        *,
        actor: str = 'ancor-core',
        materialize: bool = False,
        out_dir: str | Path | None = None,
    ) -> dict:
        proposal = self.store.propose_signal(text, actor)
        if materialize:
            return self._with_signal_confirmation(proposal, out_dir=out_dir, write=True)
        return self._signal_as_change(proposal)

    def signal_commit(
        self,
        identifier: str,
        *,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        sid = self.store.resolve_signal_proposal_id(identifier)
        ref = sid[:12]
        provided = (confirmation_ref or '').strip()
        if provided and provided != ref:
            raise ValueError('confirmation reference does not match the proposal')
        event = self.store.confirm_signal(sid, ref)
        return {
            'status': 'committed',
            'signal_id': sid,
            'change_id': sid,
            'short_id': sid[:8],
            'confirmation_reference': ref,
            'event': event,
        }

    def signal_send(
        self,
        text: str,
        *,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        proposal = self.store.propose_signal(text, actor)
        ref = (confirmation_ref or '').strip() or str(proposal['id'])[:12]
        return self.store.confirm_signal(proposal['id'], ref)

    # --- Questions ---

    def question_list(
        self,
        *,
        request_id: str | None = None,
        include_closed: bool = False,
        limit: int = 50,
    ) -> dict:
        if request_id:
            request_id = self.store.resolve_request_id(request_id)
        rows = self.store.questions(request_id)
        if not include_closed:
            rows = [r for r in rows if r['state'] == 'open']
        return collection([question_ref(r) for r in rows[:limit]], total=len(rows))

    def question_get(self, question_id: str, *, request_id: str | None = None) -> dict:
        if request_id:
            request_id = self.store.resolve_request_id(request_id)
        for row in self.store.questions(request_id):
            if row['id'] == question_id:
                return row
        raise KeyError(question_id)

    def question_create(
        self,
        *,
        request_id: str,
        question_id: str,
        body: str,
        reason: str,
        point_ids: list[str] | None = None,
        actor: str = 'root',
    ) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        return self.store.create_question(
            request_id,
            identifier=question_id,
            body=body,
            reason=reason,
            point_ids=point_ids or [],
            actor=actor,
        )

    def question_answer(
        self,
        question_id: str,
        *,
        body: str,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        q = self.question_get(question_id)
        return self.request_revise(
            q['request_id'],
            operations=[{
                'op': 'reply',
                'question_id': question_id,
                'revision': q['revision'],
                'body': body,
            }],
            input_text=body,
            actor=actor,
            confirmation_ref=confirmation_ref,
        )

    def question_withdraw(self, question_id: str, *, reason: str, actor: str = 'root') -> dict:
        return self.store.withdraw_question(question_id, reason, actor)

    # --- Notes ---

    def note_list(self, request_id: str, *, limit: int = 50, include_deleted: bool = False) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        res = self.store.list_notes(request_id, limit=limit, include_deleted=include_deleted)
        return collection([note_summary(n) for n in res['items']], total=res['count'])

    def note_get(self, request_id: str, note_id: str) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        return note_detail(self.store.get_note(request_id, note_id))

    def note_history(self, request_id: str, note_id: str) -> dict:
        return self.store.note_history(request_id, note_id)

    def note_add(self, request_id: str, body: str, *, actor: str = 'root') -> dict:
        return note_detail(self.store.add_note(request_id, body, actor=actor))

    def note_update(
        self, request_id: str, note_id: str, body: str, *, expected_revision: int, actor: str = 'root'
    ) -> dict:
        return note_detail(
            self.store.update_note(request_id, note_id, body, expected_revision=expected_revision, actor=actor))

    def note_delete(
        self, request_id: str, note_id: str, *, expected_revision: int, actor: str = 'root'
    ) -> dict:
        return note_detail(
            self.store.delete_note(request_id, note_id, expected_revision=expected_revision, actor=actor))

    # --- Events ---

    def event_get(self, event_id: int) -> dict:
        retained = self.store.events_by_ids([event_id])
        if not retained:
            raise KeyError(event_id)
        return {'event': retained[0]}

    def event_ack(self, event_ids: list[int], *, reason: str | None = None) -> dict:
        if not isinstance(event_ids, list) or not event_ids or any(type(i) is not int or i < 1 for i in event_ids):
            raise ValueError('event_ids must contain positive integer IDs')
        retained = self.store.events_by_ids(event_ids)
        by_id = {e['id']: e for e in retained}
        missing = [i for i in event_ids if i not in by_id]
        if missing:
            return {
                'acked': [],
                'already_acked': [],
                'rejected': [{'id': i, 'reason': 'not_found'} for i in missing],
                'remaining_pending': len(self.store.pending_events()),
            }
        acked, already = [], []
        for i in dict.fromkeys(event_ids):
            (already if by_id[i]['acknowledged'] else acked).append(i)
        if acked:
            self.store.ack_events(acked)
        result: dict[str, Any] = {
            'acked': acked,
            'already_acked': already,
            'rejected': [],
            'remaining_pending': len(self.store.pending_events()),
        }
        if reason is not None:
            result['reason'] = reason
        if acked:
            from .host import find_stalled_active_requests
            stalled = find_stalled_active_requests(self.store, self.goal_store)
            if stalled:
                result['stalled_requests'] = [
                    {
                        **item,
                        'warning': 'Active request now has 0 active goals, 0 open questions, and 0 pending events; spawn next /goal, create a question, or submit delivery.',
                    }
                    for item in stalled
                ]
        return result

    # --- Goals & Resources ---

    def goal_list(
        self,
        *,
        request_id: str | None = None,
        parent_goal_id: str | None = None,
        status: str | None = None,
        include_terminal: bool = False,
    ) -> dict:
        if request_id:
            request_id = self.store.resolve_request_id(request_id)
        goals = self.goal_store.list_goals(
            request_id=request_id,
            parent_goal_id=parent_goal_id,
            status=status,
            include_terminal=include_terminal,
        )
        return collection([self._clean_goal_view(g) for g in goals])

    def goal_get(self, goal_id: str) -> dict:
        goal = self._clean_goal_view(self.goal_store.get_goal(goal_id))
        children = [
            self._clean_goal_view(g)
            for g in self.goal_store.list_goals(parent_goal_id=goal_id, include_terminal=True)
        ]
        return {
            'goal': goal,
            'children': collection(children),
            'subtree_active_usage': self.goal_store.subtree_active_usage(goal_id),
            'execution_control': self.goal_store.execution_stop_status(goal_id),
        }

    def goal_spawn(self, spec: dict | str, *, caller_goal_id: str = 'root') -> dict:
        return self.goal_store.spawn_goal(spec, caller_goal_id=caller_goal_id)

    def goal_signal(
        self,
        goal_id: str,
        kind: str,
        *,
        message: str | None = None,
        generation: int | None = None,
        caller_goal_id: str = 'root',
    ) -> dict:
        payload: dict[str, Any] = {}
        if message is not None:
            payload['message'] = message
        if generation is not None:
            payload['generation'] = generation
        return self.goal_store.signal_goal(goal_id, kind, payload, caller_goal_id=caller_goal_id)

    def goal_pause(self, goal_id: str, *, mode: str = 'drain', caller_goal_id: str = 'root') -> dict:
        return self.goal_store.pause_goal(
            goal_id, mode=mode, caller_goal_id=caller_goal_id)

    def goal_resume(self, goal_id: str, *, caller_goal_id: str = 'root') -> dict:
        return self.goal_store.resume_goal(goal_id, caller_goal_id=caller_goal_id)

    def goal_stop(self, goal_id: str, *, reason: str = 'stopped', caller_goal_id: str = 'root') -> dict:
        return self.goal_store.stop_goal(
            goal_id, reason=reason, caller_goal_id=caller_goal_id)

    def goal_wait(
        self,
        goal_id: str,
        *,
        wake_after_seconds: float | None = None,
        wake_at: float | None = None,
        watch_path: str | None = None,
        reason: str = '',
        handoff: dict | None = None,
        checklist: list[dict] | None = None,
        usage: dict | None = None,
    ) -> dict:
        return self.goal_store.wait_goal(
            goal_id,
            wake_after_seconds=wake_after_seconds,
            wake_at=wake_at,
            watch_path=watch_path,
            reason=reason,
            handoff=handoff,
            checklist=checklist,
            usage=usage,
        )

    def goal_handoff(
        self,
        goal_id: str,
        *,
        handoff: dict,
        checklist: list[dict] | None = None,
        usage: dict | None = None,
    ) -> dict:
        return self.goal_store.handoff_goal(
            goal_id,
            handoff=handoff,
            checklist=checklist,
            usage=usage,
            max_shifts_per_goal=self.config.max_shifts_per_goal,
        )

    def goal_shifts(self, goal_id: str) -> dict:
        shifts = self.goal_store.list_shifts(goal_id)
        return collection(shifts)

    def goal_update_budget(
        self,
        goal_id: str,
        budget: dict,
        *,
        reason: str | None = None,
        caller_goal_id: str = 'root',
    ) -> dict:
        return self.goal_store.update_goal_budget(
            goal_id, budget, caller_goal_id=caller_goal_id, reason=reason)

    def goal_report(self, goal_id: str, payload: dict) -> dict:
        try:
            return self.goal_store.report_result(goal_id, {'goal_id': goal_id, **payload})
        except RuntimeError as exc:
            if 'is already terminal' in str(exc):
                existing = self.goal_store.get_goal(goal_id)
                return {
                    'goal_id': goal_id,
                    'already_terminal': True,
                    'status': existing['status'],
                    'result': existing.get('result'),
                }
            raise

    def cluster_status(self) -> dict:
        return self.goal_store.total_active_usage()

    # --- Delivery & Judge ---

    def delivery_submit(
        self,
        request_id: str,
        *,
        summary: str,
        artifacts: list[dict],
        eval_evidence: str | None = None,
    ) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        packet = self.judge_gate.build_judge_packet(
            request_id,
            summary=summary,
            artifacts=artifacts,
            eval_evidence=eval_evidence,
        )
        event = self.store.add_event('delivery.submitted', {
            'request_id': request_id,
            'generation': packet['request']['generation'],
            'summary': summary,
            'artifacts': artifacts,
            'judge_packet': packet,
        })
        return {'status': 'submitted_to_judge', 'event_id': event['id'], 'judge_packet': packet}

    def judge_verdict(
        self,
        *,
        request_id: str,
        delivery_event_id: int | None,
        generation: int,
        decision: str,
        summary: str,
        evidence: dict | None = None,
        feedback: list[str] | None = None,
        artifacts: list[dict] | None = None,
        actor: str = 'ancor-judge',
        runtime: list[dict] | None = None,
    ) -> dict:
        request_id = self.store.resolve_request_id(request_id)
        return self.judge_gate.apply_verdict(
            request_id,
            delivery_event_id=delivery_event_id,
            generation=generation,
            decision=decision,
            summary=summary,
            evidence=evidence,
            feedback=feedback,
            artifacts=artifacts,
            actor=actor,
            runtime=runtime,
        )

    # --- Notifications ---

    def notification_list(
        self,
        *,
        notification_id: str | None = None,
        request_id: str | None = None,
        state: str | None = None,
        open_only: bool = False,
        limit: int = 50,
    ) -> dict:
        if request_id:
            request_id = self.store.resolve_request_id(request_id)
        rows = self._notifications()
        real_open_ids = {
            row['id'] for row in rows
            if row.get('kind') == 'completion' and row.get('closed_at') is None
        }
        # Completion notices are optional transport records.  A request can be
        # awaiting acceptance even when no completion row was enqueued, so the
        # read surface derives an actionable completion entry from request state.
        derived = [
            {
                'id': item['notice_id'],
                'kind': 'completion',
                'state': 'awaiting_acceptance',
                'derived': True,
                'request_id': item['id'],
                'request_title': item['title'],
                'message_preview': item.get('result_preview'),
                'queued_at': item.get('completed_at'),
                'verification_id': item.get('verification_id'),
                'notice_present': False,
                'accept_via': item.get('accept_via'),
                'request_changes_via': item.get('request_changes_via'),
                'read_via': item.get('read_via'),
            }
            for item in awaiting_acceptances(self.store.list_requests_raw(), rows)
            if item['notice_id'] not in real_open_ids
        ]
        derived_ids = {item['id'] for item in derived}
        rows = [row for row in rows if row['id'] not in derived_ids]
        combined: list[dict[str, Any]] = [*derived, *rows]
        if notification_id:
            combined = [row for row in combined if row['id'] == notification_id]
            if not combined:
                raise KeyError(notification_id)
        if state:
            combined = [row for row in combined if row['state'] == state]
        if request_id:
            combined = [row for row in combined if row.get('request_id') == request_id]
        if open_only:
            combined = [row for row in combined if not row.get('derived') and is_open_question(row)]
        total = len(combined)
        if notification_id:
            page = combined
        else:
            derived_page = [row for row in combined if row.get('derived')][:limit]
            real_page = [row for row in combined if not row.get('derived')]
            real_page = real_page[-max(0, limit - len(derived_page)):]
            page = [*derived_page, *real_page]
        items = (
            [row if row.get('derived') else notification_detail(row) for row in page]
            if notification_id
            else [row if row.get('derived') else notification_summary(row) for row in page]
        )
        return {'notifications': collection(items, total=total)}

    def notification_send_completion(
        self,
        *,
        notification_id: str,
        request_id: str,
        message: str,
        actor: str = 'root',
    ) -> dict:
        req = self.store.get_request(request_id)
        if req['status'] != 'awaiting_acceptance':
            raise ValueError('completion requires a request awaiting human acceptance')
        if notification_id != completion_id(req):
            raise ValueError('completion id must be ' + completion_id(req))
        if len(message) > COMPLETION_MAX_CHARS:
            raise ValueError(f'completion message exceeds {COMPLETION_MAX_CHARS} characters')
        box = self.outbox(actor=actor)
        box.enqueue(notification_id, 'completion', message, actor=actor, request_id=request_id)
        return notification_detail(box.get(notification_id))

    def notification_respond(
        self,
        notification_id: str,
        *,
        answer: str,
        actor: str = 'ancor-core',
        confirmation_ref: str | None = None,
    ) -> dict:
        question = self.question_get(notification_id)
        box = self.outbox()
        try:
            existing = box.get(notification_id)
        except KeyError:
            existing = None
        if existing and existing.get('answer') is not None:
            if existing['answer'] != answer:
                raise ValueError('question already answered')
            return {'notification': notification_detail(existing),
                    'event': self._record_response_event(existing), 'confirmed': True}
        replies = question.get('replies') or []
        if replies and replies[-1]['body'] == answer:
            ref = self.store.get_change(replies[-1]['change_id'])['confirmation_reference']
        else:
            proposal = self.change_propose(
                request_id=question['request_id'],
                operations=[{'op': 'reply', 'question_id': question['id'],
                             'revision': question['revision'], 'body': answer}],
                input_text=answer, actor=actor,
            )
            ref = self.change_commit(proposal['id'], actor=actor)['confirmation_reference']
        # The notification owner projects this reply with its own destination.
        # A reply must not create an outbox row with another entry's target.
        if existing is None:
            return {'question': self.question_get(notification_id), 'confirmed': True}
        row = box.respond(notification_id, answer, ref)
        event = self._record_response_event(row)
        return {'notification': notification_detail(row), 'event': event, 'confirmed': True}

    # --- Visualize ---

    def visualize(self, *, request_id: str | None = None, output_path: str | None = None) -> dict:
        tree_text = render_text_tree(self.store.path, request_id=request_id)
        out: dict[str, Any] = {'tree': tree_text}
        if output_path:
            target = Path(output_path).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(render_html(self.store.path, request_id=request_id), encoding='utf-8')
            out['html_path'] = str(target)
        return out

    # --- Memory ---

    def memory_index(
        self,
        *,
        role: str = 'human',
        scope: str | None = None,
        category: str | None = None,
    ) -> dict:
        items = self.memory.list_index(role=role, scope=scope, category=category)
        return {
            'memory_dir': str(self.memory.root),
            'items': items,
            'count': len(items),
            'index_markdown': self.memory.render_index_markdown(role=role),
        }

    def memory_read(self, path: str, *, role: str = 'human') -> dict:
        return self.memory.read(path, role=role)

    def memory_search(self, query: str, *, role: str = 'human', limit: int = 10) -> dict:
        hits = self.memory.search(query, role=role, limit=limit)
        return {'query': query, 'items': hits, 'count': len(hits)}

    def memory_write(
        self,
        path: str,
        content: str,
        *,
        role: str = 'human',
        expected_hash: str | None = None,
        scope: str | None = None,
        summary: str | None = None,
        verified_at: str | None = None,
        owner: str | None = None,
        supersedes: list[str] | None = None,
    ) -> dict:
        return self.memory.write(
            path,
            content,
            role=role,
            expected_hash=expected_hash,
            scope=scope,
            summary=summary,
            verified_at=verified_at,
            owner=owner,
            supersedes=supersedes,
        )

    def memory_archive(
        self,
        paths: str | list[str],
        *,
        role: str = 'human',
        reason: str | None = None,
        superseded_by: str | None = None,
    ) -> dict:
        return self.memory.archive(
            paths,
            role=role,
            reason=reason,
            superseded_by=superseded_by,
        )

    def memory_prompt_context(self, *, role: str = 'goal', hostname: str | None = None) -> str:
        return self.memory.build_prompt_context(role=role, hostname=hostname)
