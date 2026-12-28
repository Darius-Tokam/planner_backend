import json
import time
import asyncio
from uuid import uuid4
from asgiref.sync import sync_to_async

from django.http import StreamingHttpResponse
from django.contrib.auth import get_user_model
from django.db import close_old_connections, transaction
from django.utils import timezone
from django.core.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import UserRateThrottle, AnonRateThrottle

from core.ai_consent import ai_consent_denied
from core.models import AgentInteraction, AgentRun, Conversation
from core.chat_turns import _fingerprint
from services.agent_runtime import admission, store


def usage_error(user):
    from services.agent_v2.budget_tour import statut_usage
    state = statut_usage(user)
    if state['bloque_par']:
        cause = state['bloque_par']
        message = ('Ton quota quotidien de jetons mesurés est atteint.' if cause == 'quota_mesure'
                   else 'La protection de coût a suspendu les appels. Certaines mesures sont indisponibles.')
        return Response({'code': cause, 'error': message, 'usage': state,
                         'signup_suggested': bool(getattr(user.profile, 'is_anonymous', False))}, status=429)
    return None


class RuntimeConfigView(APIView):
    def get(self, request):
        identifier = request.query_params.get('conversation_id')
        if identifier is not None:
            if not identifier.isdecimal() or len(identifier) > 18:
                return Response({'error': 'Conversation invalide.'}, status=400)
            if not Conversation.objects.filter(user=request.user, pk=identifier, archivee=False).exists():
                return Response({'error': 'Conversation introuvable.'}, status=404)
        return Response({'default_engine': 'v3', 'supported': ['v3'],
                         'conversation_id': int(identifier) if identifier is not None else None})


class RuntimeRunListView(APIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    throttle_classes = [UserRateThrottle, AnonRateThrottle]

    def get_throttles(self):
        from core.views import AnonymousChatThrottle
        return [*super().get_throttles(), AnonymousChatThrottle()]

    def post(self, request):
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        return self.submit(request)

    def submit(self, request):
        from core.views import _validate_chat_files
        files = request.FILES.getlist('attachment')
        invalid = _validate_chat_files(files)
        if invalid is not None:
            return invalid
        message = request.data.get('message', '')
        if not isinstance(message, str) or len(message) > 20000 or not (message.strip() or files):
            return Response({'error': 'Écris un message de moins de 20 000 caractères ou joins un fichier.'}, status=400)
        try:
            # Replays do not consume quota and remain readable after a quota stop.
            turn_id = self.turn_id(request)
            existing = AgentRun.objects.filter(pk=turn_id, user=request.user).first()
            if existing is None:
                limited = usage_error(request.user)
                if limited is not None:
                    return limited
            run = self.admit(request, turn_id, message, files)
        except Conversation.DoesNotExist:
            return Response({'error': 'Conversation introuvable.'}, status=404)
        except store.Conflict as exc:
            return Response({'code': 'run_conflict', 'error': str(exc)}, status=409)
        except (ValueError, TypeError, KeyError, ValidationError):
            return Response({'error': 'Identifiant ou demande invalide.'}, status=400)
        return self.render_run(run)

    def turn_id(self, request):
        return request.data.get('turn_id')

    def admit(self, request, turn_id, message, files):
        return admission.admit(request.user, request.data.get('conversation_id'), turn_id,
            message, _fingerprint(request), files, request.data.get('document_type', 'other'))

    def render_run(self, run):
        from core.views import _chat_doc_data
        message_row = run.conversation.messages.filter(role='user', metadata__run_id=str(run.pk)).first()
        payload = admission.snapshot(run)
        payload['attachments'] = [_chat_doc_data(doc) for doc in message_row.attachments.all()] if message_row else []
        return Response(payload, status=202)


def runtime_required():
    return Response({'code': 'runtime_required',
        'error': 'Actualise Planner pour continuer cette conversation dans le nouveau chat.'}, status=409)


class SingleMessageView(RuntimeRunListView):
    """Compatibility for MCP and schedule capture. Only V3 can execute."""

    wait_seconds = 55

    def submit(self, request):
        if any(request.data.get(key) for key in (
                'conversation_id', 'tap_demande', 'tap_option', 'tap_shifts', 'question_answer')):
            return runtime_required()
        return super().submit(request)

    def turn_id(self, request):
        return request.data.get('turn_id', uuid4())

    def admit(self, request, turn_id, message, files):
        fingerprint = _fingerprint(request)
        with transaction.atomic():
            # Serialize only the short creation of an implicit thread. A retry
            # with the same UUID must not create a second thread or upload.
            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            existing = AgentRun.objects.filter(user=request.user, pk=turn_id).first()
            thread_id = existing.conversation_id if existing else Conversation.objects.create(user=request.user).pk
            return admission.admit(request.user, thread_id, turn_id, message, fingerprint, files,
                                   request.data.get('document_type', 'other'))

    def render_run(self, run):
        # The MCP client waits up to 90s. Never hold a transaction while waiting.
        deadline = time.monotonic() + self.wait_seconds
        while run.status in ('queued', 'running') and time.monotonic() < deadline:
            time.sleep(0.5)
            run.refresh_from_db(fields=['status', 'result'])
        data = {'conversation_id': run.conversation_id, 'run_id': str(run.pk),
                'status': run.status, 'quick_replies': []}
        if run.status == 'completed':
            return Response({**data, 'response': run.result.get('message', '')})
        if run.status in admission.ACTIVE:
            prompt = ('Planner attend ta réponse dans le chat.' if run.status == 'waiting'
                      else 'Ta demande est en cours. Suis sa progression dans le chat.')
            return Response({**data, 'response': prompt}, status=202)
        return Response({**data, 'error': 'Demande interrompue. Vérifie le résultat dans le chat.'}, status=409)


class RetiredStreamView(RuntimeRunListView):
    def submit(self, request):
        return runtime_required()


class RetiredSuggestionsView(RuntimeRunListView):
    def submit(self, request):
        return Response({'quick_replies': []})


class RuntimeRunView(APIView):
    def get(self, request, run_id):
        try:
            run = AgentRun.objects.get(pk=run_id, user=request.user)
            after = max(0, int(request.query_params.get('after', 0)))
        except AgentRun.DoesNotExist:
            return Response({'error': 'Demande introuvable.'}, status=404)
        except ValueError:
            return Response({'error': 'Curseur invalide.'}, status=400)
        return Response(admission.snapshot(run, after))

    def delete(self, request, run_id):
        with transaction.atomic():
            run = AgentRun.objects.select_for_update().filter(pk=run_id, user=request.user).first()
            if run is None:
                return Response({'error': 'Demande introuvable.'}, status=404)
            if run.status in admission.ACTIVE:
                run.status = 'cancelled'
                run.result = {'status': 'cancelled', 'message': 'Demande arrêtée. Les actions déjà vérifiées restent enregistrées.'}
                run.save(update_fields=['status', 'result', 'updated_at'])
                run.interactions.filter(status='pending').update(status='cancelled')
                store.save_assistant(run)
                store.emit(run.pk, 'status', run.result, key='cancelled')
        return Response(admission.snapshot(run))


class RuntimeAnswerView(APIView):
    def post(self, request, interaction_id):
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        try:
            run = admission.resume(request.user, interaction_id, request.data.get('answer'))
        except AgentInteraction.DoesNotExist:
            return Response({'error': 'Question introuvable.'}, status=404)
        except store.InvalidAnswer as exc:
            return Response({'error': str(exc)}, status=400)
        except store.Conflict as exc:
            return Response({'error': str(exc)}, status=409)
        return Response(admission.snapshot(run), status=202)


def _event_batch(user_id, run_id, cursor):
    # Keep the large conversation history out of the polling query.
    close_old_connections()
    run = (AgentRun.objects.only('status', 'conversation_id', 'next_seq', 'result')
           .filter(pk=run_id, user_id=user_id).first())
    if run is None:
        return [], True
    # next_seq and its event are committed together. Most polls need only the run.
    # Terminal streams always replay the persisted events, even with an old counter.
    if run.status in ('queued', 'running') and run.next_seq == cursor:
        return [], False
    page = admission.snapshot(run, cursor)
    finished = page['status'] not in ('queued', 'running') and not page['has_more']
    return page['events'], finished


def _poll_delay(idle_since):
    # The worker publishes partial text about every 100 ms. Back off on long silences.
    return .09 if time.monotonic() - idle_since < 2 else .25


def _sse(event):
    return f"id: {event['seq']}\nevent: runtime\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


def event_stream(user_id, run_id, after, *, max_seconds=25):
    end = time.monotonic() + max_seconds
    cursor, last_heartbeat = after, time.monotonic()
    idle_since = last_heartbeat
    yield ': connected\n\n'
    while time.monotonic() < end:
        events, finished = _event_batch(user_id, run_id, cursor)
        for event in events:
            cursor = event['seq']
            yield _sse(event)
        if finished:
            return
        if events:
            idle_since = time.monotonic()
        else:
            if time.monotonic() - last_heartbeat >= 5:
                yield ': heartbeat\n\n'
                last_heartbeat = time.monotonic()
            time.sleep(_poll_delay(idle_since))
    yield ': reconnect\n\n'


class RuntimeStreamView(APIView):
    def get(self, request, run_id):
        if not AgentRun.objects.filter(pk=run_id, user=request.user).exists():
            return Response({'error': 'Demande introuvable.'}, status=404)
        try:
            after = max(0, int(request.query_params.get('after', request.headers.get('Last-Event-ID', 0))))
        except ValueError:
            return Response({'error': 'Curseur invalide.'}, status=400)
        reader = async_event_stream if hasattr(request._request, 'scope') else event_stream
        response = StreamingHttpResponse(reader(request.user.pk, run_id, after), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response


async def async_event_stream(user_id, run_id, after, *, max_seconds=25):
    # An async iterator is essential under ASGI: Django buffers sync iterators.
    end = time.monotonic() + max_seconds
    cursor, last_heartbeat = after, time.monotonic()
    idle_since = last_heartbeat
    yield ': connected\n\n'
    while time.monotonic() < end:
        events, finished = await sync_to_async(_event_batch)(user_id, run_id, cursor)
        for event in events:
            cursor = event['seq']
            yield _sse(event)
        if finished:
            return
        if events:
            idle_since = time.monotonic()
        else:
            if time.monotonic() - last_heartbeat >= 5:
                yield ': heartbeat\n\n'
                last_heartbeat = time.monotonic()
            await asyncio.sleep(_poll_delay(idle_since))
    yield ': reconnect\n\n'
