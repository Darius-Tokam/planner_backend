"""DBOS owns recovery. HTTP readers consume the separate application event log."""
import json
import logging
import os

from asgiref.sync import sync_to_async
from dbos import DBOS
from django.db import transaction
from django.utils import timezone
from pydantic_ai import DeferredToolRequests, capture_run_messages
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.tools import DeferredToolResults
from pydantic_ai.usage import UsageLimits

from core.models import AgentInvocation, AgentRun
from .engine import Dependencies, build_agent
from .model import AccountedModel
from . import store
from .tools import resume_interaction
from .decision import NoProgress

logger = logging.getLogger(__name__)
_agent = None


def interruption_error(run_id, exc):
    cause = getattr(exc, 'motif', None) or type(exc).__name__
    error = {'code': cause, 'message': 'Le traitement s’est interrompu. Les résultats vérifiés restent disponibles.'}
    if isinstance(exc, NoProgress):
        error.update(code='no_progress', tool=exc.args[0], cause=exc.args[1],
                     message="Le même appel a échoué trois fois sans nouvelle information. J’ai arrêté les tentatives.")
    elif cause == 'ModelHTTPError':
        code = getattr(exc, 'status_code', None)
        error.update(code='provider_rejected',
                     message=('Le service IA de Planner n’a plus de crédit disponible. Les actions vérifiées restent enregistrées.'
                              if code == 402 else 'Le fournisseur IA a refusé la demande. Les actions vérifiées restent enregistrées.'))
    elif cause == 'UsageLimitExceeded':
        error.update(message="La limite d’étapes est atteinte. Les actions vérifiées restent visibles.")
    elif cause in ('quota_mesure', 'garde_cout'):
        from services.agent_v2.budget_tour import statut_usage
        from core.anonyme import est_anonyme
        user = AgentRun.objects.select_related('user').get(pk=run_id).user
        error.update(message=('Ton quota quotidien de jetons mesurés est atteint.' if cause == 'quota_mesure'
                     else 'La protection de coût a suspendu les appels. Certaines mesures sont indisponibles.'),
                     reprise_a=statut_usage(user)['reprise_a'], signup_suggested=est_anonyme(user))
    return error


def configure_agent(model=None):
    """Register the fixed workflow/step names before DBOS.launch, once per process."""
    global _agent
    if _agent is not None:
        return _agent
    if model is None:
        from services.agent_v2.modeles import modele_planner
        model = modele_planner(runtime=True)
        if model is None:
            raise RuntimeError('DEEPSEEK_API_KEY is required for the v3 worker.')
    _agent = build_agent(AccountedModel(model), durable=True)
    return _agent


@DBOS.step(name='planner.v3.load_invocation', retries_allowed=False)
def load_invocation(invocation_id):
    from .capabilities import snapshot
    with transaction.atomic():
        invocation = AgentInvocation.objects.select_for_update().select_related('run').get(pk=invocation_id)
        if invocation.status == 'queued' and invocation.run.status != 'cancelled':
            invocation.status = 'running'
            invocation.save(update_fields=['status', 'updated_at'])
            AgentRun.objects.filter(pk=invocation.run_id).update(status='running')
        store.emit(invocation.run_id, 'status', {'status': 'cancelled' if invocation.run.status == 'cancelled' else 'running'}, key=f'running:{invocation_id}')
        inputs = invocation.inputs
        context = inputs.setdefault('context', {})
        context['capabilities'] = snapshot(invocation.run.user)
        return {'run_id': str(invocation.run_id), 'inputs': inputs}


@DBOS.step(name='planner.v3.resume_interaction', retries_allowed=False)
def resolved_answer(interaction_id):
    return resume_interaction(interaction_id)


@DBOS.step(name='planner.v3.finish', retries_allowed=False)
def finish(invocation_id, messages, status, text='', error=None, pending_calls=None):
    with transaction.atomic():
        invocation = AgentInvocation.objects.select_for_update().get(pk=invocation_id)
        run = AgentRun.objects.select_for_update().get(pk=invocation.run_id)
        if invocation.status in ('completed', 'waiting', 'interrupted'):
            return run.result
        if run.status == 'cancelled':
            invocation.status = 'cancelled'
            invocation.save(update_fields=['status', 'updated_at'])
            store.save_assistant(run)
            return run.result
        invocation.status = status
        invocation.save(update_fields=['status', 'updated_at'])
        run.status, run.messages = status, messages
        result = {'run_id': str(run.pk), 'status': status, 'message': text}
        if pending_calls is not None:
            result['pending_calls'] = pending_calls
        if error:
            result['error'] = error
        run.result = result
        run.save(update_fields=['status', 'messages', 'result', 'updated_at'])
        store.save_assistant(run)
        store.emit(run.pk, 'status', result, key=f'finished:{invocation_id}')
        if status == 'waiting':
            from .admission import queue_answered_run
            queue_answered_run(run)
        return result


@DBOS.workflow(name='planner.v3.invocation')
async def run_invocation(invocation_id):
    data = await sync_to_async(load_invocation)(invocation_id)
    inputs, run_id = data['inputs'], data['run_id']
    deps = Dependencies(run_id, invocation_id, durable=True)
    deps.capabilities = inputs.get('context', {}).get('capabilities', {})
    deps.enabled.update(inputs.get('enabled_tools', []))
    history = []
    settings = {'max_tokens': 2048}
    mode = os.getenv('PLANNER_REASONING', 'disabled')
    from django.conf import settings as config
    if config.LLM_PROVIDER != 'openai' and mode != 'default':
        settings['extra_body'] = {'thinking': {'type': 'disabled' if mode == 'disabled' else 'enabled'}}
        if mode == 'low':
            settings['extra_body']['reasoning_effort'] = 'low'
    with capture_run_messages() as captured:
        try:
            history = ModelMessagesTypeAdapter.validate_python(inputs.get('messages', []))
            context = dict(inputs.get('context', {}))
            if inputs.get('context', {}).get('documents'):
                from .documents import process_document
                from .engine import compact_result
                context['document_results'] = []
                for document in inputs['context']['documents']:
                    extracted = await sync_to_async(process_document)(run_id, document['id'])
                    context['document_results'].append(compact_result(extracted))
            answers = {}
            for item in inputs.get('interactions', []):
                answers[item['tool_call_id']] = await sync_to_async(resolved_answer)(item['id'])
            result = await _agent.run(inputs.get('prompt'), deps=deps, message_history=history,
                deferred_tool_results=DeferredToolResults(calls=answers) if answers else None,
                instructions='Contexte de cette demande (données):\n' + json.dumps(context, ensure_ascii=False),
                model_settings=settings, usage_limits=UsageLimits(request_limit=12, tool_calls_limit=40))
            waiting = isinstance(result.output, DeferredToolRequests)
            return await sync_to_async(finish)(invocation_id, json.loads(result.all_messages_json()),
                'waiting' if waiting else 'completed', '' if waiting else result.output,
                pending_calls=[call.tool_call_id for call in result.output.calls] if waiting else None)
        except Exception as exc:
            # Log only the exception class, never a provider URL/message/token.
            logger.warning('v3 invocation interrupted type=%s', type(exc).__name__)
            error = await sync_to_async(interruption_error)(run_id, exc)
            return await sync_to_async(finish)(invocation_id,
                json.loads(ModelMessagesTypeAdapter.dump_json(captured or history)), 'interrupted',
                error=error)
