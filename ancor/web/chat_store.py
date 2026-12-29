"""Isolated SQLite persistence for Web UI AI conversations (~/.ancor/web_chat.db).

Never touches requests.db business tables. Tracks threads, messages, and per-harness
native session IDs so users can switch CLI harnesses mid-conversation cleanly.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
from uuid import uuid4

from ..sqlite_utils import readonly_snapshot


class ChatStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._tx() as db:
            from ..schema import require_columns
            require_columns(db, 'chat_threads', ('scope_key',))
            require_columns(db, 'chat_messages', ('client_message_id',))
            db.executescript('''
                CREATE TABLE IF NOT EXISTS chat_threads (
                    id TEXT PRIMARY KEY,
                    scope_key TEXT NOT NULL DEFAULT 'global',
                    kind TEXT NOT NULL DEFAULT 'global',
                    title TEXT NOT NULL,
                    subtitle TEXT NOT NULL DEFAULT '',
                    request_id TEXT,
                    question_id TEXT,
                    harness_preset_id TEXT,
                    mode TEXT NOT NULL DEFAULT 'ancor',
                    cwd TEXT,
                    model TEXT,
                    reasoning_effort TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_threads_updated
                    ON chat_threads(updated_at DESC);
            ''')
            db.execute(
                'CREATE INDEX IF NOT EXISTS chat_threads_scope ON chat_threads(scope_key, updated_at DESC)'
            )
            db.executescript('''

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    client_message_id TEXT,
                    harness_id TEXT,
                    backend TEXT,
                    model TEXT,
                    tools_json TEXT NOT NULL DEFAULT '[]',
                    proposal_ids_json TEXT NOT NULL DEFAULT '[]',
                    native_item_id TEXT,
                    thinking TEXT,
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    usage_json TEXT,
                    error_text TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_messages_thread
                    ON chat_messages(thread_id, id);

                CREATE TABLE IF NOT EXISTS chat_backend_sessions (
                    thread_id TEXT NOT NULL,
                    harness_key TEXT NOT NULL,
                    native_session_id TEXT NOT NULL,
                    last_message_id INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (thread_id, harness_key)
                );
            ''')
            self._ensure_columns(db, 'chat_threads', (
                ('mode', "TEXT NOT NULL DEFAULT 'ancor'"),
                ('cwd', 'TEXT'),
                ('model', 'TEXT'),
                ('reasoning_effort', 'TEXT'),
            ))
            self._ensure_columns(db, 'chat_messages', (
                ('native_item_id', 'TEXT'),
                ('thinking', 'TEXT'),
                ('attachments_json', "TEXT NOT NULL DEFAULT '[]'"),
                ('usage_json', 'TEXT'),
                ('error_text', 'TEXT'),
            ))
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS chat_messages_client_id ON chat_messages(thread_id, client_message_id)')

    @staticmethod
    def _ensure_columns(db: sqlite3.Connection, table: str, specs: tuple[tuple[str, str], ...]) -> None:
        present = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
        for col, ddl in specs:
            if col not in present:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {col} {ddl}')

    @contextmanager
    def _tx(self):
        conn = sqlite3.connect(str(self.path), timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def find_client_message(self, thread_id: str, client_message_id: str) -> dict[str, Any] | None:
        with readonly_snapshot(self.path, timeout=20) as db:
            row = db.execute(
                'SELECT * FROM chat_messages WHERE thread_id=? AND client_message_id=?',
                (thread_id, client_message_id),
            ).fetchone()
            return self._decode_message(row) if row else None

    @staticmethod
    def _decode_message(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d['tools'] = json.loads(d.pop('tools_json', '[]') or '[]')
        d['proposal_ids'] = json.loads(d.pop('proposal_ids_json', '[]') or '[]')
        d['attachments'] = json.loads(d.pop('attachments_json', '[]') or '[]')
        raw_usage = d.pop('usage_json', None)
        d['usage'] = json.loads(raw_usage) if raw_usage else None
        return d

    @staticmethod
    def _normalize_mode(mode: str | None) -> str:
        val = (mode or 'ancor').strip().lower()
        if val not in {'ancor', 'workspace'}:
            raise ValueError(f'unsupported chat mode {mode!r}; expected ancor or workspace')
        return val

    @staticmethod
    def default_scope_key(
        kind: str,
        *,
        request_id: str | None = None,
        question_id: str | None = None,
    ) -> str:
        if kind == 'create':
            return 'create'
        if kind == 'question' and question_id:
            return f'question:{question_id}'
        if kind == 'request_changes' and request_id:
            return f'acceptance:{request_id}'
        if kind == 'revise' and request_id:
            return f'request:{request_id}'
        return 'global'

    def create_thread(
        self,
        *,
        thread_id: str | None = None,
        scope_key: str | None = None,
        kind: str = 'global',
        title: str = 'AI 对话',
        subtitle: str = '',
        request_id: str | None = None,
        question_id: str | None = None,
        harness_preset_id: str | None = None,
        mode: str | None = None,
        cwd: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        tid = (thread_id or uuid4().hex[:12]).strip()
        skey = (scope_key or self.default_scope_key(kind, request_id=request_id, question_id=question_id)).strip()
        eff_mode = self._normalize_mode(mode)
        eff_cwd = (cwd.strip() if isinstance(cwd, str) and cwd.strip() else None)
        eff_model = (model.strip() if isinstance(model, str) and model.strip() else None)
        eff_effort = (reasoning_effort.strip() if isinstance(reasoning_effort, str) and reasoning_effort.strip() else None)
        now = time.time()
        with self._tx() as db:
            existing = db.execute('SELECT * FROM chat_threads WHERE id=?', (tid,)).fetchone()
            if existing is not None:
                return dict(existing)
            db.execute(
                '''INSERT INTO chat_threads
                   (id, scope_key, kind, title, subtitle, request_id, question_id, harness_preset_id,
                    mode, cwd, model, reasoning_effort, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (tid, skey, kind, title, subtitle, request_id, question_id, harness_preset_id,
                 eff_mode, eff_cwd, eff_model, eff_effort, now, now),
            )
            return dict(db.execute('SELECT * FROM chat_threads WHERE id=?', (tid,)).fetchone())

    def open_scoped_thread(
        self,
        *,
        scope_key: str,
        kind: str = 'global',
        title: str = 'AI 对话',
        subtitle: str = '',
        request_id: str | None = None,
        question_id: str | None = None,
        harness_preset_id: str | None = None,
        mode: str | None = None,
        cwd: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        force_new: bool = False,
    ) -> dict[str, Any]:
        skey = scope_key.strip()
        if not force_new:
            with readonly_snapshot(self.path, timeout=20) as db:
                row = db.execute(
                    'SELECT * FROM chat_threads WHERE scope_key=? ORDER BY updated_at DESC LIMIT 1',
                    (skey,),
                ).fetchone()
                if row is not None:
                    return dict(row)
        return self.create_thread(
            scope_key=skey,
            kind=kind,
            title=title,
            subtitle=subtitle,
            request_id=request_id,
            question_id=question_id,
            harness_preset_id=harness_preset_id,
            mode=mode,
            cwd=cwd,
            model=model,
            reasoning_effort=reasoning_effort,
        )

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        with readonly_snapshot(self.path, timeout=20) as db:
            row = db.execute('SELECT * FROM chat_threads WHERE id=?', (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            return dict(row)

    def list_threads(self, *, scope_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with readonly_snapshot(self.path, timeout=20) as db:
            if scope_key:
                rows = db.execute(
                    'SELECT * FROM chat_threads WHERE scope_key=? ORDER BY updated_at DESC LIMIT ?',
                    (scope_key.strip(), limit),
                ).fetchall()
            else:
                rows = db.execute(
                    'SELECT * FROM chat_threads ORDER BY updated_at DESC LIMIT ?',
                    (limit,),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                cnt = db.execute(
                    "SELECT COUNT(*) FROM chat_messages WHERE thread_id=? AND role IN ('user','assistant')",
                    (d['id'],),
                ).fetchone()[0]
                first_user = db.execute(
                    "SELECT content FROM chat_messages WHERE thread_id=? AND role='user' ORDER BY id ASC LIMIT 1",
                    (d['id'],),
                ).fetchone()
                d['message_count'] = int(cnt)
                d['preview'] = (first_user['content'][:80] if first_user else '')
                out.append(d)
            return out

    def delete_thread(self, thread_id: str) -> bool:
        with self._tx() as db:
            db.execute('DELETE FROM chat_messages WHERE thread_id=?', (thread_id,))
            db.execute('DELETE FROM chat_backend_sessions WHERE thread_id=?', (thread_id,))
            cur = db.execute('DELETE FROM chat_threads WHERE id=?', (thread_id,))
            return cur.rowcount > 0

    def update_thread_harness(self, thread_id: str, harness_preset_id: str | None) -> dict[str, Any]:
        now = time.time()
        with self._tx() as db:
            cur = db.execute(
                'UPDATE chat_threads SET harness_preset_id=?, updated_at=? WHERE id=?',
                (harness_preset_id, now, thread_id),
            )
            if not cur.rowcount:
                raise KeyError(thread_id)
            return dict(db.execute('SELECT * FROM chat_threads WHERE id=?', (thread_id,)).fetchone())

    def update_thread_settings(
        self,
        thread_id: str,
        *,
        mode: str | None = None,
        cwd: str | None = None,
        update_cwd: bool = False,
        model: str | None = None,
        update_model: bool = False,
        reasoning_effort: str | None = None,
        update_reasoning_effort: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx() as db:
            row = db.execute('SELECT * FROM chat_threads WHERE id=?', (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            next_mode = self._normalize_mode(mode) if mode is not None else row['mode']
            next_cwd = (cwd.strip() if isinstance(cwd, str) and cwd.strip() else None) if update_cwd else row['cwd']
            next_model = (model.strip() if isinstance(model, str) and model.strip() else None) if update_model else row['model']
            next_effort = (
                (reasoning_effort.strip() if isinstance(reasoning_effort, str) and reasoning_effort.strip() else None)
                if update_reasoning_effort
                else row['reasoning_effort']
            )
            db.execute(
                'UPDATE chat_threads SET mode=?, cwd=?, model=?, reasoning_effort=?, updated_at=? WHERE id=?',
                (next_mode, next_cwd, next_model, next_effort, now, thread_id),
            )
            return dict(db.execute('SELECT * FROM chat_threads WHERE id=?', (thread_id,)).fetchone())

    def add_message(
        self,
        thread_id: str,
        *,
        role: str,
        content: str,
        harness_id: str | None = None,
        backend: str | None = None,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        proposal_ids: list[str] | None = None,
        client_message_id: str | None = None,
        native_item_id: str | None = None,
        thinking: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        usage: dict[str, Any] | None = None,
        error_text: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx() as db:
            if not db.execute('SELECT 1 FROM chat_threads WHERE id=?', (thread_id,)).fetchone():
                raise KeyError(thread_id)
            if client_message_id:
                existing = db.execute('SELECT * FROM chat_messages WHERE thread_id=? AND client_message_id=?', (thread_id, client_message_id)).fetchone()
                if existing:
                    if existing['content'] != content or existing['role'] != role:
                        raise ValueError('client message ID was already used for different content')
                    return self._decode_message(existing)
            cur = db.execute(
                '''INSERT INTO chat_messages
                   (thread_id, role, content, harness_id, backend, model, tools_json, proposal_ids_json,
                    native_item_id, thinking, attachments_json, usage_json, error_text, created_at, client_message_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    thread_id,
                    role,
                    content,
                    harness_id,
                    backend,
                    model,
                    json.dumps(tools or [], ensure_ascii=False),
                    json.dumps(proposal_ids or [], ensure_ascii=False),
                    native_item_id,
                    thinking,
                    json.dumps(attachments or [], ensure_ascii=False),
                    json.dumps(usage, ensure_ascii=False) if usage else None,
                    error_text,
                    now,
                    client_message_id,
                ),
            )
            db.execute('UPDATE chat_threads SET updated_at=? WHERE id=?', (now, thread_id))
            row = db.execute('SELECT * FROM chat_messages WHERE id=?', (cur.lastrowid,)).fetchone()
            return self._decode_message(row)

    def truncate_from(self, thread_id: str, message_id: int) -> dict[str, Any]:
        """Delete message_id and all subsequent messages in thread_id, returning rollback metadata."""
        now = time.time()
        with self._tx() as db:
            if not db.execute('SELECT 1 FROM chat_threads WHERE id=?', (thread_id,)).fetchone():
                raise KeyError(thread_id)
            target = db.execute(
                'SELECT id FROM chat_messages WHERE thread_id=? AND id=?',
                (thread_id, message_id),
            ).fetchone()
            if target is None:
                raise KeyError(f'message {message_id} not found in thread {thread_id}')
            rows = db.execute(
                'SELECT * FROM chat_messages WHERE thread_id=? AND id>=? ORDER BY id ASC',
                (thread_id, message_id),
            ).fetchall()
            deleted = [self._decode_message(r) for r in rows]
            turns_removed = sum(1 for m in deleted if m['role'] == 'user')
            affected_proposal_ids: list[str] = []
            for m in deleted:
                for pid in m.get('proposal_ids') or []:
                    if pid not in affected_proposal_ids:
                        affected_proposal_ids.append(pid)
            db.execute(
                'DELETE FROM chat_messages WHERE thread_id=? AND id>=?',
                (thread_id, message_id),
            )
            rem = db.execute(
                'SELECT COALESCE(MAX(id), 0) FROM chat_messages WHERE thread_id=?',
                (thread_id,),
            ).fetchone()[0]
            remaining_last_id = int(rem or 0)
            db.execute(
                'UPDATE chat_backend_sessions SET last_message_id=?, updated_at=? WHERE thread_id=?',
                (remaining_last_id, now, thread_id),
            )
            db.execute('UPDATE chat_threads SET updated_at=? WHERE id=?', (now, thread_id))
            return {
                'thread_id': thread_id,
                'truncated_from_id': message_id,
                'deleted_count': len(deleted),
                'turns_removed': turns_removed,
                'deleted_messages': deleted,
                'affected_proposal_ids': affected_proposal_ids,
                'remaining_last_message_id': remaining_last_id,
            }

    def replace_proposal_reference(self, old_id: str, new_id: str) -> None:
        """Keep historical confirmation cards linked to an edited proposal."""
        with self._tx() as db:
            rows = db.execute(
                'SELECT id, proposal_ids_json FROM chat_messages WHERE proposal_ids_json LIKE ?',
                (f'%{old_id}%',),
            ).fetchall()
            for row in rows:
                ids = json.loads(row['proposal_ids_json'])
                if old_id in ids:
                    db.execute(
                        'UPDATE chat_messages SET proposal_ids_json=? WHERE id=?',
                        (json.dumps([new_id if pid == old_id else pid for pid in ids]), row['id']),
                    )

    def list_messages(self, thread_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        with readonly_snapshot(self.path, timeout=20) as db:
            rows = db.execute(
                'SELECT * FROM chat_messages WHERE thread_id=? ORDER BY id ASC LIMIT ?',
                (thread_id, limit),
            ).fetchall()
            return [self._decode_message(r) for r in rows]

    def get_backend_session(self, thread_id: str, harness_key: str) -> dict[str, Any] | None:
        with readonly_snapshot(self.path, timeout=20) as db:
            row = db.execute(
                'SELECT * FROM chat_backend_sessions WHERE thread_id=? AND harness_key=?',
                (thread_id, harness_key),
            ).fetchone()
            return dict(row) if row else None

    def list_backend_sessions(self, thread_id: str) -> list[dict[str, Any]]:
        with readonly_snapshot(self.path, timeout=20) as db:
            rows = db.execute(
                'SELECT * FROM chat_backend_sessions WHERE thread_id=?',
                (thread_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_backend_sessions(self, thread_id: str, harness_key: str | None = None) -> int:
        with self._tx() as db:
            if harness_key is not None:
                cur = db.execute(
                    'DELETE FROM chat_backend_sessions WHERE thread_id=? AND harness_key=?',
                    (thread_id, harness_key),
                )
            else:
                cur = db.execute(
                    'DELETE FROM chat_backend_sessions WHERE thread_id=?',
                    (thread_id,),
                )
            return int(cur.rowcount or 0)

    def upsert_backend_session(
        self,
        thread_id: str,
        harness_key: str,
        native_session_id: str,
        last_message_id: int,
    ) -> None:
        now = time.time()
        with self._tx() as db:
            db.execute(
                '''INSERT INTO chat_backend_sessions
                   (thread_id, harness_key, native_session_id, last_message_id, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(thread_id, harness_key) DO UPDATE SET
                     native_session_id=excluded.native_session_id,
                     last_message_id=excluded.last_message_id,
                     updated_at=excluded.updated_at''',
                (thread_id, harness_key, native_session_id, last_message_id, now),
            )
