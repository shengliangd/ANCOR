"""Durable human notification outbox and transport-neutral delivery lifecycle."""
from contextlib import contextmanager
import asyncio
import hashlib
import json
import logging
import sqlite3
import time

from .sqlite_utils import readonly_snapshot

COMPLETION_MAX_CHARS = 400

log = logging.getLogger(__name__)


class SenderError(RuntimeError):
    """Allowlisted transport diagnostics, never native output or message text."""

    def __init__(self, reason_code, *, exception_class='RuntimeError'):
        self.diagnostics = {'exception_class': exception_class, 'reason_code': reason_code}
        super().__init__(reason_code)


class TransportUnavailable(SenderError):
    """No outbound attempt was made, so the durable item may remain pending."""






class NotificationOutbox:
    """SQLite notification lifecycle. Closed questions are not answered questions."""

    def __init__(self, path, *, coordinator_profile, target=None, clock=time.time):
        if not coordinator_profile:
            raise ValueError('coordinator profile required')
        if target is not None and (not isinstance(target, str) or ':' not in target
                                   or not target.partition(':')[2].strip()):
            raise ValueError('explicit platform:destination required')
        self.path = str(path)
        self.coordinator_profile = coordinator_profile
        self.target = target
        self.clock = clock
        with self._db() as db:
            from .schema import require_columns
            require_columns(db, 'human_notifications', (
                'request_id', 'task_id', 'queued_at', 'delivery_started_at',
                'next_attempt_at', 'closed_at', 'closed_by', 'close_reason',
            ))
            db.execute('''CREATE TABLE IF NOT EXISTS human_notifications (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, message TEXT NOT NULL,
                target TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT,
                error TEXT, answer TEXT, answer_reference TEXT,
                request_id TEXT, task_id TEXT, queued_at REAL,
                delivery_started_at REAL, next_attempt_at REAL,
                closed_at REAL, closed_by TEXT, close_reason TEXT)''')
            # A response proposal binds the exact question and the exact reply
            # before the interactor asks the human for native confirmation.
            db.execute('''CREATE TABLE IF NOT EXISTS response_proposals (
                id TEXT PRIMARY KEY, notification_id TEXT NOT NULL,
                answer TEXT NOT NULL, message TEXT NOT NULL,
                request_id TEXT, task_id TEXT,
                superseded INTEGER NOT NULL DEFAULT 0,
                confirmed INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL)''')

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _coordinator(self, actor):
        if actor != self.coordinator_profile:
            raise PermissionError('only the coordinator selects human notifications')

    @staticmethod
    def _row(db, identifier):
        row = db.execute('SELECT * FROM human_notifications WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise KeyError(identifier)
        result = dict(row)
        for column in ('request_id', 'task_id', 'queued_at', 'delivery_started_at',
                       'next_attempt_at', 'closed_at', 'closed_by', 'close_reason'):
            result.setdefault(column, None)
        result['receipt'] = json.loads(result['receipt']) if result['receipt'] else None
        result['closed'] = result['closed_at'] is not None
        return result

    @staticmethod
    def _proposal(db, proposal_id):
        row = db.execute('SELECT * FROM response_proposals WHERE id=?',
                         (proposal_id,)).fetchone()
        if row is None:
            raise KeyError(proposal_id)
        result = dict(row)
        result['superseded'] = bool(result['superseded'])
        result['confirmed'] = bool(result['confirmed'])
        return result

    def get(self, identifier):
        with readonly_snapshot(self.path) as db:
            return self._row(db, identifier)

    def list(self):
        with readonly_snapshot(self.path) as db:
            return [self._row(db, row[0])
                    for row in db.execute('SELECT id FROM human_notifications ORDER BY rowid')]

    @classmethod
    def read_existing(cls, path):
        """Host inspection without configuring transport or creating an outbox."""
        from pathlib import Path
        path = Path(path)
        if not path.exists():
            return []
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        try:
            return [cls._row(db, row[0]) for row in db.execute(
                'SELECT id FROM human_notifications ORDER BY rowid')]
        finally:
            db.close()

    def enqueue(self, identifier, kind, message, *, actor, request_id=None, task_id=None):
        self._coordinator(actor)
        if not isinstance(self.target, str) or ':' not in self.target:
            raise ValueError('human_target is required to enqueue notifications')
        if kind not in ('question', 'completion'):
            raise ValueError('only questions and completion notices are supported')
        if not all(isinstance(v, str) and v.strip() for v in (identifier, message)):
            raise ValueError('nonempty identifier and message required')
        if 'MEDIA:' in message:
            raise ValueError('notifications are text-only; MEDIA markers forbidden')
        with self._db() as db:
            duplicate = db.execute(
                'SELECT id,state,closed_at FROM human_notifications '
                'WHERE id<>? AND kind=? AND message=? AND target=? '
                'AND request_id IS ? AND task_id IS ? LIMIT 1',
                (identifier, kind, message, self.target, request_id, task_id)).fetchone()
            if duplicate is not None and kind == 'question':
                state = 'closed' if duplicate['closed_at'] is not None else duplicate['state']
                raise ValueError(
                    f'identical notification already exists as {duplicate["id"]} ({state}); '
                    'reuse its stable ID or change the question materially')
            db.execute('INSERT OR IGNORE INTO human_notifications '
                       '(id, kind, message, target, state, request_id, task_id, queued_at) '
                       'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       (identifier, kind, message, self.target, 'pending',
                        request_id, task_id, self.clock()))
            row = self._row(db, identifier)
            if (row['kind'], row['message'], row['target'], row['request_id'], row['task_id']) != (
                    kind, message, self.target, request_id, task_id):
                raise ValueError('notification identifier already has different content')
            return row

    def claim_next(self, now=None):
        """Atomically claim one pending item for the single Gateway dispatcher."""
        now = self.clock() if now is None else now
        with self._db() as db:
            row = db.execute(
                "SELECT id FROM human_notifications WHERE state='pending' "
                'AND closed_at IS NULL AND (next_attempt_at IS NULL OR next_attempt_at<=?) '
                'ORDER BY rowid LIMIT 1', (now,)).fetchone()
            if row is None:
                return None
            identifier = row[0]
            changed = db.execute(
                "UPDATE human_notifications SET state='sending',delivery_started_at=?,"
                'next_attempt_at=NULL,error=NULL WHERE id=? AND state=\'pending\'',
                (now, identifier))
            if changed.rowcount != 1:
                return None
            return self._row(db, identifier)

    def mark_sent(self, identifier, receipt):
        encoded = json.dumps(receipt)
        with self._db() as db:
            db.execute("UPDATE human_notifications SET state='sent',receipt=?,error=NULL "
                       "WHERE id=? AND state='sending'", (encoded, identifier))
            return self._row(db, identifier)

    def mark_uncertain(self, identifier, exc):
        diagnostics = (exc.diagnostics if isinstance(exc, SenderError)
                       else {'exception_class': type(exc).__name__,
                             'reason_code': 'send_exception'})
        with self._db() as db:
            db.execute("UPDATE human_notifications SET state='uncertain',error=?,"
                       "next_attempt_at=NULL WHERE id=? AND state='sending'",
                       (json.dumps(diagnostics), identifier))
            return self._row(db, identifier)

    def settle_unsent(self, identifier):
        """Stop a claimed, not-yet-sent question when it became terminal."""
        with self._db() as db:
            db.execute(
                "UPDATE human_notifications SET state=CASE "
                "WHEN answer IS NOT NULL THEN 'answered' "
                "WHEN closed_at IS NOT NULL THEN 'closed' ELSE state END,"
                "next_attempt_at=NULL WHERE id=? AND state='sending'", (identifier,))
            return self._row(db, identifier)

    def defer(self, identifier, *, reason_code, retry_at):
        diagnostics = {'exception_class': 'TransportUnavailable', 'reason_code': reason_code}
        with self._db() as db:
            db.execute("UPDATE human_notifications SET state='pending',error=?,"
                       "delivery_started_at=NULL,next_attempt_at=? "
                       "WHERE id=? AND state='sending' AND closed_at IS NULL",
                       (json.dumps(diagnostics), retry_at, identifier))
            return self._row(db, identifier)

    def close_question(self, identifier, *, closed_by, reason):
        if not all(isinstance(v, str) and v.strip() for v in (closed_by, reason)):
            raise ValueError('closed_by and close reason required')
        with self._db() as db:
            row = self._row(db, identifier)
            if row['kind'] != 'question':
                raise ValueError('only questions can be closed')
            if row['closed_at'] is not None:
                if row['close_reason'] == reason:
                    return row
                raise ValueError('question already closed for a different reason')
            if row['answer'] is not None:
                raise ValueError('answered questions cannot be closed')
            db.execute('UPDATE human_notifications SET closed_at=?,closed_by=?,close_reason=? '
                       'WHERE id=? AND closed_at IS NULL',
                       (self.clock(), closed_by, reason, identifier))
            return self._row(db, identifier)

    def close_delivery(self, identifier, *, closed_by, reason):
        """Close one undelivered notice for a structural reason, without an answer."""
        if not all(isinstance(value, str) and value.strip()
                   for value in (identifier, closed_by, reason)):
            raise ValueError('identifier, actor and close reason required')
        with self._db() as db:
            row = self._row(db, identifier)
            if row['closed_at'] is not None:
                return row
            db.execute(
                "UPDATE human_notifications SET closed_at=?, closed_by=?, close_reason=?, "
                "state=CASE WHEN state='sending' THEN state ELSE 'closed' END "
                'WHERE id=? AND closed_at IS NULL',
                (self.clock(), closed_by, reason, identifier))
            return self._row(db, identifier)

    def close_questions(self, decisions, *, closed_by, now=None):
        """Close unanswered open questions in one transaction.

        ``decisions`` maps notification ID to an allowlisted reason code.
        """
        if not decisions:
            return []
        now = self.clock() if now is None else now
        with self._db() as db:
            for identifier, reason in decisions.items():
                db.execute("UPDATE human_notifications SET closed_at=?,closed_by=?,close_reason=? "
                           "WHERE id=? AND kind='question' AND answer IS NULL AND closed_at IS NULL",
                           (now, closed_by, reason, identifier))
            return [self._row(db, identifier) for identifier in decisions]

    def respond(self, identifier, answer, reference):
        """Record a foreground human response; never resurrect a closed question."""
        if not all(isinstance(v, str) and v.strip() for v in (answer, reference)):
            raise ValueError('answer and source reference required')
        with self._db() as db:
            row = self._row(db, identifier)
            if row['kind'] != 'question':
                raise ValueError('not a question')
            if row['closed_at'] is not None:
                raise ValueError('question is closed: ' + (row['close_reason'] or 'closed'))
            if row['answer'] is not None and (row['answer'], row['answer_reference']) != (answer, reference):
                raise ValueError('question already answered')
            if row['state'] == 'pending':
                db.execute("UPDATE human_notifications SET answer=?,answer_reference=?,"
                           "state='answered',next_attempt_at=NULL WHERE id=?",
                           (answer, reference, identifier))
            else:
                db.execute('UPDATE human_notifications SET answer=?,answer_reference=? WHERE id=?',
                           (answer, reference, identifier))
            return self._row(db, identifier)

    def propose_response(self, identifier, answer):
        """Bind one exact reply to its still-open question without recording it.

        A newer proposal supersedes older unconfirmed proposals for the same
        question, so confirming a stale reply cannot silently win.
        """
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError('nonempty answer required')
        with self._db() as db:
            row = self._row(db, identifier)
            if row['kind'] != 'question':
                raise ValueError('not a question')
            if row['closed_at'] is not None:
                raise ValueError('question is closed: ' + (row['close_reason'] or 'closed'))
            if row['answer'] is not None:
                raise ValueError('question already answered')
            proposal_id = hashlib.sha256(
                (identifier + '\0' + answer).encode('utf-8')).hexdigest()
            db.execute('UPDATE response_proposals SET superseded=1 '
                       'WHERE notification_id=? AND id<>? AND confirmed=0',
                       (identifier, proposal_id))
            db.execute('INSERT OR IGNORE INTO response_proposals('
                       'id, notification_id, answer, message, request_id, '
                       'task_id, superseded, confirmed, created_at) '
                       'VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?)',
                       (proposal_id, identifier, answer, row['message'],
                        row.get('request_id'), row.get('task_id'), self.clock()))
            db.execute('UPDATE response_proposals SET superseded=0 '
                       'WHERE id=? AND confirmed=0', (proposal_id,))
            return self._proposal(db, proposal_id)

    def get_response_proposal(self, proposal_id):
        with readonly_snapshot(self.path) as db:
            proposal = self._proposal(db, proposal_id)
            if proposal['superseded']:
                raise ValueError('response proposal superseded by a newer reply')
            return proposal

    def confirm_response(self, proposal_id, reference):
        """Commit exactly one previously proposed reply as a confirmed answer."""
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError('confirmation reference required')
        with self._db() as db:
            proposal = self._proposal(db, proposal_id)
            if proposal['superseded']:
                raise ValueError('response proposal superseded by a newer reply')
            row = self._row(db, proposal['notification_id'])
            if row['kind'] != 'question':
                raise ValueError('not a question')
            if row['closed_at'] is not None:
                raise ValueError('question is closed: ' + (row['close_reason'] or 'closed'))
            if row['answer'] is not None:
                if row['answer'] != proposal['answer']:
                    raise ValueError('question already answered')
                if proposal['confirmed']:
                    return row
            if row['state'] == 'pending':
                db.execute('UPDATE human_notifications SET answer=?,answer_reference=?,'
                           "state='answered',next_attempt_at=NULL WHERE id=?",
                           (proposal['answer'], reference, proposal['notification_id']))
            else:
                db.execute('UPDATE human_notifications SET answer=?,answer_reference=? WHERE id=?',
                           (proposal['answer'], reference, proposal['notification_id']))
            db.execute('UPDATE response_proposals SET confirmed=1 WHERE id=?', (proposal_id,))
            return self._row(db, proposal['notification_id'])

    def withdraw(self, identifier, *, actor, reason):
        self._coordinator(actor)
        return self.close_question(identifier, closed_by=actor, reason=reason)

    def close_completions(self, request_id, *, closed_by, reason, now=None):
        """Close every outstanding completion notice after a human decision."""
        if not all(isinstance(value, str) and value.strip()
                   for value in (request_id, closed_by, reason)):
            raise ValueError('request, actor and close reason required')
        now = self.clock() if now is None else now
        with self._db() as db:
            rows = [self._row(db, row[0]) for row in db.execute(
                "SELECT id FROM human_notifications WHERE kind='completion' "
                'AND request_id=? AND closed_at IS NULL ORDER BY rowid',
                (request_id,))]
            for row in rows:
                db.execute(
                    'UPDATE human_notifications SET closed_at=?, closed_by=?, close_reason=?, '
                    "state=CASE WHEN state='sending' THEN state ELSE 'closed' END "
                    'WHERE id=? AND closed_at IS NULL',
                    (now, closed_by, reason, row['id']))
            return [self._row(db, row['id']) for row in rows]


class NotificationDispatcher:
    """One Gateway-owned delivery loop; transport-neutral and non-blocking."""

    def __init__(self, outbox, sender, *, resolve_request, resolve_task,
                 retry_seconds=30.0, timeout=180.0, clock=time.time):
        self.outbox = outbox
        self.sender = sender
        self.resolve_request = resolve_request
        self.resolve_task = resolve_task
        self.retry_seconds = max(1.0, float(retry_seconds))
        self.timeout = timeout
        self.clock = clock

    def _gate(self, row):
        if row['kind'] == 'completion':
            try:
                request = self.resolve_request(row['request_id'])
            except KeyError:
                return 'close', 'request_missing'
            target = request.get('target_status')
            if target is not None:
                return 'close', 'completion_no_longer_pending'
            if request.get('status') != 'awaiting_acceptance':
                return 'close', 'completion_no_longer_pending'
            if request.get('content_mode') == 'points':
                from .views import completion_id
                if row['id'] != completion_id(request):
                    return 'close', 'verification_superseded'
            return 'send', None
        if row['kind'] != 'question':
            return 'send', None
        try:
            request = self.resolve_request(row['request_id'])
        except KeyError:
            return 'close', 'request_missing'
        target = request.get('target_status')
        if target in {'cancelled', 'invalidated'}:
            return 'close', 'request_' + target
        if target is not None:
            return 'defer', 'request_transition_pending'
        status = request.get('status')
        if status == 'paused':
            return 'defer', 'request_paused'
        if status in {'cancelled', 'invalidated', 'accepted'}:
            return 'close', 'request_' + status
        if status != 'active':
            return 'close', 'request_not_active'
        task = self.resolve_task(row.get('task_id'))
        if task is not None and task.get('status') != 'blocked':
            return 'close', 'task_not_blocked'
        return 'send', None

    def _claim_and_gate(self):
        row = self.outbox.claim_next()
        if row is None:
            return None, None, None
        try:
            action, reason = self._gate(row)
        except Exception:
            return row, 'defer', 'eligibility_unavailable'
        return row, action, reason

    async def deliver_once(self):
        row, action, reason = await asyncio.to_thread(self._claim_and_gate)
        if row is None:
            return False
        if action == 'close':
            await asyncio.to_thread(self.outbox.close_delivery, row['id'],
                                    closed_by='host', reason=reason)
            return True
        if action == 'defer':
            retry_at = self.clock() + self.retry_seconds
            await asyncio.to_thread(self.outbox.defer, row['id'],
                                    reason_code=reason, retry_at=retry_at)
            return True
        current = await asyncio.to_thread(self.outbox.get, row['id'])
        if current['answer'] is not None or current['closed_at'] is not None:
            await asyncio.to_thread(self.outbox.settle_unsent, row['id'])
            return True
        try:
            receipt = await asyncio.wait_for(
                asyncio.to_thread(self.sender, row['target'], row['message']),
                timeout=self.timeout)
            if (not isinstance(receipt, dict) or receipt.get('success') is not True
                    or receipt.get('error') or receipt.get('skipped')):
                raise SenderError('delivery_unconfirmed')
        except asyncio.TimeoutError:
            await asyncio.to_thread(self.outbox.mark_uncertain, row['id'],
                                    SenderError('timeout', exception_class='TimeoutError'))
        except TransportUnavailable as exc:
            retry_at = self.clock() + self.retry_seconds
            await asyncio.to_thread(self.outbox.defer, row['id'],
                                    reason_code=exc.diagnostics['reason_code'],
                                    retry_at=retry_at)
        except Exception as exc:
            await asyncio.to_thread(self.outbox.mark_uncertain, row['id'], exc)
        else:
            await asyncio.to_thread(self.outbox.mark_sent, row['id'], receipt)
        return True

    async def run(self, is_connected):
        while is_connected():
            try:
                progressed = await self.deliver_once()
            except Exception:
                log.exception('ANCOR notification delivery iteration failed')
                progressed = False
            if not progressed:
                await asyncio.sleep(self.retry_seconds)
