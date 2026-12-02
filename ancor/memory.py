"""Markdown-first cross-backend Memory layer for ANCOR.

Layout under ``~/.ancor/memory/``:
  - ``principles.md``       Human-owned governance, taste & discipline (read-only for all agents)
  - ``environment/*.md``    Objective host/cluster facts (scoped, dated via ``verified_at``)
  - ``playbooks/*.md``      Procedural runbooks & domain conventions (lazy-loaded via INDEX.md)
  - ``episodes/*.md``       Dated troubleshooting summaries (hidden from ``judge``)
  - ``archive/<cat>/*.md``  Superseded or consolidated historical records (excluded from INDEX.md)
  - ``INDEX.md``            Auto-generated one-line table of contents (never hand-edited)

Concurrency, Anti-Drift & Integrity:
  - All writes/archives take an exclusive ``fcntl.flock`` on ``.memory.lock`` and support optimistic
    concurrency via ``expected_hash`` (SHA-256 of existing file content).
  - Summaries are capped to single-line pointers (<= 120 chars), and ``INDEX.md`` has a dedicated
    prompt budget separate from pinned ``principles``/``environment`` blocks so index entries are
    never silently starved.
  - Every write or archive is automatically committed to a local Git repository in the memory root
    (when ``git`` is available) for full auditability and zero-loss rollback.
  - Derived SQLite FTS5 index (``.index.db``) is rebuilt lazily from Markdown files and can be
    deleted at any time without data loss.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
from typing import Any

log = logging.getLogger(__name__)

ALLOWED_CATEGORIES = frozenset({'principles', 'environment', 'playbooks', 'episodes'})
WRITABLE_AGENT_CATEGORIES = frozenset({'environment', 'playbooks', 'episodes'})
DEFAULT_STALE_DAYS = 30
MAX_SUMMARY_CHARS = 120
DEFAULT_PROMPT_CHAR_BUDGET = 16000
MAX_PINNED_ENV_CHARS = 8000
MAX_INDEX_ITEMS = 120

_FRONTMATTER_RE = re.compile(r'^---\s*\n(.*?)\n---\s*\n?', re.DOTALL)
_SAFE_SEGMENT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_GITIGNORE_CONTENT = '.index.db\n.index.db-*\n.memory.lock\n*.tmp\n'


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse lightweight flat YAML frontmatter without external dependencies."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#') or ':' not in stripped:
            continue
        key, _, val = stripped.partition(':')
        k = key.strip().lower()
        v = val.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1].replace('\\"', '"')
        if k:
            meta[k] = v
    return meta, text[match.end():]


def _render_frontmatter(meta: dict[str, str], body: str) -> str:
    ordered = ['scope', 'owner', 'verified_at', 'summary']
    lines = ['---']
    for key in ordered:
        if key in meta and meta[key]:
            val = str(meta[key]).replace('\n', ' ').strip()
            if any(ch in val for ch in (':', '#', '"', "'")):
                val = '"' + val.replace('\\', '\\\\').replace('"', '\\"') + '"'
            lines.append(f'{key}: {val}')
    for key in sorted(meta):
        if key not in ordered and meta[key]:
            val = str(meta[key]).replace('\n', ' ').strip()
            if any(ch in val for ch in (':', '#', '"', "'")):
                val = '"' + val.replace('\\', '\\\\').replace('"', '\\"') + '"'
            lines.append(f'{key}: {val}')
    lines.append('---')
    clean_body = body.lstrip('\n')
    return '\n'.join(lines) + '\n\n' + clean_body + ('' if clean_body.endswith('\n') else '\n')


def _is_stale(verified_at: str | None, *, today: date, stale_days: int) -> bool:
    if not verified_at:
        return False
    try:
        parsed = date.fromisoformat(verified_at[:10])
    except ValueError:
        return False
    return (today - parsed).days > stale_days


def _first_summary_line(body: str) -> str:
    for line in body.splitlines():
        s = line.strip().lstrip('#').strip()
        if s:
            return s
    return ''


def _normalize_summary(summary: str | None, body: str = '', *, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    raw = (summary or '').strip() or _first_summary_line(body)
    cleaned = re.sub(r'\s+', ' ', raw.replace('\\"', '"')).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    clipped = cleaned[: max(1, max_chars - 1)].rstrip()
    return clipped + '…'


class MemoryStore:
    """Concurrency-safe, role-aware Markdown memory store with git audit trail and FTS5 search."""

    def __init__(
        self,
        root: str | Path,
        *,
        stale_days: int = DEFAULT_STALE_DAYS,
        today_fn=None,
        git_enabled: bool = True,
    ):
        self.root = Path(root).expanduser().resolve()
        self.stale_days = max(1, int(stale_days))
        self._today_fn = today_fn or date.today
        self._git_enabled = bool(git_enabled)
        self._lock_path = self.root / '.memory.lock'
        self._index_db_path = self.root / '.index.db'

    def ensure_layout(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in ('environment', 'playbooks', 'episodes', 'archive'):
            (self.root / sub).mkdir(exist_ok=True)
        gitignore = self.root / '.gitignore'
        if not gitignore.is_file():
            gitignore.write_text(_GITIGNORE_CONTENT, encoding='utf-8')

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open('a', encoding='utf-8') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _run_git(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if not self._git_enabled or not shutil.which('git'):
            return None
        env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'ANCOR Memory',
            'GIT_AUTHOR_EMAIL': 'memory@ancor.local',
            'GIT_COMMITTER_NAME': 'ANCOR Memory',
            'GIT_COMMITTER_EMAIL': 'memory@ancor.local',
        }
        try:
            return subprocess.run(
                ['git', *args],
                cwd=str(self.root),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug('Memory git command %s failed: %s', args, exc)
            return None

    def ensure_git_repo(self) -> bool:
        """Initialize local git repository in memory root if missing and commit baseline."""
        if not self._git_enabled or not shutil.which('git'):
            return False
        self.ensure_layout()
        if not (self.root / '.git').exists():
            res = self._run_git(['init', '-q'])
            if res is None or res.returncode != 0:
                return False
        self._git_commit('chore(memory): initialize baseline')
        return (self.root / '.git').exists()

    def _git_commit(self, message: str) -> bool:
        if not self._git_enabled or not shutil.which('git'):
            return False
        if not (self.root / '.git').exists():
            init_res = self._run_git(['init', '-q'])
            if init_res is None or init_res.returncode != 0:
                return False
        add_res = self._run_git(['add', '-A'])
        if add_res is None or add_res.returncode != 0:
            return False
        diff_res = self._run_git([' status', '--porcelain'] if False else ['status', '--porcelain'])
        if diff_res is None or not diff_res.stdout.strip():
            return False
        commit_res = self._run_git(['commit', '-q', '--no-gpg-sign', '-m', message])
        return bool(commit_res and commit_res.returncode == 0)

    def _normalize_rel_path(self, rel_path: str) -> tuple[str, str]:
        """Validate relative memory path and return (category, normalized_rel_path)."""
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise ValueError('memory path must be a non-empty string')
        cleaned = rel_path.strip().replace('\\', '/').lstrip('/')
        if '..' in cleaned.split('/'):
            raise ValueError('memory path must not contain ".."')
        if cleaned == 'principles.md':
            return 'principles', 'principles.md'
        if cleaned == 'INDEX.md':
            raise ValueError('INDEX.md is auto-generated and cannot be written directly')
        parts = cleaned.split('/')
        if len(parts) != 2 or parts[0] not in WRITABLE_AGENT_CATEGORIES:
            raise ValueError(
                'memory path must be "principles.md" or "<environment|playbooks|episodes>/<name>.md"'
            )
        cat, filename = parts
        if not filename.endswith('.md') or not _SAFE_SEGMENT_RE.match(filename):
            raise ValueError(f'invalid memory filename {filename!r}; must match [A-Za-z0-9._-]+.md')
        return cat, f'{cat}/{filename}'

    def _iter_docs(self, *, role: str = 'human') -> list[tuple[str, str, Path]]:
        if not self.root.exists():
            return []
        docs: list[tuple[str, str, Path]] = []
        p_file = self.root / 'principles.md'
        if p_file.is_file():
            docs.append(('principles', 'principles.md', p_file))
        for cat in ('environment', 'playbooks', 'episodes'):
            if role == 'judge' and cat == 'episodes':
                continue
            subdir = self.root / cat
            if not subdir.is_dir():
                continue
            for path in sorted(subdir.glob('*.md')):
                if path.is_file():
                    docs.append((cat, f'{cat}/{path.name}', path))
        return docs

    def _doc_record(self, cat: str, rel: str, path: Path) -> dict[str, Any]:
        raw = path.read_text(encoding='utf-8')
        meta, body = _parse_frontmatter(raw)
        today = self._today_fn()
        verified_at = meta.get('verified_at') or None
        stale = _is_stale(verified_at, today=today, stale_days=self.stale_days)
        return {
            'path': rel,
            'category': cat,
            'scope': meta.get('scope') or ('global' if cat != 'episodes' else 'episode'),
            'owner': meta.get('owner') or ('human' if cat == 'principles' else 'agent'),
            'verified_at': verified_at,
            'stale': stale,
            'summary': _normalize_summary(meta.get('summary'), body),
            'hash': _sha256_text(raw),
            'size_bytes': len(raw.encode('utf-8')),
        }

    def list_index(self, *, role: str = 'human', scope: str | None = None, category: str | None = None) -> list[dict]:
        items: list[dict] = []
        scope_filter = scope.strip().lower() if isinstance(scope, str) and scope.strip() else None
        cat_filter = category.strip().lower() if isinstance(category, str) and category.strip() else None
        for cat, rel, path in self._iter_docs(role=role):
            if cat_filter and cat != cat_filter:
                continue
            rec = self._doc_record(cat, rel, path)
            if scope_filter and scope_filter not in rec['scope'].lower():
                continue
            items.append(rec)
        return items

    def render_index_markdown(self, *, role: str = 'human', max_items: int = MAX_INDEX_ITEMS) -> str:
        items = [item for item in self.list_index(role=role) if item['category'] != 'principles']
        omitted = 0
        if max_items > 0 and len(items) > max_items:
            # Keep environment & playbooks prioritized, then newest episodes.
            priority = {'environment': 0, 'playbooks': 1, 'episodes': 2}
            ranked = sorted(
                items,
                key=lambda it: (priority.get(it['category'], 9), '' if it.get('verified_at') else 'z'),
            )
            kept_paths = {it['path'] for it in ranked[:max_items]}
            omitted = len(items) - len(kept_paths)
            items = [it for it in items if it['path'] in kept_paths]

        lines = ['# ANCOR Memory Index (auto-generated)', '']
        by_cat: dict[str, list[dict]] = {}
        for item in items:
            by_cat.setdefault(item['category'], []).append(item)
        for cat in ('environment', 'playbooks', 'episodes'):
            cat_items = by_cat.get(cat)
            if not cat_items:
                continue
            lines.append(f'## {cat}')
            for item in cat_items:
                flags = []
                if item['scope']:
                    flags.append(f"scope={item['scope']}")
                if item['verified_at']:
                    flags.append(f"verified={item['verified_at'][:10]}")
                if item['stale']:
                    flags.append('stale?')
                meta_str = f" ({', '.join(flags)})" if flags else ''
                lines.append(f"- `{item['path']}`{meta_str}: {item['summary']}")
            lines.append('')
        if omitted > 0:
            lines.append(f'_({omitted} additional entries omitted from index; query via `ancor_memory_search`)_')
            lines.append('')
        return '\n'.join(lines).rstrip() + '\n'

    def _regenerate_index_file(self) -> None:
        self.ensure_layout()
        content = self.render_index_markdown(role='human', max_items=0)
        target = self.root / 'INDEX.md'
        tmp = target.with_suffix('.tmp')
        tmp.write_text(content, encoding='utf-8')
        tmp.replace(target)

    def read(self, rel_path: str, *, role: str = 'human') -> dict[str, Any]:
        cat, norm = self._normalize_rel_path(rel_path)
        if role == 'judge' and cat == 'episodes':
            raise PermissionError('judge role is not permitted to read episodes memory')
        target = self.root / norm
        if not target.is_file():
            raise KeyError(norm)
        raw = target.read_text(encoding='utf-8')
        meta, body = _parse_frontmatter(raw)
        rec = self._doc_record(cat, norm, target)
        return {**rec, 'content': raw, 'body': body, 'meta': meta}

    def _validate_archive_targets(
        self,
        paths: list[str],
        *,
        role: str,
        exclude_norm: str | None = None,
    ) -> list[tuple[str, str, Path]]:
        is_agent = role in {'root', 'goal', 'judge', 'interactor'}
        if role == 'judge':
            raise PermissionError('judge role has read-only access to ANCOR memory')
        validated: list[tuple[str, str, Path]] = []
        seen: set[str] = set()
        for raw_p in paths:
            cat, norm = self._normalize_rel_path(raw_p)
            if cat == 'principles':
                raise PermissionError('principles.md cannot be archived')
            if norm == exclude_norm or norm in seen:
                continue
            seen.add(norm)
            src = self.root / norm
            if not src.is_file():
                continue
            if is_agent:
                meta, _ = _parse_frontmatter(src.read_text(encoding='utf-8'))
                if meta.get('owner', '').lower() == 'human':
                    raise PermissionError(f'{norm} has owner=human and cannot be archived by role {role!r}')
            validated.append((cat, norm, src))
        return validated

    def _archive_validated_unlocked(
        self,
        targets: list[tuple[str, str, Path]],
        *,
        role: str,
        reason: str | None = None,
        superseded_by: str | None = None,
    ) -> list[dict[str, str]]:
        archived: list[dict[str, str]] = []
        now_stamp = datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')
        today_iso = self._today_fn().isoformat()
        for cat, norm, src in targets:
            raw = src.read_text(encoding='utf-8')
            meta, body = _parse_frontmatter(raw)
            meta['archived_at'] = today_iso
            meta['archived_by'] = role
            if superseded_by:
                meta['superseded_by'] = superseded_by
            if reason:
                meta['archive_reason'] = reason.strip()
            dest_dir = self.root / 'archive' / cat
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / src.name
            if dest.exists():
                stem = src.stem
                dest = dest_dir / f'{stem}.{now_stamp}.md'
            tmp = dest.with_suffix('.md.tmp')
            tmp.write_text(_render_frontmatter(meta, body), encoding='utf-8')
            tmp.replace(dest)
            src.unlink(missing_ok=True)
            archived.append({
                'path': norm,
                'archived_to': dest.relative_to(self.root).as_posix(),
            })
        return archived

    def archive(
        self,
        rel_paths: str | list[str],
        *,
        role: str = 'human',
        reason: str | None = None,
        superseded_by: str | None = None,
    ) -> dict[str, Any]:
        """Soft-archive obsolete or consolidated memory documents into ``archive/<cat>/``."""
        paths = [rel_paths] if isinstance(rel_paths, str) else list(rel_paths or [])
        if not paths:
            raise ValueError('at least one memory path is required to archive')
        with self._locked():
            self.ensure_layout()
            targets = self._validate_archive_targets(paths, role=role)
            archived = self._archive_validated_unlocked(
                targets, role=role, reason=reason, superseded_by=superseded_by
            )
            if archived:
                self._regenerate_index_file()
                names = ', '.join(item['path'] for item in archived)
                self._git_commit(f'memory({role}): archive {names}')
            return {'archived': archived, 'count': len(archived)}

    def write(
        self,
        rel_path: str,
        content: str,
        *,
        role: str = 'human',
        expected_hash: str | None = None,
        scope: str | None = None,
        summary: str | None = None,
        verified_at: str | None = None,
        owner: str | None = None,
        supersedes: list[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise ValueError('memory content must be a non-empty string')
        cat, norm = self._normalize_rel_path(rel_path)
        is_agent = role in {'root', 'goal', 'judge', 'interactor'}

        if role == 'judge':
            raise PermissionError('judge role has read-only access to ANCOR memory')
        if is_agent and cat == 'principles':
            raise PermissionError('principles.md is human-owned and read-only for agents')

        with self._locked():
            self.ensure_layout()
            target = self.root / norm
            existing_text = target.read_text(encoding='utf-8') if target.is_file() else None
            existing_hash = _sha256_text(existing_text) if existing_text is not None else None

            if existing_text is not None and is_agent:
                existing_meta, _ = _parse_frontmatter(existing_text)
                if existing_meta.get('owner', '').lower() == 'human':
                    raise PermissionError(f'{norm} has owner=human and cannot be modified by role {role!r}')

            if expected_hash is not None:
                if existing_hash != expected_hash:
                    raise RuntimeError(
                        f'concurrent write conflict on {norm}: expected_hash={expected_hash}, current={existing_hash}'
                    )

            archive_targets = (
                self._validate_archive_targets(list(supersedes), role=role, exclude_norm=norm)
                if supersedes else []
            )

            if cat == 'principles':
                final_text = content if content.endswith('\n') else content + '\n'
            else:
                parsed_meta, body = _parse_frontmatter(content)
                merged_meta = dict(parsed_meta)
                if scope:
                    merged_meta['scope'] = scope
                elif 'scope' not in merged_meta:
                    merged_meta['scope'] = 'global'
                if owner and not is_agent:
                    merged_meta['owner'] = owner
                elif 'owner' not in merged_meta:
                    merged_meta['owner'] = 'agent' if is_agent else 'human'
                merged_meta['verified_at'] = verified_at or merged_meta.get('verified_at') or self._today_fn().isoformat()
                raw_sum = summary if summary is not None else merged_meta.get('summary')
                merged_meta['summary'] = _normalize_summary(raw_sum, body)
                final_text = _render_frontmatter(merged_meta, body)

            tmp = target.with_suffix('.md.tmp')
            tmp.write_text(final_text, encoding='utf-8')
            tmp.replace(target)

            archived = (
                self._archive_validated_unlocked(archive_targets, role=role, reason='superseded', superseded_by=norm)
                if archive_targets else []
            )
            self._regenerate_index_file()
            commit_msg = f'memory({role}): write {norm}'
            if archived:
                commit_msg += f" (supersedes {', '.join(a['path'] for a in archived)})"
            self._git_commit(commit_msg)

            rec = self._doc_record(cat, norm, target)
            if archived:
                rec['superseded'] = archived
            return rec

    def _sync_fts_index(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._index_db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS memory_files (
                path TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                scope TEXT NOT NULL,
                verified_at TEXT,
                summary TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                path UNINDEXED,
                category UNINDEXED,
                scope,
                summary,
                body
            );
        ''')
        existing = {
            row['path']: (row['mtime_ns'], row['size_bytes'])
            for row in conn.execute('SELECT path, mtime_ns, size_bytes FROM memory_files').fetchall()
        }
        current_docs = self._iter_docs(role='human')
        current_paths = {rel for _, rel, _ in current_docs}

        changed = False
        for gone in set(existing) - current_paths:
            conn.execute('DELETE FROM memory_files WHERE path=?', (gone,))
            conn.execute('DELETE FROM memory_fts WHERE path=?', (gone,))
            changed = True

        for cat, rel, path in current_docs:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if existing.get(rel) == sig:
                continue
            raw = path.read_text(encoding='utf-8')
            meta, body = _parse_frontmatter(raw)
            scope = meta.get('scope') or 'global'
            verified_at = meta.get('verified_at')
            summary = _normalize_summary(meta.get('summary'), body)
            conn.execute(
                'INSERT OR REPLACE INTO memory_files(path, category, scope, verified_at, summary, mtime_ns, size_bytes) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (rel, cat, scope, verified_at, summary, st.st_mtime_ns, st.st_size),
            )
            conn.execute('DELETE FROM memory_fts WHERE path=?', (rel,))
            conn.execute(
                'INSERT INTO memory_fts(path, category, scope, summary, body) VALUES (?, ?, ?, ?, ?)',
                (rel, cat, scope, summary, body),
            )
            changed = True

        if changed:
            conn.commit()
        return conn

    def search(self, query: str, *, role: str = 'human', limit: int = 10) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError('search query must be non-empty')
        if not self.root.exists():
            return []
        limit = max(1, min(50, int(limit)))
        # Quote tokens for safe FTS5 matching even with punctuation/paths.
        tokens = [t for t in re.findall(r'[A-Za-z0-9_\u4e00-\u9fff.-]+', query) if t]
        if not tokens:
            return []
        fts_query = ' OR '.join('"' + t.replace('"', '""') + '"' for t in tokens)

        with self._locked():
            conn = self._sync_fts_index()
            try:
                rows = conn.execute(
                    "SELECT f.path, f.category, f.scope, f.verified_at, f.summary, "
                    "snippet(memory_fts, 4, '[', ']', '...', 24) AS snippet "
                    'FROM memory_fts JOIN memory_files f ON f.path = memory_fts.path '
                    'WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts) LIMIT ?',
                    (fts_query, limit * 2),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            finally:
                conn.close()

        today = self._today_fn()
        results: list[dict[str, Any]] = []
        for row in rows:
            if role == 'judge' and row['category'] == 'episodes':
                continue
            results.append({
                'path': row['path'],
                'category': row['category'],
                'scope': row['scope'],
                'verified_at': row['verified_at'],
                'stale': _is_stale(row['verified_at'], today=today, stale_days=self.stale_days),
                'summary': row['summary'],
                'snippet': row['snippet'],
            })
            if len(results) >= limit:
                break

        # Substring fallback for CJK phrases that FTS5 unicode61 doesn't bigram-tokenize.
        if not results:
            needle = query.strip().lower()
            for cat, rel, path in self._iter_docs(role=role):
                raw = path.read_text(encoding='utf-8')
                if needle in raw.lower():
                    rec = self._doc_record(cat, rel, path)
                    idx = raw.lower().find(needle)
                    start = max(0, idx - 60)
                    end = min(len(raw), idx + len(needle) + 100)
                    results.append({
                        'path': rec['path'],
                        'category': rec['category'],
                        'scope': rec['scope'],
                        'verified_at': rec['verified_at'],
                        'stale': rec['stale'],
                        'summary': rec['summary'],
                        'snippet': raw[start:end].replace('\n', ' '),
                    })
                    if len(results) >= limit:
                        break
        return results

    def build_prompt_context(
        self,
        *,
        role: str,
        hostname: str | None = None,
        max_chars: int = DEFAULT_PROMPT_CHAR_BUDGET,
    ) -> str:
        """Assemble a deterministic, KV-cache-friendly pinned memory block for a role.

        Fixed order with separate budgets so ``INDEX.md`` is never silently starved
        by verbose ``environment/*.md`` files:
          1. ``principles.md`` + matching ``environment/*.md`` (capped at ``pinned_budget``)
          2. Auto-generated ``INDEX.md`` (pointer table for lazy-loading playbooks/episodes)
        """
        if not self.root.exists():
            return ''
        host = (hostname or socket.gethostname()).strip().lower()
        pinned_sections: list[str] = []

        p_file = self.root / 'principles.md'
        if p_file.is_file():
            text = p_file.read_text(encoding='utf-8').strip()
            if text:
                pinned_sections.append('## ANCOR Principles (read-only)\n' + text)

        env_dir = self.root / 'environment'
        if env_dir.is_dir():
            env_blocks: list[str] = []
            for path in sorted(env_dir.glob('*.md')):
                raw = path.read_text(encoding='utf-8')
                meta, body = _parse_frontmatter(raw)
                scope = (meta.get('scope') or 'global').strip().lower()
                if scope == 'global' or scope == f'host:{host}' or host in scope:
                    stale_tag = ' [stale?]' if _is_stale(
                        meta.get('verified_at'), today=self._today_fn(), stale_days=self.stale_days
                    ) else ''
                    env_blocks.append(f"### environment/{path.name}{stale_tag}\n{body.strip()}")
            if env_blocks:
                pinned_sections.append('## ANCOR Environment Facts\n' + '\n\n'.join(env_blocks))

        index_block = ''
        index_md = self.render_index_markdown(role=role).strip()
        if index_md and len(index_md.splitlines()) > 1:
            index_block = (
                '## ANCOR Memory Index (lazy-load via ancor_memory_read / ancor_memory_search)\n' + index_md
            )

        pinned_text = '\n\n'.join(pinned_sections)
        if not pinned_text and not index_block:
            return ''
        if not index_block:
            if len(pinned_text) > max_chars:
                return pinned_text[: max(0, max_chars - 32)].rstrip() + '\n... [memory truncated]\n'
            return pinned_text

        # Guarantee INDEX.md gets at least half of max_chars (or its full length when smaller).
        pinned_budget = min(MAX_PINNED_ENV_CHARS, max(1000, max_chars // 2))
        if len(pinned_text) + 2 + len(index_block) > max_chars and len(pinned_text) > pinned_budget:
            pinned_text = (
                pinned_text[: max(0, pinned_budget - 44)].rstrip()
                + '\n... [environment truncated; read via ancor_memory_read]'
            )

        combined = f'{pinned_text}\n\n{index_block}' if pinned_text else index_block
        if len(combined) > max_chars:
            combined = combined[: max(0, max_chars - 32)].rstrip() + '\n... [memory truncated]\n'
        return combined
