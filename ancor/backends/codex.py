"""Codex CLI execution backend adapter (``codex exec --json`` + dynamic MCP injection)."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile
import tomllib

from .base import BackendCapabilities, ChatStreamEvent, ExecutionBackend, LaunchSpec, OutputEvent

log = logging.getLogger(__name__)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_str_list(values: list[str]) -> str:
    return '[' + ', '.join(_toml_str(v) for v in values) + ']'


def _atomic_write_bytes(
    dst: Path,
    data: bytes,
    *,
    mode: int | None = None,
    mtime_ns: tuple[int, int] | None = None,
) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{dst.name}.', suffix='.tmp', dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp_path, mode)
        if mtime_ns is not None:
            os.utime(tmp_path, ns=mtime_ns)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _sync_isolated_codex_home(source_home: Path, target_home: Path) -> None:
    """Prepare an isolated CODEX_HOME with auth/config synced from the user's Codex dir.

    Session histories, SQLite state, and daemon sockets remain strictly inside
    ``target_home`` so ANCOR sessions never appear in the user's Codex UI.
    """
    target_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if source_home == target_home or not source_home.is_dir():
        return

    # Share auth.json via symlink so OAuth Refresh Token rotations update the single
    # authoritative file without split-brain conflicts between user CLI and ANCOR sessions.
    src_auth = source_home / 'auth.json'
    dst_auth = target_home / 'auth.json'
    try:
        if src_auth.is_file():
            # If dst_auth was previously copied and got a newer rotated token, preserve it back to source first.
            if dst_auth.is_file() and not dst_auth.is_symlink():
                src_stat = src_auth.stat()
                dst_stat = dst_auth.stat()
                if dst_stat.st_mtime_ns > src_stat.st_mtime_ns:
                    _atomic_write_bytes(
                        src_auth,
                        dst_auth.read_bytes(),
                        mode=0o600,
                        mtime_ns=(dst_stat.st_atime_ns, dst_stat.st_mtime_ns),
                    )
            already_linked = dst_auth.is_symlink() and dst_auth.resolve() == src_auth.resolve()
            if not already_linked:
                try:
                    if dst_auth.exists() or dst_auth.is_symlink():
                        dst_auth.unlink()
                    dst_auth.symlink_to(src_auth.resolve())
                except OSError:
                    # Fallback to safe mtime-checked copy on filesystems without symlink support.
                    src_stat = src_auth.stat()
                    _atomic_write_bytes(
                        dst_auth,
                        src_auth.read_bytes(),
                        mode=0o600,
                        mtime_ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns),
                    )
    except OSError as exc:
        log.debug('Failed to sync auth.json into isolated CODEX_HOME %s: %s', target_home, exc)

    # Sync config.toml and models.json whenever content changes so model/provider/MCP
    # updates in the user's Codex config take effect immediately.
    for filename in ('config.toml', 'models.json'):
        src_file = source_home / filename
        dst_file = target_home / filename
        try:
            if not src_file.is_file():
                continue
            src_bytes = src_file.read_bytes()
            if dst_file.is_file():
                try:
                    if dst_file.read_bytes() == src_bytes:
                        continue
                except OSError:
                    pass
            mode = src_file.stat().st_mode & 0o777
            _atomic_write_bytes(dst_file, src_bytes, mode=mode)
        except OSError as exc:
            log.debug('Failed to sync %s into isolated CODEX_HOME %s: %s', filename, target_home, exc)


class CodexBackend(ExecutionBackend):
    """Launches headless Codex CLI sessions with per-role ANCOR MCP tool injection."""

    capabilities = BackendCapabilities(
        supports_mcp=True,
        supports_resume=True,
        supports_readonly_fence=True,
        supports_model_telemetry=True,
    )

    def _resolve_isolated_codex_home(self, spec: LaunchSpec, merged_env: dict[str, str]) -> Path | None:
        if self.extra.get('isolate_codex_home') is False:
            return None
        if self.env.get('CODEX_HOME') or spec.env.get('CODEX_HOME'):
            return None
        explicit = self.extra.get('codex_home')
        if explicit:
            return Path(str(explicit)).expanduser().resolve()
        store_path = merged_env.get('ANCOR_STORE_PATH')
        if store_path:
            return Path(store_path).expanduser().resolve().parent / 'codex-home'
        return None

    def prepare_env(self, spec: LaunchSpec) -> dict[str, str]:
        env = self._base_env(spec)
        target_home = self._resolve_isolated_codex_home(spec, env)
        if target_home is None:
            return env
        source_home = Path(
            env.get('CODEX_HOME') or (Path(env.get('HOME') or Path.home()) / '.codex')
        ).expanduser().resolve()
        _sync_isolated_codex_home(source_home, target_home)
        env['CODEX_HOME'] = str(target_home)
        return env

    def _mcp_config_args(self, spec: LaunchSpec, *, env: dict[str, str] | None = None) -> list[str]:
        namespace = 'ancor_managed' if spec.entry_point else 'ancor'
        disabled_native = []
        if spec.entry_point:
            eff_env = env if env is not None else self.prepare_env(spec)
            codex_home = Path(eff_env.get('CODEX_HOME') or (Path(eff_env.get('HOME') or Path.home()) / '.codex'))
            try:
                with (codex_home / 'config.toml').open('rb') as config_file:
                    native_servers = tomllib.load(config_file).get('mcp_servers', {})
            except (OSError, ValueError):
                native_servers = {}
            # An override for an absent server creates a transport-less entry,
            # which Codex rejects even when enabled=false.
            if 'ancor' in native_servers:
                disabled_native = ['-c', 'mcp_servers.ancor.enabled=false']
        # Web Interactor mutations are proposals guarded by the Web confirmation
        # card. Headless clients cannot answer a second MCP approval prompt.
        approval_args = (
            ['-c', f'mcp_servers.{namespace}.default_tools_approval_mode="approve"']
            if spec.mcp_auto_approve else []
        )
        if spec.mcp_url:
            return [*disabled_native, '-c', f'mcp_servers.{namespace}.url={_toml_str(spec.mcp_url)}', *approval_args]
        if not spec.mcp_command:
            return []
        exe = spec.mcp_command[0]
        mcp_args = spec.mcp_command[1:]
        out = [
            '-c', f'mcp_servers.{namespace}.command={_toml_str(exe)}',
            '-c', f'mcp_servers.{namespace}.args={_toml_str_list(mcp_args)}',
        ]
        # Pass through critical env vars to the MCP server subprocess (Codex strips inherited env).
        mcp_env = {
            k: v for k, v in spec.env.items()
            if k in {'ANCOR_STORE_PATH', 'ANCOR_CONFIG', 'ANCOR_MEMORY_DIR', 'PYTHONPATH'} and v
        }
        if mcp_env:
            pairs = ', '.join(f'{k} = {_toml_str(v)}' for k, v in sorted(mcp_env.items()))
            out.extend(['-c', f'mcp_servers.{namespace}.env={{{pairs}}}'])
        return [*disabled_native, *out, *approval_args]

    def build_command(self, spec: LaunchSpec) -> tuple[list[str], dict[str, str], list[Path]]:
        env = self.prepare_env(spec)
        mcp_args = self._mcp_config_args(spec, env=env)
        prompt = spec.prompt
        instructions_args = (
            ['-c', f'developer_instructions={_toml_str(spec.system_prompt.strip())}']
            if spec.system_prompt and spec.system_prompt.strip() else []
        )
        model_override_args: list[str] = []
        if spec.model and spec.model.strip():
            model_override_args.extend(['-c', f'model={_toml_str(spec.model.strip())}'])
        if spec.reasoning_effort and spec.reasoning_effort.strip():
            model_override_args.extend(['-c', f'model_reasoning_effort={_toml_str(spec.reasoning_effort.strip())}'])

        effective_readonly = (
            spec.read_only if spec.read_only is not None else (spec.role in {'root', 'judge', 'interactor'})
        )

        if spec.session_id:
            cmd = [
                self.command,
                'exec', 'resume',
                '--json',
                '--skip-git-repo-check',
            ]
            if effective_readonly:
                cmd.extend(['-c', 'sandbox_mode="read-only"'])
            elif self.extra.get('sandbox'):
                cmd.extend(['-c', f'sandbox_mode={_toml_str(str(self.extra["sandbox"]))}'])
            elif self.extra.get('bypass_sandbox', False):
                cmd.append('--dangerously-bypass-approvals-and-sandbox')
            else:
                cmd.extend(['-c', 'sandbox_mode="workspace-write"'])

            if not effective_readonly and spec.writable_dirs:
                cwd_resolved = spec.cwd.resolve() if spec.cwd is not None else None
                seen_dirs: set[Path] = {cwd_resolved} if cwd_resolved is not None else set()
                extra_roots: list[str] = []
                for extra_dir in spec.writable_dirs:
                    resolved = extra_dir.resolve()
                    if resolved not in seen_dirs:
                        seen_dirs.add(resolved)
                        extra_roots.append(str(extra_dir))
                if extra_roots:
                    cmd.extend(['-c', f'sandbox_workspace_write.writable_roots={_toml_str_list(extra_roots)}'])

            if spec.images:
                img_lines = '\n'.join(f'[Attached Image File: {Path(p).expanduser().resolve()}]' for p in spec.images)
                prompt = f'{img_lines}\n\n{prompt}' if prompt else img_lines

            cmd.extend([
                *instructions_args,
                *mcp_args,
                *self.default_args,
                *spec.extra_args,
                *model_override_args,
                spec.session_id,
                prompt,
            ])
            return cmd, env, []

        cmd = [
            self.command,
            'exec',
            '--json',
            '--skip-git-repo-check',
        ]
        if effective_readonly:
            cmd.extend(['-s', 'read-only'])
        elif self.extra.get('sandbox'):
            cmd.extend(['-s', str(self.extra['sandbox'])])
        elif self.extra.get('bypass_sandbox', False):
            cmd.append('--dangerously-bypass-approvals-and-sandbox')
        elif spec.entry_point == 'web':
            cmd.extend(['-s', 'workspace-write'])
        else:
            cmd.append('--approve-for-me')

        if spec.cwd is not None:
            cmd.extend(['-C', str(spec.cwd)])
        if not effective_readonly and spec.writable_dirs:
            cwd_resolved = spec.cwd.resolve() if spec.cwd is not None else None
            seen_dirs: set[Path] = {cwd_resolved} if cwd_resolved is not None else set()
            for extra_dir in spec.writable_dirs:
                resolved = extra_dir.resolve()
                if resolved not in seen_dirs:
                    seen_dirs.add(resolved)
                    cmd.extend(['--add-dir', str(extra_dir)])

        for img_path in spec.images:
            cmd.extend(['-i', str(Path(img_path).expanduser().resolve())])

        cmd.extend(instructions_args)
        cmd.extend(self.default_args)
        cmd.extend(spec.extra_args)
        cmd.extend(model_override_args)
        cmd.extend(mcp_args)
        cmd.append(prompt)
        return cmd, env, []

    def parse_output_line(self, line: str, *, is_stderr: bool = False) -> OutputEvent | None:
        if is_stderr:
            return None
        text = line.strip()
        if not text or not text.startswith('{'):
            return None
        try:
            event = json.loads(text)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        ev_type = str(event.get('type') or '').lower()
        if 'compact' in ev_type:
            return OutputEvent(kind='compaction')
        if ev_type == 'thread.started':
            tid = event.get('thread_id')
            if isinstance(tid, str) and tid.strip():
                return OutputEvent(kind='session', session_id=tid.strip())
        if ev_type in {'turn.completed', 'response.completed'}:
            model = event.get('model')
            if isinstance(model, str) and model.strip():
                return OutputEvent(kind='model', model=model.strip(), provider='openai')
        if ev_type == 'error':
            msg = event.get('message') or event.get('error')
            if msg:
                return OutputEvent(kind='error', error=str(msg))
        return None

    def parse_chat_event(self, line: str, *, is_stderr: bool = False) -> list[ChatStreamEvent]:
        if is_stderr:
            return []
        text = line.strip()
        if not text:
            return []
        if not text.startswith('{'):
            return [ChatStreamEvent(kind='delta', text=line)]
        try:
            event = json.loads(text)
        except ValueError:
            return []
        if not isinstance(event, dict):
            return []

        events: list[ChatStreamEvent] = []
        ev_type = str(event.get('type') or '').lower()
        if ev_type == 'thread.started':
            tid = event.get('thread_id')
            if isinstance(tid, str) and tid.strip():
                events.append(ChatStreamEvent(kind='session', session_id=tid.strip()))
        elif ev_type in {'item.started', 'item.updated', 'item.completed'}:
            item = event.get('item')
            if isinstance(item, dict):
                item_type = str(item.get('type') or '').lower()
                if item_type == 'agent_message':
                    msg_text = item.get('text')
                    if isinstance(msg_text, str) and msg_text:
                        events.append(ChatStreamEvent(
                            kind='message',
                            text=msg_text,
                            item_id=str(item.get('id') or '') or None,
                        ))
                elif item_type == 'reasoning':
                    r_text = item.get('text')
                    if isinstance(r_text, str) and r_text:
                        events.append(ChatStreamEvent(kind='thinking', text=r_text))
                elif item_type in {'mcp_tool_call', 'command_execution', 'tool_call'}:
                    t_name = str(item.get('tool') or item.get('name') or item.get('command') or item_type)
                    t_id = str(item.get('id') or '')
                    if ev_type == 'item.started':
                        events.append(ChatStreamEvent(
                            kind='tool_start',
                            tool_name=t_name,
                            tool_id=t_id,
                            tool_args=item.get('arguments') or item.get('command'),
                        ))
                    elif ev_type == 'item.completed':
                        events.append(ChatStreamEvent(
                            kind='tool_end',
                            tool_name=t_name,
                            tool_id=t_id,
                            tool_result=item.get('result') or item.get('aggregated_output') or item.get('error'),
                        ))
        elif ev_type in {'turn.completed', 'response.completed'}:
            model = event.get('model')
            if isinstance(model, str) and model.strip():
                events.append(ChatStreamEvent(kind='model', model=model.strip(), provider='openai'))
            usage = event.get('usage')
            events.append(ChatStreamEvent(kind='done', usage=usage if isinstance(usage, dict) else None))
        elif ev_type in {'turn.failed', 'error'}:
            err_obj = event.get('error')
            msg = (err_obj.get('message') if isinstance(err_obj, dict) else err_obj) or event.get('message')
            if msg:
                events.append(ChatStreamEvent(kind='error', error=str(msg)))
        return events
