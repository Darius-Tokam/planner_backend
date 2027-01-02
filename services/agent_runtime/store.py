import hashlib
import json
import logging
from datetime import date, time
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from core.models import AgentEvent, AgentInteraction, AgentOperation, AgentRun, ConversationMessage

logger = logging.getLogger(__name__)


class Conflict(ValueError):
    pass


class InvalidAnswer(ValueError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    default=str).encode()).hexdigest()


def emit(run_id, kind, data, *, key=None):
    with transaction.atomic():
        # Streaming can emit dozens of events. Lock only the sequence, not the transcript.
        run = AgentRun.objects.select_for_update().only('next_seq').get(pk=run_id)
        key = key or str(uuid4())
        existing = AgentEvent.objects.filter(run=run, key=key).first()
        if existing:
            return existing
        run.next_seq += 1
        run.save(update_fields=['next_seq', 'updated_at'])
        return AgentEvent.objects.create(run=run, seq=run.next_seq, kind=kind, data=data, key=key)


def events(user, run_id, after=0):
    run = AgentRun.objects.get(user=user, pk=run_id)
    return run.events.filter(seq__gt=after)


def _wire_date(value):
    if isinstance(value, (date, time)):
        return value.isoformat()
    raise TypeError('Invalid tool result value')


def public_card(result):
    """Use the same small projection for live results, reconnects and persisted messages."""
    card = {k: result[k] for k in ('operation_id', 'tool', 'success', 'cause', 'refresh',
                                  'notification_activation_required') if k in result}
    from .catalog import MAIL_TOOLS
    from .progress import outcome
    if item := outcome(result):
        card['step'] = item
    if result.get('tool') == 'get_weather' and result.get('success'):
        card['weather_source'] = 'eccc'
    if result.get('tool') == 'search_web' and result.get('success'):
        sources = (result.get('data') or {}).get('results', [])
        if sources:
            card['web_sources'] = [{'title': row['title'], 'url': row['url']} for row in sources]
    if result.get('tool') == 'lookup_places' and (result.get('data') or {}).get('attribution'):
        card['osm'] = True
    if result.get('tool') == 'estimate_trip':
        data = result.get('data') or {}
        if data.get('attribution') or data.get('provider') == 'OSRM · OpenStreetMap':
            card['osm'] = True
        if result.get('success') and all(k in data for k in ('leave_at', 'arrive_at', 'minutes')):
            # Exact route facts only. Never send coordinates, private place names or tool arguments.
            card['trip'] = {k: data[k] for k in ('leave_at', 'arrive_at', 'minutes', 'metres',
                            'mode', 'traffic', 'city_centres') if k in data}
    if result.get('tool') in MAIL_TOOLS and (result.get('data') or {}).get('mail_card'):
        card['mail_card'] = result['data']['mail_card']
    receipt = result.get('receipt') or {}
    if receipt:
        card['receipt'] = {k: receipt[k] for k in ('statut', 'source', 'summary') if k in receipt}
    if (receipt or result.get('success') is False) and receipt.get('statut') not in ('confirme', 'sans_mutation'):
        card['message'] = str(result.get('message', ''))[:1000]
    return card


def commit_operation(run_id, call_id, tool, arguments, execute):
    """No callback retry. The receipt commits atomically with Django effects."""
    signature = digest({'tool': tool, 'arguments': arguments})
    with transaction.atomic():
        run = AgentRun.objects.select_for_update().get(pk=run_id)
        existing = AgentOperation.objects.filter(run=run, tool_call_id=call_id).first()
        if existing:
            if existing.arguments_hash != signature:
                raise Conflict('Identité d’appel réutilisée avec des arguments différents.')
            return existing.result
        operation = AgentOperation.objects.create(run=run, tool_call_id=call_id, tool=tool,
            arguments_hash=signature, arguments=arguments)
        cause = 'tool_exception'
        try:
            with transaction.atomic():
                result = execute()
                # Reject non-serializable results inside the savepoint, before commit.
                cause = 'invalid_tool_result'
                if not isinstance(result, dict):
                    raise TypeError('Invalid tool result')
                result = json.loads(json.dumps(result, default=_wire_date, allow_nan=False))
        except Exception as exc:
            logger.warning('runtime tool failed tool=%s error_type=%s', tool, type(exc).__name__)
            result = {'success': False, 'data': {}, 'issue': 'echec', 'cause': cause,
                      'message': 'L’outil a échoué. Ses écritures ont été annulées.'}
        from .policy import EFFECTS
        result = {**result, 'operation_id': str(operation.pk), 'tool_call_id': call_id, 'tool': tool,
                  'observed_at': operation.created_at.isoformat(),
                  'access': 'effect' if tool in EFFECTS else 'read'}
        from .capabilities import read_outcome
        if outcome := read_outcome(tool, result):
            result['outcome'] = outcome
        operation.result = result
        operation.save(update_fields=['result'])
        emit(run.pk, 'tool_result', public_card(result), key=f'operation:{operation.pk}')
        return result


def observation(operation):
    """Facts for history, without payloads, private arguments or live authorization."""
    result = operation.result
    receipt = (result.get('receipt') or {}).get('statut')
    return {'operation_id': str(operation.pk), 'tool': operation.tool,
            'observed_at': operation.created_at.isoformat(),
            **{k: result[k] for k in ('access', 'success', 'cause', 'outcome', 'issue') if k in result},
            **({'receipt_status': receipt} if receipt else {})}


def history_metadata(run, error=None):
    """Keep terminal cards with the message. Exclude raw tool data and private arguments."""
    from .progress import history
    cards, activation, mail = {}, False, {}
    for pk, result in run.operations.order_by('created_at').values_list('pk', 'result'):
        activation |= bool(result.get('notification_activation_required'))
        public = public_card(result)
        if 'mail_card' in public:
            mail = {'mail_card': public['mail_card']}
        receipt = result.get('receipt') or {}
        if not receipt and result.get('success') is not False and not any(
                public.get(key) for key in ('osm', 'trip', 'weather_source', 'web_sources')):
            continue
        cards[str(pk)] = {**public, 'operation_id': str(pk)}
    return {'runtime_receipts': cards, 'runtime_error': error, 'activation_notifications': activation,
            **mail, **history(run)}


def save_assistant(run):
    """Persist the public projection even when a turn ends outside the worker."""
    status = run.status
    text, error = run.result.get('message', ''), run.result.get('error')
    metadata = {'engine_version': 'v3', 'run_id': str(run.pk), 'conversation_id': run.conversation_id, 'status': status}
    if status in ('completed', 'interrupted', 'cancelled'):
        metadata.update(history_metadata(run, error))
    # One assistant message per run; resumption updates the same message.
    message = ConversationMessage.objects.filter(conversation=run.conversation,
        role='assistant', metadata__run_id=str(run.pk)).first()
    if message is None:
        ConversationMessage.objects.create(user=run.user, conversation=run.conversation,
                                           role='assistant', content=text, metadata=metadata)
    else:
        message.content, message.metadata = text, metadata
        message.save(update_fields=['content', 'metadata'])


def validate_answer(interaction, value):
    if not isinstance(value, dict):
        raise InvalidAnswer('Réponse structurée requise.')
    if interaction.kind == 'confirmation':
        if interaction.prepared.get('tool') == 'replace_schedule' and 'shifts' in value:
            from services.agent.tools.replace_schedule import InvalidPlan, validate_shifts
            if set(value) != {'approved', 'shifts'} or value.get('approved') is not True:
                raise InvalidAnswer('Confirme explicitement les décalages.')
            try:
                validate_shifts(interaction.question['schedule_plan']['suggestions'], value['shifts'])
            except InvalidPlan as exc:
                raise InvalidAnswer(str(exc)) from None
            return value
        if set(value) != {'approved'} or type(value['approved']) is not bool:
            raise InvalidAnswer('Une décision explicite est requise.')
    elif interaction.kind == 'text' or set(value) == {'text'}:
        if set(value) != {'text'} or not isinstance(value['text'], str) or not 1 <= len(value['text'].strip()) <= 4000:
            raise InvalidAnswer('Saisis une réponse de 1 à 4 000 caractères.')
    elif interaction.kind == 'choice':
        options = {str(option['id']) for option in interaction.question.get('options', [])}
        if set(value) != {'choice'} or str(value['choice']) not in options:
            raise InvalidAnswer('Choisis une des options proposées.')
    else:
        from .questions import validate_form_answer
        validate_form_answer(interaction.question, value)
    return value


def answer(user, interaction_id, value):
    with transaction.atomic():
        # Always lock the run before its interaction: same order as the worker.
        found = AgentInteraction.objects.get(pk=interaction_id, run__user=user)
        AgentRun.objects.select_for_update().get(pk=found.run_id)
        interaction = AgentInteraction.objects.select_for_update().get(pk=found.pk)
        value = validate_answer(interaction, value)
        if interaction.status == 'answered' and interaction.answer == value:
            return interaction
        if interaction.status != 'pending':
            raise Conflict('Cette question a déjà reçu une réponse.')
        if interaction.expires_at <= timezone.now():
            raise Conflict('Cette question a expiré. Demande une nouvelle vérification.')
        interaction.answer, interaction.status = value, 'answered'
        interaction.answered_at = timezone.now()
        interaction.save(update_fields=['answer', 'status', 'answered_at'])
        emit(interaction.run_id, 'interaction_answered', {'id': str(interaction.pk)},
             key=f'answer:{interaction.pk}')
        return interaction
