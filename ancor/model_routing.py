"""Shared category validation for registered execution backends."""
import re

_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
DEFAULT_PROVIDER_COOLDOWN_SECONDS = 600.0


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
