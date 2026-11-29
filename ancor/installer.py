"""Skill installer for external CLI platforms (``ancor install <target>``).

Installing the ``ancor`` package itself never touches third-party tool directories.
This module explicitly installs/checks/uninstalls the Interactor skill into selected targets.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import json
import sys
import subprocess

from .config import AncorConfig, load_config
from .prompt_loader import load_interactor_prompt


@dataclass(frozen=True)
class TargetSpec:
    name: str
    description: str
    env_override: str
    default_rel_path: str

    def skills_dir(self, *, home: Path | None = None) -> Path:
        override = os.environ.get(self.env_override)
        if override:
            return Path(override).expanduser().resolve()
        base = (home or Path.home()).expanduser().resolve()
        return base / self.default_rel_path


TARGETS: dict[str, TargetSpec] = {
    'codex': TargetSpec(
        name='codex',
        description='OpenAI Codex CLI (~/.codex/skills/ancor)',
        env_override='ANCOR_CODEX_SKILLS_DIR',
        default_rel_path='.codex/skills/ancor',
    ),
}

MCP_COMMANDS = {
    'codex': {'add': ['codex', 'mcp', 'add', 'ancor', '--'],
              'remove': ['codex', 'mcp', 'remove', 'ancor']},
}


def find_skill_source(explicit: str | Path | None = None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if (p / 'SKILL.md').exists():
            return p
        raise FileNotFoundError(f'SKILL.md not found under {p}')
    candidates = [
        Path(__file__).resolve().parent / 'assets' / 'skills' / 'ancor',
    ]
    for candidate in candidates:
        if (candidate / 'SKILL.md').exists():
            return candidate
    raise FileNotFoundError('Packaged ANCOR Interactor skill (assets/skills/ancor/SKILL.md) not found')


def _tree_digest(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    digests: dict[str, str] = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            digests[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def check_target(target_name: str, *, source: Path | None = None, home: Path | None = None) -> dict:
    if target_name not in TARGETS:
        raise ValueError(f'unknown install target {target_name!r}; expected one of {sorted(TARGETS)}')
    spec = TARGETS[target_name]
    dest = spec.skills_dir(home=home)
    src = find_skill_source(source)
    src_map = _tree_digest(src)
    dst_map = _tree_digest(dest)
    installed = bool(dst_map) and (dest / 'SKILL.md').exists()
    role_path = dest / 'references' / 'ROLE.md'
    role_current = role_path.is_file() and role_path.read_text(encoding='utf-8') == load_interactor_prompt('native')
    up_to_date = installed and role_current and all(dst_map.get(k) == v for k, v in src_map.items())
    return {
        'target': target_name,
        'description': spec.description,
        'destination': str(dest),
        'installed': installed,
        'skill_installed': installed,
        'tool_connection': 'verify_in_native_cli',
        'role_instructions_current': role_current,
        'up_to_date': up_to_date,
        'files': sorted(src_map.keys()),
    }


def install_target(
    target_name: str,
    *,
    source: Path | None = None,
    home: Path | None = None,
    dry_run: bool = False,
    config: AncorConfig | None = None,
    connect: bool = False,
) -> dict:
    if target_name not in TARGETS:
        raise ValueError(f'unknown install target {target_name!r}; expected one of {sorted(TARGETS)}')
    if connect and home is not None and not dry_run and target_name in MCP_COMMANDS:
        raise ValueError('Automatic tool registration uses the active CLI installation; omit home or use dry_run')
    spec = TARGETS[target_name]
    dest = spec.skills_dir(home=home)
    src = find_skill_source(source)
    cfg = config or load_config()
    command = [sys.executable, '-m', 'ancor.cli.main']
    command.extend(['--config', str(cfg.config_path)] if cfg.config_path else ['--db', str(cfg.store_path)])
    command.extend(['mcp', '--role', 'interactor', '--entry-point', target_name])
    connection = {
        'entry_point': target_name, 'mode': 'native',
        'mcp_server': {'command': command[0], 'args': command[1:]},
        'confirmation': {'entry_point': 'web', 'url': cfg.web.public_url},
        'notification_routing': 'Configured separately; backend selection does not subscribe this entry.',
    }
    copied: list[str] = []
    for path in sorted(src.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        out = dest / rel
        copied.append(rel.as_posix())
        if not dry_run:
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, out)
    connection_path = dest / 'references' / 'connection.json'
    if not dry_run:
        connection_path.parent.mkdir(parents=True, exist_ok=True)
        connection_path.write_text(json.dumps(connection, ensure_ascii=False, indent=2) + '\n')
        (connection_path.parent / 'ROLE.md').write_text(load_interactor_prompt('native'), encoding='utf-8')
    registration = MCP_COMMANDS.get(target_name, {}).get('add')
    setup = [*registration, *command] if registration else None
    connected = False
    if connect and setup and not dry_run:
        if home is not None:
            raise ValueError('Automatic tool registration uses the active CLI installation; omit home or use dry_run')
        subprocess.run(setup, check=True)
        connected = True
        connection['registered'] = True
        connection_path.write_text(json.dumps(connection, ensure_ascii=False, indent=2) + '\n')
    return {
        'target': target_name,
        'action': 'install',
        'dry_run': dry_run,
        'source': str(src),
        'destination': str(dest),
        'files': copied,
        'connection': connection,
        'connection_file': str(connection_path),
        'tool_registration_command': setup,
        'tools_registered': connected,
        'next_step': 'Register tool_registration_command (or use --connect), then restart the native conversation. Pending proposals are reviewed in ANCOR Web.',
    }


def uninstall_target(
    target_name: str,
    *,
    home: Path | None = None,
    dry_run: bool = False,
    connect: bool = False,
) -> dict:
    if target_name not in TARGETS:
        raise ValueError(f'unknown install target {target_name!r}; expected one of {sorted(TARGETS)}')
    spec = TARGETS[target_name]
    dest = spec.skills_dir(home=home)
    existed = dest.exists()
    remove_command = MCP_COMMANDS.get(target_name, {}).get('remove')
    if connect and remove_command and not dry_run:
        if home is not None:
            raise ValueError('Native tool removal uses the active CLI installation; omit home or use dry_run')
        subprocess.run(remove_command, check=True)
    if existed and not dry_run:
        shutil.rmtree(dest)
    return {
        'target': target_name,
        'action': 'uninstall',
        'dry_run': dry_run,
        'destination': str(dest),
        'removed': existed,
        'tool_removal_command': remove_command if connect else None,
    }


def list_targets(*, source: Path | None = None, home: Path | None = None) -> list[dict]:
    return [check_target(name, source=source, home=home) for name in TARGETS]
