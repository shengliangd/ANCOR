"""Sidecar active_goals store, structured /goal contracts, generic resource attenuation & tree cascade.

The alignment layer (requests, point_versions, changes, grants, questions) stays
authoritative and untouched. This module owns the thin deterministic execution
substrate:
  - active_goals topology, generic 3-layer budgets (limits / allowed / constraints),
    sessions, PIDs and external job/resource handles
  - monotonic capability & resource attenuation on spawn (open-ended key-based
    checks + inherited natural-language constraints)
  - deterministic tree-cascading pause(drain|preempt), resume and stop/cancel
  - structured Goal / GoalResult validation and parent wakeup routing
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import signal
import time
from uuid import uuid4

from .model_routing import CategoryError, normalize_category

ACTIVE_GOAL_STATUSES = frozenset({'running', 'waiting_external', 'paused'})
TERMINAL_GOAL_STATUSES = frozenset({'completed', 'blocked', 'infeasible', 'cancelled'})
ALL_GOAL_STATUSES = ACTIVE_GOAL_STATUSES | TERMINAL_GOAL_STATUSES
NON_TERMINAL_BUDGET_STATUSES = frozenset({'running', 'waiting_external', 'paused'})
ACTIVE_HANDLE_STATUSES = frozenset({'pending', 'running', 'queued', 'active'})
ACTIVE_JOB_STATUSES = ACTIVE_HANDLE_STATUSES


class AttenuationError(ValueError):
    """Raised when a child /goal violates monotonic capability or resource attenuation."""


class QuotaExceededError(RuntimeError):
    """Raised when resource acquisition exceeds a goal or ancestor limit/allowlist."""


def init_goal_tables(db) -> None:
    """Initialize sidecar execution-plane tables inside requirements.db."""
    db.executescript('''
        CREATE TABLE IF NOT EXISTS goal_runtime_settings (
            name TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS goal_run_failures (
            goal_id TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL,
            retry_at REAL NOT NULL,
            error TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS goal_stop_intents (
            goal_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS goal_native_sessions (
            goal_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            profile TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS goal_waits (
            goal_id TEXT PRIMARY KEY,
            wake_at REAL,
            watch_path TEXT,
            reason TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS judge_deliveries (
            event_id INTEGER PRIMARY KEY,
            attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0,
            result_json TEXT,
            error TEXT
        );
        CREATE TABLE IF NOT EXISTS active_goals (
            goal_id TEXT PRIMARY KEY,
            parent_goal_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            objective TEXT NOT NULL,
            done_criteria TEXT NOT NULL,
            scope TEXT NOT NULL,
            budget TEXT NOT NULL,
            session_id TEXT NOT NULL,
            pid INTEGER,
            external_job_ids TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            paused_by_ancestor TEXT,
            needs_wake INTEGER NOT NULL DEFAULT 1,
            pending_signals TEXT NOT NULL DEFAULT '[]',
            result_json TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            deadline_at REAL,
            category TEXT,
            observed_models TEXT NOT NULL DEFAULT '[]',
            backend TEXT,
            backend_args TEXT NOT NULL DEFAULT '[]',
            handoff_json TEXT,
            checklist_json TEXT NOT NULL DEFAULT '[]',
            session_compactions INTEGER NOT NULL DEFAULT 0,
            handoff_requested INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS active_goals_parent ON active_goals(parent_goal_id);
        CREATE INDEX IF NOT EXISTS active_goals_request ON active_goals(request_id, status);
        CREATE INDEX IF NOT EXISTS active_goals_status ON active_goals(status, needs_wake);

        CREATE TABLE IF NOT EXISTS goal_shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_id TEXT NOT NULL,
            shift_seq INTEGER NOT NULL,
            backend TEXT,
            backend_args TEXT NOT NULL DEFAULT '[]',
            session_id TEXT NOT NULL DEFAULT '',
            reused_session INTEGER NOT NULL DEFAULT 0,
            rotation_reason TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            exit_code INTEGER,
            outcome TEXT,
            handoff_snapshot TEXT,
            observed_models TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS goal_shifts_goal ON goal_shifts(goal_id, shift_seq);

        CREATE TABLE IF NOT EXISTS judge_verdicts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            decision TEXT NOT NULL,
            summary TEXT NOT NULL,
            feedback TEXT NOT NULL DEFAULT '[]',
            artifacts TEXT NOT NULL DEFAULT '[]',
            evidence TEXT,
            attempt INTEGER NOT NULL DEFAULT 1,
            runtime TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS judge_verdicts_request
            ON judge_verdicts(request_id, generation, id);
    ''')
    existing_cols = {row[1] for row in db.execute('PRAGMA table_info(active_goals)')}
    migrations = (
        ('backend', 'TEXT'),
        ('backend_args', "TEXT NOT NULL DEFAULT '[]'"),
        ('handoff_json', 'TEXT'),
        ('checklist_json', "TEXT NOT NULL DEFAULT '[]'"),
        ('session_compactions', 'INTEGER NOT NULL DEFAULT 0'),
        ('handoff_requested', 'INTEGER NOT NULL DEFAULT 0'),
    )
    for col, col_def in migrations:
        if col not in existing_cols:
            db.execute(f'ALTER TABLE active_goals ADD COLUMN {col} {col_def}')


def default_process_killer(pid: int) -> bool:
    """Terminate an owned process group and confirm exit before reporting success."""
    if not pid or pid <= 0:
        return False
    # Runner children are group leaders. Never signal the caller's own group.
    try:
        grouped = os.getpgid(pid) == pid
    except ProcessLookupError:
        grouped = True
    except OSError:
        return False
    def alive():
        if not grouped:
            return is_pid_alive(pid)
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # Zombies cannot execute; parent reap may occur after this synchronous call.
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / 'stat').read_text().rsplit(') ', 1)[1].split()
                if int(fields[2]) == pid and fields[0] != 'Z':
                    return True
            except (OSError, ValueError, IndexError):
                continue
        return False
    for sig, timeout in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 2.0)):
        if not alive():
            return True
        try:
            (os.killpg if grouped else os.kill)(pid, sig)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not alive():
                return True
            time.sleep(.02)
    return not alive()


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        try:
            return Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[0] != 'Z'
        except (OSError, IndexError):
            return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _nonempty_str(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be a non-empty string')
    return value.strip()


def _is_path_key(key: str) -> bool:
    return key == 'paths' or key.endswith('_paths') or key.endswith('.paths')


def _is_non_additive_limit(key: str) -> bool:
    return key == 'wall_hours' or key.endswith('_hours') or key.startswith('max_single_')


def _normalize_path(raw: str) -> str:
    text = _nonempty_str(raw, 'path entry')
    return str(Path(text).expanduser().resolve())


def _path_within(child_path: str, parent_paths: list[str]) -> bool:
    child = Path(child_path).expanduser().resolve()
    for candidate in parent_paths:
        parent = Path(candidate).expanduser().resolve()
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            continue
    return False


def _parse_budget(raw_budget: dict | None, extra_writable_paths: list[str] | None = None) -> dict:
    """Parse generic 3-layer budget: limits (numeric), allowed (allowlists), constraints (natural language)."""
    if raw_budget is None:
        raw_budget = {}
    if not isinstance(raw_budget, dict):
        raise ValueError('budget must be an object')

    raw_limits = raw_budget.get('limits') or {}
    if not isinstance(raw_limits, dict):
        raise ValueError('budget.limits must be an object mapping resource keys to numbers')
    limits: dict[str, float | int] = {}
    for k, v in raw_limits.items():
        key = _nonempty_str(k, 'budget.limits key')
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f'budget.limits[{key!r}] must be a non-negative number')
        if key == 'wall_hours' and v <= 0:
            raise ValueError('budget.limits["wall_hours"] must be positive')
        limits[key] = v

    raw_allowed = raw_budget.get('allowed') or {}
    if not isinstance(raw_allowed, dict):
        raise ValueError('budget.allowed must be an object mapping category keys to string lists')
    allowed: dict[str, list[str]] = {}
    for k, vals in raw_allowed.items():
        key = _nonempty_str(k, 'budget.allowed key')
        if not isinstance(vals, list):
            raise ValueError(f'budget.allowed[{key!r}] must be a list of strings')
        if _is_path_key(key):
            allowed[key] = list(dict.fromkeys(_normalize_path(p) for p in vals))
        else:
            allowed[key] = list(dict.fromkeys(_nonempty_str(v, f'budget.allowed[{key!r}]') for v in vals))

    if extra_writable_paths:
        merged = list(dict.fromkeys([
            *allowed.get('writable_paths', []),
            *(_normalize_path(p) for p in extra_writable_paths),
        ]))
        allowed['writable_paths'] = merged

    raw_constraints = raw_budget.get('constraints') or []
    if not isinstance(raw_constraints, list):
        raise ValueError('budget.constraints must be a list of natural-language strings')
    constraints = list(dict.fromkeys(
        _nonempty_str(c, 'budget.constraints entry') for c in raw_constraints))

    return {
        'limits': limits,
        'allowed': allowed,
        'constraints': constraints,
    }


def parse_goal_spec(spec, *, caller_goal_id: str = 'root') -> dict:
    """Parse and validate a structured /goal contract (dict or YAML string)."""
    if isinstance(spec, str):
        try:
            import hermes_yaml as yaml
            loaded = yaml.safe_load(spec)
        except ModuleNotFoundError:
            try:
                import yaml
                loaded = yaml.safe_load(spec)
            except ModuleNotFoundError:
                from ruamel.yaml import YAML
                loaded = YAML(typ='safe').load(spec)
        if not isinstance(loaded, dict):
            raise ValueError('goal YAML must decode to an object')
        data = dict(loaded)
    elif isinstance(spec, dict):
        data = dict(spec)
    else:
        raise ValueError('goal specification must be an object or YAML string')

    goal_id = data.get('goal_id')
    if goal_id is None or (isinstance(goal_id, str) and not goal_id.strip()):
        goal_id = 'g_' + uuid4().hex[:10]
    else:
        goal_id = _nonempty_str(goal_id, 'goal_id')
        if goal_id == 'root':
            raise ValueError('goal_id cannot be reserved name "root"')

    parent_goal_id = data.get('parent_goal_id') or caller_goal_id or 'root'
    parent_goal_id = _nonempty_str(parent_goal_id, 'parent_goal_id')
    if caller_goal_id and parent_goal_id != caller_goal_id:
        raise PermissionError(
            f'caller {caller_goal_id!r} cannot forge parent_goal_id {parent_goal_id!r}')

    req_ref = data.get('request_ref')
    if isinstance(req_ref, dict):
        request_id = _nonempty_str(req_ref.get('id'), 'request_ref.id')
        generation = req_ref.get('generation')
    else:
        request_id = _nonempty_str(data.get('request_id'), 'request_ref.id')
        generation = data.get('generation')
    if type(generation) is not int or generation < 1:
        raise ValueError('request_ref.generation must be a positive integer')

    objective = _nonempty_str(data.get('objective'), 'objective')
    done_criteria = _nonempty_str(data.get('done_criteria'), 'done_criteria')

    raw_scope = data.get('scope')
    if raw_scope is None:
        raw_scope = {}
    if not isinstance(raw_scope, dict):
        raise ValueError('scope must be an object')
    readable = raw_scope.get('readable_requests')
    if not isinstance(readable, list) or not readable:
        readable = [request_id]
    readable = list(dict.fromkeys(_nonempty_str(r, 'scope.readable_requests') for r in readable))
    if request_id not in readable:
        raise ValueError('scope.readable_requests must include request_ref.id')

    scope_paths = raw_scope.get('writable_paths')
    if scope_paths is not None and not isinstance(scope_paths, list):
        raise ValueError('scope.writable_paths must be a list of paths')

    can_ask_human = raw_scope.get('can_ask_human', False)
    if type(can_ask_human) is not bool:
        raise ValueError('scope.can_ask_human must be a boolean')
    if can_ask_human:
        raise AttenuationError('non-root goals must have scope.can_ask_human = false')

    budget = _parse_budget(data.get('budget'), extra_writable_paths=scope_paths)
    category = normalize_category(data.get('category'))

    return {
        'goal_id': goal_id,
        'parent_goal_id': parent_goal_id,
        'request_ref': {'id': request_id, 'generation': generation},
        'objective': objective,
        'done_criteria': done_criteria,
        'scope': {
            'readable_requests': readable,
            'can_ask_human': False,
        },
        'budget': budget,
        'category': category,
    }


def check_category_allowed(goal: dict) -> None:
    """Enforce ``budget.allowed.category`` (inherited monotonically like any allowlist).

    Omitting ``category`` means the ancor-exec default model and is always allowed.
    """
    category = goal.get('category')
    allowed = (goal.get('budget') or {}).get('allowed') or {}
    if category is not None and 'category' in allowed and category not in allowed['category']:
        raise AttenuationError(
            f"category {category!r} is not in budget.allowed.category {allowed['category']}")


def validate_and_inherit_attenuation(parent: dict, child: dict, active_siblings: list[dict],
                                     *, now: float | None = None) -> dict:
    """Enforce generic monotonic attenuation (limits, allowed, constraints) and inherit parent bounds."""
    if child['scope'].get('can_ask_human'):
        raise AttenuationError('child goal cannot set can_ask_human=true')

    parent_readable = set(parent['scope']['readable_requests'])
    child_readable = set(child['scope']['readable_requests'])
    if not child_readable <= parent_readable:
        extra = sorted(child_readable - parent_readable)
        raise AttenuationError(
            f"child readable_requests {extra} exceeds parent scope {sorted(parent_readable)}")

    p_budget = parent['budget']
    c_budget = child['budget']

    # 1. Generic numeric limits attenuation
    c_limits = dict(c_budget['limits'])
    for key, p_cap in p_budget['limits'].items():
        if _is_non_additive_limit(key):
            if key in c_limits:
                if float(c_limits[key]) > float(p_cap):
                    raise AttenuationError(
                        f"child limit {key!r} ({c_limits[key]}) exceeds parent limit ({p_cap})")
                if key == 'wall_hours' and now is not None and parent.get('deadline_at') is not None:
                    rem_h = max(0.0, (float(parent['deadline_at']) - float(now)) / 3600.0)
                    if float(c_limits[key]) > rem_h + 1e-6:
                        raise AttenuationError(
                            f"child wall_hours ({c_limits[key]}) exceeds parent remaining wall time ({rem_h:.2f}h)")
            else:
                # Inherit parent's non-additive cap so child cannot bypass it
                c_limits[key] = p_cap
        else:
            # Additive numeric resource: sum(active siblings) + child <= parent_cap
            # If child omits a parent-limited additive key, its allocation is 0 (cannot bypass parent).
            c_val = float(c_limits.get(key, 0))
            if key not in c_limits:
                c_limits[key] = 0
            sibling_sum = sum(float(s['budget']['limits'].get(key, 0)) for s in active_siblings)
            if sibling_sum + c_val > float(p_cap) + 1e-9:
                raise AttenuationError(
                    f"child limit {key!r} ({c_val:g}) plus active siblings ({sibling_sum:g}) "
                    f"exceeds parent limit ({p_cap:g})")

    # 2. Generic discrete allowlists attenuation
    c_allowed = dict(c_budget['allowed'])
    for key, p_vals in p_budget['allowed'].items():
        if key not in c_allowed:
            # Inherit parent's allowlist unchanged
            c_allowed[key] = list(p_vals)
            continue
        c_vals = c_allowed[key]
        if _is_path_key(key):
            for path in c_vals:
                if not _path_within(path, p_vals):
                    raise AttenuationError(
                        f"child allowed {key!r} path {path!r} is outside parent {p_vals}")
        else:
            extra = sorted(set(c_vals) - set(p_vals))
            if extra:
                raise AttenuationError(
                    f"child allowed {key!r} {extra} exceeds parent allowlist {p_vals}")

    # 3. Natural-language soft constraints: auto-inherit all parent constraints + append child's
    merged_constraints = list(dict.fromkeys([
        *p_budget.get('constraints', []),
        *c_budget.get('constraints', []),
    ]))

    return {
        **child,
        'budget': {
            'limits': c_limits,
            'allowed': c_allowed,
            'constraints': merged_constraints,
        },
    }


def validate_goal_result(result: dict, *, expected_goal_id: str | None = None) -> dict:
    """Validate structured GoalResult receipt (child -> parent)."""
    if not isinstance(result, dict):
        raise ValueError('GoalResult must be an object')
    goal_id = _nonempty_str(result.get('goal_id') or expected_goal_id, 'goal_id')
    if expected_goal_id and goal_id != expected_goal_id:
        raise ValueError(f'GoalResult goal_id {goal_id!r} does not match {expected_goal_id!r}')
    generation = result.get('request_generation')
    if type(generation) is not int or generation < 1:
        raise ValueError('request_generation must be a positive integer')
    status = result.get('status')
    if status not in TERMINAL_GOAL_STATUSES:
        raise ValueError(f'status must be one of {sorted(TERMINAL_GOAL_STATUSES)}')
    summary = _nonempty_str(result.get('summary'), 'summary')

    raw_artifacts = result.get('artifacts', [])
    if not isinstance(raw_artifacts, list):
        raise ValueError('artifacts must be a list')
    artifacts = []
    for item in raw_artifacts:
        if not isinstance(item, dict):
            raise ValueError('each artifact must be an object with path and desc')
        artifacts.append({
            'path': _nonempty_str(item.get('path'), 'artifact.path'),
            'desc': _nonempty_str(item.get('desc'), 'artifact.desc'),
        })

    metrics = result.get('metrics', {})
    if not isinstance(metrics, dict):
        raise ValueError('metrics must be an object')

    open_issues = result.get('open_issues', [])
    if not isinstance(open_issues, list) or any(not isinstance(i, str) or not i.strip() for i in open_issues):
        raise ValueError('open_issues must be a list of non-empty strings')
    if status in {'blocked', 'infeasible'} and not open_issues:
        raise ValueError(f'status={status!r} requires at least one entry in open_issues')

    return {
        'goal_id': goal_id,
        'request_generation': generation,
        'status': status,
        'summary': summary,
        'artifacts': artifacts,
        'metrics': metrics,
        'open_issues': open_issues,
    }


HANDOFF_MAX_BYTES = 3072
CHECKLIST_STATUSES = frozenset({'pending', 'in_progress', 'done', 'skipped'})
ROTATION_REASONS = frozenset({
    'first_run',
    'agent_handoff',
    'compaction_limit',
    'backend_fallback',
})


def validate_handoff(raw: dict, *, now: float, shift_seq: int = 0) -> dict:
    """Validate and normalize a bounded (<= 3KB) shift handoff ledger entry."""
    if not isinstance(raw, dict):
        raise ValueError('handoff must be an object')
    allowed_keys = {'verified_progress', 'dead_ends', 'next_step', 'artifact_refs', 'updated_at', 'shift_seq'}
    unknown = set(raw) - allowed_keys
    if unknown:
        raise ValueError('unsupported handoff fields: ' + ', '.join(sorted(unknown)))

    vp_raw = raw.get('verified_progress')
    if isinstance(vp_raw, str):
        verified_progress = [_nonempty_str(vp_raw, 'handoff.verified_progress')]
    elif isinstance(vp_raw, list):
        verified_progress = [_nonempty_str(item, 'handoff.verified_progress[]') for item in vp_raw]
    else:
        raise ValueError('handoff.verified_progress must be a non-empty string or list of strings')

    next_step = _nonempty_str(raw.get('next_step'), 'handoff.next_step')

    de_raw = raw.get('dead_ends', [])
    if not isinstance(de_raw, list):
        raise ValueError('handoff.dead_ends must be a list of strings')
    dead_ends = [_nonempty_str(item, 'handoff.dead_ends[]') for item in de_raw]

    ar_raw = raw.get('artifact_refs', [])
    if not isinstance(ar_raw, list):
        raise ValueError('handoff.artifact_refs must be a list of strings')
    artifact_refs = [_nonempty_str(item, 'handoff.artifact_refs[]') for item in ar_raw]

    normalized = {
        'verified_progress': verified_progress,
        'dead_ends': dead_ends,
        'next_step': next_step,
        'artifact_refs': artifact_refs,
        'updated_at': float(now),
        'shift_seq': int(shift_seq),
    }
    encoded_size = len(json.dumps(normalized, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    if encoded_size > HANDOFF_MAX_BYTES:
        raise ValueError(
            f'handoff exceeds {HANDOFF_MAX_BYTES} byte limit ({encoded_size} bytes); keep it concise and store bulk logs on disk'
        )
    return normalized


def validate_checklist(raw: list) -> list[dict]:
    """Validate optional structured goal checklist items."""
    if not isinstance(raw, list):
        raise ValueError('checklist must be a list of item objects')
    seen_ids: set[str] = set()
    items: list[dict] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f'checklist[{idx}] must be an object')
        item_id = _nonempty_str(entry.get('id'), f'checklist[{idx}].id')
        if item_id in seen_ids:
            raise ValueError(f'duplicate checklist item id {item_id!r}')
        seen_ids.add(item_id)
        text = _nonempty_str(entry.get('item'), f'checklist[{idx}].item')
        status = str(entry.get('status') or 'pending').strip().lower()
        if status not in CHECKLIST_STATUSES:
            raise ValueError(f'checklist[{idx}].status must be one of {sorted(CHECKLIST_STATUSES)}')
        out = {'id': item_id, 'item': text, 'status': status}
        if entry.get('verify_hint') is not None and str(entry['verify_hint']).strip():
            out['verify_hint'] = str(entry['verify_hint']).strip()
        if entry.get('evidence') is not None and str(entry['evidence']).strip():
            out['evidence'] = str(entry['evidence']).strip()
        items.append(out)
    return items


def _decode_shift(row) -> dict:
    item = dict(row)
    item['backend_args'] = json.loads(item.get('backend_args') or '[]')
    item['reused_session'] = bool(item.get('reused_session'))
    item['handoff_snapshot'] = json.loads(item['handoff_snapshot']) if item.get('handoff_snapshot') else None
    item['observed_models'] = json.loads(item.get('observed_models') or '[]')
    return item


def _decode_goal(row) -> dict:
    item = dict(row)
    item['scope'] = json.loads(item['scope'])
    item['budget'] = json.loads(item['budget'])
    item['external_job_ids'] = json.loads(item['external_job_ids'])
    item['pending_signals'] = json.loads(item['pending_signals'])
    item['result'] = json.loads(item['result_json']) if item.get('result_json') else None
    item['needs_wake'] = bool(item['needs_wake'])
    item['observed_models'] = json.loads(item.get('observed_models') or '[]')
    item['backend'] = item.get('backend')
    item['backend_args'] = json.loads(item.get('backend_args') or '[]')
    item['handoff'] = json.loads(item['handoff_json']) if item.get('handoff_json') else None
    item['checklist'] = json.loads(item.get('checklist_json') or '[]')
    item['session_compactions'] = int(item.get('session_compactions') or 0)
    item['handoff_requested'] = bool(item.get('handoff_requested'))
    item['request_ref'] = {'id': item['request_id'], 'generation': item['generation']}
    return item


class GoalStore:
    """Thin deterministic substrate over active_goals inside requirements.db."""

    def __init__(self, store, *, clock=time.time, global_limits: dict[str, float | int] | None = None,
                 category_router=None):
        self.store = store
        self.clock = clock
        self.global_limits = _parse_budget({'limits': global_limits or {}})['limits']
        if global_limits is not None:
            with self.store._transaction() as db:
                db.execute('INSERT OR REPLACE INTO goal_runtime_settings(name, value) VALUES (?, ?)',
                           ('global_limits', json.dumps(self.global_limits)))
        self.category_router = category_router

    def _global_limits_db(self, db) -> dict:
        row = db.execute('SELECT value FROM goal_runtime_settings WHERE name=?',
                         ('global_limits',)).fetchone()
        return json.loads(row['value']) if row else self.global_limits

    def _validate_category(self, category: str | None) -> str | None:
        if category is None:
            return None
        if self.category_router is None:
            raise CategoryError(
                f'category {category!r} requested but no model routing is configured; '
                'omit category to use the ancor-exec default model')
        return self.category_router.validate(category)

    def _get(self, db, goal_id: str) -> dict:
        row = db.execute('SELECT * FROM active_goals WHERE goal_id=?', (goal_id,)).fetchone()
        if row is None:
            raise KeyError(goal_id)
        return _decode_goal(row)

    def _children(self, db, parent_goal_id: str) -> list[dict]:
        rows = db.execute(
            'SELECT * FROM active_goals WHERE parent_goal_id=? ORDER BY created_at, goal_id',
            (parent_goal_id,)).fetchall()
        return [_decode_goal(r) for r in rows]

    def _descendants(self, db, goal_id: str) -> list[dict]:
        result = []
        queue = [goal_id]
        seen = {goal_id}
        while queue:
            current = queue.pop(0)
            for child in self._children(db, current):
                cid = child['goal_id']
                if cid not in seen:
                    seen.add(cid)
                    result.append(child)
                    queue.append(cid)
        return result

    def _ancestors(self, db, goal_id: str) -> list[dict]:
        chain = []
        current = self._get(db, goal_id)
        seen = {goal_id}
        while current['parent_goal_id'] != 'root':
            pid = current['parent_goal_id']
            if pid in seen:
                break
            seen.add(pid)
            parent = self._get(db, pid)
            chain.append(parent)
            current = parent
        return chain

    def _is_ancestor(self, db, ancestor_id: str, target_id: str) -> bool:
        if ancestor_id == 'root':
            return True
        if ancestor_id == target_id:
            return False
        return any(node['goal_id'] == ancestor_id for node in self._ancestors(db, target_id))

    def _require_authority(self, db, caller_goal_id: str, target_id: str, *, allow_self: bool = False) -> None:
        if caller_goal_id == 'root':
            return
        if allow_self and caller_goal_id == target_id:
            return
        if not self._is_ancestor(db, caller_goal_id, target_id):
            raise PermissionError(
                f'caller {caller_goal_id!r} is not root or an ancestor of goal {target_id!r}')

    def get_goal(self, goal_id: str) -> dict:
        with self.store._transaction() as db:
            return self._get(db, goal_id)

    def list_goals(self, *, request_id: str | None = None, parent_goal_id: str | None = None,
                   status: str | None = None, include_terminal: bool = False) -> list[dict]:
        clauses = []
        params = []
        if request_id is not None:
            clauses.append('request_id=?')
            params.append(request_id)
        if parent_goal_id is not None:
            clauses.append('parent_goal_id=?')
            params.append(parent_goal_id)
        if status is not None:
            clauses.append('status=?')
            params.append(status)
        elif not include_terminal:
            placeholders = ','.join('?' for _ in ACTIVE_GOAL_STATUSES)
            clauses.append(f'status IN ({placeholders})')
            params.extend(sorted(ACTIVE_GOAL_STATUSES))
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with self.store._transaction() as db:
            rows = db.execute(
                f'SELECT * FROM active_goals{where} ORDER BY created_at, goal_id',
                params).fetchall()
            return [_decode_goal(r) for r in rows]

    def subtree(self, goal_id: str) -> list[dict]:
        with self.store._transaction() as db:
            root = self._get(db, goal_id)
            return [root, *self._descendants(db, goal_id)]

    def spawn_goal(self, spec, *, caller_goal_id: str = 'root', session_id: str | None = None) -> dict:
        """Persist a new /goal after verifying request state and generic monotonic attenuation."""
        parsed = parse_goal_spec(spec, caller_goal_id=caller_goal_id)
        parsed['category'] = self._validate_category(parsed['category'])
        now = float(self.clock())
        request_id = parsed['request_ref']['id']
        generation = parsed['request_ref']['generation']
        parent_id = parsed['parent_goal_id']

        with self.store._transaction() as db:
            req = self.store._get(db, 'requests', request_id)
            if req['status'] != 'active' or req.get('target_status') is not None:
                raise ValueError(f'request {request_id} is not stably active')
            if req['generation'] != generation:
                raise RuntimeError(
                    f"goal generation {generation} does not match current request generation {req['generation']}")
            if db.execute('SELECT 1 FROM active_goals WHERE goal_id=?', (parsed['goal_id'],)).fetchone():
                raise ValueError(f"goal_id {parsed['goal_id']!r} already exists")

            if parent_id != 'root':
                parent = self._get(db, parent_id)
                if db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?', (parent_id,)).fetchone():
                    raise RuntimeError('parent execution stop is unconfirmed; cannot spawn child')
                if parent['status'] not in {'running', 'waiting_external'}:
                    raise RuntimeError(
                        f"parent goal {parent_id} is {parent['status']}; cannot spawn child goal")
                siblings = [
                    child for child in self._children(db, parent_id)
                    if child['status'] in NON_TERMINAL_BUDGET_STATUSES
                ]
                parsed = validate_and_inherit_attenuation(parent, parsed, siblings, now=now)
                wall_hours = parsed['budget']['limits'].get('wall_hours')
                deadline = (now + float(wall_hours) * 3600.0) if wall_hours is not None else None
                parent_deadline = parent.get('deadline_at')
                if parent_deadline is not None:
                    deadline = min(deadline, float(parent_deadline)) if deadline is not None else float(parent_deadline)
            else:
                global_limits = self._global_limits_db(db)
                if global_limits:
                    active_l1 = [
                        g for g in self._children(db, 'root')
                        if g['status'] in NON_TERMINAL_BUDGET_STATUSES
                    ]
                    for key, cap in global_limits.items():
                        if _is_non_additive_limit(key):
                            requested = parsed['budget']['limits'].setdefault(key, cap)
                            if requested > cap:
                                raise AttenuationError(f'L1 limit {key!r} exceeds global limit ({cap:g})')
                            continue
                        # Missing allocation is zero, not unlimited. Persist it so
                        # child processes enforce the same bound without host config.
                        req_val = float(parsed['budget']['limits'].setdefault(key, 0))
                        allocated = sum(float(g['budget']['limits'].get(key, 0)) for g in active_l1)
                        if allocated + req_val > float(cap) + 1e-9:
                            raise AttenuationError(
                                f"L1 allocation for {key!r} ({req_val:g}) plus existing L1s "
                                f"({allocated:g}) exceeds global limit ({cap:g})")
                wall_hours = parsed['budget']['limits'].get('wall_hours')
                deadline = (now + float(wall_hours) * 3600.0) if wall_hours is not None else None

            check_category_allowed(parsed)
            # Empty until Hermes has actually created a session. Timestamps and
            # pending recovery signals do not establish session identity.
            sid = session_id or ''
            db.execute(
                'INSERT INTO active_goals('
                'goal_id, parent_goal_id, request_id, generation, objective, done_criteria, '
                'scope, budget, session_id, pid, external_job_ids, status, paused_by_ancestor, '
                'needs_wake, pending_signals, result_json, created_at, updated_at, deadline_at, category) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 1, ?, NULL, ?, ?, ?, ?)',
                (
                    parsed['goal_id'], parent_id, request_id, generation,
                    parsed['objective'], parsed['done_criteria'],
                    json.dumps(parsed['scope'], ensure_ascii=False),
                    json.dumps(parsed['budget'], ensure_ascii=False),
                    sid, '[]', 'running', '[]', now, now, deadline, parsed['category'],
                ))
            if parent_id == 'root' and req.get('observed_generation', 0) < generation:
                db.execute('UPDATE requests SET observed_generation=? WHERE id=?',
                           (generation, request_id))
            return self._get(db, parsed['goal_id'])

    def record_observed_model(self, goal_id: str, model: str, provider: str | None = None) -> bool:
        """Append one actually-used (model, provider) pair, observed by Hermes' post_api_request hook."""
        model = (model or '').strip()
        if not model:
            return False
        entry = {'model': model, 'provider': (provider or '').strip() or None}
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            seen = list(goal['observed_models'])
            if entry in seen:
                return False
            seen.append(entry)
            db.execute('UPDATE active_goals SET observed_models=? WHERE goal_id=?',
                       (json.dumps(seen, ensure_ascii=False), goal_id))
            return True

    def read_request_for_goal(self, goal_id: str, request_id: str) -> dict:
        """Direct authoritative DB read for a non-root goal, enforcing scope.readable_requests."""
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if request_id not in goal['scope']['readable_requests']:
                raise PermissionError(
                    f'goal {goal_id} is not authorized to read request {request_id}')
            req = self.store._get(db, 'requests', request_id)
            points = self.store._points(db, request_id)
            grants = [dict(r) for r in db.execute(
                'SELECT id, action, target, scope FROM grants '
                'WHERE request_id=? AND revoked_change_id IS NULL ORDER BY created_at, id',
                (request_id,))]
            from .request_contract import FIELDS
            return {
                'request_id': req['id'],
                'title': req['title'],
                'status': req['status'],
                'generation': req['generation'],
                'content_mode': req['content_mode'],
                'fields': {
                    field: [{'point_id': p['point_id'], 'version_id': p['version_id'], 'body': p['body']}
                            for p in points if p['field'] == field]
                    for field in FIELDS
                },
                **({'brief': req['brief']} if req['content_mode'] != 'points' else {}),
                'grants': grants,
            }

    def signal_goal(self, goal_id: str, kind: str, payload: dict, *, caller_goal_id: str = 'root') -> dict:
        """Send a control signal (steer / update_generation) down the tree."""
        if kind not in {'steer', 'update_generation', 'child_result', 'watcher_event', 'recovery'}:
            raise ValueError(f'unsupported signal kind {kind!r}')
        now = float(self.clock())
        with self.store._transaction() as db:
            if goal_id == 'root':
                raise PermissionError(
                    "ancor_goal_signal is parent->child only and cannot target 'root'; "
                    "to report upward to parent/root, use ancor_goal_report"
                )
            goal = self._get(db, goal_id)
            if kind in {'steer', 'update_generation'}:
                self._require_authority(db, caller_goal_id, goal_id)
            if goal['status'] in TERMINAL_GOAL_STATUSES:
                if not (goal['status'] == 'blocked' and kind in {'steer', 'update_generation'}):
                    raise RuntimeError(f"cannot signal terminal goal {goal_id} ({goal['status']})")
            signals = list(goal['pending_signals'])
            signal_entry = {'kind': kind, 'payload': dict(payload), 'at': now}
            signals.append(signal_entry)
            new_gen = goal['generation']
            if kind == 'update_generation':
                req = self.store._get(db, 'requests', goal['request_id'])
                requested_gen = payload.get('generation', req['generation'])
                if type(requested_gen) is not int or requested_gen < 1:
                    raise ValueError('update_generation requires positive integer generation')
                new_gen = requested_gen
                signal_entry['payload']['generation'] = new_gen
                signal_entry['payload'].setdefault(
                    'instruction',
                    'Re-read authoritative requirement text directly from DB via ancor_request_read.')
                if caller_goal_id == 'root':
                    db.execute('UPDATE requests SET observed_generation=? WHERE id=?',
                               (new_gen, goal['request_id']))
            needs_wake = 0 if goal['status'] == 'paused' else 1
            unblocking = goal['status'] == 'blocked'
            new_status = 'running' if ((goal['status'] == 'waiting_external' or unblocking) and needs_wake) else goal['status']
            if needs_wake:
                db.execute('DELETE FROM goal_waits WHERE goal_id=?', (goal_id,))
            if unblocking:
                db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
                db.execute(
                    'UPDATE active_goals SET generation=?, pending_signals=?, needs_wake=?, '
                    'status=?, result_json=NULL, updated_at=? WHERE goal_id=?',
                    (new_gen, json.dumps(signals, ensure_ascii=False), needs_wake, new_status, now, goal_id))
            else:
                db.execute(
                    'UPDATE active_goals SET generation=?, pending_signals=?, needs_wake=?, '
                    'status=?, updated_at=? WHERE goal_id=?',
                    (new_gen, json.dumps(signals, ensure_ascii=False), needs_wake, new_status, now, goal_id))
            return self._get(db, goal_id)

    def wait_goal(self, goal_id: str, *, wake_after_seconds: float | None = None,
                  wake_at: float | None = None, watch_path: str | None = None,
                  reason: str = '', handoff: dict | None = None,
                  checklist: list[dict] | None = None) -> dict:
        """Park a running goal in waiting_external until wake_at or watch_path exists (zero LLM cost).

        Optionally updates the shift handoff ledger and structured checklist atomically in the same transaction.
        """
        now = float(self.clock())
        target_wake = None
        if wake_after_seconds is not None:
            if isinstance(wake_after_seconds, bool) or not isinstance(wake_after_seconds, (int, float)) or not math.isfinite(wake_after_seconds) or wake_after_seconds <= 0:
                raise ValueError('wake_after_seconds must be a positive number')
            target_wake = now + float(wake_after_seconds)
        if wake_at is not None:
            if isinstance(wake_at, bool) or not isinstance(wake_at, (int, float)) or not math.isfinite(wake_at) or wake_at <= 0:
                raise ValueError('wake_at must be a positive epoch timestamp')
            target_wake = float(wake_at) if target_wake is None else min(target_wake, float(wake_at))
        clean_path = None
        if watch_path is not None and str(watch_path).strip():
            clean_path = str(Path(str(watch_path).strip()).expanduser())
        if target_wake is None and clean_path is None:
            raise ValueError('wait_goal requires wake_after_seconds, wake_at, or watch_path')
        clean_reason = str(reason or '').strip()
        validated_checklist = validate_checklist(checklist) if checklist is not None else None
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal['status'] not in {'running', 'waiting_external'}:
                raise RuntimeError(f"goal {goal_id} is {goal['status']}, not running or waiting_external")
            if db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?', (goal_id,)).fetchone():
                raise RuntimeError('execution stop is unconfirmed; wait rejected')
            shift_seq = int(db.execute(
                'SELECT COALESCE(MAX(shift_seq), 0) FROM goal_shifts WHERE goal_id=?', (goal_id,)
            ).fetchone()[0])
            validated_handoff = (
                validate_handoff(handoff, now=now, shift_seq=shift_seq) if handoff is not None else None
            )
            db.execute(
                'INSERT OR REPLACE INTO goal_waits(goal_id, wake_at, watch_path, reason, created_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (goal_id, target_wake, clean_path, clean_reason, now))
            set_clauses = ["status='waiting_external'", 'needs_wake=0', 'updated_at=?']
            params: list = [now]
            if validated_handoff is not None:
                set_clauses.append('handoff_json=?')
                params.append(json.dumps(validated_handoff, ensure_ascii=False))
            if validated_checklist is not None:
                set_clauses.append('checklist_json=?')
                params.append(json.dumps(validated_checklist, ensure_ascii=False))
            params.append(goal_id)
            db.execute(f"UPDATE active_goals SET {', '.join(set_clauses)} WHERE goal_id=?", params)
            db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
            return {
                'goal_id': goal_id,
                'status': 'waiting_external',
                'wake_at': target_wake,
                'watch_path': clean_path,
                'reason': clean_reason,
                **({'handoff': validated_handoff} if validated_handoff is not None else {}),
                **({'checklist': validated_checklist} if validated_checklist is not None else {}),
                'hint': (
                    'Goal is now parked in waiting_external; end this turn now without further '
                    'tool calls so the watcher can resume you when ready.'
                ),
            }

    def handoff_goal(
        self,
        goal_id: str,
        *,
        handoff: dict,
        checklist: list[dict] | None = None,
        max_shifts_per_goal: int = 20,
    ) -> dict:
        """Persist shift handoff, discard current session_id, and schedule a fresh shift.

        Anti-loop guard: transitions to ``blocked`` if total shifts reach ``max_shifts_per_goal``
        or 3 consecutive agent_handoffs make no progress on verified_progress/checklist.
        """
        now = float(self.clock())
        validated_checklist = validate_checklist(checklist) if checklist is not None else None
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal['status'] != 'running':
                raise RuntimeError(f"goal {goal_id} is {goal['status']}, not running")
            if db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?', (goal_id,)).fetchone():
                raise RuntimeError('execution stop is unconfirmed; handoff rejected')
            shift_seq = int(db.execute(
                'SELECT COALESCE(MAX(shift_seq), 0) FROM goal_shifts WHERE goal_id=?', (goal_id,)
            ).fetchone()[0])
            validated_handoff = validate_handoff(handoff, now=now, shift_seq=shift_seq)
            effective_checklist = validated_checklist if validated_checklist is not None else goal['checklist']

            # Anti-loop check 1: max shifts reached
            if shift_seq >= max_shifts_per_goal:
                db.execute(
                    'UPDATE active_goals SET handoff_json=?, checklist_json=?, updated_at=? WHERE goal_id=?',
                    (
                        json.dumps(validated_handoff, ensure_ascii=False),
                        json.dumps(effective_checklist, ensure_ascii=False),
                        now,
                        goal_id,
                    ),
                )
                result = validate_goal_result({
                    'goal_id': goal_id,
                    'request_generation': goal['generation'],
                    'status': 'blocked',
                    'summary': f'Reached max_shifts_per_goal ({max_shifts_per_goal}) during handoff; escalating to parent.',
                    'open_issues': [f'shift_limit_exceeded: {shift_seq} >= {max_shifts_per_goal}'],
                })
                return {**self._report_result_db(db, goal, result, now), 'blocked_by_guard': 'max_shifts_per_goal'}

            # Anti-loop check 2: 3 consecutive agent_handoff shifts with identical verified_progress & checklist
            recent = db.execute(
                'SELECT rotation_reason, handoff_snapshot FROM goal_shifts '
                'WHERE goal_id=? ORDER BY shift_seq DESC LIMIT 3',
                (goal_id,),
            ).fetchall()
            prev_handoff = goal.get('handoff')
            stagnant = False
            if (
                prev_handoff is not None
                and prev_handoff.get('verified_progress') == validated_handoff['verified_progress']
                and effective_checklist == goal['checklist']
                and len(recent) >= 2
                and all(r['rotation_reason'] == 'agent_handoff' for r in recent[:2])
            ):
                prior_snaps = [json.loads(r['handoff_snapshot']) for r in recent[:2] if r['handoff_snapshot']]
                if len(prior_snaps) == 2 and all(
                    s.get('verified_progress') == validated_handoff['verified_progress'] for s in prior_snaps
                ):
                    stagnant = True

            if stagnant:
                db.execute(
                    'UPDATE active_goals SET handoff_json=?, checklist_json=?, updated_at=? WHERE goal_id=?',
                    (
                        json.dumps(validated_handoff, ensure_ascii=False),
                        json.dumps(effective_checklist, ensure_ascii=False),
                        now,
                        goal_id,
                    ),
                )
                result = validate_goal_result({
                    'goal_id': goal_id,
                    'request_generation': goal['generation'],
                    'status': 'blocked',
                    'summary': 'Detected 3 consecutive handoffs without verified progress; escalating to parent.',
                    'open_issues': ['stagnant_handoff_loop: verified_progress and checklist unchanged across 3 handoffs'],
                })
                return {**self._report_result_db(db, goal, result, now), 'blocked_by_guard': 'stagnant_handoff_loop'}

            db.execute(
                "UPDATE active_goals SET handoff_json=?, checklist_json=?, session_id='', "
                'session_compactions=0, handoff_requested=1, needs_wake=1, updated_at=? '
                'WHERE goal_id=?',
                (
                    json.dumps(validated_handoff, ensure_ascii=False),
                    json.dumps(effective_checklist, ensure_ascii=False),
                    now,
                    goal_id,
                ),
            )
            db.execute('DELETE FROM goal_waits WHERE goal_id=?', (goal_id,))
            db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
            return {
                'goal_id': goal_id,
                'status': 'running',
                'needs_wake': True,
                'session_discarded': True,
                'handoff': validated_handoff,
                'checklist': effective_checklist,
                'hint': (
                    'Handoff saved and session discarded; end this turn now without further tool calls '
                    'so ANCOR can start the next shift with a fresh context.'
                ),
            }

    def list_shifts(self, goal_id: str) -> list[dict]:
        with self.store._transaction() as db:
            rows = db.execute(
                'SELECT * FROM goal_shifts WHERE goal_id=? ORDER BY shift_seq, id', (goal_id,)
            ).fetchall()
            return [_decode_shift(r) for r in rows]

    def enforce_shift_limit(self, goal_id: str, *, max_shifts_per_goal: int) -> dict | None:
        """If goal has already reached max_shifts_per_goal, deterministically block it and return result."""
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal['status'] != 'running':
                return None
            count = int(db.execute(
                'SELECT COUNT(*) FROM goal_shifts WHERE goal_id=?', (goal_id,)
            ).fetchone()[0])
            if count < max_shifts_per_goal:
                return None
            result = validate_goal_result({
                'goal_id': goal_id,
                'request_generation': goal['generation'],
                'status': 'blocked',
                'summary': f'Goal reached max_shifts_per_goal ({max_shifts_per_goal}); escalating to parent.',
                'open_issues': [f'shift_limit_exceeded: {count} >= {max_shifts_per_goal}'],
            })
            return self._report_result_db(db, goal, result, now)

    def record_compaction(self, goal_id: str, *, count: int = 1) -> int:
        inc = max(1, int(count))
        now = float(self.clock())
        with self.store._transaction() as db:
            db.execute(
                'UPDATE active_goals SET session_compactions = session_compactions + ?, updated_at=? WHERE goal_id=?',
                (inc, now, goal_id),
            )
            row = db.execute('SELECT session_compactions FROM active_goals WHERE goal_id=?', (goal_id,)).fetchone()
            if row is None:
                raise KeyError(goal_id)
            return int(row['session_compactions'])

    def start_shift(
        self,
        goal_id: str,
        *,
        backend: str | None,
        backend_args: list[str] | None,
        session_id: str,
        reused_session: bool,
        rotation_reason: str | None,
    ) -> dict:
        if rotation_reason is not None and rotation_reason not in ROTATION_REASONS:
            raise ValueError(f'invalid rotation_reason {rotation_reason!r}')
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            shift_seq = int(db.execute(
                'SELECT COALESCE(MAX(shift_seq), 0) FROM goal_shifts WHERE goal_id=?', (goal_id,)
            ).fetchone()[0]) + 1
            if reused_session:
                new_compactions = int(goal['session_compactions'])
                new_sid = session_id or goal['session_id']
            else:
                new_compactions = 0
                new_sid = ''
            db.execute(
                'UPDATE active_goals SET session_id=?, session_compactions=?, '
                'handoff_requested=0, updated_at=? WHERE goal_id=?',
                (new_sid, new_compactions, now, goal_id),
            )
            cur = db.execute(
                'INSERT INTO goal_shifts('
                'goal_id, shift_seq, backend, backend_args, session_id, reused_session, '
                'rotation_reason, started_at, handoff_snapshot) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    goal_id,
                    shift_seq,
                    backend,
                    json.dumps(list(backend_args or []), ensure_ascii=False),
                    new_sid,
                    int(bool(reused_session)),
                    rotation_reason,
                    now,
                    json.dumps(goal['handoff'], ensure_ascii=False) if goal.get('handoff') else None,
                ),
            )
            row = db.execute('SELECT * FROM goal_shifts WHERE id=?', (cur.lastrowid,)).fetchone()
            return _decode_shift(row)

    def finish_shift(
        self,
        shift_id: int,
        *,
        goal_id: str,
        exit_code: int | None,
        outcome: str,
    ) -> None:
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            db.execute(
                'UPDATE goal_shifts SET finished_at=?, exit_code=?, outcome=?, session_id=?, '
                'handoff_snapshot=?, observed_models=? WHERE id=?',
                (
                    now,
                    exit_code,
                    outcome,
                    goal['session_id'],
                    json.dumps(goal['handoff'], ensure_ascii=False) if goal.get('handoff') else None,
                    json.dumps(goal.get('observed_models') or [], ensure_ascii=False),
                    shift_id,
                ),
            )

    def update_goal_budget(self, goal_id: str, budget: dict, *, caller_goal_id: str = 'root',
                           reason: str | None = None) -> dict:
        """Dynamically update a non-terminal goal's 3-layer budget (e.g. to yield resources to higher-priority work)."""
        normalized = _parse_budget(budget)
        now = float(self.clock())
        with self.store._transaction() as db:
            self._require_authority(db, caller_goal_id, goal_id)
            goal = self._get(db, goal_id)
            if goal['status'] in TERMINAL_GOAL_STATUSES and goal['status'] != 'blocked':
                raise RuntimeError(f"cannot update budget of terminal goal {goal_id} ({goal['status']})")
            if goal['parent_goal_id'] != 'root':
                parent = self._get(db, goal['parent_goal_id'])
                _check_attenuation(parent['budget'], normalized)
            if self.global_limits:
                for key, limit_val in normalized.get('limits', {}).items():
                    if key in self.global_limits and float(limit_val) > float(self.global_limits[key]):
                        raise QuotaExceededError(
                            f"budget limit {key}={limit_val} exceeds global limit {self.global_limits[key]}")
            db.execute(
                'UPDATE active_goals SET budget=?, updated_at=? WHERE goal_id=?',
                (json.dumps(normalized, ensure_ascii=False), now, goal_id))
            if reason and goal['status'] != 'paused':
                signals = list(goal['pending_signals'])
                signals.append({
                    'kind': 'steer',
                    'payload': {'message': f'Budget updated: {reason}', 'budget': normalized},
                    'at': now,
                })
                unblocking = goal['status'] == 'blocked'
                new_status = 'running' if (goal['status'] == 'waiting_external' or unblocking) else goal['status']
                db.execute('DELETE FROM goal_waits WHERE goal_id=?', (goal_id,))
                if unblocking:
                    db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
                    db.execute(
                        'UPDATE active_goals SET pending_signals=?, needs_wake=1, status=?, result_json=NULL, updated_at=? WHERE goal_id=?',
                        (json.dumps(signals, ensure_ascii=False), new_status, now, goal_id))
                else:
                    db.execute(
                        'UPDATE active_goals SET pending_signals=?, needs_wake=1, status=?, updated_at=? WHERE goal_id=?',
                        (json.dumps(signals, ensure_ascii=False), new_status, now, goal_id))
            return self._get(db, goal_id)

    def report_result(self, goal_id: str, result: dict) -> dict:
        """Record a structured GoalResult and notify parent (Root via events, or parent goal via signal)."""
        validated = validate_goal_result(result, expected_goal_id=goal_id)
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal['status'] in TERMINAL_GOAL_STATUSES:
                raise RuntimeError(f"goal {goal_id} is already terminal ({goal['status']})")
            if goal['status'] == 'paused':
                raise RuntimeError(f'goal {goal_id} is paused; result rejected')
            if db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?', (goal_id,)).fetchone():
                raise RuntimeError('execution stop is unconfirmed; result rejected')
            if validated['request_generation'] != goal['generation']:
                raise RuntimeError(
                    f"result generation {validated['request_generation']} does not match "
                    f"goal generation {goal['generation']}; re-read your current contract")
            return self._report_result_db(db, goal, validated, now)

    def _report_result_db(self, db, goal, validated, now):
        goal_id = goal['goal_id']
        # Execution metadata comes from Hermes hooks, never from the reporting agent.
        validated.update(category=goal.get('category'),
                         observed_models=goal.get('observed_models') or [])
        db.execute('DELETE FROM goal_waits WHERE goal_id=?', (goal_id,))
        db.execute(
            'UPDATE active_goals SET status=?, paused_by_ancestor=NULL, '
            'needs_wake=0, result_json=?, updated_at=? WHERE goal_id=?',
            (validated['status'], json.dumps(validated, ensure_ascii=False), now, goal_id))
        parent_id = goal['parent_goal_id']
        if parent_id == 'root':
            self.store._add_event(
                db,
                f"goal.{validated['status']}",
                {
                    'goal_id': goal_id,
                    'request_id': goal['request_id'],
                    'generation': validated['request_generation'],
                    'status': validated['status'],
                    'summary': validated['summary'],
                    'artifacts': validated['artifacts'],
                    'metrics': validated['metrics'],
                    'open_issues': validated['open_issues'],
                    'category': goal.get('category'),
                    'observed_models': goal.get('observed_models') or [],
                },
                source_key=f"goal.result:{goal_id}:{validated['status']}:{int(now * 1000)}",
            )
        else:
            parent = self._get(db, parent_id)
            if parent['status'] not in TERMINAL_GOAL_STATUSES:
                signals = list(parent['pending_signals'])
                signals.append({
                    'kind': 'child_result',
                    'payload': {**validated, 'category': goal.get('category'),
                                'observed_models': goal.get('observed_models') or []},
                    'at': now,
                })
                needs_wake = 0 if parent['status'] == 'paused' else 1
                new_status = ('running' if (parent['status'] == 'waiting_external' and needs_wake)
                              else parent['status'])
                db.execute(
                    'UPDATE active_goals SET pending_signals=?, needs_wake=?, status=?, updated_at=? '
                    'WHERE goal_id=?',
                    (json.dumps(signals, ensure_ascii=False), needs_wake, new_status, now, parent_id))
        return self._get(db, goal_id)

    def pause_goal(self, goal_id: str, *, mode: str = 'drain', caller_goal_id: str = 'root',
                   process_killer=default_process_killer, job_canceller=None, session_stopper=None) -> dict:
        """Deterministically pause target and cascade down the entire subtree."""
        if mode not in {'drain', 'preempt'}:
            raise ValueError('pause mode must be "drain" or "preempt"')
        now = float(self.clock())
        paused_ids: list[str] = []

        with self.store._transaction() as db:
            self._require_authority(db, caller_goal_id, goal_id)
            target = self._get(db, goal_id)
            if target['status'] in TERMINAL_GOAL_STATUSES:
                raise RuntimeError(f"cannot pause terminal goal {goal_id} ({target['status']})")

            nodes = [target, *self._descendants(db, goal_id)]
            for node in nodes:
                nid = node['goal_id']
                if node['status'] in TERMINAL_GOAL_STATUSES:
                    continue
                db.execute('INSERT INTO goal_stop_intents(goal_id, mode) VALUES (?, ?) ON CONFLICT(goal_id) '
                           "DO UPDATE SET mode=CASE WHEN mode='preempt' THEN mode ELSE excluded.mode END",
                           (nid, mode))
                if nid == goal_id:
                    ancestor_marker = node['paused_by_ancestor']
                    db.execute(
                        "UPDATE active_goals SET status='paused', paused_by_ancestor=?, "
                        'needs_wake=0, updated_at=? WHERE goal_id=?',
                        (ancestor_marker, now, nid))
                    paused_ids.append(nid)
                elif node['status'] != 'paused':
                    db.execute(
                        "UPDATE active_goals SET status='paused', paused_by_ancestor=?, "
                        'needs_wake=0, updated_at=? WHERE goal_id=?',
                        (goal_id, now, nid))
                    paused_ids.append(nid)

        settled = self.settle_stops(goal_ids=[n['goal_id'] for n in nodes],
                                    process_killer=process_killer, job_canceller=job_canceller,
                                    session_stopper=session_stopper)

        return {
            'goal_id': goal_id,
            'mode': mode,
            'paused_goals': paused_ids,
            **settled,
        }

    def resume_goal(self, goal_id: str, *, caller_goal_id: str = 'root') -> dict:
        """Deterministically resume target and descendants paused_by_ancestor == goal_id."""
        now = float(self.clock())
        resumed_ids: list[str] = []
        with self.store._transaction() as db:
            self._require_authority(db, caller_goal_id, goal_id)
            target = self._get(db, goal_id)
            if target['status'] == 'blocked':
                if db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?', (goal_id,)).fetchone():
                    raise RuntimeError('cannot resume while execution stop is unconfirmed')
                signals = list(target['pending_signals'])
                signals.append({'kind': 'steer', 'payload': {'message': 'Unblocked and resumed by parent.'}, 'at': now})
                db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
                db.execute('DELETE FROM goal_waits WHERE goal_id=?', (goal_id,))
                db.execute(
                    "UPDATE active_goals SET status='running', paused_by_ancestor=NULL, "
                    'needs_wake=1, pending_signals=?, result_json=NULL, updated_at=? WHERE goal_id=?',
                    (json.dumps(signals, ensure_ascii=False), now, goal_id))
                return {'goal_id': goal_id, 'resumed_goals': [goal_id]}
            if target['status'] != 'paused':
                raise RuntimeError(f"goal {goal_id} is {target['status']}, not paused or blocked")
            if target['paused_by_ancestor'] is not None:
                ancestor = self._get(db, target['paused_by_ancestor'])
                if ancestor['status'] == 'paused':
                    raise RuntimeError(
                        f"cannot resume {goal_id} while ancestor {ancestor['goal_id']} is still paused")

            nodes = [target, *self._descendants(db, goal_id)]
            if any(db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?',
                              (n['goal_id'],)).fetchone() for n in nodes):
                raise RuntimeError('cannot resume while execution stop is unconfirmed')
            for node in nodes:
                nid = node['goal_id']
                if node['status'] != 'paused':
                    continue
                if nid != goal_id and node['paused_by_ancestor'] != goal_id:
                    continue
                has_active = any(
                    h.get('status', 'running') in ACTIVE_HANDLE_STATUSES
                    for h in node['external_job_ids']
                )
                has_signals = bool(node['pending_signals'])
                if has_active and not has_signals:
                    new_status, needs_wake = 'waiting_external', 0
                else:
                    new_status, needs_wake = 'running', 1
                db.execute(
                    'UPDATE active_goals SET status=?, paused_by_ancestor=NULL, '
                    'needs_wake=?, updated_at=? WHERE goal_id=?',
                    (new_status, needs_wake, now, nid))
                resumed_ids.append(nid)
        return {'goal_id': goal_id, 'resumed_goals': resumed_ids}

    def stop_goal(self, goal_id: str, *, reason: str = 'stopped', caller_goal_id: str = 'root',
                  process_killer=default_process_killer, job_canceller=None, session_stopper=None) -> dict:
        """Fence the subtree immediately; retain execution handles until confirmed stopped."""
        now = float(self.clock())
        cancelled_ids = []
        with self.store._transaction() as db:
            self._require_authority(db, caller_goal_id, goal_id)
            nodes = [self._get(db, goal_id), *self._descendants(db, goal_id)]
            for node in nodes:
                nid = node['goal_id']
                db.execute('INSERT OR REPLACE INTO goal_stop_intents(goal_id, mode) VALUES (?, ?)', (nid, 'preempt'))
                db.execute('DELETE FROM goal_waits WHERE goal_id=?', (nid,))
                if node['status'] in TERMINAL_GOAL_STATUSES and node['status'] != 'blocked':
                    continue
                cancel_result = {'goal_id': nid, 'request_generation': node['generation'],
                    'status': 'cancelled', 'summary': reason, 'artifacts': [], 'metrics': {}, 'open_issues': []}
                db.execute("UPDATE active_goals SET status='cancelled', paused_by_ancestor=NULL, "
                           'needs_wake=0, result_json=?, updated_at=? WHERE goal_id=?',
                           (json.dumps(cancel_result, ensure_ascii=False), now, nid))
                cancelled_ids.append(nid)
        settled = self.settle_stops(goal_ids=[n['goal_id'] for n in nodes],
                                    process_killer=process_killer, job_canceller=job_canceller,
                                    session_stopper=session_stopper)
        return {'goal_id': goal_id, 'cancelled_goals': cancelled_ids, **settled}

    def settle_stops(self, *, goal_ids=None, process_killer=default_process_killer, job_canceller=None,
                     session_stopper=None):
        """Retry persisted stop intents; failed confirmations never erase handles."""
        with self.store._transaction() as db:
            intents = [dict(r) for r in db.execute('SELECT * FROM goal_stop_intents')]
        killed, cancelled, pending = [], [], []
        for intent in intents:
            gid = intent['goal_id']
            if goal_ids is not None and gid not in goal_ids:
                continue
            node = self.get_goal(gid)
            pid = node.get('pid')
            if pid:
                try:
                    stopped = bool(process_killer and process_killer(pid))
                except Exception:
                    stopped = False
                if stopped:
                    with self.store._transaction() as db:
                        db.execute('UPDATE active_goals SET pid=NULL WHERE goal_id=? AND pid=?', (gid, pid))
                    killed.append(pid)
            with self.store._transaction() as db:
                native = db.execute('SELECT * FROM goal_native_sessions WHERE goal_id=?', (gid,)).fetchone()
            sid = node.get('session_id') or (native['title'] if native else '')
            session_confirmed = not sid
            if sid:
                try:
                    if session_stopper is None:
                        from .session_control import confirm_session_stopped
                        session_confirmed = confirm_session_stopped(sid, native['profile'] if native else 'ancor-exec')
                    else:
                        session_confirmed = bool(session_stopper(sid))
                except Exception:
                    session_confirmed = False
            if intent['mode'] == 'preempt':
                for handle in node['external_job_ids']:
                    if handle.get('status', 'running') not in ACTIVE_HANDLE_STATUSES:
                        continue
                    try:
                        stopped = bool(job_canceller and job_canceller(handle))
                    except Exception:
                        stopped = False
                    if stopped:
                        with self.store._transaction() as db:
                            current = self._get(db, gid)
                            handles = [({**h, 'status': 'cancelled', 'cancelled_at': float(self.clock())}
                                        if h['handle_id'] == handle['handle_id'] else h)
                                       for h in current['external_job_ids']]
                            db.execute('UPDATE active_goals SET external_job_ids=? WHERE goal_id=?',
                                       (json.dumps(handles, ensure_ascii=False), gid))
                        cancelled.append(handle['handle_id'])
            with self.store._transaction() as db:
                current = self._get(db, gid)
                live = not session_confirmed or current.get('pid') or (intent['mode'] == 'preempt' and any(
                    h.get('status', 'running') in ACTIVE_HANDLE_STATUSES for h in current['external_job_ids']))
                if live:
                    pending.append(gid)
                else:
                    db.execute('DELETE FROM goal_stop_intents WHERE goal_id=?', (gid,))
        return {'killed_pids': killed, 'cancelled_jobs': cancelled, 'pending_stops': pending,
                'stop_confirmed': not pending}

    def _subtree_active_usage_db(self, db, goal_id: str) -> dict[str, float]:
        nodes = [self._get(db, goal_id), *self._descendants(db, goal_id)]
        totals: dict[str, float] = {}
        for node in nodes:
            for handle in node['external_job_ids']:
                if handle.get('status', 'running') in ACTIVE_HANDLE_STATUSES:
                    for key, amt in (handle.get('usage') or {}).items():
                        totals[key] = totals.get(key, 0.0) + float(amt)
        return totals

    def release_resource_usage(self, goal_id: str, *, handle_id: str | None = None,
                               status: str = 'released', detail: str | None = None) -> dict:
        """Release one or all active external resource handles owned by a goal."""
        if status not in {'released', 'succeeded', 'failed', 'cancelled'}:
            raise ValueError(f'invalid release status {status!r}')
        now = float(self.clock())
        released: list[str] = []
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            updated = []
            for h in goal['external_job_ids']:
                is_active = h.get('status', 'running') in ACTIVE_HANDLE_STATUSES
                matches = handle_id is None or h.get('handle_id') == handle_id
                if is_active and matches:
                    released.append(h['handle_id'])
                    updated.append({
                        **h,
                        'status': status,
                        'detail': detail if detail is not None else h.get('detail'),
                        'finished_at': now,
                    })
                else:
                    updated.append(h)
            if handle_id is not None and not released:
                found = any(h.get('handle_id') == handle_id for h in goal['external_job_ids'])
                if not found:
                    raise KeyError(f'unknown handle_id {handle_id!r} on goal {goal_id}')
            db.execute(
                'UPDATE active_goals SET external_job_ids=?, updated_at=? WHERE goal_id=?',
                (json.dumps(updated, ensure_ascii=False), now, goal_id))
            return {'goal_id': goal_id, 'released': released, 'status': status}

    def subtree_active_usage(self, goal_id: str) -> dict[str, float]:
        """Compute active resource usage map across goal_id and its entire subtree."""
        with self.store._transaction() as db:
            return self._subtree_active_usage_db(db, goal_id)

    def register_resource_usage(self, goal_id: str, *, handle_id: str,
                                usage: dict[str, float | int] | None = None,
                                tags: dict[str, str] | None = None,
                                metadata: dict | None = None) -> dict:
        """Atomically enforce generic limits/allowed along the ancestor chain and register handle."""
        handle_id = _nonempty_str(handle_id, 'handle_id')
        usage = dict(usage or {})
        tags = dict(tags or {})
        for k, v in usage.items():
            _nonempty_str(k, 'usage key')
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise ValueError(f'usage[{k!r}] must be a non-negative number')
        for k, v in tags.items():
            _nonempty_str(k, 'tags key')
            _nonempty_str(v, f'tags[{k!r}]')

        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal['status'] != 'running':
                raise QuotaExceededError(
                    f"goal {goal_id} is {goal['status']}; resource acquisition rejected")

            # Check actual reservations atomically as well as L1 allocations:
            # completed goals can still own live external resource handles.
            global_usage = {}
            for row in db.execute('SELECT external_job_ids FROM active_goals'):
                for handle in json.loads(row['external_job_ids']):
                    if handle.get('status', 'running') in ACTIVE_HANDLE_STATUSES:
                        for key, amount in (handle.get('usage') or {}).items():
                            global_usage[key] = global_usage.get(key, 0) + amount
            global_limits = self._global_limits_db(db)
            for key, amount in usage.items():
                cap = global_limits.get(key)
                if cap is not None and global_usage.get(key, 0) + amount > cap + 1e-9:
                    raise QuotaExceededError(f'global resource limit exceeded for {key!r}: limit={cap:g}')

            chain = [goal, *self._ancestors(db, goal_id)]
            for node in chain:
                if db.execute('SELECT 1 FROM goal_stop_intents WHERE goal_id=?', (node['goal_id'],)).fetchone():
                    raise QuotaExceededError('execution stop is unconfirmed; acquisition rejected')
                if node['status'] in {'paused', 'cancelled'}:
                    raise QuotaExceededError(
                        f"ancestor goal {node['goal_id']} is {node['status']}; acquisition rejected")
                allowed = node['budget'].get('allowed') or {}
                for tag_key, tag_val in tags.items():
                    if tag_key in allowed:
                        if _is_path_key(tag_key):
                            if not _path_within(tag_val, allowed[tag_key]):
                                raise QuotaExceededError(
                                    f"tag {tag_key}={tag_val!r} outside allowed paths on {node['goal_id']}")
                        elif tag_val not in allowed[tag_key]:
                            raise QuotaExceededError(
                                f"tag {tag_key}={tag_val!r} not in allowed {allowed[tag_key]} on {node['goal_id']}")

                limits = node['budget'].get('limits') or {}
                subtree_usage = self._subtree_active_usage_db(db, node['goal_id'])
                for res_key, req_amt in usage.items():
                    if res_key in limits:
                        cap = float(limits[res_key])
                        current = float(subtree_usage.get(res_key, 0.0))
                        if current + float(req_amt) > cap + 1e-9:
                            raise QuotaExceededError(
                                f"resource limit exceeded for {res_key!r} on {node['goal_id']}: "
                                f"active={current:g} + requested={req_amt:g} > limit={cap:g}")

            handles = list(goal['external_job_ids'])
            if any(h['handle_id'] == handle_id for h in handles):
                raise ValueError(f'handle_id {handle_id!r} already registered on goal {goal_id}')
            entry = {
                'handle_id': handle_id,
                'job_id': handle_id,
                'usage': usage,
                'tags': tags,
                'status': 'running',
                'submitted_at': now,
                **({'metadata': metadata} if metadata else {}),
            }
            handles.append(entry)
            db.execute(
                'UPDATE active_goals SET external_job_ids=?, updated_at=? WHERE goal_id=?',
                (json.dumps(handles, ensure_ascii=False), now, goal_id))
            return entry

    def mark_waiting_external(self, goal_id: str) -> dict:
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal['status'] != 'running':
                return goal
            db.execute(
                "UPDATE active_goals SET status='waiting_external', "
                'needs_wake=0, updated_at=? WHERE goal_id=?',
                (now, goal_id))
            return self._get(db, goal_id)

    def set_process(self, goal_id: str, pid: int, session_id: str | None = None) -> dict:
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            sid = session_id or goal['session_id']
            db.execute(
                'UPDATE active_goals SET pid=?, session_id=?, needs_wake=0, updated_at=? WHERE goal_id=?',
                (int(pid), sid, now, goal_id))
            if goal['status'] != 'running':
                db.execute('INSERT INTO goal_stop_intents(goal_id, mode) VALUES (?, ?) '
                           'ON CONFLICT(goal_id) DO UPDATE SET mode=goal_stop_intents.mode',
                           (goal_id, 'preempt' if goal['status'] == 'cancelled' else 'drain'))
            return self._get(db, goal_id)

    def bind_session(self, goal_id: str, session_id: str) -> None:
        session_id = _nonempty_str(session_id, 'session_id')
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            if goal.get('handoff_requested'):
                return
            db.execute('UPDATE active_goals SET session_id=? WHERE goal_id=?', (session_id, goal_id))
            if goal['status'] == 'paused' or goal['status'] in TERMINAL_GOAL_STATUSES:
                db.execute('INSERT INTO goal_stop_intents(goal_id, mode) VALUES (?, ?) '
                           'ON CONFLICT(goal_id) DO UPDATE SET mode=goal_stop_intents.mode',
                           (goal_id, 'preempt' if goal['status'] == 'cancelled' else 'drain'))

    def bind_backend(self, goal_id: str, backend: str, backend_args: list[str] | None = None) -> None:
        backend = _nonempty_str(backend, 'backend')
        with self.store._transaction() as db:
            db.execute(
                'UPDATE active_goals SET backend=?, backend_args=?, updated_at=? WHERE goal_id=?',
                (backend, json.dumps(list(backend_args or []), ensure_ascii=False), float(self.clock()), goal_id),
            )

    def clear_session_for_fallback(self, goal_id: str) -> None:
        with self.store._transaction() as db:
            db.execute(
                "UPDATE active_goals SET session_id='', backend=NULL, backend_args='[]', updated_at=? WHERE goal_id=?",
                (float(self.clock()), goal_id),
            )

    def prepare_native_session(self, goal_id: str, profile: str) -> None:
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            title = f"ancor-{goal['request_id']}-{goal_id}"
            db.execute('INSERT OR REPLACE INTO goal_native_sessions VALUES (?, ?, ?)', (goal_id, title, profile))

    def request_execution_stop(self, goal_id: str) -> None:
        with self.store._transaction() as db:
            db.execute("INSERT OR IGNORE INTO goal_stop_intents(goal_id, mode) VALUES (?, 'drain')", (goal_id,))

    def clear_process(self, goal_id: str, *, session_id: str | None = None) -> dict:
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            sid = session_id or goal['session_id']
            has_active = any(
                h.get('status', 'running') in ACTIVE_HANDLE_STATUSES
                for h in goal['external_job_ids']
            )
            new_status = goal['status']
            if goal['status'] == 'running' and has_active and not goal['pending_signals']:
                new_status = 'waiting_external'
            db.execute(
                'UPDATE active_goals SET pid=NULL, session_id=?, status=?, updated_at=? WHERE goal_id=?',
                (sid, new_status, now, goal_id))
            return self._get(db, goal_id)

    def finish_run(self, goal_id: str, signals: list[dict], *, error: str | None = None,
                   interrupted: bool = False) -> dict:
        """Reconcile a reaped/failed launch, preserving work and bounding retries."""
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            db.execute('UPDATE active_goals SET pid=NULL WHERE goal_id=?', (goal_id,))
            if goal['status'] != 'running':
                if goal['status'] == 'waiting_external' and error is None and not interrupted:
                    db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
                if goal['status'] == 'paused' and signals:
                    db.execute('UPDATE active_goals SET pending_signals=? WHERE goal_id=?',
                               (json.dumps([*signals, *goal['pending_signals']], ensure_ascii=False), goal_id))
                return self._get(db, goal_id)
            if goal.get('handoff_requested') and error is None and not interrupted:
                db.execute("UPDATE active_goals SET session_id='' WHERE goal_id=?", (goal_id,))
                db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
                return self._get(db, goal_id)
            pending = goal['pending_signals']
            has_active = any(h.get('status', 'running') in ACTIVE_HANDLE_STATUSES
                             for h in goal['external_job_ids'])
            if error is None and has_active and not pending and not interrupted:
                db.execute("UPDATE active_goals SET status='waiting_external', needs_wake=0 WHERE goal_id=?",
                           (goal_id,))
                db.execute('DELETE FROM goal_run_failures WHERE goal_id=?', (goal_id,))
                return self._get(db, goal_id)
            restored = [*signals, *pending]
            reason = error or ('host interrupted execution' if interrupted else
                               'process exited without a result or active external work')
            prior = db.execute('SELECT attempts FROM goal_run_failures WHERE goal_id=?', (goal_id,)).fetchone()
            attempts = (prior['attempts'] if prior else 0) + (0 if interrupted else 1)
            retry_at = now if interrupted else now + min(300, 5 * 2 ** min(attempts - 1, 6))
            restored.append({'kind': 'recovery', 'payload': {'reason': reason, 'attempt': attempts}, 'at': now})
            db.execute('UPDATE active_goals SET pending_signals=?, needs_wake=1, updated_at=? WHERE goal_id=?',
                       (json.dumps(restored, ensure_ascii=False), now, goal_id))
            db.execute('INSERT OR REPLACE INTO goal_run_failures VALUES (?, ?, ?, ?)',
                       (goal_id, attempts, retry_at, reason))
            if attempts >= 3:
                result = validate_goal_result({
                    'goal_id': goal_id, 'request_generation': goal['generation'],
                    'status': 'blocked', 'summary': 'Execution failed after three attempts',
                    'open_issues': [reason],
                })
                return self._report_result_db(db, goal, result, now)
            return self._get(db, goal_id)

    def consume_signals(self, goal_id: str) -> list[dict]:
        now = float(self.clock())
        with self.store._transaction() as db:
            goal = self._get(db, goal_id)
            signals = list(goal['pending_signals'])
            if signals or goal['needs_wake']:
                db.execute(
                    "UPDATE active_goals SET pending_signals='[]', needs_wake=0, updated_at=? "
                    'WHERE goal_id=?',
                    (now, goal_id))
            return signals

    def goals_needing_wake(self) -> list[dict]:
        with self.store._transaction() as db:
            rows = db.execute(
                "SELECT * FROM active_goals WHERE status='running' AND needs_wake=1 "
                '''AND pid IS NULL AND NOT EXISTS (SELECT 1 FROM goal_stop_intents s WHERE s.goal_id=active_goals.goal_id) AND NOT EXISTS (
                    SELECT 1 FROM goal_run_failures f WHERE f.goal_id=active_goals.goal_id
                    AND f.retry_at > ?) ORDER BY created_at, goal_id''', (float(self.clock()),)).fetchall()
            return [_decode_goal(r) for r in rows]

    def total_active_usage(self) -> dict:
        """Global active resource utilization view for Root Agent."""
        totals: dict[str, float] = {}
        by_goal: dict[str, dict[str, float]] = {}
        with self.store._transaction() as db:
            rows = db.execute('SELECT * FROM active_goals').fetchall()
            for row in rows:
                goal = _decode_goal(row)
                g_usage: dict[str, float] = {}
                for handle in goal['external_job_ids']:
                    if handle.get('status', 'running') in ACTIVE_HANDLE_STATUSES:
                        for key, amt in (handle.get('usage') or {}).items():
                            val = float(amt)
                            totals[key] = totals.get(key, 0.0) + val
                            g_usage[key] = g_usage.get(key, 0.0) + val
                if g_usage:
                    by_goal[goal['goal_id']] = g_usage
        return {
            'active_usage': totals,
            'global_limits': self.global_limits,
            'by_goal': by_goal,
        }
