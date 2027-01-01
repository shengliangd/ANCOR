"""Materialize frozen change proposals as read-only confirmation files.

The database change row is authoritative.  A proposal file is a stable,
human-readable Markdown rendering of the frozen confirmation text so an agent
can hand the user a clickable link and one-line summary instead of repeating
the proposal body in chat.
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

_OP_LABELS: dict[str, str] = {
    'create': '新建需求',
    'add': '新增条目',
    'replace': '修改条目',
    'delete': '删除条目',
    'title': '修改标题',
    'retitle': '修改标题',
    'priority': '调整优先级',
    'reply': '回复问题',
    'resolve_question': '关闭问题',
    'pause': '暂停需求',
    'resume': '恢复需求',
    'cancel': '取消需求',
    'accept': '验收通过',
    'request_changes': '退回修改',
    'grant': '授予权限',
    'revoke': '撤销权限',
    'signal': '发送信号',
}


def proposal_dir(out_dir: str | Path | None = None) -> Path:
    if out_dir is not None:
        return Path(out_dir).expanduser().resolve()
    configured = os.environ.get(PROPOSAL_DIR_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / DEFAULT_PROPOSAL_DIR).resolve()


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


def _md_cell(value: str) -> str:
    return value.replace('|', '\\|').replace('\n', ' ').strip()


def build_proposal_summary(
    change: dict[str, Any],
    *,
    title: str | None = None,
) -> str:
    """Build a concise one-line summary for chat display without exposing the full body."""
    operations = [op for op in (change.get('operations') or []) if isinstance(op, dict)]
    kinds = sorted({str(op.get('op')) for op in operations if op.get('op')})
    labels = [_OP_LABELS.get(k, k) for k in kinds]
    action = ' / '.join(labels) if labels else '提案变更'
    req_id = str(change.get('request_id') or '').strip()
    short_req = f' #{req_id[:8]}' if req_id and 'create' not in kinds else ''
    shown_title = (title or '').strip()
    title_part = f'「{shown_title}」' if shown_title else ''
    return f'{action}{short_req}{title_part}（{len(operations)} 项操作）'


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
    operations = [op for op in (change.get('operations') or []) if isinstance(op, dict)]
    kinds = sorted({str(op.get('op')) for op in operations if op.get('op')})
    status = '已提交' if change.get('committed_at') else '待确认'
    req_id = str(change.get('request_id') or '').strip()
    req_cell = f'`{req_id[:8]}` (`{req_id}`)' if req_id else '—'
    ops_text = f'{", ".join(kinds) if kinds else "unknown"}（{len(operations)} 项）'

    lines = [
        '# ANCOR 提案确认单',
        '',
        '| 字段 | 内容 |',
        '| --- | --- |',
        f'| 确认单 | `{reference}` |',
        f'| 状态 | {status} |',
        f'| 需求 | {req_cell} |',
    ]
    if shown_title:
        lines.append(f'| 标题 | {_md_cell(shown_title)} |')
    lines.extend([
        f'| 操作 | {_md_cell(ops_text)} |',
        f'| 提案人 | {_md_cell(str(change.get("actor", "")))} |',
        f'| 创建时间 | {_iso(change.get("created_at"))} |',
        f'| Change ID | `{change.get("id", "")}` |',
        '',
        '## 提案内容',
        '',
        text,
        '',
        '---',
        '',
        f'- 内容哈希：`{digest}`',
        f'- 确认方式：确认 `{reference}` 后由入口执行 `ancor core change commit {reference}`。',
        '',
    ])
    return '\n'.join(lines), digest


def write_proposal_file(
    change: dict[str, Any],
    presentation: dict[str, Any] | None,
    *,
    out_dir: str | Path | None = None,
    title: str | None = None,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Write one proposal file and return its display metadata."""
    body, digest = render_proposal_file(change, presentation, title=title)
    reference = str(change.get('id', ''))[:12]
    summary = build_proposal_summary(change, title=title)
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
    result: dict[str, Any] = {
        'reference': reference,
        'path': str(path),
        'file_url': path.as_uri(),
        'relative_path': relative,
        'hash': digest,
        'title': title or '',
        'summary': summary,
        'display': (
            f'Show the user `summary` and a clickable Markdown link using `file_url` '
            f'([{reference}.md]({path.as_uri()}))'
            + (f' (and `web_url`: {web_url})' if web_url else '')
            + f', without reading back, pasting, or paraphrasing the proposal body. '
            f'If your harness exposes a native interactive choice/question UI '
            f'(e.g. `ask_question`, `request_user_input_async`), you MUST invoke it to confirm `{reference}` '
            f'(options: Confirm `{reference}` / Request changes / Cancel) — frozen proposal approval is '
            f'not a trivial yes/no question. Ensure the clickable link is visible before or alongside the choice UI.'
        ),
        'fallback': f'cat {path}',
    }
    # Presentation only: creating or inspecting a draft must never send it.
    if os.getenv('HERMES_SESSION_PLATFORM', '').strip().lower() in {'telegram', 'feishu'}:
        result['display'] = (
            f'Send the frozen `{reference}.md` from `path` as a native document to the same chat and thread '
            'before asking for approval. Use `hermes send --to <origin> --json` with `MEDIA:<absolute path>` '
            'as the only message. Verify the trusted destination, success, message_id and no attachment drops. '
            'If uncertain, stop and explain; do not ask for approval or resend blindly. '
            f'After delivery, show `summary` and ask via the native choice UI: Confirm `{reference}` / '
            'Request changes / Cancel. Repeat delivery for each revision.'
        )
        del result['fallback']
    if web_url:
        result['web_url'] = web_url
    return result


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
