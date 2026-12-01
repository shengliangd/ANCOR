from __future__ import annotations

import json
from pathlib import Path

from ancor.backends.agy import AgyBackend
from ancor.backends.base import LaunchSpec
from ancor.backends.registry import ADAPTER_CLASSES


def test_agy_registered():
    assert 'agy' in ADAPTER_CLASSES
    assert ADAPTER_CLASSES['agy'] is AgyBackend


def test_build_command_readonly_and_goal(tmp_path: Path):
    backend = AgyBackend(name='agy', command='agy', default_args=['--model', 'gemini-4'])

    ro_cmd, _, cleanup = backend.build_command(
        LaunchSpec(role='judge', prompt='check status', system_prompt='Be strict.')
    )
    assert cleanup == []
    assert ro_cmd[:4] == ['agy', '--model', 'gemini-4', '--output-format']
    assert '--mode' in ro_cmd and 'plan' in ro_cmd
    assert '--sandbox' in ro_cmd
    assert ro_cmd[-1] == '-p=Be strict.\n\ncheck status'

    goal_dir = tmp_path / 'work'
    goal_cmd, _, _ = backend.build_command(
        LaunchSpec(
            role='goal',
            prompt='fix bug',
            session_id='conv-123',
            writable_dirs=[goal_dir],
            extra_args=['--effort', 'high'],
        )
    )
    assert '--mode' in goal_cmd and 'auto' in goal_cmd
    assert '--add-dir' in goal_cmd and str(goal_dir) in goal_cmd
    assert '-r' in goal_cmd and 'conv-123' in goal_cmd
    assert '--effort' in goal_cmd and 'high' in goal_cmd
    assert goal_cmd[-1] == '-p=fix bug'


def test_parse_output_and_chat_events():
    backend = AgyBackend(name='agy', command='agy')

    init_line = json.dumps({'event': 'init', 'conversation_id': 'conv-abc'})
    ev = backend.parse_output_line(init_line)
    assert ev is not None and ev.kind == 'session' and ev.session_id == 'conv-abc'
    chat_ev = backend.parse_chat_event(init_line)
    assert len(chat_ev) == 1 and chat_ev[0].kind == 'session' and chat_ev[0].session_id == 'conv-abc'

    tool_start = json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_index': 2,
            'state': 'ACTIVE',
            'step_type': 'tool',
            'tool_name': 'write_file',
            'tool_info': {'name': 'write_file', 'parameters': {'Path': '/tmp/a.py'}},
        },
    })
    start_events = backend.parse_chat_event(tool_start)
    assert len(start_events) == 1
    assert start_events[0].kind == 'tool_start'
    assert start_events[0].tool_name == 'write_file'
    assert start_events[0].tool_id == '2'
    assert start_events[0].tool_args == {'Path': '/tmp/a.py'}

    tool_end = json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_index': 2,
            'state': 'DONE',
            'step_type': 'tool',
            'tool_name': 'write_file',
            'tool_info': {'name': 'write_file'},
        },
    })
    end_events = backend.parse_chat_event(tool_end)
    assert len(end_events) == 1 and end_events[0].kind == 'tool_end'

    delta_line = json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_index': 3,
            'state': 'ACTIVE',
            'step_type': 'agent_response',
            'text_delta': 'Hello',
        },
    })
    delta_events = backend.parse_chat_event(delta_line)
    assert len(delta_events) == 1 and delta_events[0].kind == 'delta' and delta_events[0].text == 'Hello'

    result_ok = json.dumps({'event': 'result', 'result': {'status': 'SUCCESS'}})
    assert backend.parse_output_line(result_ok) is None
    assert backend.parse_chat_event(result_ok)[0].kind == 'done'

    result_err = json.dumps({'event': 'result', 'result': {'status': 'FAILED', 'error': 'boom'}})
    out_err = backend.parse_output_line(result_err)
    assert out_err is not None and out_err.kind == 'error' and out_err.error == 'boom'
    chat_err = backend.parse_chat_event(result_err)
    assert len(chat_err) == 1 and chat_err[0].kind == 'error' and chat_err[0].error == 'boom'
