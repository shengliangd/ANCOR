import pytest

from ancor.backends import LaunchSpec
from ancor.backends import CodexBackend
from ancor.daemon import AncorDaemon
from ancor.prompt_loader import load_execution_prompt
from ancor.watcher import build_goal_prompt


@pytest.mark.parametrize('role', ['root', 'goal', 'judge'])
def test_launches_receive_only_their_role_instructions(role):
    prompt = load_execution_prompt(role)
    assert 'ANCOR Execution Conventions' in prompt
    assert 'override global defaults' in prompt
    assert 'separately for each phase' in prompt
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


def test_goal_prompt_rejects_proxy_completion():
    prompt = load_execution_prompt('goal')
    assert 'Before choosing an approach and before reporting completion' in prompt
    assert 'A proxy can guide the work' in prompt
    assert 'report the gap' in prompt
    assert 'equivalent methods' in prompt


def test_goal_prompt_prioritizes_useful_work_before_waiting():
    prompt = load_execution_prompt('goal')
    assert 'Before waiting on a child goal, external job, or other dependency' in prompt
    assert 'prepare the next iteration' in prompt
    assert 'When no useful independent work remains, call `ancor_goal_wait`' in prompt
    assert 'Do not invent busywork' in prompt
    assert 'then call `ancor_goal_wait` to release your session until children finish' not in prompt
    assert 'park the parent with `ancor_goal_wait` until the monitor reports' not in prompt


def test_goal_prompt_and_soul_encode_scaffolding_goodput_and_handoff_subtraction():
    goal_soul = load_execution_prompt('goal')
    assert 'disposable scaffolding' in goal_soul
    assert 'update_generation' in goal_soul
    assert 'goodput' in goal_soul.lower()
    assert 'implied ETA' in goal_soul

    launch_prompt = build_goal_prompt(
        {
            'goal_id': 'g-lead',
            'request_id': 'req1',
            'parent_goal_id': 'root',
            'request_ref': {'id': 'req1', 'generation': 2},
            'objective': 'Run pipeline',
            'done_criteria': 'All outputs verified',
            'scope': {'readable_requests': ['req1']},
            'budget': {},
            'handoff': {'verified_progress': 'phase 1 done', 'next_step': 'check lock'},
        },
        [],
        shift_seq=2,
        rotation_reason='agent_handoff',
    )
    assert 'predecessor scaffolding' in launch_prompt
    assert 'obsolete premises' in launch_prompt
    assert 'simplify or refactor directly' in launch_prompt
