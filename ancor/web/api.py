"""Interactive ANCOR Web Workbench FastAPI router (mounted under /api/web)."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..backends import BackendRegistry
from ..config import AncorConfig, _parse_categories, save_categories, save_web_active_preset
from ..core_api import AncorCore
from ..daemon import daemon_status
from ..notifiers.dispatcher import delivery_health
from ..request_contract import DEFAULT_PRIORITY, FIELDS, LABELS, PRIORITIES, PRIORITY_LABELS, normalize_priority
from ..views import actionable_notifications, notification_detail, request_detail
from ..visualizer import judge_shares_model
from .chat_relay import ChatRelay, list_backend_models, list_harnesses
from .chat_store import ChatStore
from .session_pool import SessionPool


# --- Request Bodies ---

class ProposeChangeBody(BaseModel):
    request_id: str | None = None
    operations: list[dict[str, Any]]
    input: str = Field(default='web ui change', min_length=1)
    base: dict[str, int] | None = None


class CommitChangeBody(BaseModel):
    override_operations: list[dict[str, Any]] | None = None
    input: str | None = None


class RespondNotificationBody(BaseModel):
    answer: str = Field(min_length=1)


class SendSignalBody(BaseModel):
    text: str = Field(min_length=1)


class SetInboxDimmedBody(BaseModel):
    key: str = Field(min_length=1, max_length=300)
    dimmed: bool = True


class RequestGroupBody(BaseModel):
    id: str
    name: str
    collapsed: bool = False
    requestIds: list[str] = Field(default_factory=list)


class RequestOrganizationBody(BaseModel):
    groups: list[RequestGroupBody] = Field(default_factory=list)
    ungroupedOrder: list[str] = Field(default_factory=list)
    ungroupedCollapsed: bool = False


class RenameRequestBody(BaseModel):
    title: str = Field(min_length=1)


class CreateThreadBody(BaseModel):
    thread_id: str | None = None
    scope_key: str | None = None
    kind: str = 'global'
    title: str = 'AI 对话'
    subtitle: str = ''
    request_id: str | None = None
    question_id: str | None = None
    harness_preset_id: str | None = None
    mode: str | None = None
    cwd: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    force_new: bool = False


class UpdateThreadBody(BaseModel):
    mode: str | None = None
    cwd: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None


class UploadAttachmentBody(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    mime: str = Field(default='application/octet-stream', max_length=128)
    data_base64: str = Field(min_length=1)


class SendMessageBody(BaseModel):
    content: str = Field(default='')
    preset_id: str | None = None
    client_message_id: str = Field(min_length=1, max_length=128)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    model: str | None = None
    reasoning_effort: str | None = None


class SetActiveHarnessBody(BaseModel):
    preset_id: str = Field(min_length=1)


class CategoryRouteTargetBody(BaseModel):
    backend: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)


class CategoryEntryBody(BaseModel):
    backend: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    fallbacks: list[CategoryRouteTargetBody] = Field(default_factory=list)


class UpdateCategoriesBody(BaseModel):
    categories: dict[str, CategoryEntryBody] = Field(default_factory=dict)


class WriteMemoryBody(BaseModel):
    path: str = Field(min_length=1)
    content: str = Field(min_length=1)
    expected_hash: str | None = None
    scope: str | None = None
    summary: str | None = None
    verified_at: str | None = None


# --- Helpers ---

def _sse(payload: dict[str, Any]) -> str:
    return f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=f'not found: {exc}')
    if isinstance(exc, RuntimeError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def _file_fingerprint(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _enrich_proposal(core: AncorCore, change_row: dict[str, Any]) -> dict[str, Any]:
    ops = change_row.get('operations') or []
    rid = change_row.get('request_id')
    creating = bool(ops and ops[0].get('op') == 'create')
    req_title = ops[0].get('title', '新需求') if creating else ''
    req_priority = normalize_priority(ops[0].get('priority'), default=DEFAULT_PRIORITY) if creating else DEFAULT_PRIORITY
    req_row = None
    if not creating and rid:
        try:
            req_row = core.store.get_request(rid)
            req_title = req_row.get('title', '')
            req_priority = normalize_priority(req_row.get('priority'), default=DEFAULT_PRIORITY)
        except KeyError:
            req_row = None

    # Fetch referenced points and questions for rich diff display
    enriched_ops: list[dict[str, Any]] = []
    with core.store._transaction() as db:
        for op in ops:
            kind = op.get('op')
            item = dict(op)
            if kind == 'priority' and req_row is not None:
                item['old_priority'] = req_priority
            elif kind in {'replace', 'invalidate'} and op.get('version_id'):
                pt = db.execute(
                    'SELECT field, body, revision FROM point_versions WHERE version_id=?',
                    (op['version_id'],),
                ).fetchone()
                if pt:
                    item['old_field'] = pt['field']
                    item['old_body'] = pt['body']
                    item['old_revision'] = pt['revision']
                    item.setdefault('field', pt['field'])
            elif kind in {'reply', 'resolve_question'} and op.get('question_id'):
                q = db.execute(
                    'SELECT body, reason, state FROM questions WHERE id=?',
                    (op['question_id'],),
                ).fetchone()
                if q:
                    item['question_body'] = q['body']
                    item['question_reason'] = q['reason']
            enriched_ops.append(item)

    kind = 'create' if creating else (ops[0].get('op', 'revise') if len(ops) == 1 else 'revise')
    return {
        'id': change_row['id'],
        'request_id': rid,
        'request_title': req_title,
        'request_priority': req_priority,
        'kind': kind,
        'actor': change_row.get('actor') or 'web-interactor',
        'base': change_row.get('base') or {},
        'operations': ops,
        'enriched_operations': enriched_ops,
        'created_at': change_row.get('created_at'),
        'committed_at': change_row.get('committed_at'),
        'status': 'committed' if change_row.get('committed_at') else 'pending',
    }


def _list_uncommitted_proposals(core: AncorCore, request_id: str | None = None) -> list[dict[str, Any]]:
    with core.store.readonly_session() as db:
        if request_id:
            rows = db.execute(
                'SELECT id FROM changes WHERE request_id=? AND committed_at IS NULL ORDER BY created_at DESC',
                (request_id,),
            ).fetchall()
        else:
            rows = db.execute(
                'SELECT id FROM changes WHERE committed_at IS NULL ORDER BY created_at DESC LIMIT 50',
            ).fetchall()
        raw = [core.store._change(db, r['id']) for r in rows]
    return [_enrich_proposal(core, c) for c in raw]


def _human_progress_summary(req: dict[str, Any], goals: list[dict[str, Any]], open_qs: list[dict[str, Any]], verdicts: list[dict[str, Any]]) -> str:
    st = req.get('status')
    if st == 'accepted':
        return '已完成最终验收并结项。'
    if st == 'cancelled':
        return '该需求已取消。'
    if st == 'paused':
        return '已暂停推进，随时可恢复。'
    if st == 'awaiting_acceptance':
        if verdicts:
            return verdicts[0].get('summary') or '交付已就绪，等待你的最终验收。'
        return '交付已就绪，等待你的最终验收。'
    if open_qs:
        return f'当前有 {len(open_qs)} 个问题需要你确认，回复后将继续推进。'
    running = [g for g in goals if g.get('status') == 'running']
    waiting = [g for g in goals if g.get('status') == 'waiting_external']
    completed = [g for g in goals if g.get('status') == 'completed']
    if running:
        return f'正在推进中：{running[0]["objective"]}（已完成 {len(completed)} 项子步骤）。'
    if waiting:
        return f'等待外部条件：{waiting[0]["objective"]}。'
    if completed:
        return f'已完成 {len(completed)} 项子步骤，等待下一步汇总或核验。'
    return '需求已锚定，等待调度安排执行。'


_TEXT_ARTIFACT_SUFFIXES = {'.md', '.txt', '.csv', '.json', '.yaml', '.yml', '.log', '.py', '.js', '.ts', '.html', '.svg'}


def _request_artifacts(req: dict, goals: list[dict], verdicts: list[dict], *, store=None) -> list[dict]:
    """Collect current-generation deliverables, including files omitted by Judge."""
    artifacts: dict[str, dict] = {}
    sources = [v.get('artifacts') or [] for v in verdicts if v.get('generation') == req['generation']]
    if store is not None:
        with store._readonly() as db:
            rows = db.execute(
                "SELECT payload FROM events WHERE kind='delivery.submitted' "
                "AND json_extract(payload, '$.request_id')=? ORDER BY id DESC", (req['id'],),
            ).fetchall()
        for row in rows:
            delivery = json.loads(row['payload'])
            if delivery.get('generation') == req['generation']:
                sources.append(delivery.get('artifacts') or [])
                break
    sources.extend((g.get('result') or {}).get('artifacts') or [] for g in goals
                   if g.get('generation') == req['generation'] and g.get('status') == 'completed')
    for source in sources:
        for item in source:
            if not isinstance(item, dict) or not isinstance(item.get('path'), str) or not item['path']:
                continue
            path = item['path']
            if path in artifacts:
                continue
            file = Path(path)
            artifacts[path] = {
                'path': path, 'desc': item.get('desc') or file.name,
                'available': file.is_absolute() and file.is_file(),
                'previewable': file.suffix.lower() in _TEXT_ARTIFACT_SUFFIXES,
            }
    return list(artifacts.values())


def _load_waits_by_goal(core: AncorCore) -> dict[str, dict[str, Any]]:
    with core.store._readonly() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_waits'").fetchone():
            return {}
        return {
            r['goal_id']: dict(r)
            for r in db.execute('SELECT goal_id, wake_at, watch_path, reason, created_at FROM goal_waits')
        }


def _load_shifts_by_goal(core: AncorCore, goal_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    if not goal_ids:
        return {}
    out: dict[str, list[dict[str, Any]]] = {gid: [] for gid in goal_ids}
    with core.store._readonly() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_shifts'").fetchone():
            return out
        placeholders = ','.join('?' for _ in goal_ids)
        rows = db.execute(
            f'SELECT * FROM goal_shifts WHERE goal_id IN ({placeholders}) ORDER BY shift_seq, id',
            tuple(goal_ids),
        ).fetchall()
        for r in rows:
            d = dict(r)
            for col in ('backend_args', 'observed_models'):
                if isinstance(d.get(col), str):
                    d[col] = json.loads(d[col])
            d['reused_session'] = bool(d.get('reused_session'))
            if isinstance(d.get('handoff_snapshot'), str):
                d['handoff_snapshot'] = json.loads(d['handoff_snapshot'])
            d.pop('session_id', None)
            out.setdefault(d['goal_id'], []).append(d)
    return out


def create_web_router(
    config: AncorConfig,
    *,
    core: AncorCore | None = None,
    chat_store: ChatStore | None = None,
    chat_relay: ChatRelay | None = None,
    mcp_url: str | None = None,
    session_pool: SessionPool | None = None,
    shutdown_event: asyncio.Event | None = None,
) -> APIRouter:
    ancor_core = core or AncorCore(config)
    cstore = chat_store or ChatStore(config.runtime_dir / 'web_chat.db')
    registry = BackendRegistry.from_config(config)
    pool = session_pool or SessionPool()
    relay = chat_relay or ChatRelay(
        config, cstore, registry=registry, mcp_url=mcp_url, session_pool=pool,
    )

    router = APIRouter()
    active_preset_ref = [config.web.active_preset]
    categories_ref = [dict(config.categories)]

    def _serialize_categories(cats: dict) -> dict[str, dict[str, Any]]:
        return {
            name: {
                'backend': c.backend,
                'args': list(c.args),
                'fallbacks': [{'backend': fb.backend, 'args': list(fb.args)} for fb in c.fallbacks],
            }
            for name, c in cats.items()
        }

    def _effective_default_harness_id(harnesses: list[dict[str, Any]]) -> str:
        saved = active_preset_ref[0]
        if saved and any(h['id'] == saved and h.get('available') for h in harnesses):
            return saved
        return harnesses[0]['id'] if harnesses else 'config-default'

    def _build_inbox(*, all_reqs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        # Temporarily hide uncommitted proposals from inbox until proposal cleanup/expiry is implemented.
        proposals: list[dict[str, Any]] = []
        if all_reqs is None:
            all_reqs = ancor_core.store.list_requests_raw()
        req_by_id = {r['id']: r for r in all_reqs}
        # Paused requests are intentionally parked: their open questions and
        # notifications stay out of the human inbox until the user resumes them.
        paused_ids = {r['id'] for r in all_reqs if r['status'] == 'paused'}

        all_questions = ancor_core.store.questions()
        open_questions = []
        for q in all_questions:
            if q['state'] == 'open' and q['request_id'] not in paused_ids:
                req = req_by_id.get(q['request_id'])
                open_questions.append({
                    **q,
                    'request_title': req['title'] if req else '',
                    'request_priority': (req.get('priority') or 'medium') if req else 'medium',
                })

        acceptances = []
        for r in all_reqs:
            if r['status'] == 'awaiting_acceptance':
                verdicts = list(reversed(ancor_core.judge_gate.list_verdicts(r['id'])))
                goals = ancor_core.goal_store.list_goals(request_id=r['id'], include_terminal=True)
                latest = verdicts[0] if verdicts else None
                if latest is not None:
                    latest = {**latest, 'shared_models': judge_shares_model(latest, goals)}
                acceptances.append({
                    'request': request_detail(r, include_text=False),
                    'latest_verdict': latest,
                    'artifacts': _request_artifacts(r, goals, verdicts, store=ancor_core.store),
                })

        known_q_ids = {q['id'] for q in all_questions}
        notifs = [
            {
                **notification_detail(n),
                'request_priority': (
                    (req_by_id[n['request_id']].get('priority') or 'medium')
                    if n.get('request_id') in req_by_id else 'medium'
                ),
            }
            for n in actionable_notifications(ancor_core._notifications())
            if n['kind'] == 'question' and n['id'] not in known_q_ids
            and n.get('request_id') not in paused_ids
        ]

        total = len(proposals) + len(open_questions) + len(acceptances) + len(notifs)
        return {
            'proposals': proposals,
            'questions': open_questions,
            'acceptances': acceptances,
            'notifications': notifs,
            'total': total,
            'dimmed': ancor_core.store.list_dimmed_inbox(),
        }

    # --- Bootstrap & Live Sync ---

    @router.get('/health')
    def runtime_health():
        # Independent of requests.db, including during an exclusive lock.
        status = daemon_status(config)
        return {'daemon': {key: status.get(key) for key in (
            'health', 'pid', 'supervisor_pid', 'last_scan_at', 'scan_age_seconds', 'stale_after_seconds',
        )}, 'notifications': delivery_health(config)}

    @router.get('/bootstrap')
    def bootstrap():
        all_reqs = ancor_core.store.list_requests_raw()
        inbox = _build_inbox(all_reqs=all_reqs)
        harnesses = [h.to_dict() for h in list_harnesses(config, registry)]
        active_count = sum(1 for r in all_reqs if r['status'] in {'active', 'awaiting_acceptance', 'paused'})
        return {
            'entry_point': {'id': 'web', 'mode': 'managed', 'confirmation': 'web'},
            'inbox_count': inbox['total'],
            'active_requests_count': active_count,
            'harnesses': harnesses,
            'default_harness_id': _effective_default_harness_id(harnesses),
            'daemon': daemon_status(config),
            'resources': ancor_core.cluster_status(),
            'field_labels': LABELS,
            'field_order': list(FIELDS),
            'priorities': list(PRIORITIES),
            'priority_labels': PRIORITY_LABELS,
        }

    @router.get('/stream')
    async def event_stream():
        async def gen():
            db_path = config.store_path
            wal_path = Path(str(db_path) + '-wal')
            notif_path = config.notifications_path
            last_fp = (
                _file_fingerprint(db_path),
                _file_fingerprint(wal_path),
                _file_fingerprint(notif_path),
            )
            yield _sse({'type': 'connected', 'ts': time.time()})
            ticks = 0
            while not (shutdown_event and shutdown_event.is_set()):
                if shutdown_event is not None:
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=1.2)
                        break
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(1.2)
                ticks += 1
                fp = (
                    _file_fingerprint(db_path),
                    _file_fingerprint(wal_path),
                    _file_fingerprint(notif_path),
                )
                if fp != last_fp:
                    last_fp = fp
                    yield _sse({'type': 'refresh', 'ts': time.time()})
                elif ticks % 12 == 0:
                    yield ': keepalive\n\n'

        return StreamingResponse(
            gen(),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )

    # --- Inbox & Requests ---

    @router.get('/inbox')
    def inbox():
        return _build_inbox()

    @router.get('/inbox/dimmed')
    def inbox_dimmed():
        return {'items': ancor_core.store.list_dimmed_inbox()}

    @router.post('/inbox/dimmed')
    def set_inbox_dimmed(body: SetInboxDimmedBody):
        try:
            items = ancor_core.store.set_inbox_dimmed(body.key, body.dimmed)
        except Exception as exc:
            raise _http_error(exc)
        return {'items': items}

    @router.get('/requests/organization')
    def get_request_organization():
        saved = ancor_core.store.get_ui_state('request_organization')
        if not isinstance(saved, dict):
            return {'groups': [], 'ungroupedOrder': [], 'ungroupedCollapsed': False}
        return {
            'groups': saved.get('groups', []),
            'ungroupedOrder': saved.get('ungroupedOrder', []),
            'ungroupedCollapsed': bool(saved.get('ungroupedCollapsed', False)),
        }

    @router.put('/requests/organization')
    def put_request_organization(body: RequestOrganizationBody):
        payload = body.model_dump()
        ancor_core.store.set_ui_state('request_organization', payload)
        return payload

    def _sum_goal_resources(goals_list: list[dict[str, Any]], by_goal: dict[str, dict[str, float]]) -> tuple[dict[str, float], list[dict[str, Any]]]:
        totals: dict[str, float] = {}
        goal_items: list[dict[str, Any]] = []
        for g in goals_list:
            gid = g.get('goal_id')
            if not gid:
                continue
            usage = by_goal.get(gid) or {}
            clean = {k: float(v) for k, v in usage.items() if isinstance(v, (int, float)) and float(v) > 0}
            if clean:
                goal_items.append({'goal_id': gid, 'usage': clean})
                for k, v in clean.items():
                    totals[k] = round(totals.get(k, 0.0) + v, 4)
        return totals, goal_items

    @router.get('/requests')
    def list_requests(include_closed: bool = Query(default=True)):
        with ancor_core.store.readonly_session():
            rows = ancor_core.store.list_requests_raw()
            all_goals = ancor_core.goal_store.list_goals(include_terminal=True)
            goals_by_req: dict[str, list[dict[str, Any]]] = {}
            for g in all_goals:
                goals_by_req.setdefault(g['request_id'], []).append(g)
            all_qs = ancor_core.store.questions()
            qs_by_req: dict[str, list[dict[str, Any]]] = {}
            for q in all_qs:
                if q['state'] == 'open':
                    qs_by_req.setdefault(q['request_id'], []).append(q)
            verdicts_by_req = ancor_core.judge_gate.list_all_verdicts_by_request()
            cluster = ancor_core.cluster_status()
            by_goal = cluster.get('by_goal') or {}

        items = []
        for r in reversed(rows):
            is_terminal = r['status'] in {'accepted', 'cancelled', 'invalidated'}
            if not include_closed and is_terminal:
                continue
            r_goals = goals_by_req.get(r['id'], [])
            r_qs = qs_by_req.get(r['id'], [])
            verdicts = list(reversed(verdicts_by_req.get(r['id'], [])))
            req_usage, _ = _sum_goal_resources(r_goals, by_goal)
            items.append({
                **request_detail(r, include_text=False),
                'open_questions_count': len(r_qs),
                'goals_count': len(r_goals),
                'running_goals_count': sum(1 for g in r_goals if g['status'] == 'running'),
                'resource_usage': req_usage,
                'progress_summary': _human_progress_summary(r, r_goals, r_qs, verdicts),
            })
        return {'items': items, 'count': len(items), 'resources': cluster}

    @router.get('/requests/{request_id}')
    def get_request(request_id: str):
        with ancor_core.store.readonly_session():
            try:
                req = ancor_core.store.get_request(request_id)
            except KeyError as exc:
                raise _http_error(exc)
            content = ancor_core.store.content(request_id)
            grants = ancor_core.store.active_grants(request_id)
            goals = ancor_core.goal_store.list_goals(request_id=request_id, include_terminal=True)
            waits = _load_waits_by_goal(ancor_core)
            shifts_by_goal = _load_shifts_by_goal(ancor_core, [g['goal_id'] for g in goals])
            by_goal = {
                g['goal_id']: (g.get('resource_usage') or {})
                for g in goals
                if g.get('status') in {'pending', 'running', 'waiting_external', 'paused'}
            }
            req_usage, _ = _sum_goal_resources(goals, by_goal)
            safe_goals = []
            for g in goals:
                item = dict(g)
                item.pop('session_id', None)
                item['wait'] = waits.get(g['goal_id'])
                item['shifts'] = shifts_by_goal.get(g['goal_id'], [])
                item['resource_usage'] = {
                    k: float(v) for k, v in (by_goal.get(g['goal_id']) or {}).items()
                    if isinstance(v, (int, float)) and float(v) > 0
                }
                safe_goals.append(item)

            verdicts = list(reversed(ancor_core.judge_gate.list_verdicts(request_id)))
            for v in verdicts:
                v['shared_models'] = judge_shares_model(v, safe_goals)
            questions = ancor_core.store.questions(request_id)
            open_qs = [q for q in questions if q['state'] == 'open']
            notes = ancor_core.note_list(request_id, limit=50)['items']
            changes = ancor_core.change_history(request_id, limit=50, include_notes=False)['items']
            artifacts = _request_artifacts(req, safe_goals, verdicts, store=ancor_core.store)
        # Temporarily hide uncommitted proposals from request detail until proposal cleanup/expiry is implemented.
        pending_proposals: list[dict[str, Any]] = []

        return {
            'request': request_detail(req, include_text=True),
            'content_mode': content['mode'],
            'fields': content['fields'],
            'field_labels': LABELS,
            'grants': grants,
            'goals': safe_goals,
            'resource_usage': req_usage,
            'judge_verdicts': verdicts,
            'artifacts': artifacts,
            'questions': questions,
            'notes': notes,
            'changes': changes,
            'pending_proposals': pending_proposals,
            'progress_summary': _human_progress_summary(req, safe_goals, open_qs, verdicts),
        }

    @router.get('/requests/{request_id}/artifact')
    def get_artifact(request_id: str, path: str, preview: bool = False):
        try:
            req = ancor_core.store.get_request(request_id)
        except KeyError as exc:
            raise _http_error(exc)
        artifacts = _request_artifacts(
            req, ancor_core.goal_store.list_goals(request_id=request_id, include_terminal=True),
            list(reversed(ancor_core.judge_gate.list_verdicts(request_id))),
            store=ancor_core.store,
        )
        artifact = next((a for a in artifacts if a['path'] == path), None)
        if artifact is None:
            raise HTTPException(status_code=404, detail='该文件不属于此需求当前版本的交付成果')
        if not artifact['available']:
            raise HTTPException(status_code=404, detail='交付文件当前不可用，请核对保存位置')
        file = Path(path)
        if preview:
            if not artifact['previewable']:
                raise HTTPException(status_code=415, detail='此文件类型请下载后查看')
            with file.open('rb') as stream:
                data = stream.read(65537)
            return {'content': data[:65536].decode('utf-8', errors='replace'), 'truncated': len(data) > 65536}
        return FileResponse(file, filename=file.name, media_type='application/octet-stream')

    @router.get('/goals/{goal_id}')
    def get_goal(goal_id: str):
        try:
            data = ancor_core.goal_get(goal_id)
        except KeyError as exc:
            raise _http_error(exc)
        goal = dict(data['goal'])
        goal.pop('session_id', None)
        waits = _load_waits_by_goal(ancor_core)
        goal['wait'] = waits.get(goal_id)
        shifts = _load_shifts_by_goal(ancor_core, [goal_id]).get(goal_id, [])
        return {
            'goal': goal,
            'children': data['children']['items'],
            'subtree_active_usage': data['subtree_active_usage'],
            'shifts': shifts,
        }

    # --- Atomic Change Proposals & Commits ---

    @router.get('/changes/{change_id}')
    def get_change(change_id: str):
        try:
            raw = ancor_core.change_get(change_id)
        except KeyError as exc:
            raise _http_error(exc)
        return _enrich_proposal(ancor_core, raw)

    @router.post('/changes/propose')
    def propose_change(body: ProposeChangeBody):
        try:
            proposal = ancor_core.change_propose(
                request_id=body.request_id,
                operations=body.operations,
                input_text=body.input,
                base=body.base,
                actor='web-user',
                source_kind='web_ui',
                entry_point='web',
            )
            return _enrich_proposal(ancor_core, proposal)
        except Exception as exc:
            raise _http_error(exc)

    @router.post('/changes/{change_id}/commit')
    def commit_change(change_id: str, body: CommitChangeBody | None = None):
        try:
            existing = ancor_core.change_get(change_id)
            target_id = change_id
            if body and body.override_operations is not None:
                if existing.get('committed_at') is not None:
                    raise RuntimeError('change is already committed')
                is_create = bool(body.override_operations and body.override_operations[0].get('op') == 'create')
                new_prop = ancor_core.change_propose(
                    request_id=None if is_create else existing.get('request_id'),
                    operations=body.override_operations,
                    input_text=(body.input or (existing.get('source') or {}).get('input') or 'web confirmation'),
                    base=None if is_create else (existing.get('base') or None),
                    actor='web-user',
                    source_kind='web_ui_edited_proposal',
                )
                target_id = new_prop['id']
            result = ancor_core.change_commit(target_id, actor='web-user')
            if target_id != change_id:
                cstore.replace_proposal_reference(change_id, target_id)
                with ancor_core.store._transaction() as db:
                    db.execute('DELETE FROM change_presentations WHERE change_id=?', (change_id,))
                    db.execute('DELETE FROM changes WHERE id=? AND committed_at IS NULL', (change_id,))
            return result
        except Exception as exc:
            raise _http_error(exc)

    @router.delete('/changes/{change_id}')
    def discard_change(change_id: str):
        try:
            existing = ancor_core.change_get(change_id)
            if existing.get('committed_at') is not None:
                raise RuntimeError('cannot discard an already committed change')
            with ancor_core.store._transaction() as db:
                db.execute('DELETE FROM change_presentations WHERE change_id=?', (change_id,))
                db.execute('DELETE FROM changes WHERE id=? AND committed_at IS NULL', (change_id,))
            return {'discarded': True, 'change_id': change_id}
        except Exception as exc:
            raise _http_error(exc)

    @router.patch('/requests/{request_id}/title')
    def rename_request(request_id: str, body: RenameRequestBody):
        try:
            return ancor_core.request_rename(request_id, title=body.title)
        except Exception as exc:
            raise _http_error(exc)

    @router.post('/requests/{request_id}/accept')
    def accept_request_direct(request_id: str):
        try:
            return ancor_core.request_accept(request_id, actor='web-user')
        except Exception as exc:
            raise _http_error(exc)

    @router.post('/notifications/{notification_id}/respond')
    def respond_notification(notification_id: str, body: RespondNotificationBody):
        try:
            return ancor_core.notification_respond(notification_id, answer=body.answer, actor='web-user')
        except Exception as exc:
            raise _http_error(exc)

    @router.post('/signals')
    def send_signal(body: SendSignalBody):
        try:
            return ancor_core.signal_send(body.text, actor='web-user')
        except Exception as exc:
            raise _http_error(exc)

    # --- System & Memory (Advanced Mode) ---

    @router.get('/system/status')
    def system_status():
        harnesses = [h.to_dict() for h in list_harnesses(config, registry)]
        cluster = ancor_core.cluster_status()
        by_goal = cluster.get('by_goal') or {}
        rows = ancor_core.store.list_requests_raw()
        all_goals = ancor_core.goal_store.list_goals(include_terminal=True)
        goals_by_req: dict[str, list[dict[str, Any]]] = {}
        for g in all_goals:
            goals_by_req.setdefault(g['request_id'], []).append(g)
        resources_by_request: list[dict[str, Any]] = []
        for r in reversed(rows):
            usage, goal_items = _sum_goal_resources(goals_by_req.get(r['id'], []), by_goal)
            if usage:
                resources_by_request.append({
                    'request_id': r['id'],
                    'short_id': r['id'][:8],
                    'title': r.get('title') or r['id'][:8],
                    'status': r.get('status') or '',
                    'usage': usage,
                    'goals': goal_items,
                })
        resources_by_request.sort(key=lambda item: sum(item['usage'].values()), reverse=True)
        return {
            'config_path': str(config.config_path) if config.config_path else None,
            'store_path': str(config.store_path),
            'daemon': daemon_status(config),
            'resources': cluster,
            'resources_by_request': resources_by_request,
            'harnesses': harnesses,
            'session_pool': relay.session_pool.status_summary(),
            'mcp_http_url': relay.mcp_url,
            'backends': sorted(config.backends.keys()),
            'categories': _serialize_categories(categories_ref[0]),
        }

    @router.put('/system/categories')
    def update_categories(body: UpdateCategoriesBody):
        raw = {
            name: {
                'backend': entry.backend,
                'args': list(entry.args),
                'fallbacks': [{'backend': fb.backend, 'args': list(fb.args)} for fb in entry.fallbacks],
            }
            for name, entry in body.categories.items()
        }
        try:
            if config.config_path is not None:
                parsed = save_categories(config.config_path, raw, config.backends)
                persisted = True
            else:
                parsed = _parse_categories(raw, config.backends)
                persisted = False
        except Exception as exc:
            raise _http_error(exc)
        categories_ref[0] = parsed
        return {
            'categories': _serialize_categories(parsed),
            'persisted': persisted,
        }

    @router.get('/memory')
    def memory_index(category: str | None = None, q: str | None = None):
        try:
            if q and q.strip():
                return ancor_core.memory_search(q.strip(), role='human', limit=20)
            return ancor_core.memory_index(role='human', category=category)
        except Exception as exc:
            raise _http_error(exc)

    @router.get('/memory/doc')
    def memory_read(path: str = Query(..., min_length=1)):
        try:
            return ancor_core.memory_read(path, role='human')
        except Exception as exc:
            raise _http_error(exc)

    @router.put('/memory/doc')
    def memory_write(body: WriteMemoryBody):
        try:
            return ancor_core.memory_write(
                body.path,
                body.content,
                role='human',
                expected_hash=body.expected_hash,
                scope=body.scope,
                summary=body.summary,
                verified_at=body.verified_at,
            )
        except Exception as exc:
            raise _http_error(exc)

    # --- AI Harness Chat Relay ---

    @router.get('/chat/harnesses')
    def chat_harnesses():
        items = [h.to_dict() for h in list_harnesses(config, registry)]
        ws = getattr(config, 'workspace', None)
        default_cwd = str(Path(ws).expanduser().resolve()) if ws else str(Path.home().resolve())
        return {
            'items': items,
            'default_id': _effective_default_harness_id(items),
            'default_workspace': default_cwd,
        }

    @router.get('/chat/models')
    def chat_models(preset_id: str | None = None, refresh: bool = Query(default=False)):
        try:
            return list_backend_models(config, preset_id, registry, refresh=refresh)
        except Exception as exc:
            raise _http_error(exc)

    @router.put('/chat/harness')
    def set_active_harness(body: SetActiveHarnessBody):
        items = [h.to_dict() for h in list_harnesses(config, registry)]
        if not any(h['id'] == body.preset_id for h in items):
            raise HTTPException(status_code=400, detail=f'unknown harness preset {body.preset_id!r}')
        active_preset_ref[0] = body.preset_id
        persisted = False
        if config.config_path is not None:
            try:
                save_web_active_preset(config.config_path, body.preset_id)
                persisted = True
            except Exception as exc:
                raise _http_error(exc)
        return {'preset_id': body.preset_id, 'persisted': persisted}

    @router.get('/chat/threads')
    def list_threads(scope_key: str | None = None):
        return {'items': cstore.list_threads(scope_key=scope_key)}

    @router.post('/chat/threads')
    def create_thread(body: CreateThreadBody):
        if body.cwd is not None and body.cwd.strip():
            cwd_path = Path(body.cwd.strip()).expanduser().resolve()
            if not cwd_path.is_dir():
                raise HTTPException(status_code=400, detail=f'工作目录不存在：{cwd_path}')
        try:
            if body.scope_key:
                return cstore.open_scoped_thread(
                    scope_key=body.scope_key,
                    kind=body.kind,
                    title=body.title,
                    subtitle=body.subtitle,
                    request_id=body.request_id,
                    question_id=body.question_id,
                    harness_preset_id=body.harness_preset_id,
                    mode=body.mode,
                    cwd=body.cwd,
                    model=body.model,
                    reasoning_effort=body.reasoning_effort,
                    force_new=body.force_new,
                )
            return cstore.create_thread(
                thread_id=body.thread_id,
                kind=body.kind,
                title=body.title,
                subtitle=body.subtitle,
                request_id=body.request_id,
                question_id=body.question_id,
                harness_preset_id=body.harness_preset_id,
                mode=body.mode,
                cwd=body.cwd,
                model=body.model,
                reasoning_effort=body.reasoning_effort,
            )
        except Exception as exc:
            raise _http_error(exc)

    @router.patch('/chat/threads/{thread_id}')
    async def update_thread(thread_id: str, body: UpdateThreadBody):
        try:
            before = cstore.get_thread(thread_id)
        except KeyError as exc:
            raise _http_error(exc)
        fields_set = body.model_fields_set
        update_cwd = 'cwd' in fields_set
        normalized_cwd: str | None = None
        if update_cwd and body.cwd is not None and body.cwd.strip():
            cwd_path = Path(body.cwd.strip()).expanduser().resolve()
            if not cwd_path.is_dir():
                raise HTTPException(status_code=400, detail=f'工作目录不存在：{cwd_path}')
            normalized_cwd = str(cwd_path)
        try:
            updated = cstore.update_thread_settings(
                thread_id,
                mode=body.mode if 'mode' in fields_set else None,
                cwd=normalized_cwd,
                update_cwd=update_cwd,
                model=body.model if 'model' in fields_set else None,
                update_model=('model' in fields_set),
                reasoning_effort=body.reasoning_effort if 'reasoning_effort' in fields_set else None,
                update_reasoning_effort=('reasoning_effort' in fields_set),
            )
        except Exception as exc:
            raise _http_error(exc)
        if updated.get('mode') != before.get('mode') or updated.get('cwd') != before.get('cwd'):
            await relay.reset_thread_sessions(thread_id)
        return updated

    @router.delete('/chat/threads/{thread_id}')
    async def delete_thread(thread_id: str):
        await relay.reset_thread_sessions(thread_id)
        return {'deleted': cstore.delete_thread(thread_id)}

    def _discard_uncommitted_proposals(proposal_ids: list[str]) -> tuple[list[str], list[str]]:
        discarded: list[str] = []
        retained: list[str] = []
        for pid in proposal_ids:
            try:
                existing = ancor_core.change_get(pid)
            except KeyError:
                continue
            if existing.get('committed_at') is not None:
                retained.append(pid)
                continue
            with ancor_core.store._transaction() as db:
                db.execute('DELETE FROM change_presentations WHERE change_id=?', (pid,))
                db.execute('DELETE FROM changes WHERE id=? AND committed_at IS NULL', (pid,))
            discarded.append(pid)
        return discarded, retained

    @router.post('/chat/threads/{thread_id}/uploads')
    def upload_thread_attachment(thread_id: str, body: UploadAttachmentBody):
        try:
            cstore.get_thread(thread_id)
        except KeyError as exc:
            raise _http_error(exc)
        raw_b64 = body.data_base64.strip()
        if ',' in raw_b64 and raw_b64.startswith('data:'):
            raw_b64 = raw_b64.split(',', 1)[1]
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail='无效的 Base64 文件数据')
        max_bytes = 15 * 1024 * 1024
        if len(raw_bytes) > max_bytes:
            raise HTTPException(status_code=400, detail='附件大小不能超过 15 MB')
        safe_tid = re.sub(r'[^A-Za-z0-9._-]+', '_', thread_id).strip('._') or 'thread'
        orig_name = Path(body.filename).name
        safe_name = re.sub(r'[^A-Za-z0-9._-]+', '_', orig_name).strip('._') or 'upload.bin'
        stored_name = f'{uuid4().hex[:10]}-{safe_name}'
        uploads_dir = (Path(config.runtime_dir).expanduser().resolve() / 'chat_uploads' / safe_tid)
        uploads_dir.mkdir(parents=True, exist_ok=True)
        dest = uploads_dir / stored_name
        dest.write_bytes(raw_bytes)
        return {
            'id': stored_name,
            'name': orig_name,
            'mime': body.mime,
            'size': len(raw_bytes),
            'path': str(dest),
            'url': f'/api/web/chat/uploads/{safe_tid}/{stored_name}',
        }

    @router.get('/chat/uploads/{thread_dir}/{filename}')
    def get_uploaded_attachment(thread_dir: str, filename: str):
        uploads_root = (Path(config.runtime_dir).expanduser().resolve() / 'chat_uploads').resolve()
        candidate = (uploads_root / thread_dir / filename).resolve()
        try:
            candidate.relative_to(uploads_root)
        except ValueError:
            raise HTTPException(status_code=403, detail='forbidden path')
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail='attachment not found')
        return FileResponse(candidate)

    @router.get('/chat/threads/{thread_id}/messages')
    def get_thread_messages(thread_id: str):
        try:
            thread = cstore.get_thread(thread_id)
        except KeyError as exc:
            raise _http_error(exc)
        msgs = cstore.list_messages(thread_id)
        # Hydrate any referenced proposals so UI renders live confirmation cards
        proposals: dict[str, Any] = {}
        for m in msgs:
            for pid in m.get('proposal_ids') or []:
                if pid not in proposals:
                    try:
                        proposals[pid] = _enrich_proposal(ancor_core, ancor_core.change_get(pid))
                    except KeyError:
                        proposals[pid] = {'id': pid, 'status': 'discarded'}
        return {'thread': thread, 'messages': msgs, 'proposals': proposals}

    @router.post('/chat/threads/{thread_id}/messages')
    async def send_thread_message(thread_id: str, body: SendMessageBody):
        try:
            cstore.get_thread(thread_id)
        except KeyError as exc:
            raise _http_error(exc)
        if not body.content.strip() and not body.attachments:
            raise HTTPException(status_code=400, detail='消息内容和附件不能同时为空')

        async def gen():
            async for event in relay.stream_turn(
                thread_id,
                body.content,
                preset_id=body.preset_id,
                client_message_id=body.client_message_id,
                attachments=body.attachments,
                model=body.model,
                reasoning_effort=body.reasoning_effort,
            ):
                if event.get('type') == 'proposal' and event.get('change_id'):
                    try:
                        event = {
                            **event,
                            'proposal': _enrich_proposal(ancor_core, ancor_core.change_get(event['change_id'])),
                        }
                    except KeyError:
                        pass
                yield _sse(event)

        return StreamingResponse(
            gen(),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )

    @router.post('/chat/threads/{thread_id}/messages/{message_id}/recall')
    async def recall_thread_message(thread_id: str, message_id: int):
        try:
            res = await relay.rollback_thread(thread_id, message_id)
        except Exception as exc:
            raise _http_error(exc)
        discarded, retained = _discard_uncommitted_proposals(res.get('affected_proposal_ids') or [])
        return {
            **res,
            'discarded_proposal_ids': discarded,
            'retained_committed_proposal_ids': retained,
        }

    @router.post('/chat/threads/{thread_id}/messages/{message_id}/edit')
    async def edit_thread_message(thread_id: str, message_id: int, body: SendMessageBody):
        if not body.content.strip() and not body.attachments:
            raise HTTPException(status_code=400, detail='编辑后的消息内容和附件不能同时为空')
        try:
            rollback_res = await relay.rollback_thread(thread_id, message_id)
        except Exception as exc:
            raise _http_error(exc)
        discarded, retained = _discard_uncommitted_proposals(rollback_res.get('affected_proposal_ids') or [])

        async def gen():
            yield _sse({
                'type': 'rolled_back',
                'truncated_from_id': message_id,
                'turns_removed': rollback_res.get('turns_removed', 0),
                'rollback_strategy': rollback_res.get('rollback_strategy', 'none'),
                'discarded_proposal_ids': discarded,
                'retained_committed_proposal_ids': retained,
            })
            async for event in relay.stream_turn(
                thread_id,
                body.content,
                preset_id=body.preset_id,
                client_message_id=body.client_message_id,
                attachments=body.attachments,
                model=body.model,
                reasoning_effort=body.reasoning_effort,
            ):
                if event.get('type') == 'proposal' and event.get('change_id'):
                    try:
                        event = {
                            **event,
                            'proposal': _enrich_proposal(ancor_core, ancor_core.change_get(event['change_id'])),
                        }
                    except KeyError:
                        pass
                yield _sse(event)

        return StreamingResponse(
            gen(),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )

    @router.get('/chat/threads/{thread_id}/live')
    async def reattach_thread_turn(thread_id: str):
        buf = relay.get_live_turn(thread_id)
        if buf is None:
            return {'active': False}

        async def gen():
            async for event in buf.subscribe():
                if event.get('type') == 'proposal' and event.get('change_id'):
                    try:
                        event = {
                            **event,
                            'proposal': _enrich_proposal(ancor_core, ancor_core.change_get(event['change_id'])),
                        }
                    except KeyError:
                        pass
                yield _sse(event)

        return StreamingResponse(
            gen(),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )

    @router.post('/chat/threads/{thread_id}/cancel')
    async def cancel_thread_turn(thread_id: str):
        stopped = await relay.cancel_thread(thread_id)
        return {'cancelled': stopped}

    return router
