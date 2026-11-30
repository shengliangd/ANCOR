"""Materialize frozen change proposals as read-only confirmation files.

The database change row is authoritative.  A proposal file is only a stable,
human-readable rendering of the frozen confirmation text so an agent can show
it through its own file viewer instead of repeating the content in chat.
"""
from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

PROPOSAL_DIR_ENV = 'ANCOR_PROPOSAL_DIR'
DEFAULT_PROPOSAL_DIR = Path('.ancor') / 'proposals'


def proposal_dir(out_dir: str | Path | None = None) -> Path:
    if out_dir is not None:
        return Path(out_dir).expanduser().resolve()
    configured = os.environ.get(PROPOSAL_DIR_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.cwd() / DEFAULT_PROPOSAL_DIR).resolve()


def presentation_text(presentation: dict[str, Any] | None) -> str:
    if not presentation:
        return ''
    questions = presentation.get('questions') or []
    if not questions:
        return ''
    text = questions[0].get('question') if isinstance(questions[0], dict) else None
    return text if isinstance(text, str) else ''


def _iso(timestamp: Any) -> str:
    try:
        value = float(timestamp)
    except (TypeError, ValueError):
        return ''
    return datetime.fromtimestamp(value).astimezone().isoformat(timespec='seconds')


def _clean_title(line: str) -> str:
    return line.strip().strip('*#').strip()


def render_proposal_file(
    change: dict[str, Any],
    presentation: dict[str, Any] | None,
    *,
    title: str | None = None,
) -> tuple[str, str]:
    """Return ``(markdown, content_hash)`` for one frozen proposal."""
    reference = str(change.get('id', ''))[:12]
    text = presentation_text(presentation).strip()
    if not text:
        raise ValueError('change has no frozen confirmation presentation')
    digest = 'sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest()
    shown_title = (title or '').strip() or _clean_title(text.splitlines()[0])
    operations = change.get('operations') or []
    kinds = sorted({str(op.get('op')) for op in operations if isinstance(op, dict)})
    lines = [
        '# ANCOR 提案确认单',
        '',
        f'- 确认单: `{reference}`',
        f'- change: `{change.get("id", "")}`',
        f'- request: `{change.get("request_id", "")}`',
    ]
    if shown_title:
        lines.append(f'- 标题: {shown_title}')
    status = '已提交' if change.get('committed_at') else '待确认'
    lines.extend([
        f'- 提案人: {change.get("actor", "")}',
        f'- 创建时间: {_iso(change.get("created_at"))}',
        f'- 操作: {", ".join(kinds) if kinds else "unknown"}（{len(operations)} 项）',
        f'- 状态: {status}',
        '',
        '---',
        '',
        text,
        '',
        '---',
        '',
        f'内容哈希: `{digest}`',
        f'确认方式: 回复「确认 {reference}」；入口执行 `ancor core change commit {reference}`。',
        '',
    ])
    return '\n'.join(lines), digest


def write_proposal_file(
    change: dict[str, Any],
    presentation: dict[str, Any] | None,
    *,
    out_dir: str | Path | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Write one proposal file and return its display metadata."""
    body, digest = render_proposal_file(change, presentation, title=title)
    reference = str(change.get('id', ''))[:12]
    directory = proposal_dir(out_dir)
    created = not directory.exists()
    directory.mkdir(parents=True, exist_ok=True)
    if created:
        try:
            directory.chmod(0o700)
        except OSError:
            pass
    path = directory / f'{reference}.md'
    temporary = directory / f'.{reference}.{os.getpid()}.tmp'
    temporary.write_text(body, encoding='utf-8')
    try:
        os.chmod(temporary, 0o444)
    except OSError:
        pass
    try:
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
    try:
        os.chmod(path, 0o444)
    except OSError:
        pass
    try:
        relative = str(path.relative_to(Path.cwd().resolve()))
    except ValueError:
        relative = None
    return {
        'reference': reference,
        'path': str(path),
        'relative_path': relative,
        'hash': digest,
        'title': title or '',
        'display': '用当前 harness 的文件查看/预览接口打开这个路径；不要粘贴正文。',
        'fallback': f'cat {path}',
    }


def clean_proposal_files(
    *,
    older_than_days: int = 30,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Remove old proposal renderings; the database remains authoritative."""
    if older_than_days < 0:
        raise ValueError('older_than_days must not be negative')
    directory = proposal_dir(out_dir)
    if not directory.is_dir():
        return {'directory': str(directory), 'removed': 0, 'paths': []}
    cutoff = time.time() - older_than_days * 86400
    removed: list[str] = []
    for path in sorted(directory.glob('*.md')):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(str(path))
        except OSError:
            continue
    return {'directory': str(directory), 'removed': len(removed), 'paths': removed}
