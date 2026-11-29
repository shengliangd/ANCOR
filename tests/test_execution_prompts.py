import pytest

from ancor.backends import LaunchSpec
from ancor.backends import CodexBackend
from ancor.daemon import AncorDaemon
from ancor.prompt_loader import load_execution_prompt


@pytest.mark.parametrize('role', ['root', 'goal', 'judge'])
def test_launches_receive_only_their_role_instructions(role):
    prompt = load_execution_prompt(role)
    assert 'ANCOR Execution Conventions' in prompt
    for candidate in ('root', 'goal', 'judge'):
        assert (f'Your assigned ANCOR role is `{candidate}`.' in prompt) == (candidate == role)

    # Runtime memory is appended to the assigned role instructions.
    class Memory:
        def build_prompt_context(self, *, role):
            return f'Memory for {role}'

    daemon = object.__new__(AncorDaemon)
    daemon.memory = Memory()
    augmented = daemon._role_system_prompt(role)
    assert augmented == f'{prompt.rstrip()}\n\nMemory for {role}'
    backend = CodexBackend(name='codex', command='codex')
    cmd, _, _ = backend.build_command(LaunchSpec(
        role=role, goal_id='g1' if role == 'goal' else None,
        prompt='continue', system_prompt=augmented,
    ))
    import json
    expected_cfg = f'developer_instructions={json.dumps(augmented.strip(), ensure_ascii=False)}'
    assert expected_cfg in cmd
    assert cmd[cmd.index(expected_cfg) - 1] == '-c'
    assert cmd[-1] == 'continue'


def test_unknown_execution_role_is_rejected():
    with pytest.raises(ValueError):
        load_execution_prompt('../goal')
