from datetime import timedelta
from tempfile import TemporaryDirectory
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import AgentInteraction, AgentInvocation, AgentRun, Conversation, ConversationMessage, UploadedDocument
from services.agent_runtime.store import emit


class RuntimeAPITests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('api-runtime')
        self.other = get_user_model().objects.create_user('api-other')
        self.user.profile.ai_consent_at = timezone.now()
        self.user.profile.save()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.conv = Conversation.objects.create(user=self.user, engine_version='v3')

    def post(self, **extra):
        return self.client.post('/api/chat/runs/', {'conversation_id': self.conv.pk,
            'turn_id': str(uuid4()), 'message': 'Bonjour', **extra}, format='json')

    def test_admission_replay_and_payload_identity(self):
        turn = str(uuid4())
        first = self.post(turn_id=turn)
        self.assertEqual(first.status_code, 202)
        second = self.post(turn_id=turn)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(first.data['run_id'], second.data['run_id'])
        self.assertEqual(AgentInvocation.objects.count(), 1)
        self.assertEqual(ConversationMessage.objects.filter(role='user').count(), 1)
        self.assertEqual(self.post(turn_id=turn, message='Different').status_code, 409)

    def test_pending_run_survives_history_reload(self):
        run_id = self.post().data['run_id']
        response = self.client.get(f'/api/conversations/{self.conv.pk}/messages/')
        assistants = [m for m in response.data['messages'] if m['role'] == 'assistant']
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0]['metadata']['run_id'], run_id)

    def test_migration_preserves_threads_and_retires_only_stale_turns(self):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        from core.models import ChatTurn
        migrate = import_module('core.migrations.0055_v3_for_everyone').migrate_threads
        old = Conversation.objects.create(user=self.user, engine_version='v2', archivee=True, epinglee=True)
        msg = old.messages.create(user=self.user, role='assistant', content='Historique')
        stale = ChatTurn.objects.create(user=self.user, turn_id=uuid4(), status='running')
        fresh = ChatTurn.objects.create(user=self.user, turn_id=uuid4(), status='running')
        ChatTurn.objects.filter(pk=stale.pk).update(updated_at=timezone.now()-timedelta(days=1))
        for _ in range(2):
            migrate(apps, SimpleNamespace(connection=connection))
        self.assertTrue(Conversation.objects.filter(pk=old.pk, engine_version='v3', archivee=True,
                                                   epinglee=True, updated_at=old.updated_at).exists())
        self.assertEqual(old.messages.get(pk=msg.pk).content, 'Historique')
        self.assertEqual(ChatTurn.objects.get(pk=stale.pk).status, 'interrupted')
        self.assertEqual(ChatTurn.objects.get(pk=fresh.pk).status, 'running')
        self.assertEqual(self.post(turn_id=str(stale.turn_id)).status_code, 409)
        self.assertFalse(AgentInvocation.objects.exists())

    def test_migrated_transcript_includes_only_the_owners_text_and_no_old_approvals(self):
        conv = self.conv
        conv.messages.create(user=self.user, role='user', content='Le projet Atlas')
        reply = conv.messages.create(user=self.user, role='assistant', content='Prévu lundi.',
            metadata={'quick_replies': ['oui'], 'question_custom': {'id': 'ancien'}, 'activation_notifications': True})
        conv.messages.create(user=self.other, role='user', content='Autre compte')
        conv.messages.create(user=self.other, role='assistant', content='Autre réponse')
        conv.messages.create(user=self.user, role='user', content='Non terminé')
        run = AgentRun.objects.get(pk=self.post(message='Décale-le.').data['run_id'])
        inputs = run.invocations.get().inputs
        self.assertEqual([part['content'] for m in inputs['messages'] for part in m['parts']],
                         ['Le projet Atlas', 'Prévu lundi.'])
        messages = self.client.get(f'/api/conversations/{conv.pk}/messages/').data['messages']
        self.assertEqual(next(m['metadata'] for m in messages if m['id'] == reply.pk), {'activation_notifications': True})
        self.assertNotIn('Autre compte', str(messages))
        self.assertIn('question_custom', conv.messages.get(pk=reply.pk).metadata)

    @patch('core.runtime_views.SingleMessageView.wait_seconds', 0)
    def test_mcp_retries_share_a_v3_run_and_never_replay_old_controls(self):
        data = {'turn_id': str(uuid4()), 'message': 'Lis mon planning'}
        first = self.client.post('/api/chat/', data)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(AgentRun.objects.get().conversation.engine_version, 'v3')
        self.assertEqual(self.client.post('/api/chat/', data).data, first.data)
        self.assertEqual(self.client.post('/api/chat/', {**data, 'message': 'Autre'}).status_code, 409)
        self.assertEqual(self.client.post('/api/chat/', {'tap_demande': 'ancienne', 'message': 'oui'}).status_code, 409)
        self.assertEqual(self.client.post('/api/chat/stream/', data).status_code, 409)
        self.assertEqual(self.client.post('/api/chat/quick-replies/', data).data, {'quick_replies': []})
        self.assertEqual(Conversation.objects.count(), 2)
        self.assertEqual(AgentInvocation.objects.count(), 1)

    def test_interrupted_effects_remain_visible_to_the_next_request(self):
        from services.agent_runtime.tools import execute_call
        run = AgentRun.objects.get(pk=self.post(message='Crée Lire').data['run_id'])
        receipt = execute_call(run.pk, 'created', 'create_task', {'title': 'Lire'})
        AgentRun.objects.filter(pk=run.pk).update(status='interrupted')
        next_run = AgentRun.objects.get(pk=self.post(message='As-tu terminé ?').data['run_id'])
        facts = next_run.context['interrupted_results']
        self.assertEqual(facts[0]['operation_id'], receipt['operation_id'])
        self.assertEqual(facts[0]['receipt']['statut'], 'confirme')

    def test_legacy_routes_cannot_execute_a_v3_conversation(self):
        for path in ('/api/chat/', '/api/chat/stream/'):
            response = self.client.post(path, {'conversation_id': self.conv.pk, 'message': 'Bonjour'})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.data['code'], 'runtime_required')

    def test_expired_question_releases_conversation_without_action(self):
        from services.agent_runtime.admission import expire_waiting
        run = AgentRun.objects.get(pk=self.post().data['run_id'])
        run.status = 'waiting'
        run.save()
        AgentInteraction.objects.create(run=run, tool_call_id='old', kind='text',
            question={'question': 'Quand ?'}, expires_at=timezone.now() - timedelta(seconds=1))
        expire_waiting()
        run.refresh_from_db()
        self.assertEqual(run.status, 'cancelled')
        self.assertFalse(run.operations.exists())
        saved = self.conv.messages.get(role='assistant')
        self.assertEqual(saved.metadata['status'], 'cancelled')
        self.assertEqual(saved.metadata['runtime_error']['code'], 'question_expired')
        self.assertEqual(self.post().status_code, 202)

    def test_owner_scope_and_consent(self):
        other_conv = Conversation.objects.create(user=self.other, engine_version='v3')
        self.assertEqual(self.post(conversation_id=other_conv.pk).status_code, 404)
        first = self.post()
        self.assertEqual(first.status_code, 202)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f"/api/chat/runs/{first.data['run_id']}/").status_code, 404)
        self.assertEqual(self.client.post('/api/chat/runs/', {}, format='json').status_code, 403)

    def test_one_active_run_and_late_legacy_creation_upgrades_on_admission(self):
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.post().status_code, 409)
        legacy = Conversation.objects.create(user=self.user, engine_version='v2')
        self.assertEqual(self.post(conversation_id=legacy.pk).status_code, 202)
        legacy.refresh_from_db()
        self.assertEqual(legacy.engine_version, 'v3')

    def test_snapshot_cursor_and_terminal_receipts(self):
        run_id = self.post().data['run_id']
        run = AgentRun.objects.get(pk=run_id)
        one = emit(run.pk, 'text', {'part_id': 'a', 'text': 'Bonjour'}, key='text')
        two = emit(run.pk, 'status', {'status': 'completed'}, key='complete')
        run.status = 'completed'
        run.save()
        response = self.client.get(f'/api/chat/runs/{run_id}/?after={one.seq}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([e['seq'] for e in response.data['events']], [two.seq])
        self.assertEqual(response.data['status'], 'completed')

    def test_answer_validation_and_single_resumption(self):
        run = AgentRun.objects.get(pk=self.post().data['run_id'])
        run.status = 'waiting'
        run.save()
        run.invocations.update(status='waiting')
        interaction = AgentInteraction.objects.create(run=run, tool_call_id='hours', kind='text',
            question={'kind': 'text', 'question': 'Quelle heure ?'}, expires_at=timezone.now() + timedelta(hours=1))
        url = f'/api/chat/interactions/{interaction.pk}/answer/'
        self.assertEqual(self.client.post(url, {'answer': {'text': ''}}, format='json').status_code, 400)
        self.assertEqual(self.client.post(url, {'answer': {'text': '15:00 - 17:00'}}, format='json').status_code, 202)
        self.assertEqual(self.client.post(url, {'answer': {'text': '15:00 - 17:00'}}, format='json').status_code, 202)
        self.assertEqual(run.invocations.count(), 2)
        resumed = run.invocations.order_by('number').last()
        self.assertEqual(resumed.inputs['interactions'][0]['tool_call_id'], 'hours')

    @override_settings(PLANNER_RUNTIME_DEFAULT='v2', PLANNER_V3_USER_IDS='999999')
    def test_v3_for_every_client_including_older_apps(self):
        old = self.client.post('/api/conversations/', {}, format='json')
        new = self.client.post('/api/conversations/', {'client_runtime': 'v3'}, format='json')
        self.assertEqual(old.data['engine_version'], 'v3')
        self.assertEqual(new.data['engine_version'], 'v3')
        info = self.client.get('/api/chat/runtime/').data
        self.assertEqual(info['default_engine'], 'v3')
        self.assertEqual(info['supported'], ['v3'])

    def test_invalid_identifier_is_400_and_stream_replays_after_cursor(self):
        self.assertEqual(self.post(turn_id='not-a-uuid').status_code, 400)
        run = AgentRun.objects.get(pk=self.post().data['run_id'])
        first = emit(run.pk, 'text', {'part_id': 'p', 'text': 'Début'}, key='a')
        last = emit(run.pk, 'text', {'part_id': 'p', 'text': 'Début et fin'}, key='b')
        run.status = 'completed'
        run.save()
        response = self.client.get(f'/api/chat/runs/{run.pk}/events/?after={first.seq}')
        body = b''.join(response.streaming_content).decode()
        self.assertIn(f'id: {last.seq}', body)
        self.assertNotIn(f'id: {first.seq}\n', body)
        from asgiref.sync import async_to_sync
        from core.runtime_views import async_event_stream

        async def replay():
            return ''.join([chunk async for chunk in async_event_stream(run.user_id, run.pk, first.seq)])

        self.assertEqual(async_to_sync(replay)(), body)

    def test_live_stream_flushes_before_completion_and_avoids_empty_event_queries(self):
        from asgiref.sync import async_to_sync, sync_to_async
        from core.runtime_views import _event_batch, _poll_delay, async_event_stream
        import time

        run = AgentRun.objects.get(pk=self.post().data['run_id'])
        with self.assertNumQueries(1):
            self.assertEqual(_event_batch(run.user_id, run.pk, run.next_seq), ([], False))
        self.assertLessEqual(_poll_delay(time.monotonic()), .1)
        self.assertGreater(_poll_delay(time.monotonic() - 5), .1)

        async def read():
            stream = async_event_stream(run.user_id, run.pk, run.next_seq)
            self.assertEqual(await anext(stream), ': connected\n\n')
            for n, text in enumerate(['Première partie', 'Première partie et fin']):
                await sync_to_async(emit)(run.pk, 'text', {'part_id': 'p', 'text': text}, key=f'live-{n}')
                self.assertIn(text, await anext(stream))
            await stream.aclose()

        async_to_sync(read)()

    def test_cancel_preserves_receipts_and_prevents_new_tool_effects(self):
        run = AgentRun.objects.get(pk=self.post().data['run_id'])
        from services.agent_runtime.tools import execute_call
        result = execute_call(run.pk, 'before', 'create_task', {'title': 'Déjà enregistrée'})
        response = self.client.delete(f'/api/chat/runs/{run.pk}/')
        self.assertEqual(response.data['status'], 'cancelled')
        saved = self.conv.messages.get(role='assistant')
        self.assertEqual(saved.content, response.data['result']['message'])
        self.assertEqual(saved.metadata['runtime_receipts'][result['operation_id']]['receipt']['statut'], 'confirme')
        result = execute_call(run.pk, 'late', 'create_task', {'title': 'Too late'})
        self.assertEqual(result['cause'], 'run_cancelled')

    def test_uploaded_documents_are_saved_once_and_queued(self):
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            turn = str(uuid4())
            def request():
                return self.client.post('/api/chat/runs/', {'conversation_id': self.conv.pk,
                    'turn_id': turn, 'attachment': [SimpleUploadedFile('one.pdf', b'%PDF-1.4\nabc'),
                    SimpleUploadedFile('two.pdf', b'%PDF-1.4\ndef')]}, format='multipart')
            self.assertEqual(request().status_code, 202)
            self.assertEqual(request().status_code, 202)
            self.assertEqual(UploadedDocument.objects.count(), 2)
            self.assertEqual(ConversationMessage.objects.get(role='user').attachments.count(), 2)
