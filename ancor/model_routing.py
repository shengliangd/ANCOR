"""Shared category validation for registered execution backends."""
import json
import re

_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
DEFAULT_PROVIDER_COOLDOWN_SECONDS = 600.0


class BackendUnavailable(Exception):
    """Retry on the next scheduler scan, without charging the task."""


def backend_error(text: str) -> bool:
    """Only match provider diagnostics, not arbitrary agent/tool output."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get('event') or event.get('type')
            result = event.get('result')
            if kind == 'result' and isinstance(result, dict) and result.get('status') == 'FAILED':
                line = str(result.get('error') or result.get('response') or '')
            elif kind in ('error', 'turn.failed') or event.get('is_error') is True:
                line = str(event.get('error') or event.get('message') or result or '')
            else:
                continue
        elif not re.match(r'^(?:error\b|fatal\b|http\b|individual quota|you.ve hit your usage limit|'
                          r'rate limit|quota exceeded|authentication failed|service unavailable|[45]\d\d\b)', line.lower()):
            continue
        if re.search(r'individual quota reached|quota exceeded|insufficient_quota|usage limit|'
                     r'rate[ _-]?limit(?:ed|[ _-](?:reached|exceeded))|too many requests|authentication failed|invalid api key|'
                     r'unauthorized|service unavailable|\b(?:http(?: status)?|status(?: code)?)[: ]+('
                     r'401|429|503)\b', line.lower()):
            return True
    return False


class CategoryError(ValueError):
    """A requested execution category is unavailable."""


def normalize_category(raw) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('category must be a non-empty string when provided')
    value = raw.strip().lower()
    if not _CATEGORY_RE.match(value):
        raise ValueError(f'category {raw!r} must match {_CATEGORY_RE.pattern}')
    return value
