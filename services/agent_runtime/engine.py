"""Single PydanticAI loop. Custom tools have explicit DBOS steps."""
import json
import time
from uuid import UUID
from dataclasses import dataclass, field

from asgiref.sync import sync_to_async
from dbos import DBOS
from pydantic_ai import Agent, DeferredToolRequests
from pydantic_ai.exceptions import CallDeferred
from pydantic_ai.messages import PartStartEvent, PartDeltaEvent, TextPart, TextPartDelta, UserPromptPart, ToolReturnPart
from pydantic_ai.tools import Tool

from core.models import AgentOperation
from .catalog import TOOL_MAP, description_for
from .capabilities import available
from . import policy, store
from .prompts import SYSTEM
from .tools import execute_call, schema_for, failure, recheck_read
from .decision import (DecisionModel, decision_pending, waits_for_question, can_report_options,
                       previous_effect)

CORE_TOOLS = frozenset({
    'list_mail_connections', 'list_mail_proposals', 'search_mail', 'search_mail_sources',
    'list_tasks', 'create_task', 'update_task', 'complete_task', 'delete_task',
    'list_blocks', 'create_block', 'update_block', 'delete_block', 'schedule_task_at', 'replace_schedule',
    'get_today_schedule', 'get_week_schedule', 'find_free_slots', 'search_places', 'estimate_trip', 'get_weather',
    'search_web', 'lookup_places',
    'list_goals', 'create_goal', 'update_goal', 'manage_reminder', 'list_reminders',
    'send_notification', 'read_planning_skill', 'ask_question_custom',
})


@dataclass
class Dependencies:
    run_id: str
    invocation_id: str
    durable: bool = False
    enabled: set = field(default_factory=lambda: set(CORE_TOOLS))
    request_key: str = ''
    attempt_id: str = ''
    capabilities: dict = field(default_factory=dict)


def compact_result(result):
    if isinstance(result.get('data'), dict) and result['data'].get('requires_user_decision'):
        result = {**result, 'requires_user_decision': True}
    if len(json.dumps(result, default=str)) <= 16000 or not result.get('operation_id'):
        return result
    data = result.get('data') or {}
    compact = {k: result[k] for k in ('operation_id', 'tool', 'success', 'cause', 'issue', 'access', 'observed_at',
               'requires_user_decision', 'notification_activation_required', 'outcome') if k in result}
    if result.get('receipt'):
        receipt = result['receipt']
        compact['receipt'] = {k: receipt[k] for k in ('statut', 'source', 'summary') if k in receipt}
        compact['receipt']['checks'] = len(receipt.get('postconditions', []))
    compact['message'] = str(result.get('message', ''))[:1000]
    compact['data'] = {'truncated': True, 'result_ref': result['operation_id'],
                       'instruction': 'Relis les champs utiles via read_tool_result, section data ou receipt.'}
    if isinstance(data, dict):
        compact['data'].update({k: v for k, v in data.items() if k in ('total', 'count', 'offset', 'next_offset')
                                and isinstance(v, int)})
        names = list(data)[:100]
        if len(json.dumps(names)) <= 6000:
            compact['data']['available_fields'] = names
    return compact


def bounded_page(value, offset, limit, path=()):
    if not isinstance(offset, int) or not isinstance(limit, int) or offset < 0 or not 1 <= limit <= 4000:
        return failure('invalid_page', 'Portion invalide.')
    if isinstance(value, dict):
        keys = list(value)[offset:offset + min(limit, 100)]
        page = {key: value[key] for key in keys}
    elif isinstance(value, (list, str)):
        page = value[offset:offset + limit]
    else:
        return {'data': value, 'truncated': False}
    total = len(value)
    truncated = offset + len(page) < total
    # Large individual fields are references, not silently chopped facts.
    def entry(item, child_path):
        nonlocal truncated
        if len(json.dumps(item, ensure_ascii=True)) > 1000:
            truncated = True
            return {'read_path': child_path, 'truncated': True, 'type': type(item).__name__}
        return item
    if isinstance(page, dict):
        page = {key: entry(item, [*path, key]) for key, item in page.items()}
    elif isinstance(page, list):
        page = [entry(item, [*path, str(offset + i)]) for i, item in enumerate(page)]
    result = {'data': page, 'total': total, 'offset': offset, 'truncated': truncated}
    while len(json.dumps(result)) > 15000 and len(page) > 1:
        page = dict(list(page.items())[:len(page)//2]) if isinstance(page, dict) else page[:len(page)//2]
        result.update(data=page, truncated=True)
    result['next_offset'] = offset + len(page) if offset + len(page) < total else None
    return result


@DBOS.step(name='planner.v3.tool', retries_allowed=False)
def durable_tool(run_id, call_id, name, arguments):
    return execute_call(run_id, call_id, name, arguments)


@DBOS.step(name='planner.v3.recheck', retries_allowed=False)
def durable_recheck(run_id, call_id, operation_id):
    return recheck_read(run_id, call_id, operation_id)


@DBOS.step(name='planner.v3.plan_steps', retries_allowed=False)
def durable_plan(run_id, tools):
    from .progress import plan
    return plan(run_id, tools)


def _read_result(run_id, operation_id, path, offset, limit, section='data'):
    # Scope to this conversation's owner; no arbitrary database object read.
    from core.models import AgentRun
    run = AgentRun.objects.get(pk=run_id)
    try:
        operation_id = UUID(str(operation_id))
    except (ValueError, TypeError):
        return failure('invalid_reference', 'Référence de résultat invalide.')
    operation = AgentOperation.objects.filter(pk=operation_id, run__user_id=run.user_id,
                                               run__conversation_id=run.conversation_id).first()
    if operation is None:
        return failure('result_not_found', 'Résultat absent de cette conversation.')
    if operation.tool == 'search_mail_sources':
        from .mail_sources import current
        if not current(run.user, operation.result.get('_mail_versions', [])):
            return failure('box_unavailable', 'Accès modifié. Revérifie la boîte.')
    if section not in ('data', 'receipt') or section not in operation.result:
        return failure('invalid_path', 'Section absente du résultat.')
    value = operation.result[section]
    try:
        for key in path:
            value = value[int(key)] if isinstance(value, list) else value[key]
    except (TypeError, ValueError, IndexError, KeyError):
        return failure('invalid_path', 'Chemin absent du résultat.')
    return bounded_page(value, offset, limit, path)


def _earlier_turns(run_id, offset=0):
    """Page older conversation references without loading transcripts or other chats."""
    from django.db.models.functions import Substr
    from core.models import AgentRun
    if not 0 <= offset <= 100000:
        return failure('invalid_page', 'Décalage invalide.')
    run = AgentRun.objects.only('user_id', 'conversation_id', 'created_at').get(pk=run_id)
    page = list(AgentRun.objects.filter(
        user_id=run.user_id, conversation_id=run.conversation_id, status='completed',
        created_at__lt=run.created_at,
    ).order_by('-created_at', '-pk').annotate(preview=Substr('prompt', 1, 240))
        .values('id', 'created_at', 'preview')[offset:offset + 11])
    return {'turns': [{'run_id': str(item['id']), 'at': item['created_at'].isoformat(),
                       'request_preview': item['preview']} for item in page[:10]],
            'next_offset': offset + 10 if len(page) > 10 else None}


@DBOS.step(name='planner.v3.earlier_turns', retries_allowed=False)
def durable_earlier_turns(*args):
    return _earlier_turns(*args)


def _read_turn(run_id, previous_id, field, offset, limit):
    from core.models import AgentRun
    try:
        previous_id = UUID(str(previous_id))
    except (ValueError, TypeError):
        return failure('invalid_reference', 'Référence de demande invalide.')
    run = AgentRun.objects.get(pk=run_id)
    previous = AgentRun.objects.filter(pk=previous_id, user_id=run.user_id,
        conversation_id=run.conversation_id, created_at__lt=run.created_at, status='completed').first()
    if previous is None or field not in ('prompt', 'answer', 'operations'):
        return failure('turn_not_found', 'Demande ou champ absent de cette conversation.')
    value = (previous.prompt if field == 'prompt' else previous.result.get('message', '') if field == 'answer'
             else [store.observation(op) for op in previous.operations.order_by('created_at')])
    return bounded_page(value, offset, limit)


@DBOS.step(name='planner.v3.read_turn', retries_allowed=False)
def durable_read_turn(*args):
    return _read_turn(*args)


@DBOS.step(name='planner.v3.read_result', retries_allowed=False)
def durable_read_result(*args):
    return _read_result(*args)


async def stream_events(ctx, stream):
    deps = ctx.deps
    # Only a pending human authorization can make a draft ineligible for publication.
    awaiting_choice = decision_pending(ctx.messages) and not can_report_options(ctx.messages)
    prefix = deps.request_key or f'{deps.invocation_id}:{ctx.run_step}'
    texts, published, last = {}, {}, 0.0

    async def publish(index, force=False):
        nonlocal last
        text = texts[index]
        old = published.get(index)
        now = time.monotonic()
        if text == old or (not force and old is not None and len(text) - len(old) < 80 and now - last < .1):
            return
        await sync_to_async(store.emit)(deps.run_id, 'text', {
            'part_id': f'{prefix}:{index}', 'attempt_id': deps.attempt_id,
            'text': text}, key=f'text:{prefix}:{deps.attempt_id}:{index}:{len(text)}')
        published[index], last = text, now

    async for event in stream:
        if awaiting_choice:
            continue
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            texts[event.index] = event.part.content
            await publish(event.index, force=True)
        elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            texts[event.index] = texts.get(event.index, '') + event.delta.content_delta
            await publish(event.index)
    for index in texts:
        await publish(index, force=True)


def build_agent(model, *, durable=False):
    tools = []
    for name in TOOL_MAP:
        if name in policy.EXCLUDED:
            continue

        def make_tool(tool_name):
            async def invoke(ctx, **arguments):
                if tool_name in policy.EFFECTS and (prior := previous_effect(ctx.messages, tool_name, arguments)):
                    return {**prior, 'already_processed': True}
                if waits_for_question(ctx.messages, tool_name, arguments):
                    return failure('clarification_pending', 'Attends la réponse à la question liée à cette action.')
                fn = durable_tool if ctx.deps.durable else execute_call
                result = await sync_to_async(fn)(ctx.deps.run_id, ctx.tool_call_id, tool_name, arguments)
                if result.get('status') == 'waiting':
                    raise CallDeferred(metadata={'interaction_id': result['interaction_id']})
                return compact_result(result)
            return invoke

        async def prepare(ctx, definition):
            if not available(definition.name, ctx.deps.capabilities):
                return None
            # Rebuild discovery from the persisted protocol too: a DBOS replay
            # may return a cached load_tools result without executing its body.
            enabled = set(ctx.deps.enabled)
            for message in reversed(ctx.messages):
                if any(isinstance(p, UserPromptPart) for p in message.parts):
                    break
                for part in message.parts:
                    if isinstance(part, ToolReturnPart) and part.tool_name == 'load_tools' and isinstance(part.content, dict):
                        enabled.update(part.content.get('available_next_request', []))
            return definition if definition.name in enabled else None

        description = description_for(name)
        tool = Tool.from_schema(make_tool(name), name, description, schema_for(name), takes_ctx=True,
                                sequential=name in policy.EFFECTS or name == 'search_web')
        tool.prepare = prepare
        tools.append(tool)

    async def load_tools(ctx, names: list[str]):
        allowed = set(TOOL_MAP) - policy.EXCLUDED
        if len(names) > 12 or any(name not in allowed for name in names):
            return failure('invalid_tool_names', 'Choisis des noms dans le catalogue.', {'names': sorted(allowed)})
        ready = [name for name in names if available(name, ctx.deps.capabilities)]
        ctx.deps.enabled.update(ready)
        return {'available_next_request': ready, 'unavailable': [n for n in names if n not in ready]}

    async def read_tool_result(ctx, operation_id: str, path: list[str] = [], offset: int = 0, limit: int = 20, section: str = 'data'):
        if not 0 <= offset or not 1 <= limit <= 4000 or len(path) > 8:
            return failure('invalid_page', 'Vérifie le chemin, le début et la taille de la portion.')
        fn = durable_read_result if ctx.deps.durable else _read_result
        return await sync_to_async(fn)(ctx.deps.run_id, operation_id, path, offset, limit, section)

    catalog = '\n'.join(f'{name}: {description_for(name)[:180]}' for name in TOOL_MAP
                        if name not in CORE_TOOLS and name not in policy.EXCLUDED)
    async def read_turn(ctx, run_id: str, field: str = 'prompt', offset: int = 0, limit: int = 1000):
        fn = durable_read_turn if ctx.deps.durable else _read_turn
        return await sync_to_async(fn)(ctx.deps.run_id, run_id, field, offset, limit)

    async def list_earlier_turns(ctx, offset: int = 0):
        fn = durable_earlier_turns if ctx.deps.durable else _earlier_turns
        return await sync_to_async(fn)(ctx.deps.run_id, offset)

    async def verify_read(ctx, operation_id: str):
        fn = durable_recheck if ctx.deps.durable else recheck_read
        result = await sync_to_async(fn)(ctx.deps.run_id, ctx.tool_call_id, operation_id)
        return compact_result(result)

    async def plan_steps(ctx, tools: list[str]):
        from .progress import plan
        blocked = [name for name in tools if not available(name, ctx.deps.capabilities)]
        if blocked:
            return failure('capability_unavailable', 'Adapte le plan aux capacités disponibles.', {'tools': blocked})
        fn = durable_plan if ctx.deps.durable else plan
        return await sync_to_async(fn)(ctx.deps.run_id, tools)

    # A saved read can be subject to a per-turn limit, just like a direct web search.
    tools.extend([Tool(verify_read, takes_ctx=True, sequential=True, description='Vérifie maintenant une lecture du fil avec ses paramètres originaux. Prend son operation_id. Jamais une modification.'),
                  Tool(plan_steps, takes_ctx=True, description='Affiche le plan de cette demande complexe. De 2 à 8 noms d’outils métier dans l’ordre prévu, répétitions permises. N’exécute rien.'),
                  Tool(read_turn, takes_ctx=True, description='Relit prompt, answer ou operations d’une demande précédente par référence, sans perdre les corrections anciennes.'),
                  Tool(list_earlier_turns, takes_ctx=True, description='Retrouve les demandes plus anciennes du fil courant, par 10 de la plus récente à la plus ancienne. Suite via next_offset. Détails via read_turn.'),
                  Tool(load_tools, takes_ctx=True, description='Active les schémas complets du catalogue:\n' + catalog),
                  Tool(read_tool_result, takes_ctx=True, description='Relit une portion d’un résultat volumineux par référence.')])
    agent = Agent(DecisionModel(model), name='planner_v3', deps_type=Dependencies, output_type=[str, DeferredToolRequests],
                  instructions=SYSTEM, tools=tools, event_stream_handler=stream_events, retries=2)
    @agent.output_validator
    async def require_resolved_decision(ctx, output):
        if isinstance(output, str) and decision_pending(ctx.messages) and not can_report_options(ctx.messages):
            from pydantic_ai import ModelRetry
            raise ModelRetry('Une décision reste requise par un outil. Utilise ask_question_custom; tu peux encore lire les disponibilités avant de la formuler.')
        return output
    if durable:
        from pydantic_ai.durable_exec.dbos import DBOSAgent
        return DBOSAgent(agent, model_step_config={'retries_allowed': False})
    return agent
