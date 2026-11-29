import json

import pytest

from ancor.backends import LaunchSpec
from ancor.backends.hermes import HermesBackend
from ancor.daemon import AncorDaemon
from ancor.prompt_loader import load_execution_prompt
from ancor.session_identity import PREFIX, identity, launch_identity


@pytest.mark.parametrize('role', ['root', 'goal', 'judge'])
def test_launches_receive_only_their_role_instructions(role, monkeypatch):
    prompt = load_execution_prompt(role)
    assert 'ANCOR Execution Conventions' in prompt
    for candidate in ('root', 'goal', 'judge'):
        assert (f'Your assigned ANCOR role is `{candidate}`.' in prompt) == (candidate == role)

    # Native Hermes launches retain the frozen identity and inject the same role.
    frozen = launch_identity(role, 'g1' if role == 'goal' else None)
    data = json.loads(frozen.removeprefix(PREFIX))
    assert data['instructions'] == prompt
    monkeypatch.setenv('HERMES_EPHEMERAL_SYSTEM_PROMPT', frozen)
    assert identity()['role'] == role

    # The standalone daemon adds role-scoped memory, including on Hermes launches.
    class Memory:
        def build_prompt_context(self, *, role):
            return f'Memory for {role}'

    daemon = object.__new__(AncorDaemon)
    daemon.memory = Memory()
    augmented = daemon._role_system_prompt(role)
    assert augmented == f'{prompt.rstrip()}\n\nMemory for {role}'
    backend = HermesBackend(name='hermes', command='hermes')
    _, env, _ = backend.build_command(LaunchSpec(
        role=role, goal_id='g1' if role == 'goal' else None,
        prompt='continue', system_prompt=augmented,
    ))
    data = json.loads(env['HERMES_EPHEMERAL_SYSTEM_PROMPT'].removeprefix(PREFIX))
    assert data['instructions'] == augmented


def test_unknown_execution_role_is_rejected():
    with pytest.raises(ValueError):
        load_execution_prompt('../goal')
