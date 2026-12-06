"""ExecutionBackend protocol, capability declarations, and launch contracts."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import signal
from typing import Any, Literal

RoleName = Literal['root', 'goal', 'judge', 'interactor']
_SAFE_DIR_RE = re.compile(r'[^A-Za-z0-9._-]+')


def ensure_readonly_workspace(runtime_dir: Path) -> Path:
    """Return a clean, isolated directory for read-only roles (root/judge/interactor)."""
    path = Path(runtime_dir).expanduser().resolve() / 'workspaces' / '_readonly'
    path.mkdir(parents=True, exist_ok=True)
    return path


def resolve_goal_workspace(goal: dict[str, Any], runtime_dir: Path) -> tuple[Path, list[Path]]:
    """Resolve primary cwd and extra writable dirs for a goal without inheriting daemon cwd.

    Priority:
      1. Existing directories (or parent dirs of existing files) declared in
         ``scope.writable_paths`` / ``budget.allowed.writable_paths``.
      2. Isolated per-goal fallback directory ``<runtime_dir>/workspaces/<goal_id>/``.
    """
    raw_paths: list[str] = []
    scope = goal.get('scope')
    if isinstance(scope, dict):
        wp = scope.get('writable_paths')
        if isinstance(wp, list):
            raw_paths.extend(p for p in wp if isinstance(p, str) and p.strip())
    budget = goal.get('budget')
    if isinstance(budget, dict):
        allowed = budget.get('allowed')
        if isinstance(allowed, dict):
            wp = allowed.get('writable_paths')
            if isinstance(wp, list):
                raw_paths.extend(p for p in wp if isinstance(p, str) and p.strip())

    resolved_dirs: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_paths:
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute():
            continue
        candidate = candidate.resolve()
        target: Path | None = None
        if candidate.is_dir():
            target = candidate
        elif candidate.is_file():
            target = candidate.parent
        if target is not None and target not in seen:
            seen.add(target)
            resolved_dirs.append(target)

    if resolved_dirs:
        return resolved_dirs[0], resolved_dirs[1:]

    raw_id = str(goal.get('goal_id') or 'default').strip()
    safe_id = _SAFE_DIR_RE.sub('_', raw_id).strip('._') or 'default'
    fallback = Path(runtime_dir).expanduser().resolve() / 'workspaces' / safe_id
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback, []


def cleanup_launch_files(paths: list[Path]) -> None:
    for path in paths:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


@dataclass(frozen=True)
class ChatStreamEvent:
    kind: Literal[
        'session',
        'model',
        'delta',
        'message',
        'thinking',
        'tool_start',
        'tool_end',
        'error',
        'done',
    ]
    text: str | None = None
    session_id: str | None = None
    model: str | None = None
    provider: str | None = None
    tool_name: str | None = None
    tool_id: str | None = None
    tool_args: Any = None
    tool_result: Any = None
    error: str | None = None
    item_id: str | None = None
    usage: dict[str, Any] | None = None


@dataclass(frozen=True)
class BackendCapabilities:
    supports_mcp: bool = True
    supports_resume: bool = True
    supports_readonly_fence: bool = False
    supports_model_telemetry: bool = False
    supports_managed_interactor: bool = True


@dataclass
class LaunchSpec:
    role: RoleName
    prompt: str
    system_prompt: str = ''
    goal_id: str | None = None
    session_id: str | None = None
    session_title: str | None = None
    extra_args: list[str] = field(default_factory=list)
    mcp_command: list[str] = field(default_factory=list)
    mcp_url: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    cwd: Path | None = None
    writable_dirs: list[Path] = field(default_factory=list)
    mcp_auto_approve: bool = False
    # Explicit read-only override: None falls back to role-based default (root/judge/interactor).
    read_only: bool | None = None
    # Real local image file paths to pass to multimodal-capable backends.
    images: list[Path] = field(default_factory=list)
    # Optional per-turn / per-thread model & reasoning effort overrides.
    model: str | None = None
    reasoning_effort: str | None = None
    # The interaction owner is independent of the CLI used to run the agent.
    entry_point: Literal['web', 'runtime'] | None = None


@dataclass(frozen=True)
class OutputEvent:
    kind: Literal['session', 'model', 'compaction', 'error']
    session_id: str | None = None
    model: str | None = None
    provider: str | None = None
    error: str | None = None


class ExecutionBackend:
    """Base adapter for launching, observing, and stopping headless CLI agent sessions."""

    name: str = 'base'
    capabilities: BackendCapabilities = BackendCapabilities()

    def __init__(
        self,
        *,
        name: str,
        command: str,
        default_args: list[str] | None = None,
        env: dict[str, str] | None = None,
        extra: dict | None = None,
    ):
        self.name = name
        self.command = command
        self.default_args = list(default_args or [])
        self.env = dict(env or {})
        self.extra = dict(extra or {})

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        raise NotImplementedError

    def parse_output_line(self, line: str, *, is_stderr: bool = False) -> OutputEvent | None:
        return None

    def parse_chat_event(self, line: str, *, is_stderr: bool = False) -> list[ChatStreamEvent]:
        """Parse one stdout/stderr line into normalized interactive chat stream events."""
        ev = self.parse_output_line(line, is_stderr=is_stderr)
        if ev is not None:
            if ev.kind == 'session' and ev.session_id:
                return [ChatStreamEvent(kind='session', session_id=ev.session_id)]
            if ev.kind == 'model' and ev.model:
                return [ChatStreamEvent(kind='model', model=ev.model, provider=ev.provider)]
            if ev.kind == 'error' and ev.error:
                return [ChatStreamEvent(kind='error', error=ev.error)]
            return []
        if not is_stderr:
            stripped = line.rstrip('\r\n')
            if stripped and not stripped.lstrip().startswith('{'):
                return [ChatStreamEvent(kind='delta', text=stripped + '\n')]
        return []

    async def stop_session(self, pid: int | None, session_id: str | None = None) -> bool:
        """Default graceful stop: SIGTERM then SIGKILL on the process group."""
        if not pid or pid <= 0:
            return True
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return True
        except OSError:
            pgid = None

        for sig, wait_s in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
            try:
                if pgid == pid:
                    os.killpg(pid, sig)
                else:
                    os.kill(pid, sig)
            except ProcessLookupError:
                return True
            except OSError:
                return False
            deadline = asyncio.get_running_loop().time() + wait_s
            while asyncio.get_running_loop().time() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                await asyncio.sleep(0.05)
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True

    def check_available(self) -> tuple[bool, str]:
        resolved = shutil.which(self.command)
        if not resolved:
            return False, f'executable {self.command!r} not found in PATH'
        return True, resolved

    def check_managed_available(self) -> tuple[bool, str]:
        if not self.capabilities.supports_managed_interactor:
            return False, '尚未支持会话级工具注入，可安装为原生交互入口'
        return self.check_available()

    def _base_env(self, spec: LaunchSpec) -> dict[str, str]:
        if spec.entry_point == 'web' and not self.capabilities.supports_managed_interactor:
            raise ValueError('Backend does not support isolated tools for managed Web conversations')
        merged = dict(os.environ)
        for key in list(merged):
            if key in {
                'GOAL_ID',
                'ANCOR_GOAL_ID',
                'ANCOR_ROLE',
                'ANCOR_ENTRY_POINT',
                'ANCOR_LAUNCH_CWD',
            }:
                merged.pop(key, None)
        merged.update(self.env)
        merged.update(spec.env)
        if spec.cwd is not None and not merged.get('ANCOR_LAUNCH_CWD'):
            merged['ANCOR_LAUNCH_CWD'] = str(spec.cwd)
        merged['ANCOR_ROLE'] = spec.role
        if spec.entry_point:
            merged['ANCOR_ENTRY_POINT'] = spec.entry_point
        if spec.goal_id:
            merged['GOAL_ID'] = spec.goal_id
            merged['ANCOR_GOAL_ID'] = spec.goal_id
        return merged
