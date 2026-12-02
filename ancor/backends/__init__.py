"""Pluggable CLI execution backends for ANCOR; currently ships the Codex adapter."""
from .base import (
    BackendCapabilities,
    ChatStreamEvent,
    ExecutionBackend,
    LaunchSpec,
    OutputEvent,
    ensure_readonly_workspace,
    resolve_goal_workspace,
)
from .agy import AgyBackend
from .codex import CodexBackend
from .dsh import DshBackend
from .registry import BackendRegistry, BackendRouter, ResolvedRoute

__all__ = [
    'AgyBackend',
    'BackendCapabilities',
    'ChatStreamEvent',
    'BackendRegistry',
    'BackendRouter',
    'CodexBackend',
    'DshBackend',
    'ExecutionBackend',
    'LaunchSpec',
    'OutputEvent',
    'ResolvedRoute',
    'ensure_readonly_workspace',
    'resolve_goal_workspace',
]
