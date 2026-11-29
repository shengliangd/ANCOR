"""Pluggable CLI execution backends for ANCOR; currently ships the Codex adapter."""
from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent
from .codex import CodexBackend
from .registry import BackendRegistry, BackendRouter, ResolvedRoute

__all__ = [
    'BackendCapabilities',
    'ChatStreamEvent',
    'BackendRegistry',
    'BackendRouter',
    'CodexBackend',
    'ExecutionBackend',
    'LaunchSpec',
    'OutputEvent',
    'ResolvedRoute',
]
