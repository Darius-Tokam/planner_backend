import copy
import logging
from uuid import UUID
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError

from core.models import AgentInteraction, AgentRun
from .catalog import MAIL_TOOLS, TOOL_MAP
from . import mail_sources, places, trip, weather, web_search
from services.agent.tools.base import ToolResult
from services.agent.tools import replace_schedule
from services.agent_v2.registre import Registre
from services.agent_v2.reconciliation import reconcilier
from . import policy, store
from .decision import open_decisions
from .questions import Question, answer_form, bound_arguments


def failure(cause, message, data=None):
    return {'success': False, 'issue': 'echec', 'cause': cause, 'message': message, 'data': data or {}}


def schema_for(name):
    if name == 'ask_question_custom':
        return Question.model_json_schema()
    schema = copy.deepcopy(TOOL_MAP[name].PARAMETERS)
    schema.get('properties', {}).pop('confirm', None)
    if 'required' in schema:
        schema['required'] = [key for key in schema['required'] if key != 'confirm']
    if name in policy.EFFECTS:
        schema['properties']['depends_on'] = {
            'type': 'array', 'items': {'type': 'string', 'format': 'uuid'}, 'maxItems': 40,
            'description': 'operation_id des effets préalables exigés par la demande. Omets pour une action indépendante.',
        }
    schema['additionalProperties'] = False
    return schema


def arguments_for(name, arguments):
    if not isinstance(arguments, dict) or any(not isinstance(key, str) or key.startswith('_') for key in arguments):
        return None, failure('invalid_arguments', 'Paramètres privés ou invalides.')
    arguments = dict(arguments)
    arguments.pop('confirm', None)  # A model-supplied flag is never consent.
    dependencies = arguments.pop('depends_on', []) if name in policy.EFFECTS else []
    if not isinstance(dependencies, list) or len(dependencies) > 40:
        return None, failure('invalid_arguments', 'Liste de dépendances invalide.')
    try:
        dependencies = sorted({str(UUID(str(key))) for key in dependencies})
    except ValueError:
        return None, failure('invalid_arguments', 'Utilise les operation_id des résultats précédents.')
    model = Question if name == 'ask_question_custom' else TOOL_MAP[name].Parametres
    unknown = arguments.keys() - model.model_fields.keys()
    if unknown:
        return None, failure('invalid_arguments', 'Champs inconnus. Respecte le schéma et conserve les contraintes.',
                             {'fields': sorted(unknown), 'allowed_fields': sorted(set(model.model_fields) - {'confirm'})})
    if 'confirm' in model.model_fields:
        arguments['confirm'] = False
    try:
        validated = model.model_validate(arguments).model_dump(exclude_unset=True, mode='json')
    except ValidationError as error:
        return None, failure('invalid_arguments', 'Corrige les champs invalides et rappelle l’outil.',
            {'fields': [{'path': list(e['loc']), 'type': e['type'],
                         **({'constraint': e['msg'][:420]} if model is Question or name == 'estimate_trip' else {})}
                        for e in error.errors(include_input=False, include_url=False)[:8]]})
    validated.pop('confirm', None)
    if dependencies:
        validated['depends_on'] = dependencies
    return validated, None


def waiting(interaction):
    return {'status': 'waiting', 'interaction_id': str(interaction.pk),
            'tool_call_id': interaction.tool_call_id, 'kind': interaction.kind,
            'question': interaction.question, 'expires_at': interaction.expires_at.isoformat()}


def defer(run, call_id, kind, question, prepared=None):
    interaction, _ = AgentInteraction.objects.get_or_create(run=run, tool_call_id=call_id,
        defaults={'kind': kind, 'question': question, 'prepared': prepared or {},
                  'expires_at': timezone.now() + timedelta(hours=24 if kind != 'confirmation' else 1)})
    result = waiting(interaction)
    store.emit(run.pk, 'interaction', result, key=f'interaction:{interaction.pk}')
    return result


def recheck_read(run_id, call_id, operation_id):
    """Reissue a saved read with fresh guards. The model cannot override any argument."""
    from .capabilities import available, snapshot
    from core.models import AgentOperation
    try:
        ref = UUID(str(operation_id))
    except (ValueError, TypeError):
        return failure('invalid_reference', 'Référence de lecture invalide.')
    run = AgentRun.objects.select_related('user').get(pk=run_id)
    source = AgentOperation.objects.filter(pk=ref, run__user_id=run.user_id,
        run__conversation_id=run.conversation_id, run__created_at__lte=run.created_at).first()
    if source is None:
        return failure('result_not_found', 'Lecture absente de ce fil.')
    name = source.tool
    if (name not in TOOL_MAP or name in policy.EXCLUDED or name in policy.EFFECTS
            or name == 'ask_question_custom' or source.result.get('receipt')
            or source.result.get('access', 'read') != 'read'):
        return failure('not_a_read', 'Aucun effet rejoué. Vérifie la cible avec une lecture.')
    if not available(name, snapshot(run.user)):
        return failure('capability_unavailable', 'Accès actuellement indisponible pour cette lecture.')
    if name == mail_sources.NAME and not mail_sources.current(run.user, source.result.get('_mail_versions', [])):
        return failure('box_unavailable', 'Accès modifié. Revérifie la boîte.')
    return execute_call(run_id, call_id, name, source.arguments, source=source)


def execute_call(run_id, call_id, name, arguments, *, source=None):
    from .progress import update
    update(run_id, call_id, name, 'running')
    result = _execute_call_db(run_id, call_id, name, arguments, source=source)
    if result.get('status') == 'waiting':
        update(run_id, call_id, name, 'waiting')
    if result.get('success') is False and 'operation_id' not in result:
        # The model sees precisely which calls never reached execution.
        if result.get('cause') in {'invalid_arguments', 'invalid_decision'}:
            result['repair'] = {'tool': name, 'executed': False,
                'instruction': 'Corrige cet appel ou demande le renseignement manquant. Ne rejoue aucun effet.'}
        update(run_id, call_id, name, 'rejected' if result.get('repair') else 'failed')
        # Keep a diagnosis without storing model arguments or user content.
        store.emit(run_id, 'tool_rejected', {
            'tool': name if name in TOOL_MAP else 'unknown', 'cause': result.get('cause'),
        }, key='rejected:' + store.digest([call_id, name, result.get('cause')]))
    return finish_delivery(result)


def finish_delivery(result):
    if result.get('tool') == 'send_notification' and result.get('cause') == 'delivery_pending':
        from .delivery import deliver
        return deliver(result['operation_id'])
    return result


def _execute_call_db(run_id, call_id, name, arguments, *, source=None):
    if name not in TOOL_MAP or name in policy.EXCLUDED:
        return failure('unknown_tool', 'Cet outil n’est pas disponible. Consulte le catalogue.')
    args, error = arguments_for(name, arguments)
    if error:
        return error
    if name == mail_sources.NAME:
        return _read_mail_source(run_id, call_id, args)
    if name in (trip.NAME, weather.NAME, web_search.NAME, places.NAME):
        return _external_read(run_id, call_id, name, args, source=source)
    with transaction.atomic():
        run = AgentRun.objects.select_for_update().select_related('user').get(pk=run_id)
        if run.status == 'cancelled':
            return failure('run_cancelled', 'Cette demande a été arrêtée.')
        from core.ai_consent import has_ai_consent
        if not has_ai_consent(run.user):
            return failure('ai_consent_required', 'Le consentement IA a été révoqué. Aucune nouvelle action autorisée.')
        get_user_model().objects.select_for_update().get(pk=run.user_id)
        if name == 'optimize_week' and not args.get('start_date'):
            args['start_date'] = run.context.get('date') or timezone.localdate(run.created_at).isoformat()
        signature = store.digest({'tool': name, 'arguments': args})
        existing = run.operations.filter(tool_call_id=call_id).first()
        if existing:
            if existing.arguments_hash != signature:
                return failure('call_identity_conflict', 'Cet identifiant d’appel a déjà été utilisé.')
            return existing.result
        if name in policy.EFFECTS and run.operations.filter(tool__in=MAIL_TOOLS).exists():
            return failure('mail_review_required', 'Confirme ce changement depuis la carte Courriels.')
        interaction = run.interactions.filter(tool_call_id=call_id).first()
        if interaction:
            if interaction.prepared.get('signature') != signature:
                return failure('call_identity_conflict', 'Cet identifiant appartient à une autre question ou action.')
            return waiting(interaction)
        pending = open_decisions(run) if name in policy.EFFECTS or name == 'ask_question_custom' else {}
        if name == 'ask_question_custom':
            if target := args.get('target_tool'):
                from .capabilities import available, snapshot
                flags = snapshot(run.user)
                if not available(target, flags) or (target == 'send_notification' and not flags['push_device']):
                    return failure('capability_unavailable',
                        'Ne collecte pas de données inutilisables. Propose une alternative ou la carte d’activation.',
                        {'target_tool': target, 'capabilities': flags})
            refs = set(args.get('decision_ids', []))
            scope = args.get('scope', 'all')
            if not refs.issubset(pending) or any(scope not in ('all', pending[key]) for key in refs) or (not refs and any(
                    args.get('scope', 'all') in ('all', scope) for scope in pending.values())):
                return failure('invalid_decision', 'Rattache la question aux operation_id des conflits concernés.',
                               {'open_decisions': pending})
            return defer(run, call_id, args['kind'], answer_form(args),
                         {'tool': name, 'arguments': args, 'signature': signature})
        if any(policy.touches(name, args, scope) for scope in pending.values()):
            return failure('decision_pending', "Attends le choix sur cette action. Utilise ask_question_custom avec decision_ids.",
                           {'open_decisions': pending})
        if not policy.prerequisites_met(run, args.get('depends_on')):
            return failure('dependency_unverified', 'Un effet préalable de cette demande n’est pas confirmé.')
        effect_args = {k: v for k, v in args.items() if k != 'depends_on'}
        if name in policy.EFFECTS:
            # Changing a call id or an ordering constraint does not resolve unknown effects.
            uncertain = run.operations.filter(tool=name, result__issue='effet_a_verifier')
            for previous in uncertain.only('arguments', 'result'):
                if {k: v for k, v in previous.arguments.items() if k != 'depends_on'} == effect_args:
                    return previous.result
        if name == 'send_notification':
            from services.notification_delivery import has_device
            if not (args.get('body') or '').strip():
                return failure('invalid_arguments', 'Précise le contenu de la notification.')
            if not has_device(run.user):
                return store.commit_operation(run.pk, call_id, name, args, missing_device)
        try:
            targets = policy.snapshot(run.user, name, args)
        except replace_schedule.InvalidPlan as exc:
            return failure('invalid_plan', str(exc))
        except policy.UnresolvedTarget as exc:
            return failure('ambiguous_target' if exc.candidates else 'target_not_found',
                           "Vérifie la date et choisis une seule cible avant de demander confirmation.",
                           {'candidates': exc.candidates})
        except ObjectDoesNotExist:
            return failure('target_not_found', 'La cible n’existe pas dans ce compte. Relis les éléments disponibles.')
        if any(row.get('skipped') and not row.get('reporte_au_lendemain')
               for day in targets.get('plan', []) for row in day):
            return failure('incomplete_plan', 'Le calcul laisse des éléments sans place. Relis la proposition avant de modifier le planning.')
        if policy.confirmation_required(name, args, targets):
            declined = run.interactions.filter(kind='confirmation', status='answered',
                prepared__tool=name, answer__approved=False).values_list('question', flat=True)
            refused = any(q.get('arguments') == effect_args for q in declined)
            if refused:
                return failure('user_declined', 'L’utilisateur a refusé cette action. Continue les autres demandes indépendantes.')
            return defer(run, call_id, 'confirmation', {
                'question': (replace_schedule.question(args, targets['targets']) if name == 'replace_schedule' else
                             'Envoyer maintenant cette notification à tes appareils abonnés ?'
                             if name == 'send_notification' else
                             'Modifier le trajet de ce lieu pour tous ces éléments ?'
                             if targets.get('shared_place') else 'Confirmer cette action ?'),
                **({'schedule_plan': replace_schedule.card(run.user, args, targets)} if name == 'replace_schedule' else {}),
                'tool': name, 'arguments': effect_args,
                'targets': targets['targets']}, {'tool': name, 'arguments': args,
                'signature': signature, 'snapshot': targets})
        return perform(run, call_id, name, args)


def _external_read(run_id, call_id, name, args, *, source=None):
    """Run public data lookups outside account locks. Recheck consent before saving."""
    from core.ai_consent import has_ai_consent
    run = AgentRun.objects.select_related('user').get(pk=run_id)
    if run.status == 'cancelled' or not has_ai_consent(run.user):
        return failure('access_denied', 'Demande annulée ou consentement retiré.')
    existing = run.operations.filter(tool_call_id=call_id).first()
    if existing:
        if existing.arguments_hash != store.digest({'tool': name, 'arguments': args}):
            return failure('call_identity_conflict', 'Cet identifiant appartient à un autre appel.')
        return existing.result
    # A recheck reuses the exact time already validated in the original operation.
    if name == trip.NAME and source is None and not trip.supplied_time(run, args):
        return failure('invalid_arguments', 'Aucune source pour cette heure. Cite l’heure fournie dans time_source '
                       'ou demande uniquement departure par ask_question_custom, sans deviner une heure de fin.')
    result = read_provider(name, lambda: web_search.execute(run, **args) if name == web_search.NAME
                           else TOOL_MAP[name].execute(run.user, **args))

    def commit():
        current = AgentRun.objects.select_related('user').get(pk=run_id)
        if current.status == 'cancelled' or not has_ai_consent(current.user):
            return failure('access_denied', 'Demande annulée ou consentement retiré.')
        return result.to_dict()
    return store.commit_operation(run_id, call_id, name, args, commit)


def read_provider(name, read):
    """Isolate the read only. Consent checks, commit and all effects stay outside."""
    try:
        return read()
    except Exception as exc:
        logging.getLogger(__name__).warning('external read failed tool=%s type=%s', name, type(exc).__name__)
        return ToolResult(False, cause='provider_error', message="La lecture a échoué lors de cet appel.")


def _read_mail_source(run_id, call_id, args):
    # Gmail and model calls can take seconds. Do not hold a lock on the account while waiting.
    from core.ai_consent import has_ai_consent
    run = AgentRun.objects.select_related('user').get(pk=run_id)
    if run.status == 'cancelled' or not has_ai_consent(run.user):
        return failure('access_denied', 'Demande annulée ou consentement retiré.')
    existing = run.operations.filter(tool_call_id=call_id).first()
    if existing:
        if existing.arguments_hash != store.digest({'tool': mail_sources.NAME, 'arguments': args}):
            return failure('call_identity_conflict', 'Cet identifiant appartient à un autre appel.')
        # Replay only while the same authorization is still current.
        if not mail_sources.current(run.user, existing.result.get('_mail_versions', [])):
            return mail_sources.unavailable().to_dict()
        return {k: v for k, v in existing.result.items() if k != '_mail_versions'}
    read = read_provider(mail_sources.NAME, lambda: mail_sources.lookup(run.user, mail_sources.Parametres.model_validate(args)))
    result, versions = (read, []) if isinstance(read, ToolResult) else read
    def commit():
        if AgentRun.objects.filter(pk=run_id, status='cancelled').exists() or not mail_sources.current(run.user, versions):
            return mail_sources.unavailable().to_dict()
        return {**result.to_dict(), '_mail_versions': versions}
    recorded = store.commit_operation(run_id, call_id, mail_sources.NAME, args, commit)
    return {k: v for k, v in recorded.items() if k != '_mail_versions'}


def missing_device():
    return {**failure('aucun_appareil', 'Aucun appareil abonné. Rien n’a été envoyé.'),
            'notification_activation_required': True}


def perform(run, call_id, name, args, *, approved=False, targets=None, proposal=None, shifts=None):
    def effect():
        if name == 'send_notification':
            from core.models import AgentDelivery, AgentOperation
            from services.notification_delivery import has_device
            if not approved:
                return failure('approval_required', 'Confirme l’envoi avant de continuer.')
            if not has_device(run.user):
                return missing_device()
            operation = AgentOperation.objects.get(run=run, tool_call_id=call_id)
            AgentDelivery.objects.create(operation=operation, payload={k: args[k] for k in ('title', 'body') if k in args})
            return {'success': True, 'issue': 'effet_a_verifier', 'cause': 'delivery_pending',
                    'data': {}, 'message': 'Notification préparée; envoi non encore confirmé.'}
        # JSON is the durable wire format; domain tools expect typed dates/times.
        typed = {k: v for k, v in args.items() if k != 'depends_on'}
        if 'confirm' in TOOL_MAP[name].Parametres.model_fields:
            typed['confirm'] = approved
        values = TOOL_MAP[name].Parametres.model_validate(typed).model_dump(exclude_unset=True)
        if approved and name in ('cancel_scheduled_block', 'clear_all_blocks'):
            values['_target_ids'] = targets or {}
        if name == 'replace_schedule' and approved:
            values['_approved_fingerprint'] = proposal['fingerprint']
            values['_shifts'] = shifts
        elif proposal is not None:
            values['_expected_entries'] = proposal['fingerprint']
            if name == 'organize_day':
                values['_arrangement'] = proposal['plan'][0]
            else:
                values['_arrangements'] = proposal['plan']
        # Private execution context is never a document field or a change request.
        if name == 'create_task':
            values['_operation_id'] = call_id
        result = TOOL_MAP[name].execute(run.user, **values)
        if not isinstance(result, ToolResult):
            raise TypeError('Invalid tool result contract')
        payload = result.to_dict()
        if name in policy.MUTATIONS:
            registry = Registre()
            action = registry.ajouter(name, args, result, cle_operation=call_id)
            reconcilier(run.user, registry)
            payload['receipt'] = registry.par_id(action.id).recu
            payload['refresh'] = policy.refresh_keys(name)
            receipt = payload['receipt']
            data = result.data or {}
            if result.success:
                if name in ('organize_day', 'optimize_week') and not data.get('applied'):
                    receipt['statut'] = 'sans_mutation'
                elif name == 'update_preferences' and not data.get('updated_fields'):
                    receipt['statut'] = 'sans_mutation'
                elif name == 'clear_all_blocks' and data.get('deleted_count') == 0:
                    receipt['statut'] = 'sans_mutation'
                if name == 'import_document':
                    created = len(data.get('blocs', [])) + len(data.get('dates', []))
                    skipped, pending = len(data.get('ignores', [])), data.get('en_attente', 0)
                else:
                    created, skipped, pending = len(data.get('created', [])), len(data.get('skipped', [])), 0
                if receipt['statut'] == 'confirme' and (skipped or pending or name == 'import_document'):
                    receipt['summary'] = {'created': created, 'skipped': skipped}
                    if pending:
                        receipt['summary']['pending'] = pending
                    if skipped or pending:
                        receipt['statut'] = 'partiel'
                    elif not created:
                        receipt['statut'] = 'sans_mutation'
            if result.success and receipt['statut'] not in ('confirme', 'sans_mutation', 'partiel'):
                payload['issue'] = 'effet_a_verifier'
                payload['cause'] = 'receipt_unverified'
                payload['message'] += '\nLa relecture ne confirme pas cet effet. Relis la cible avant toute autre écriture.'
        needs_alert = False
        if result.success:
            data = payload.get('data') or {}
            if name in ('create_task', 'update_task'):
                needs_alert = bool(data.get('task', {}).get('alert_at'))
            elif name == 'manage_reminder':
                needs_alert = data.get('reminder', {}).get('status') == 'pending'
            elif name == 'manage_recurrence' and data.get('series', {}).get('active'):
                from core.models import RecurrenceSeries
                series = RecurrenceSeries.objects.filter(user=run.user, pk=data['series']['id']).first()
                needs_alert = bool(series and (series.kind == 'reminder' or series.due_time or series.alert_time))
        if needs_alert:
            from services.notification_delivery import has_device
            payload['notification_activation_required'] = not has_device(run.user)
        return payload
    result = store.commit_operation(run.pk, call_id, name, args, effect)
    return result


def resume_interaction(interaction_id):
    # Send only after the outbox and approved operation commit.
    result = finish_delivery(_resume_interaction_db(interaction_id))
    if result.get('success') is False and 'operation_id' not in result:
        from .progress import update
        interaction = AgentInteraction.objects.get(pk=interaction_id)
        update(interaction.run_id, interaction.tool_call_id, interaction.prepared.get('tool'),
               'declined' if result.get('cause') == 'user_declined' else 'failed')
    return result


def _resume_interaction_db(interaction_id):
    found = AgentInteraction.objects.get(pk=interaction_id)
    with transaction.atomic():
        run = AgentRun.objects.select_for_update().select_related('user').get(pk=found.run_id)
        from core.ai_consent import has_ai_consent
        if run.status == 'cancelled' or not has_ai_consent(run.user):
            return failure('run_stopped', 'La demande ou son autorisation IA a été arrêtée.')
        get_user_model().objects.select_for_update().get(pk=run.user_id)
        interaction = AgentInteraction.objects.select_for_update().get(pk=found.pk)
        if interaction.status != 'answered':
            return failure('answer_missing', 'Cette interaction attend une réponse valide.')
        if interaction.kind != 'confirmation':
            return {'success': True, 'data': {'answer': interaction.answer,
                                             **bound_arguments(interaction.question, interaction.answer),
                                             'decision_ids': interaction.question.get('decision_ids', [])},
                    'message': 'Réponse de l’utilisateur à cette question précise.'}
        prepared = interaction.prepared
        # A committed receipt takes precedence over later target changes.
        existing = run.operations.filter(tool_call_id=interaction.tool_call_id).first()
        if existing:
            if existing.arguments_hash != prepared.get('signature'):
                return failure('call_identity_conflict', 'Le reçu appartient à une autre action.')
            return existing.result
        if not interaction.answer.get('approved'):
            return failure('user_declined', 'L’utilisateur a refusé cette action. Continue les autres demandes indépendantes.')
        if interaction.expires_at <= timezone.now():
            return failure('confirmation_expired', 'Confirmation expirée. Prépare une nouvelle demande.')
        name, args = prepared['tool'], prepared['arguments']
        if not policy.prerequisites_met(run, args.get('depends_on')):
            return failure('dependency_unverified', 'Effet préalable non confirmé.')
        pending = open_decisions(run)
        if any(policy.touches(name, args, scope) for scope in pending.values()):
            return failure('decision_pending', 'Résous le conflit avant de préparer cette action.',
                           {'open_decisions': pending})
        try:
            current = policy.snapshot(run.user, name, args, prepared=prepared.get('snapshot'))
        except (ObjectDoesNotExist, policy.UnresolvedTarget, replace_schedule.InvalidPlan):
            return failure('target_changed', 'La cible a changé ou disparu. Relis-la avant de proposer une action.')
        if current != prepared['snapshot'] or (name in policy.PLANS and 'plan' not in current):
            return failure('target_changed', 'La cible a changé depuis la confirmation. Aucune action exécutée.')
        targets = {}
        for target in current['targets']:
            targets.setdefault(target['model'], []).append(target['id'])
        return perform(run, interaction.tool_call_id, name, args, approved=True, targets=targets, shifts=interaction.answer.get("shifts"),
                       proposal=current if name in policy.PLANS or name == "replace_schedule" else None)
