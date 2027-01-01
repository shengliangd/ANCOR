"""Per-role MCP stdio server exposing ANCOR's native tool surface to any CLI backend.

Launched by ExecutionBackend adapters (currently Codex) as:
    ancor mcp --role <root|goal|judge|interactor> [--goal-id <id>] [--config <path>]

Role and goal_id are frozen at process launch so the model cannot escalate privileges
or spoof another goal's identity.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from .config import AncorConfig, load_config
from .core_api import AncorCore
from .goals import AttenuationError
from .tool_surface import build_surface

log = logging.getLogger(__name__)


def build_role_tools(
    core: AncorCore,
    *,
    role: str,
    goal_id: str | None = None,
    delivery_id: int | None = None,
    patrol_token: str | None = None,
    entry_point: str | None = None,
) -> tuple[dict[str, tuple[str, dict, list[str]]], dict[str, Any]]:
    """Build (definitions, handlers) for a single frozen ANCOR role using tool_surface.py."""
    if role not in {'root', 'goal', 'judge', 'interactor', 'web_interactor'}:
        raise ValueError(f'unsupported ANCOR MCP role {role!r}')
    if delivery_id is not None and (role != 'judge' or patrol_token is not None or entry_point):
        raise ValueError('delivery requires a dedicated final Judge')
    if patrol_token is not None:
        if role != 'judge' or not patrol_token or entry_point:
            raise ValueError('patrol requires a scoped Judge process')
        from .patrol import Patrol
        patrol = Patrol(core.store, core.clock)
        text = {'type': 'string', 'minLength': 1, 'maxLength': 500}
        return {
            'ancor_request_read': ('Read the assigned requirement.', {'request_id': text}, ['request_id']),
            'ancor_judge_patrol': (
                'Finish quietly or send one material concern to Root. Advice requires issue (stable lowercase '
                'slug), evidence, concern and impact on the user.',
                {'decision': {'type': 'string', 'enum': ['quiet', 'advise']}, 'issue': text,
                 'evidence': text, 'impact': text, 'concern': text}, ['decision']),
        }, {
            'request_read': lambda args: patrol.read(core, patrol_token, args['request_id']),
            'judge_patrol': lambda args: patrol.report(patrol_token, **args),
        }
    if role == 'goal' and not (goal_id and goal_id.strip()):
        raise ValueError('goal_id is required when role="goal"')

    is_web_interactor = role == 'web_interactor'
    if entry_point and ((role == 'web_interactor' and entry_point != 'web')
                        or (role != 'web_interactor' and entry_point == 'web')
                        or role not in {'interactor', 'web_interactor'}):
        raise ValueError('interaction entry does not match the frozen MCP role')
    entry_name = 'web' if is_web_interactor else (entry_point or 'native')
    surface_role = 'interactor' if is_web_interactor else role
    caller_id = 'root' if role == 'root' else (goal_id or '')

    def _get_context(args):
        if args.get('event_id') is not None:
            if role != 'root':
                raise PermissionError('Root Agent role required to inspect events')
            return core.event_get(args['event_id'])
        if args.get('request_id'):
            return core.request_get(
                args['request_id'],
                include_content=bool(args.get('include_content', False)),
                include_history=bool(args.get('include_history', False)),
                include_events=(role == 'root'),
                include_closed_notifications=bool(args.get('include_closed_notifications', False)),
                notification_limit=args.get('notification_limit', 10),
                before_id=args.get('before_id'),
                include_title=(role != 'root'),
            )
        return core.overview(include_events=(role == 'root'), include_title=(role != 'root'))

    def _question(args):
        action = args['action']
        if action == 'list':
            return core.question_list(
                request_id=args.get('request_id'),
                include_closed=bool(args.get('include_closed', False)),
                limit=args.get('limit', 50),
            )
        if action == 'get':
            return core.question_get(args['id'], request_id=args.get('request_id'))
        if action == 'create':
            if role != 'root':
                raise PermissionError('Root Agent role required')
            return core.question_create(
                request_id=args['request_id'],
                question_id=args['id'],
                body=args['body'],
                reason=args['reason'],
                point_ids=args.get('point_ids') or [],
                actor='root',
            )
        if action == 'withdraw':
            if role != 'root':
                raise PermissionError('Root Agent role required')
            return core.question_withdraw(args['id'], reason=args['reason'], actor='root')
        raise ValueError(f'unknown question action {action!r}')

    def _change(args):
        action = args['action']
        if action == 'get':
            return core.change_get(args['change_id'])
        if action == 'history':
            return core.change_history(
                args['request_id'],
                before=args.get('before'),
                limit=args.get('limit', 50),
                include_notes=(role == 'root'),
            )
        if action == 'propose':
            if surface_role != 'interactor':
                raise PermissionError('interactor role required')
            proposal = core.change_propose(
                request_id=args.get('request_id'),
                operations=args['operations'],
                input_text=args['input'],
                base=args.get('base'),
                actor='web-interactor' if is_web_interactor else 'interactor',
                source_kind='web_interactor' if is_web_interactor else 'native_interactor',
                entry_point=entry_name,
                materialize=not is_web_interactor,
            )
            return _proposal_result(proposal)
        raise ValueError(f'unknown change action {action!r}')

    def _proposal_result(proposal):
        if not is_web_interactor:
            view = core.proposal_view(proposal)
            confirmation = dict(view.get('confirmation') or {})
            confirmation.update({'entry_point': entry_name})
            return {
                **view,
                'entry_point': entry_name,
                'confirmation': confirmation,
                'message': (
                    'Proposal saved. Show the confirmation file with your harness file viewer; '
                    'do not paste its body. Commit only the frozen proposal after the user confirms '
                    'the 确认单.'
                ),
            }
        return {
            'status': 'awaiting_web_confirmation',
            'entry_point': entry_name,
            'change_id': proposal['id'], 'request_id': proposal['request_id'],
            'proposal': proposal,
            'confirmation': {'entry_point': 'web', 'url': core.config.web.public_url + '/', 'change_id': proposal['id']},
            'message': 'Proposal saved. The human must review and confirm it in ANCOR Web; do not commit it yourself.',
        }

    def _propose_change(request_id, operations, input_text):
        return _proposal_result(core.change_propose(
            request_id=request_id, operations=operations, input_text=input_text,
            actor='web-interactor' if is_web_interactor else 'interactor',
            source_kind='web_interactor' if is_web_interactor else 'native_interactor',
            entry_point=entry_name,
            materialize=not is_web_interactor,
        ))

    def _request(args):
        action = args['action']
        if action == 'advance':
            if role != 'root':
                raise PermissionError('Root Agent role required')
            return core.request_advance(args['request_id'])
        if surface_role != 'interactor':
            raise PermissionError('interactor role required')
        if action in {'pause', 'resume'}:
            return _propose_change(args['request_id'], [{'op': action, 'reason': args['reason']}], args['reason'])
        if action == 'cancel':
            reason = args.get('reason') or 'cancelled'
            proposals = [_propose_change(rid, [{'op': 'cancel', 'reason': reason}], reason)
                         for rid in args['request_ids']]
            return {
                'status': 'awaiting_web_confirmation' if is_web_interactor else 'awaiting_confirmation',
                'proposals': proposals, 'change_ids': [p['change_id'] for p in proposals],
            }
        if action == 'accept':
            verification = core.store.latest_verification(args['request_id'])
            if verification is None:
                raise ValueError('verification required before acceptance')
            return _propose_change(args['request_id'], [{'op': 'accept', 'verification_id': verification['id']}], 'accept')
        if action == 'request_changes':
            return _propose_change(args['request_id'], [{'op': 'request_changes', 'feedback': args['feedback']}], args['feedback'])
        raise ValueError(f'unknown request action {action!r}')

    def _notify(args):
        action = args['action']
        if action == 'list':
            return core.notification_list(
                notification_id=args.get('id'),
                request_id=args.get('request_id'),
                state=args.get('state'),
                open_only=bool(args.get('open_only', False)),
                limit=args.get('limit', 50),
            )
        if action == 'send':
            if role != 'root':
                raise PermissionError('Root Agent role required')
            return core.notification_send_completion(
                notification_id=args['id'],
                request_id=args['request_id'],
                message=args['message'],
                actor='root',
            )
        if action == 'respond':
            if surface_role != 'interactor':
                raise PermissionError('interactor role required')
            question = core.question_get(args['id'])
            if question.get('state') != 'open':
                raise ValueError('question is not open')
            return _propose_change(question['request_id'], [{
                'op': 'reply', 'question_id': question['id'],
                'revision': question['revision'], 'body': args['answer'],
            }], args['answer'])
        raise ValueError(f'unknown notification action {action!r}')

    def _note(args):
        action = args['action']
        rid = args['request_id']
        if action == 'list':
            return core.note_list(rid, limit=args.get('limit', 50), include_deleted=bool(args.get('include_deleted', False)))
        if action == 'get':
            return core.note_get(rid, args['note_id'])
        if action == 'history':
            return core.note_history(rid, args['note_id'])
        if role != 'root':
            raise PermissionError('Root Agent role required')
        if action == 'add':
            return core.note_add(rid, args['body'], actor='root')
        if action == 'update':
            return core.note_update(rid, args['note_id'], args['body'], expected_revision=args['expected_revision'], actor='root')
        if action == 'delete':
            return core.note_delete(rid, args['note_id'], expected_revision=args['expected_revision'], actor='root')
        raise ValueError(f'unknown note action {action!r}')

    def _signal(args):
        proposal = core.store.propose_signal(args['text'], 'entry:' + entry_name)
        path = '/review/signals/' + proposal['id']
        return {
            'status': 'awaiting_web_confirmation' if is_web_interactor else 'awaiting_confirmation',
            'signal_proposal': proposal,
            'confirmation': {'entry_point': 'web', 'url': path if is_web_interactor else core.config.web.public_url + path},
            'message': 'Open the review URL and let the human confirm this signal. It has not been sent.',
        }

    methods = {
        'get_context': _get_context,
        'request_show': lambda args: core.request_show(
            args['request_id'],
            include_content=bool(args.get('include_content', False)),
            include_history=bool(args.get('include_history', False)),
            recent_goal_limit=args.get('recent_goals', 5),
            recent_notification_limit=args.get('recent_notifications', 3),
            recent_note_limit=args.get('recent_notes', 3),
            include_events=(role == 'root'),
            include_title=(role != 'root'),
        ),
        'visualize': lambda args: core.visualize(request_id=args.get('request_id'), output_path=args.get('output_path')),
        'ack_events': lambda args: core.event_ack(args['event_ids'], reason=args.get('reason')),
        'notify': _notify,
        'note': _note,
        'question': _question,
        'change': _change,
        'request': _request,
        'signal': _signal,
        'goal_list': lambda args: core.goal_list(
            request_id=args.get('request_id'),
            parent_goal_id=args.get('parent_goal_id'),
            status=args.get('status'),
            include_terminal=bool(args.get('include_terminal', False)),
        ),
        'goal_get': lambda args: core.goal_get(args['goal_id']),
        'goal_self': lambda _args: core.goal_get(caller_id),
        'goal_read_request': lambda args: core.request_read(args['request_id'], goal_id=caller_id),
        'goal_spawn': lambda args: core.goal_spawn(
            args['goal_yaml'] if args.get('goal_yaml') else args, caller_goal_id=caller_id),
        'goal_signal': lambda args: core.goal_signal(
            args['goal_id'], args['kind'], message=args.get('message'),
            generation=args.get('generation'), caller_goal_id=caller_id),
        'goal_pause': lambda args: core.goal_pause(
            args['goal_id'], mode=args.get('mode', 'drain'), caller_goal_id=caller_id),
        'goal_resume': lambda args: core.goal_resume(args['goal_id'], caller_goal_id=caller_id),
        'goal_stop': lambda args: core.goal_stop(
            args['goal_id'], reason=args.get('reason', 'stopped'), caller_goal_id=caller_id),
        'goal_wait': lambda args: core.goal_wait(
            caller_id,
            wake_after_seconds=args.get('wake_after_seconds'),
            wake_at=args.get('wake_at'),
            watch_path=args.get('watch_path'),
            reason=args.get('reason', ''),
            handoff=args.get('handoff'),
            checklist=args.get('checklist'),
            usage=args.get('usage'),
        ),
        'goal_handoff': lambda args: core.goal_handoff(
            caller_id,
            handoff=args['handoff'],
            checklist=args.get('checklist'),
            usage=args.get('usage'),
        ),
        'goal_update_budget': lambda args: core.goal_update_budget(
            args['goal_id'], args['budget'], reason=args.get('reason'), caller_goal_id=caller_id),
        'goal_report': lambda args: core.goal_report(caller_id, args),
        'cluster_status': lambda _args: core.cluster_status(),
        'delivery_submit': lambda args: core.delivery_submit(
            args['request_id'],
            summary=args['summary'],
            artifacts=args['artifacts'],
            eval_evidence=args.get('eval_evidence'),
        ),
        'judge_read_request': lambda args: core.request_read(args['request_id'], include_title=False),
        'judge_verdict': lambda args: core.judge_verdict(
            request_id=args['request_id'],
            delivery_event_id=args.get('delivery_event_id'),
            generation=args['generation'],
            decision=args['decision'],
            summary=args['summary'],
            evidence=args.get('evidence'),
            feedback=args.get('feedback'),
            artifacts=args.get('artifacts'),
            actor='ancor-judge',
        ),
    }

    change_properties = {}
    if surface_role == 'interactor':
        from .atomic_tools import interfaces as atomic_interfaces
        atomic_defs, _ = atomic_interfaces(None, interactor=True, coordinator=False)
        change_properties = atomic_defs['ancor_change'][1]

    definitions, handlers = build_surface(role=surface_role, methods=methods, change_properties=change_properties)

    if delivery_id is not None:
        sections = ('summary', 'artifacts', 'eval_evidence')

        def assigned_packet():
            with core.store._readonly() as db:
                row = db.execute("SELECT payload FROM events WHERE id=? AND kind='delivery.submitted' "
                                 "AND acknowledged=0", (delivery_id,)).fetchone()
                if not row:
                    raise ValueError('delivery is closed or unknown')
                packet = json.loads(row[0])['judge_packet']
                ref = packet['request']
                current = db.execute('SELECT generation FROM requests WHERE id=?', (ref['id'],)).fetchone()
                if not current or current[0] != ref['generation']:
                    raise ValueError('superseded delivery')
                return packet

        def read_requirement(args):
            with core.store.readonly_session():
                if args['request_id'] != assigned_packet()['request']['id']:
                    raise PermissionError('outside assigned delivery')
                return methods['judge_read_request'](args)

        def read_delivery(args):
            section, offset = args['section'], args.get('offset', 0)
            if section not in sections or type(offset) is not int or offset < 0:
                raise ValueError('invalid delivery section or character offset')
            value = assigned_packet()['delivery'].get(section)
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            end = offset + 2000
            return {'section': section, 'text': text[offset:end], 'total_chars': len(text),
                    'next_offset': end if end < len(text) else None}

        def submit_verdict(args):
            if args['delivery_event_id'] != delivery_id:
                raise PermissionError('outside assigned delivery')
            return methods['judge_verdict'](args)

        definitions['ancor_delivery_read'] = (
            'Read selected evidence from this submission only, 2000 characters per page. '
            'Artifacts are JSON text. Use next_offset only when more detail is necessary.',
            {'section': {'type': 'string', 'enum': list(sections)},
             'offset': {'type': 'integer', 'minimum': 0}}, ['section'])
        handlers.update(request_read=read_requirement, delivery_read=read_delivery, judge_verdict=submit_verdict)

    # Cross-backend ANCOR Memory tools (role-scoped read/write; judge is read-only & cannot see episodes).
    definitions['ancor_memory_index'] = (
        'List the auto-generated ANCOR memory index (environment facts, playbooks, and episodes).',
        {
            'scope': {'type': 'string'},
            'category': {'type': 'string', 'enum': ['principles', 'environment', 'playbooks', 'episodes']},
        },
        [],
    )
    handlers['memory_index'] = lambda args: core.memory_index(
        role=surface_role, scope=args.get('scope'), category=args.get('category'))

    definitions['ancor_memory_read'] = (
        'Read one ANCOR memory document by relative path (e.g. "environment/topology.md", "playbooks/external-jobs.md").',
        {'path': {'type': 'string', 'minLength': 1}},
        ['path'],
    )
    handlers['memory_read'] = lambda args: core.memory_read(args['path'], role=surface_role)

    definitions['ancor_memory_search'] = (
        'Full-text search across ANCOR Markdown memory documents.',
        {
            'query': {'type': 'string', 'minLength': 1},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50},
        },
        ['query'],
    )
    handlers['memory_search'] = lambda args: core.memory_search(
        args['query'], role=surface_role, limit=args.get('limit', 10))

    if role in {'root', 'goal'}:
        definitions['ancor_memory_write'] = (
            'Atomically create or update an agent-writable ANCOR memory file under environment/, playbooks/, or episodes/. '
            'Keep summary concise (single line, <= 120 chars). Pass expected_hash when updating an existing file, and '
            'supersedes=[...] to soft-archive obsolete or merged documents in the same atomic step.',
            {
                'path': {'type': 'string', 'minLength': 1},
                'content': {'type': 'string', 'minLength': 1},
                'expected_hash': {'type': 'string'},
                'scope': {'type': 'string'},
                'summary': {'type': 'string', 'maxLength': 120},
                'verified_at': {'type': 'string'},
                'supersedes': {'type': 'array', 'items': {'type': 'string', 'minLength': 1}},
            },
            ['path', 'content'],
        )
        handlers['memory_write'] = lambda args: core.memory_write(
            args['path'],
            args['content'],
            role=role,
            expected_hash=args.get('expected_hash'),
            scope=args.get('scope'),
            summary=args.get('summary'),
            verified_at=args.get('verified_at'),
            supersedes=args.get('supersedes'),
        )

        definitions['ancor_memory_archive'] = (
            'Soft-archive obsolete or superseded agent-owned memory documents into archive/ so they leave INDEX.md '
            'without losing historical data. Human-owned files and principles.md cannot be archived.',
            {
                'paths': {'type': 'array', 'items': {'type': 'string', 'minLength': 1}, 'minItems': 1},
                'reason': {'type': 'string'},
                'superseded_by': {'type': 'string'},
            },
            ['paths'],
        )
        handlers['memory_archive'] = lambda args: core.memory_archive(
            args['paths'],
            role=role,
            reason=args.get('reason'),
            superseded_by=args.get('superseded_by'),
        )

    return definitions, handlers


def execute_role_tool(
    definitions: dict,
    handlers: dict,
    name: str,
    arguments: dict | None,
) -> str:
    """Validate and invoke one ANCOR tool, returning a JSON string."""
    if name not in definitions:
        return json.dumps({'error': f'tool {name!r} is not authorized for this role', 'code': 'forbidden'})
    _desc, properties, required = definitions[name]
    args = dict(arguments or {})
    missing = [
        f for f in required
        if f not in args or args[f] is None
        or (isinstance(args[f], str) and not args[f].strip())
        or (isinstance(args[f], (list, dict)) and not args[f])
    ]
    if missing:
        return json.dumps({
            'error': f'{name} is missing required fields: {", ".join(missing)}',
            'code': 'invalid_request',
            'missing_fields': missing,
            'tool': name,
        }, ensure_ascii=False)
    unknown = set(args) - set(properties)
    if unknown:
        return json.dumps({
            'error': 'unsupported arguments: ' + ', '.join(sorted(unknown)),
            'code': 'invalid_request',
            'tool': name,
        }, ensure_ascii=False)
    handler = handlers[name.removeprefix('ancor_')]
    try:
        result = handler(args)
        return json.dumps(result, ensure_ascii=False)
    except AttenuationError as exc:
        return json.dumps({'error': str(exc), 'code': 'attenuation_violation', 'tool': name}, ensure_ascii=False)
    except Exception as exc:
        log.exception('ANCOR MCP tool %s failed', name)
        code = (
            'forbidden' if isinstance(exc, PermissionError) else
            'not_found' if isinstance(exc, KeyError) else
            'invalid_request' if isinstance(exc, ValueError) else
            'state_conflict' if isinstance(exc, RuntimeError) else 'internal'
        )
        return json.dumps({'error': str(exc), 'code': code, 'tool': name}, ensure_ascii=False)


def create_mcp_server(
    *,
    role: str,
    goal_id: str | None = None,
    delivery_id: int | None = None,
    patrol_token: str | None = None,
    entry_point: str | None = None,
    config: AncorConfig | None = None,
    core: AncorCore | None = None,
):
    from mcp.server.lowlevel import Server
    from mcp import types

    ancor_core = core or AncorCore(config or load_config())
    definitions, handlers = build_role_tools(
        ancor_core, role=role, goal_id=goal_id, entry_point=entry_point, patrol_token=patrol_token, delivery_id=delivery_id)

    def _build_tool_list() -> list[types.Tool]:
        tools = []
        for name, (description, properties, required) in definitions.items():
            tools.append(types.Tool(
                name=name,
                description=description,
                inputSchema={
                    'type': 'object',
                    'properties': properties,
                    'required': required,
                    'additionalProperties': False,
                },
            ))
        return tools

    if hasattr(Server, 'list_tools'):
        # mcp v1.x lowlevel decorator API
        server = Server(f'ancor-{role}')

        @server.list_tools()
        async def list_tools() -> list[types.Tool]:
            return _build_tool_list()

        @server.call_tool()
        async def call_tool(name: str, arguments: dict | None) -> list[types.TextContent]:
            payload = await asyncio.to_thread(execute_role_tool, definitions, handlers, name, arguments)
            return [types.TextContent(type='text', text=payload)]

        return server

    # mcp v2.x lowlevel callback API
    async def on_list_tools(_ctx, _params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=_build_tool_list())

    async def on_call_tool(_ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        payload = await asyncio.to_thread(
            execute_role_tool, definitions, handlers, params.name, params.arguments
        )
        return types.CallToolResult(content=[types.TextContent(type='text', text=payload)])

    return Server(
        f'ancor-{role}',
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def create_mcp_http_app(
    *,
    role: str = 'web_interactor',
    config: AncorConfig | None = None,
    core: AncorCore | None = None,
):
    """Build an in-process Streamable HTTP ASGI app (mcp v2+) and its session manager, or (None, None)."""
    try:
        server = create_mcp_server(role=role, config=config, core=core)
    except Exception:
        return None, None
    if not hasattr(server, 'streamable_http_app'):
        return None, None
    http_app = server.streamable_http_app(
        streamable_http_path='/',
        stateless_http=True,
        json_response=True,
        host='127.0.0.1',
    )
    return http_app, getattr(server, '_session_manager', None)


async def run_mcp_stdio(
    *,
    role: str,
    goal_id: str | None = None,
    delivery_id: int | None = None,
    patrol_token: str | None = None,
    entry_point: str | None = None,
    config_path: str | Path | None = None,
    store_path: str | Path | None = None,
) -> None:
    from mcp.server.stdio import stdio_server

    cfg = load_config(config_path, store_path_override=store_path)
    server = create_mcp_server(role=role, goal_id=goal_id or os.environ.get('GOAL_ID'), config=cfg,
                               entry_point=entry_point, patrol_token=patrol_token, delivery_id=delivery_id)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )
