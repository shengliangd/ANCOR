"""Compact, model-facing projections for progressive disclosure.

Raw store and native records are internal. Model-facing code must return one of
the projections in this module: collection items, one exact detail, or the wake
packet assembled by ``host.py``. Exact text is never authoritative until read
through a single-object detail path.
"""

import json

TITLE_MAX_CHARS = 80
DEFAULT_PREVIEW_CHARS = 160
MESSAGE_PREVIEW_CHARS = 120
ANSWER_PREVIEW_CHARS = 160
ATTENTION_PREVIEW_CHARS = 80
EVENT_PAYLOAD_PREVIEW_CHARS = 300
REASON_PREVIEW_CHARS = 160
NOTE_PREVIEW_CHARS = 240
TRANSITION_LIMIT = 20
DRAFT_LIMIT = 20
OPEN_NOTIFICATION_STATES = {'pending', 'sending', 'uncertain'}


def collection(items, total=None):
    """Return the single collection envelope used by every list surface."""
    items = list(items)
    total = len(items) if total is None else int(total)
    return {'items': items, 'count': total, 'returned': len(items),
            'truncated': len(items) < total}


def preview(value, limit=DEFAULT_PREVIEW_CHARS):
    """Return ``(preview, truncated)`` without changing short values."""
    if not isinstance(value, str):
        return value, False
    if limit < 0:
        raise ValueError('preview limit must not be negative')
    if len(value) <= limit:
        return value, False
    return value[:limit].rstrip() + '...', True


def _preview_field(target, field, value, limit=DEFAULT_PREVIEW_CHARS):
    if value is None:
        return
    shown, truncated = preview(value, limit)
    if shown:
        target[field + '_preview'] = shown
        if truncated:
            target[field + '_truncated'] = True


def request_exact_via(request_id):
    return {'tool': 'ancor_request_get', 'args': {'request_id': request_id}}


def notification_exact_via(identifier):
    return {'tool': 'ancor_notification_get', 'args': {'id': identifier}}


def event_exact_via(event_id):
    return {'tool': 'ancor_event_get', 'args': {'event_id': event_id}}


def request_ref(request, progression=None, *, exact_via=False, include_title=True):
    """Identity and health for one request in a collection."""
    item = {
        'id': request['id'],
        'short_id': request['id'][:8],
        'priority': request.get('priority') or 'medium',
        'status': request['status'],
        'replacement_of': request.get('replacement_of'),
    }
    if include_title:
        item['title'] = request['title']
    for key in ('generation', 'observed_generation'):
        if key in request:
            item[key] = request[key]
    if request.get('target_status') is not None:
        item['target_status'] = request['target_status']
    generation = request.get('generation')
    observed = request.get('observed_generation')
    if generation is not None:
        item['coordination'] = {
            'pending': (
                request.get('status') == 'active'
                and request.get('target_status') is None
                and (observed or 0) < generation
            ),
            'generation': generation,
            'observed_generation': observed,
        }
    if progression is not None:
        item['progression'] = {
            'state': progression.get('state'),
            'reason': progression.get('reason'),
            'waiting_on': progression.get('waiting_on'),
        }
        if progression.get('human_waiting'):
            item['progression']['human_waiting'] = progression['human_waiting']
    if exact_via:
        item['exact_via'] = request_exact_via(request['id'])
    return item


def completion_id(request):
    base = 'accept:' + request['id']
    if request.get('content_mode') == 'points':
        return base + ':' + str(request.get('verification_id'))
    return base


def awaiting_acceptances(requests, notifications, *, include_title=True):
    """Requests whose coordinator-verified result needs the human's decision."""
    waiting = {request['id']: request for request in requests or ()
               if request.get('status') == 'awaiting_acceptance'}
    latest = {}
    for row in notifications or ():
        if row.get('kind') != 'completion' or row.get('closed_at') is not None:
            continue
        request = waiting.get(row.get('request_id'))
        if request is not None:
            latest[request['id']] = row
    items = []
    for request_id, request in waiting.items():
        row = latest.get(request_id)
        result_preview, truncated = preview(
            row.get('message') if row else None, DEFAULT_PREVIEW_CHARS)
        item = {
            'id': request_id,
            'priority': request.get('priority') or 'medium',
            'status': 'awaiting_acceptance',
            'state': 'awaiting_human_acceptance',
            'reason': 'human_acceptance_pending',
            'notice_id': completion_id(request),
            'notice_present': row is not None,
            'verification_id': request.get('verification_id'),
            'result_preview': result_preview,
            'read_via': request_exact_via(request_id),
            'accept_via': {
                'tool': 'ancor_request',
                'args': {'action': 'accept', 'request_id': request_id},
            },
            'request_changes_via': {
                'tool': 'ancor_request',
                'args': {'action': 'request_changes', 'request_id': request_id,
                         'feedback': '<exact human change request>'},
            },
        }
        if include_title:
            item['title'] = request['title']
        if row is not None:
            item['notice_state'] = row.get('state')
            item['notice_delivered'] = row.get('state') == 'sent'
        completed_at = (row.get('delivery_started_at') or row.get('queued_at')
                        if row is not None else None)
        if completed_at is not None:
            item['completed_at'] = completed_at
        if row is not None and truncated:
            item['result_truncated'] = True
        items.append(item)
    items.sort(key=lambda item: (item.get('completed_at') is not None,
                                 item.get('completed_at') or 0, item['id']),
               reverse=True)
    return items


def request_detail(request, draft=None, *, include_text=True, include_audit=True, include_title=True):
    """One request; compact model queries omit text, expanded details retain it."""
    item = {
        'id': request['id'],
        'short_id': request['id'][:8],
        'priority': request.get('priority') or 'medium',
        'status': request['status'],
        'target_status': request.get('target_status'),
        'replacement_of': request.get('replacement_of'),
    }
    if include_title:
        item['title'] = request['title']
    keys = ['content_mode', 'generation', 'control_version', 'observed_generation']
    if include_title:
        keys.insert(2, 'title_version')
    if include_audit:
        keys.extend(('notes_version', 'verification_id'))
    for key in keys:
        if key in request:
            item[key] = request[key]
    generation = request.get('generation')
    observed = request.get('observed_generation')
    if generation is not None:
        item['coordination'] = {
            'pending': (
                request.get('status') == 'active'
                and request.get('target_status') is None
                and (observed or 0) < generation
            ),
            'generation': generation,
            'observed_generation': observed,
        }
    if request.get('status') == 'awaiting_acceptance':
        item['completion_notice_id'] = completion_id(request)
    if include_text:
        item['brief'] = request['brief']
        if draft and draft.get('summary'):
            item['summary'] = draft['summary']
    if not include_audit:
        item = {key: value for key, value in item.items() if value is not None}
    return item


def request_content(content, brief, *, expanded=False):
    """One authoritative text representation, without storage/audit columns."""
    result = {}
    if expanded:
        if content['mode'] == 'points':
            result['fields'] = {
                field: [{key: point[key] for key in ('point_id', 'version_id', 'body')}
                        for point in points]
                for field, points in content['fields'].items()}
        else:
            result['brief'] = brief
    else:
        result['counts'] = {field: len(points)
                            for field, points in content['fields'].items()}
    return result


def note_summary(note):
    """Compact request-note reference; full text requires note_detail."""
    body_preview, truncated = preview(note['body'], NOTE_PREVIEW_CHARS)
    item = {
        'id': note['id'],
        'request_id': note['request_id'],
        'body_preview': body_preview,
        'revision': note['revision'],
        'created_at': note['created_at'],
        'updated_at': note['updated_at'],
    }
    if truncated:
        item['body_truncated'] = True
    if note.get('deleted_at') is not None:
        item['deleted'] = True
    return item


def note_detail(note):
    """Full request note, including soft-deleted history."""
    item = {
        'id': note['id'],
        'request_id': note['request_id'],
        'body': note['body'],
        'revision': note['revision'],
        'created_at': note['created_at'],
        'updated_at': note['updated_at'],
    }
    if note.get('deleted_at') is not None:
        item['deleted'] = True
        item['deleted_at'] = note['deleted_at']
    return item


def draft_summary(draft):
    brief, brief_truncated = preview(draft.get('brief'), DEFAULT_PREVIEW_CHARS)
    item = {
        'id': draft['id'],
        'title': draft['title'],
        'replacement_of': draft.get('replacement_of'),
        'brief_preview': brief,
    }
    _preview_field(item, 'summary', draft.get('summary'), DEFAULT_PREVIEW_CHARS)
    item['truncated'] = bool(brief_truncated or item.get('summary_truncated'))
    if brief_truncated:
        item['brief_truncated'] = True
    return item


def is_open_question(row):
    return (row.get('kind') == 'question' and row.get('answer') is None
            and row.get('closed_at') is None)


def actionable_notifications(rows):
    """Keep unresolved human questions and delivery failures, not history."""
    return [row for row in rows or () if is_open_question(row)]


def notification_counts(rows):
    rows = list(rows or ())
    open_questions = [row for row in rows if is_open_question(row)]
    delivery_issues = [row for row in rows
                       if row.get('state') in OPEN_NOTIFICATION_STATES
                       and row.get('closed_at') is None]
    answered = [row for row in rows
                if row.get('answer') is not None and row.get('closed_at') is None]
    closed = [row for row in rows if row.get('closed_at') is not None]
    return {'total': len(rows), 'open_questions': len(open_questions),
            'delivery_issues': len(delivery_issues), 'answered': len(answered),
            'closed': len(closed)}


def request_counts(requests):
    counts = {}
    for request in requests or ():
        status = request.get('status') or 'unknown'
        counts[status] = counts.get(status, 0) + 1
    return counts


def event_counts(events):
    counts = {}
    for event in events or ():
        kind = event.get('kind') or 'unknown'
        counts[kind] = counts.get(kind, 0) + 1
    return counts


_ATTENTION_PRIORITY = {
    'triage': 10,
    'stale_heartbeat': 20,
    'question_answered_not_resumed': 25,
    'question_delivery_unconfirmed': 25,
    'blocked_without_wait': 30,
    'question_superseded': 30,
    'acceptance_pending': 40,
    'no_work': 50,
    'no_active_task': 50,
}


def bounded_latest(items, limit, *, id_key='id', before_id=None):
    """Return a bounded chronological slice plus the true source count."""
    rows = list(items)
    if before_id is not None:
        rows = [row for row in rows
                if isinstance(row.get(id_key), int) and row[id_key] < before_id]
    total = len(rows)
    if limit < 1:
        raise ValueError('limit must be positive')
    return collection(rows[-limit:], total=total)


def notification_selection(rows, limit=20):
    """Keep unresolved questions visible before recent delivery notices."""
    if len(rows) <= limit:
        return list(rows)
    open_questions = [row for row in rows
                      if row.get('kind') == 'question' and row.get('answer') is None
                      and row.get('closed_at') is None]
    chosen = {row['id'] for row in open_questions[:limit]}
    if len(chosen) < limit:
        for row in reversed(rows):
            if len(chosen) >= limit:
                break
            chosen.add(row['id'])
    return [row for row in rows if row['id'] in chosen]


def notification_summary(row, *, exact_via=False):
    """Project one durable notification for a collection."""
    answer = row.get('answer')
    answer_preview, answer_truncated = preview(answer, ANSWER_PREVIEW_CHARS)
    summary = {
        'id': row['id'],
        'kind': row['kind'],
        'state': row['state'],
        'answered': answer is not None,
        'closed': bool(row.get('closed_at')),
    }
    for field in ('request_id', 'task_id'):
        if row.get(field) is not None:
            summary[field] = row[field]
    if answer_preview:
        summary['answer_preview'] = answer_preview
    _preview_field(summary, 'message', row.get('message'), MESSAGE_PREVIEW_CHARS)
    if row.get('close_reason'):
        _preview_field(summary, 'close_reason', row['close_reason'], REASON_PREVIEW_CHARS)
    if row.get('closed_by'):
        summary['closed_by'] = row['closed_by']
    if answer_truncated:
        summary['answer_truncated'] = True
    error = row.get('error')
    if error:
        try:
            decoded = json.loads(error)
            summary['error_code'] = decoded.get('reason_code') or decoded.get('detail') or 'error'
        except (TypeError, ValueError):
            summary['error_code'] = str(error)[:120]
    if exact_via:
        summary['exact_via'] = notification_exact_via(row['id'])
    return summary


def notification_detail(row):
    """Expose one complete notification without the transport-error key a client
    interprets as a failed tool result."""
    detail = dict(row)
    if 'error' in detail:
        detail['delivery_error'] = detail.pop('error')
    return detail


def transition_summary(event):
    """Project retained request-transition history without transport identity."""
    payload = event.get('payload') or {}
    summary = {
        'id': event['id'],
        'kind': event['kind'],
        'request_id': payload.get('request_id'),
        'command_id': payload.get('command_id'),
        'from_status': payload.get('from_status'),
        'target_status': payload.get('target_status'),
        'replacement_id': payload.get('replacement_id'),
    }
    for field in ('reason', 'summary'):
        _preview_field(summary, field, payload.get(field), DEFAULT_PREVIEW_CHARS)
    return summary


_EVENT_REFERENCE_KEYS = (
    'request_id', 'task_id', 'task_ids', 'notification_id', 'draft_id',
    'cancellation_id', 'key',
)


def event_summary(event, payload_limit=EVENT_PAYLOAD_PREVIEW_CHARS, *, exact_via=False):
    """Project one durable event while retaining its acknowledgement identity."""
    payload = event.get('payload')
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    payload_preview, payload_truncated = preview(encoded, payload_limit)
    summary = {
        'id': event['id'],
        'kind': event['kind'],
        'payload_preview': payload_preview,
    }
    if event.get('source_key'):
        summary['source_key'] = event['source_key']
    if payload_truncated:
        summary['payload_truncated'] = True
    if isinstance(payload, dict):
        for key in _EVENT_REFERENCE_KEYS:
            if payload.get(key) is not None:
                summary[key] = payload[key]
    if exact_via:
        summary['exact_via'] = event_exact_via(event['id'])
    return summary


def event_summaries(events, limit, *, exact_via=False):
    """Keep host liveness and the newest input visible under a tight cap."""
    events = [event for event in events or () if event.get('kind') != 'host.stalled']
    if not events:
        return []
    priority = [event for kind in ('host.liveness',)
                for event in events if event['kind'] == kind]
    rest = [event for event in events if event['kind'] != 'host.liveness']
    ordered = priority + rest
    if len(ordered) > limit:
        ordered = ordered[:max(0, limit - 1)] + [events[-1]]
        seen, unique = set(), []
        for event in ordered:
            if event['id'] not in seen:
                seen.add(event['id'])
                unique.append(event)
        ordered = unique
    return [event_summary(event, exact_via=exact_via) for event in ordered]
