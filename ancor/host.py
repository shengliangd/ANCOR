"""Backend-independent scheduling queries shared by the daemon and API."""
from .goals import ACTIVE_HANDLE_STATUSES

STALLED_COOLDOWN_SECONDS = 900


def find_stalled_active_requests(store, goal_store, snapshot=None) -> list[dict]:
    """Return stably active requests with 0 active goals and 0 pending events that need Root attention.

    Includes:
    - Requests with 0 open questions (periodic watchdog).
    - Requests with open question(s) where the latest goal updated *after* the latest open question
      was created (early/non-blocking question whose parallel goal later stopped; checked once).
    """
    snapshot = snapshot or store.snapshot()
    active_reqs = [
        r for r in snapshot['requests']
        if r['status'] == 'active' and r.get('target_status') is None
    ]
    if not active_reqs:
        return []
    active_goal_reqs = {
        g['request_id'] for g in goal_store.list_goals(include_terminal=False)
    }
    latest_goal_updated: dict[str, float] = {}
    for g in goal_store.list_goals(include_terminal=True):
        rid = g['request_id']
        ts = float(g.get('updated_at') or g.get('created_at') or 0.0)
        if ts > latest_goal_updated.get(rid, 0.0):
            latest_goal_updated[rid] = ts

    latest_open_q_created: dict[str, float] = {}
    for q in store.questions():
        if q.get('state') != 'open':
            continue
        rid = q['request_id']
        ts = float(q.get('created_at') or 0.0)
        if ts >= latest_open_q_created.get(rid, -1.0):
            latest_open_q_created[rid] = ts

    pending_event_reqs = {
        (e.get('payload') or {}).get('request_id')
        for e in store.pending_events()
        if isinstance(e.get('payload'), dict) and (e.get('payload') or {}).get('request_id')
    }
    stalled = []
    for req in active_reqs:
        rid = req['id']
        if rid in active_goal_reqs or rid in pending_event_reqs:
            continue
        has_open_q = rid in latest_open_q_created
        g_ts = latest_goal_updated.get(rid, 0.0)
        if has_open_q and g_ts <= latest_open_q_created[rid]:
            continue
        stalled.append({
            'request_id': rid,
            'title': req.get('title', ''),
            'generation': req['generation'],
            'has_open_questions': has_open_q,
            'latest_goal_updated_at': g_ts,
        })
    return stalled


def goal_summary(goal: dict) -> dict:
    """Compact summary of one active_goals node for Root Agent wake packets."""
    return {
        'goal_id': goal['goal_id'],
        'parent_goal_id': goal['parent_goal_id'],
        'request_id': goal['request_id'],
        'generation': goal['generation'],
        'status': goal['status'],
        'paused_by_ancestor': goal['paused_by_ancestor'],
        'objective': goal['objective'][:160],
        'budget': goal['budget'],
        'category': goal.get('category'),
        'observed_models': goal.get('observed_models') or [],
        'active_handles': sum(
            1 for h in goal['external_job_ids']
            if h.get('status', 'running') in ACTIVE_HANDLE_STATUSES
        ),
        'needs_wake': goal['needs_wake'],
        'pid': goal['pid'],
    }
