"""Versioned points and transactional changes, independent of transport and prompts.

The requests row is a current projection; versions and committed changes are
retained. Human-authored request content is never rewritten during initialization.
"""
import json
import time
from uuid import uuid4

from .request_contract import DEFAULT_PRIORITY, FIELDS, normalize_priority

POINT_OPS = {'append', 'replace', 'invalidate'}
CONTROL_OPS = {'pause', 'resume', 'cancel', 'accept', 'request_changes', 'grant', 'revoke'}


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def envelope(items, total=None):
    total = len(items) if total is None else total
    return {'items': items, 'count': total, 'returned': len(items),
            'truncated': total > len(items)}


class Changes:
    def _init_changes(self, db):
        db.executescript('''
            CREATE TABLE IF NOT EXISTS changes (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL,
                base TEXT NOT NULL, operations TEXT NOT NULL, source TEXT NOT NULL,
                actor TEXT NOT NULL, created_at REAL NOT NULL,
                committed_at REAL, confirmation_reference TEXT, result TEXT);
            CREATE TABLE IF NOT EXISTS change_presentations (
                change_id TEXT PRIMARY KEY, reference TEXT UNIQUE NOT NULL, args TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS changes_scope ON changes(request_id, committed_at);
            CREATE TABLE IF NOT EXISTS point_versions (
                version_id TEXT PRIMARY KEY, point_id TEXT NOT NULL,
                request_id TEXT NOT NULL, field TEXT NOT NULL, body TEXT NOT NULL,
                revision INTEGER NOT NULL, created_at REAL NOT NULL,
                created_by TEXT NOT NULL, change_id TEXT NOT NULL,
                replaces TEXT, invalidated_at REAL, invalidated_by TEXT,
                invalidated_change_id TEXT, position INTEGER NOT NULL,
                UNIQUE(point_id, revision));
            CREATE UNIQUE INDEX IF NOT EXISTS point_current
                ON point_versions(point_id) WHERE invalidated_at IS NULL;
            CREATE INDEX IF NOT EXISTS point_versions_request
                ON point_versions(request_id, invalidated_at);
            CREATE TABLE IF NOT EXISTS questions (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL, task_id TEXT,
                body TEXT NOT NULL, reason TEXT NOT NULL, point_ids TEXT NOT NULL,
                state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL, created_by TEXT NOT NULL,
                resolved_change_id TEXT, closed_reason TEXT);
            CREATE INDEX IF NOT EXISTS questions_request
                ON questions(request_id, created_at, id);
            CREATE TABLE IF NOT EXISTS question_replies (
                id TEXT PRIMARY KEY, question_id TEXT NOT NULL, change_id TEXT NOT NULL,
                body TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS question_replies_question
                ON question_replies(question_id, created_at, id);
            CREATE TABLE IF NOT EXISTS question_delivery (
                question_id TEXT PRIMARY KEY, forwarded INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS grants (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL, action TEXT NOT NULL,
                target TEXT NOT NULL, scope TEXT NOT NULL, change_id TEXT NOT NULL,
                created_at REAL NOT NULL, revoked_change_id TEXT);
            CREATE INDEX IF NOT EXISTS grants_request
                ON grants(request_id);
            CREATE TABLE IF NOT EXISTS command_bindings (
                command_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                verification_id INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS note_versions (
                id TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL,
                created_at INTEGER NOT NULL, deleted_at INTEGER,
                actor TEXT NOT NULL,
                PRIMARY KEY(id, revision));
        ''')

    def _points(self, db, rid, history=False):
        query = 'SELECT * FROM point_versions WHERE request_id=?'
        if not history:
            query += ' AND invalidated_at IS NULL'
        return [dict(row) for row in db.execute(query + ' ORDER BY position, point_id, revision', (rid,))]

    def content(self, rid, *, history=False):
        rid = self.resolve_request_id(rid)
        with self._readonly() as db:
            req = self._get(db, 'requests', rid)
            points = self._points(db, rid, history)
            return {'mode': req['content_mode'], 'generation': req['generation'],
                    'fields': {f: [p for p in points if p['field'] == f] for f in FIELDS},
                    **({'legacy_brief': req['brief']} if req['content_mode'] == 'legacy' else {})}

    def resolve_request_id(self, identifier):
        """Resolve a full request ID or a unique prefix (at least 8 characters)."""
        if not isinstance(identifier, str) or not identifier.strip():
            raise KeyError(identifier)
        value = identifier.strip()
        with self._readonly() as db:
            row = db.execute('SELECT id FROM requests WHERE id=?', (value,)).fetchone()
            if row is not None:
                return row['id']
            if len(value) < 8:
                raise KeyError(value)
            pattern = value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            rows = db.execute(
                "SELECT id,title FROM requests WHERE id LIKE ? ESCAPE '\\' ORDER BY id LIMIT 3",
                (pattern,),
            ).fetchall()
        if not rows:
            raise KeyError(value)
        if len(rows) > 1:
            candidates = ', '.join(
                f"{row['id'][:12]} ({str(row['title'])[:40]})" for row in rows)
            raise ValueError(
                f'ambiguous request id prefix {value!r}; matches: {candidates}')
        return rows[0]['id']

    def _change(self, db, cid):
        row = self._get(db, 'changes', cid)
        for field in ('base', 'operations', 'source', 'result'):
            row[field] = json.loads(row[field]) if row[field] is not None else None
        return row

    def change_presentation_args(self, cid):
        with self._readonly() as db:
            row = db.execute('SELECT args FROM change_presentations WHERE change_id=?', (cid,)).fetchone()
            return json.loads(row['args']) if row else None

    def change_presentation_reference(self, cid):
        """Return the frozen 12-character confirmation reference for one change."""
        with self._readonly() as db:
            row = db.execute('SELECT reference FROM change_presentations WHERE change_id=?', (cid,)).fetchone()
            if row is None:
                raise ValueError('change has no confirmation presentation')
            return row['reference']

    def change_by_reference(self, reference):
        with self._readonly() as db:
            row = db.execute('SELECT change_id FROM change_presentations WHERE reference=?', (reference,)).fetchone()
            if row is None:
                raise ValueError('unknown confirmation reference')
            return row['change_id']

    def get_change(self, cid):
        with self._readonly() as db:
            return self._change(db, cid)

    def list_changes(self, rid, *, before=None, limit=50, include_notes=True):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('limit must be between 1 and 200')
        with self._readonly() as db:
            self._get(db, 'requests', rid)
            rows = db.execute('SELECT id FROM changes WHERE request_id=? AND committed_at IS NOT NULL '
                              'ORDER BY committed_at DESC, rowid DESC', (rid,)).fetchall()
            ids = [r['id'] for r in rows]
            if not include_notes:
                ids = [cid for cid in ids if self._change(db, cid)['source'].get('kind') != 'coordinator_note']
            if before is not None:
                if before not in ids:
                    raise KeyError(before)
                ids = ids[ids.index(before) + 1:]
            return envelope([self._change(db, i) for i in ids[:limit]], len(ids))

    def propose_change(self, rid, operations, *, actor, source, base=None):
        self._text(actor)
        if not isinstance(source, dict) or not isinstance(operations, list) or not operations:
            raise ValueError('source object and nonempty operations required')
        if len(operations) > 200:
            raise ValueError('at most 200 operations per change')
        allowed = POINT_OPS | CONTROL_OPS | {'create', 'title', 'priority', 'reply', 'resolve_question'}
        for op in operations:
            if not isinstance(op, dict) or op.get('op') not in allowed:
                raise ValueError('unknown change operation')
        shapes = {
            'create': ({'title', 'fields'}, {'priority'}),
            'append': ({'field', 'body'}, set()), 'replace': ({'version_id', 'body'}, {'field'}),
            'invalidate': ({'version_id'}, set()), 'title': ({'title'}, set()),
            'priority': ({'priority'}, set()),
            'reply': ({'question_id', 'revision', 'body'}, set()),
            'resolve_question': ({'question_id', 'revision', 'reason'}, set()),
            **{a: ({'reason'}, set()) for a in ('pause', 'resume', 'cancel')},
            'accept': ({'verification_id'}, set()), 'request_changes': ({'feedback'}, set()),
            'grant': ({'action', 'target', 'scope'}, set()), 'revoke': ({'grant_id'}, set()),
        }
        for op in operations:
            required, optional = shapes[op['op']]
            if not required <= set(op) or set(op) - required - optional - {'op'}:
                raise ValueError('unexpected or missing operation fields')
            for key in ('revision', 'verification_id'):
                if key in op and (type(op[key]) is not int or op[key] < 1):
                    raise ValueError(f'{key} must be a positive integer')
            if 'priority' in op:
                normalize_priority(op['priority'], default=None)
        lifecycle = [op for op in operations if op['op'] in {'pause', 'resume', 'cancel', 'accept', 'request_changes'}]
        if len(lifecycle) > 1:
            raise ValueError('at most one lifecycle action per change')
        if any(op['op'] == 'accept' for op in operations) and any(op['op'] in POINT_OPS for op in operations):
            raise ValueError('cannot accept and change requests together')
        cid = uuid4().hex
        creating = operations[0]['op'] == 'create'
        rid = rid or (uuid4().hex if creating else None)
        with self._transaction() as db:
            if creating:
                if db.execute('SELECT 1 FROM requests WHERE id=?', (rid,)).fetchone():
                    raise ValueError('request already exists')
                expected = {}
            else:
                req = self._get(db, 'requests', rid)
                expected = {key: req[key] for key in self._touched_versions(operations)}
                if not isinstance(base, dict) or any(type(base.get(k)) is not int or base[k] != v for k, v in expected.items()):
                    raise RuntimeError('stale or missing base versions; read current request and propose again')
            # Validate the exact entire batch in a rollback-only savepoint.
            db.execute('SAVEPOINT validate_change')
            try:
                self._apply_operations(db, rid, operations, cid, actor, 'proposal-validation')
            finally:
                db.execute('ROLLBACK TO validate_change')
                db.execute('RELEASE validate_change')
            from .presentation import change_confirmation
            presentation = change_confirmation(self, db, rid, operations, cid)
            db.execute('INSERT INTO change_presentations VALUES(?,?,?)', (cid, cid[:12], encode(presentation)))
            db.execute('INSERT INTO changes VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)',
                       (cid, rid, encode(expected), encode(operations), encode(source), actor, time.time()))
            return self._change(db, cid)

    @staticmethod
    def _touched_versions(ops):
        touched = set()
        for op in ops:
            kind = op['op']
            if kind in POINT_OPS:
                touched.update(('generation', 'control_version'))
            elif kind == 'title':
                touched.update(('title_version',))
            elif kind == 'priority':
                touched.update(('control_version',))
            elif kind in CONTROL_OPS:
                touched.update(('generation', 'control_version'))
            elif kind in {'reply', 'resolve_question'}:
                touched.update(('generation', 'control_version'))
        return touched

    def commit_change(self, cid, confirmation_reference):
        self._text(confirmation_reference)
        with self._transaction() as db:
            change = self._change(db, cid)
            if change['committed_at'] is not None:
                return change['result']
            rid = change['request_id']
            if change['base']:
                req = self._get(db, 'requests', rid)
                if any(req[key] != value for key, value in change['base'].items()):
                    raise RuntimeError('change conflicts with current versions; propose and confirm again')
            result = self._apply_operations(db, rid, change['operations'], cid,
                                            change['actor'], confirmation_reference)
            db.execute('UPDATE changes SET committed_at=?, confirmation_reference=?, result=? WHERE id=?',
                       (time.time(), confirmation_reference, encode(result), cid))
            event_payload = {
                'request_id': rid, 'change_id': cid,
                'generation': result['generation'],
                'content_changed': result['content_changed'],
            }
            if result.get('priority_changed'):
                event_payload['priority_changed'] = True
                event_payload['priority'] = result['priority']
            self._add_event(db, 'request.changed', event_payload, source_key='change:' + cid,
                acknowledged=not result['needs_coordination'])
            return result

    def _apply_operations(self, db, rid, operations, cid, actor, reference):
        now = time.time()
        creating = operations[0]['op'] == 'create'
        if creating:
            op = operations[0]
            title = self._title(op['title'])
            priority = normalize_priority(op.get('priority'), default=DEFAULT_PRIORITY)
            db.execute('INSERT INTO drafts(id,title,brief) VALUES(?,?,?)', (cid, title, ''))
            db.execute('INSERT INTO requests(id,draft_id,title,priority,brief,confirmation_reference,status,content_mode) '
                       "VALUES(?,?,?,?,'',?,'active','points')", (rid, cid, title, priority, reference))
        req = self._get(db, 'requests', rid)
        title_only = all(op['op'] == 'title' for op in operations)
        if not title_only and (req['status'] in {'cancelled', 'invalidated', 'accepted'} or req['target_status'] is not None):
            raise ValueError('request is terminal or transitioning')
        content_changed, title_changed, control_changed = creating, False, False
        priority_changed = False
        significant = False
        touched_points = set()
        question_revisions = {}
        for index, op in enumerate(operations):
            kind = op['op']
            if kind == 'create':
                if not creating or index != 0:
                    raise ValueError('create must be the first operation on a new request')
                self._append_fields(db, rid, op.get('fields', {}), cid, actor, now)
            elif kind in POINT_OPS:
                if self._get(db, 'requests', rid)['content_mode'] != 'points':
                    raise ValueError('point edits require a structured request')
                if kind == 'append':
                    self._append_point(db, rid, op['field'], op['body'], cid, actor, now)
                else:
                    point = db.execute('SELECT * FROM point_versions WHERE version_id=? AND request_id=? '
                                       'AND invalidated_at IS NULL', (op['version_id'], rid)).fetchone()
                    if point is None or point['point_id'] in touched_points:
                        raise RuntimeError('point version is no longer current or modified twice')
                    touched_points.add(point['point_id'])
                    db.execute('UPDATE point_versions SET invalidated_at=?, invalidated_by=?, '
                               'invalidated_change_id=? WHERE version_id=?',
                               (now, actor, cid, point['version_id']))
                    if kind == 'replace':
                        self._append_point(db, rid, op.get('field', point['field']), op['body'], cid, actor, now,
                                           previous=point)
                content_changed = True
            elif kind == 'title':
                db.execute('UPDATE requests SET title=? WHERE id=?', (self._title(op['title']), rid))
                title_changed = True
            elif kind == 'priority':
                new_priority = normalize_priority(op['priority'], default=None)
                cur_priority = self._get(db, 'requests', rid)['priority']
                db.execute('UPDATE requests SET priority=? WHERE id=?', (new_priority, rid))
                control_changed = True
                if new_priority != cur_priority:
                    priority_changed = True
                    significant = True
            elif kind in {'reply', 'resolve_question'}:
                q = self._get(db, 'questions', op['question_id'])
                initial_revision = question_revisions.setdefault(q['id'], q['revision'])
                if q['request_id'] != rid or q['state'] != 'open' or initial_revision != op['revision']:
                    raise RuntimeError('question changed or is closed')
                if kind == 'reply':
                    db.execute('INSERT INTO question_replies VALUES(?,?,?,?,?)',
                               (uuid4().hex, q['id'], cid, self._text(op['body']), now))
                    db.execute('UPDATE questions SET revision=revision+1 WHERE id=?', (q['id'],))
                else:
                    self._text(op['reason'])
                    db.execute("UPDATE questions SET state='resolved', revision=revision+1, "
                               'resolved_change_id=?,closed_reason=? WHERE id=?', (cid, op['reason'], q['id']))
                significant = True
            elif kind in {'pause', 'resume', 'cancel'}:
                current = self._get(db, 'requests', rid)
                allowed = {'paused'} if kind == 'resume' else {'active'} if kind == 'pause' else {'active', 'paused', 'awaiting_acceptance'}
                if current['status'] not in allowed or current['target_status']:
                    raise ValueError(f'{kind} requires a compatible stable request')
                target = {'pause': 'paused', 'resume': 'active', 'cancel': 'cancelled'}[kind]
                self._text(op['reason'])
                db.execute('UPDATE requests SET target_status=? WHERE id=?', (target, rid))
                self._add_event(db, 'request.transition_requested', {
                    'request_id': rid, 'from_status': current['status'], 'target_status': target,
                    'reason': op['reason'], 'change_id': cid, 'confirmation_reference': reference})
                control_changed = significant = True
            elif kind == 'request_changes':
                if req['status'] != 'awaiting_acceptance':
                    raise ValueError('request_changes requires awaiting acceptance')
                self._add_event(db, 'request.changes_requested', {
                    'request_id': rid, 'feedback': self._text(op['feedback']),
                    'change_id': cid, 'confirmation_reference': reference})
                db.execute("UPDATE requests SET status='active' WHERE id=?", (rid,))
                control_changed = significant = True
            elif kind == 'accept':
                verification = self._latest_verification(db, rid)
                if (content_changed or req['status'] != 'awaiting_acceptance' or verification is None
                        or verification['id'] != op['verification_id']
                        or verification['payload'].get('generation', 1) != req['generation']):
                    raise RuntimeError('acceptance must bind the current verification and generation')
                if req['content_mode'] == 'points':
                    self._check_verification(db, req, verification['payload']['evidence'])
                db.execute("UPDATE requests SET status='accepted' WHERE id=?", (rid,))
                self._add_event(db, 'request.accepted', {
                    'request_id': rid, 'change_id': cid, 'generation': req['generation'],
                    'verification_event_id': verification['id'],
                    'evidence': verification['payload']['evidence'],
                    'confirmation_reference': reference}, acknowledged=True)
                control_changed = True
            elif kind == 'grant':
                db.execute('INSERT INTO grants VALUES(?,?,?,?,?,?,?,NULL)',
                           (uuid4().hex, rid, self._text(op['action']), self._text(op['target']),
                            self._text(op['scope']), cid, now))
                control_changed = significant = True
            elif kind == 'revoke':
                grant = self._get(db, 'grants', op['grant_id'])
                if grant['request_id'] != rid or grant['revoked_change_id'] is not None:
                    raise ValueError('grant is not active on this request')
                db.execute('UPDATE grants SET revoked_change_id=? WHERE id=?', (cid, grant['id']))
                control_changed = significant = True
        if content_changed:
            points = self._points(db, rid)
            if not any(p['field'] == 'outcome' for p in points):
                raise ValueError('at least one active outcome required')
            brief = '\n\n'.join(f'{field}:\n' + '\n'.join('- ' + p['body'] for p in points if p['field'] == field)
                                for field in FIELDS if any(p['field'] == field for p in points))
            db.execute('UPDATE requests SET brief=?,generation=generation+? WHERE id=?',
                       (brief, 0 if creating else 1, rid))
            if req['status'] == 'awaiting_acceptance':
                db.execute("UPDATE requests SET status='active' WHERE id=?", (rid,))
                control_changed = True
        if title_changed:
            db.execute('UPDATE requests SET title_version=title_version+1 WHERE id=?', (rid,))
        if control_changed:
            db.execute('UPDATE requests SET control_version=control_version+1 WHERE id=?', (rid,))
        current = self._get(db, 'requests', rid)
        return {'request_id': rid, 'change_id': cid, 'generation': current['generation'],
                'priority': current['priority'], 'priority_changed': priority_changed,
                'content_changed': content_changed, 'needs_coordination': content_changed or significant,
                'status': current['status']}

    def rename_request(self, rid, title):
        """Update a request's display-only title without touching execution state or events."""
        rid = self.resolve_request_id(rid)
        new_title = self._title(title)
        with self._transaction() as db:
            req = self._get(db, 'requests', rid)
            previous_title = req['title']
            changed = new_title != previous_title
            if changed:
                db.execute(
                    'UPDATE requests SET title=?, title_version=title_version+1 WHERE id=?',
                    (new_title, rid),
                )
            updated = self._get(db, 'requests', rid)
            return {
                'request_id': rid,
                'title': updated['title'],
                'previous_title': previous_title,
                'title_version': updated['title_version'],
                'changed': changed,
            }

    def _append_fields(self, db, rid, fields, cid, actor, now):
        if not isinstance(fields, dict) or set(fields) - set(FIELDS):
            raise ValueError('fields must contain only outcome, constraint, advice, context')
        for field, bodies in fields.items():
            if not isinstance(bodies, list):
                raise ValueError('each field must be a list of strings')
            for body in bodies:
                self._append_point(db, rid, field, body, cid, actor, now)

    def _append_point(self, db, rid, field, body, cid, actor, now, previous=None):
        if field not in FIELDS:
            raise ValueError('unknown point field')
        self._text(body)
        position = db.execute('SELECT COALESCE(MAX(position),0)+1 FROM point_versions WHERE request_id=?',
                              (rid,)).fetchone()[0]
        db.execute('INSERT INTO point_versions VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)',
                   (uuid4().hex, previous['point_id'] if previous else uuid4().hex, rid, field, body,
                    previous['revision'] + 1 if previous else 1, now, actor, cid,
                    previous['version_id'] if previous else None,
                    previous['position'] if previous else position))

    def create_question(self, rid, *, identifier, body, reason, actor, task_id=None, point_ids=()):
        for value in (identifier, body, reason, actor):
            self._text(value)
        with self._transaction() as db:
            req = self._get(db, 'requests', rid)
            if req['status'] != 'active' or req['target_status']:
                raise ValueError('question requires stable active request')
            existing = db.execute('SELECT * FROM questions WHERE id=?', (identifier,)).fetchone()
            if existing:
                if any(existing[k] != v for k, v in {'request_id': rid, 'task_id': task_id,
                       'body': body, 'reason': reason, 'point_ids': encode(list(point_ids))}.items()):
                    raise RuntimeError('question identity already used')
                return dict(existing)
            active = {p['point_id'] for p in self._points(db, rid)}
            if not set(point_ids) <= active:
                raise ValueError('question references inactive or foreign points')
            db.execute('INSERT INTO questions VALUES(?,?,?,?,?,?,?,1,?,?,NULL,NULL)',
                       (identifier, rid, task_id, body, reason, encode(list(point_ids)), 'open', time.time(), actor))
            db.execute('INSERT INTO question_delivery VALUES(?,0)', (identifier,))
            return self._get(db, 'questions', identifier)

    def questions(self, rid=None):
        with self._readonly() as db:
            if rid is None:
                rows = [dict(r) for r in db.execute(
                    'SELECT * FROM questions ORDER BY created_at,id')]
            else:
                rows = [dict(r) for r in db.execute(
                    'SELECT * FROM questions WHERE request_id=? ORDER BY created_at,id', (rid,))]
            if not rows:
                return rows
            if rid is None:
                reply_rows = db.execute('SELECT * FROM question_replies ORDER BY created_at,id').fetchall()
            else:
                qids = [r['id'] for r in rows]
                placeholders = ','.join('?' for _ in qids)
                reply_rows = db.execute(
                    f'SELECT * FROM question_replies WHERE question_id IN ({placeholders}) ORDER BY created_at,id',
                    qids,
                ).fetchall()
            replies_by_q: dict[str, list[dict]] = {}
            for rr in reply_rows:
                item = dict(rr)
                replies_by_q.setdefault(item['question_id'], []).append(item)
            for row in rows:
                row['point_ids'] = json.loads(row['point_ids'])
                row['replies'] = replies_by_q.get(row['id'], [])
            return rows

    def withdraw_question(self, qid, reason, actor):
        self._text(reason)
        with self._transaction() as db:
            q = self._get(db, 'questions', qid)
            if q['state'] == 'open':
                db.execute("UPDATE questions SET state='withdrawn',revision=revision+1,closed_reason=? WHERE id=?",
                           (reason, qid))
                self._add_event(db, 'question.withdrawn', {'question_id': qid, 'request_id': q['request_id'],
                                                         'reason': reason, 'actor': actor}, acknowledged=True)
            return self._get(db, 'questions', qid)


    def _note_history(self, db, note, actor='root'):
        db.execute('INSERT INTO note_versions VALUES(?,?,?,?,?,?)',
                   (note['id'], note['revision'], note['body'], note['updated_at'], note['deleted_at'], actor))
        req = self._get(db, 'requests', note['request_id'])
        cid = uuid4().hex
        now = time.time()
        kind = 'invalidate' if note['deleted_at'] else 'append' if note['revision'] == 1 else 'replace'
        operation = {'op': kind, 'field': 'notes', 'point_id': note['id'], 'revision': note['revision'], 'body': note['body']}
        db.execute('INSERT INTO changes VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (cid, note['request_id'], encode({'notes_version': req['notes_version']}), encode([operation]),
                    encode({'kind': 'coordinator_note'}), actor, now, now, None, encode({'note_id': note['id']})))
        db.execute('UPDATE requests SET notes_version=notes_version+1 WHERE id=?', (note['request_id'],))

    def note_history(self, rid, nid):
        with self._transaction() as db:
            self._get_note(db, rid, nid)
            return envelope([dict(r) for r in db.execute('SELECT * FROM note_versions WHERE id=? ORDER BY revision', (nid,))])

    def _check_verification(self, db, req, evidence):
        data = json.loads(evidence)
        if data.get('generation') != req['generation']:
            raise RuntimeError('verification must bind current generation')
        required_points = {p['version_id']: p for p in self._points(db, req['id'])
                           if p['field'] in {'outcome', 'constraint'}}
        required = set(required_points)
        coverage = data.get('coverage')
        if (not isinstance(coverage, list) or any(not isinstance(c, dict) for c in coverage)
                or len(coverage) != len(required) or {c.get('version_id') for c in coverage} != required):
            raise ValueError('verification must cover every current outcome and constraint version')
        for item in coverage:
            self._text(item.get('evidence'))
        unmet = [p for p in required_points.values() if next(
            item for item in coverage if item['version_id'] == p['version_id']).get('satisfied') is not True]
        if unmet:
            labels = ', '.join(f"{p['field']}: {p['body']}" for p in unmet)
            raise ValueError('verification has unsatisfied current outcomes or constraints: ' + labels)

    def sync_questions(self, box):
        """Bridge current question delivery intents idempotently.

        Transport writes are outside the business transaction. Repeating enqueue
        with the same ID is safe after a crash before marking an intent forwarded.
        """
        with self._transaction() as db:
            pending = [dict(row) for row in db.execute('SELECT q.* FROM questions q JOIN question_delivery d '
                       'ON q.id=d.question_id WHERE d.forwarded=0')]
        for question in pending:
            if question['state'] != 'open' or box.target is None:
                continue
            box.enqueue(question['id'], 'question', question['body'], actor=box.coordinator_profile,
                        request_id=question['request_id'], task_id=question['task_id'])
            with self._transaction() as db:
                db.execute('UPDATE question_delivery SET forwarded=1 WHERE question_id=?', (question['id'],))
        rows = {r['id']: r for r in box.list()}
        for question in self.questions():
            req = self.get_request(question['request_id'])
            if question['state'] == 'open' and (req['status'] in {'accepted', 'cancelled', 'invalidated'}
                    or req['target_status'] in {'cancelled', 'invalidated'}):
                question = self.withdraw_question(question['id'], 'request_' + (req['target_status'] or req['status']), 'host')
            row = rows.get(question['id'])
            if not row:
                continue
            if question.get('replies') and row.get('answer') is None and not row.get('closed_at'):
                reply = question['replies'][-1]
                change = self.get_change(reply['change_id'])
                if change.get('committed_at'):
                    try:
                        box.respond(question['id'], reply['body'], change['confirmation_reference'])
                    except ValueError as exc:
                        if 'question is closed' not in str(exc):
                            raise
                    row = box.get(question['id'])
            if question['state'] != 'open' and row.get('answer') is None and not row.get('closed_at'):
                box.close_question(question['id'], closed_by='request_store',
                                   reason=question.get('closed_reason') or 'question_' + question['state'])

    def active_grants(self, rid):
        with self._readonly() as db:
            self._get(db, 'requests', rid)
            return [dict(r) for r in db.execute('SELECT * FROM grants WHERE request_id=? '
                                               'AND revoked_change_id IS NULL ORDER BY created_at,id', (rid,))]

    def pending_coordination(self):
        with self._transaction() as db:
            return [dict(r) for r in db.execute(
                "SELECT id,generation,observed_generation FROM requests r "
                "WHERE content_mode='points' AND status='active' AND target_status IS NULL "
                "AND observed_generation<>generation")]
