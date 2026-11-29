"""Load packaged, backend-neutral instructions for one execution role."""
from pathlib import Path


def load_execution_prompt(role: str) -> str:
    if role not in {'root', 'goal', 'judge'}:
        raise ValueError(f'unsupported execution role {role!r}')
    base = Path(__file__).with_name('prompts')
    common = (base / 'common.md').read_text(encoding='utf-8').strip()
    specific = (base / role / 'SOUL.md').read_text(encoding='utf-8').strip()
    return f'{common}\n\n{specific}\n'
