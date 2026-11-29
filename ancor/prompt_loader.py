"""Load packaged, backend-neutral instructions for one execution role."""
from pathlib import Path


def load_execution_prompt(role: str) -> str:
    if role not in {'root', 'goal', 'judge'}:
        raise ValueError(f'unsupported execution role {role!r}')
    base = Path(__file__).with_name('prompts')
    common = (base / 'common.md').read_text(encoding='utf-8').strip()
    specific = (base / role / 'SOUL.md').read_text(encoding='utf-8').strip()
    return f'{common}\n\n{specific}\n'


def load_interactor_prompt(entry_point: str) -> str:
    if entry_point not in {'web', 'native'}:
        raise ValueError(f'unsupported interaction entry {entry_point!r}')
    base = Path(__file__).with_name('prompts')
    role = (base / 'interactor' / 'SOUL.md').read_text(encoding='utf-8')
    workflow = (base / 'interactor' / 'WORKFLOW.md').read_text(encoding='utf-8')
    entry = (base / 'entries' / f'{entry_point}.md').read_text(encoding='utf-8')
    standard = (base.parent / 'assets/skills/ancor/references/REQUEST_STANDARD.md').read_text(encoding='utf-8')
    return f'{role.strip()}\n\n{workflow.strip()}\n\n{entry.strip()}\n\n{standard.strip()}\n'
