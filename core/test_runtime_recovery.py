"""Contract regressions for V3, across independent tool families."""
import json
from unittest.mock import patch
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.utils import timezone
from pydantic_ai import DeferredToolRequests
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from core.models import Conversation, Task, UserPlace
from services.agent_runtime import progress, store
from services.agent_runtime.admission import admit
from services.agent_runtime.engine import Dependencies, build_agent
from services.agent_runtime.tools import execute_call, resume_interaction


class RecoveryTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('contract-owner')
        self.user.profile.ai_consent_at = timezone.now()
        self.user.profile.save()
        conv = Conversation.objects.create(user=self.user)
        self.run = admit(self.user, conv.pk, uuid4(), 'Essai', 'test')

    def tool(self, name, **args):
        return execute_call(self.run.pk, str(uuid4()), name, args)

    def agent(self, stream):
        deps = Dependencies(str(self.run.pk), str(self.run.invocations.get().pk))
        return async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Essai', deps=deps)

    def test_empty_reads_are_visible_in_live_and_restored_progress(self):
        for name in ('list_tasks', 'list_goals', 'list_blocks', 'list_reminders', 'search_places'):
            result = self.tool(name)
            self.assertTrue(result['success'], result)
            self.assertEqual(result['outcome'], 'empty')
            self.assertEqual(store.public_card(result)['step']['state'], 'empty')
        history = store.history_metadata(self.run)['runtime_progress']
        self.assertEqual([s['state'] for s in history['steps']], ['empty'] * 5)
        # A free day is a useful answer, not a failed schedule lookup.
        self.assertEqual(progress.outcome(self.tool('get_today_schedule'))['state'], 'done')
        incomplete = {'tool': 'search_mail_sources', 'tool_call_id': 'read', 'success': True,
                      'data': {'partial': True, 'results': []}}
        self.assertEqual(progress.outcome(incomplete)['state'], 'partial')

    def test_repair_does_not_repeat_a_sibling_with_the_same_tool(self):
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            args = ('{"title":"Lire"}', '{"bad":"value"}', '{"title":"Lire"}')
            if len(results) < 3:
                yield {0: DeltaToolCall(name='create_task', tool_call_id=str(len(results)), json_args=args[len(results)])}
            else:
                self.assertTrue(results[-1]['already_processed'])
                self.assertEqual(results[0]['operation_id'], results[-1]['operation_id'])
                yield 'Une seule création vérifiée.'
        self.agent(stream)
        self.assertEqual(self.run.operations.count(), 1)

    def test_discovery_and_plans_respect_capabilities_even_after_load_tools(self):
        async def stream(messages, info):
            names = {tool.name for tool in info.function_tools}
            self.assertIn('list_mail_connections', names)
            self.assertNotIn('search_mail', names)
            self.assertNotIn('estimate_trip', names)
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not results:
                yield {0: DeltaToolCall(name='load_tools', tool_call_id='load', json_args='{"names":["search_mail"]}')}
            elif len(results) == 1:
                self.assertEqual(results[-1]['available_next_request'], [])
                yield {0: DeltaToolCall(name='plan_steps', tool_call_id='plan',
                                        json_args='{"tools":["search_mail","create_task"]}')}
            else:
                self.assertEqual(results[-1]['cause'], 'capability_unavailable')
                yield 'Connexion requise.'
        deps = Dependencies(str(self.run.pk), str(self.run.invocations.get().pk),
                            capabilities={'mail_readable': False, 'confirmed_places': False})
        async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Essai', deps=deps)
        self.assertFalse(self.run.events.filter(kind='plan').exists())

    def test_repair_expires_after_two_attempts_and_never_retries_an_unverified_receipt(self):
        from services.agent_runtime.decision import repair_targets
        from pydantic_ai.messages import ModelRequest, UserPromptPart
        def returned(content):
            return ModelRequest(parts=[ToolReturnPart(tool_name='create_task', content=content, tool_call_id='call')])
        invalid = self.tool('create_task', unexpected=1)
        self.assertEqual(repair_targets([returned(invalid)]), {'create_task'})
        self.assertEqual(repair_targets([returned(invalid)] * 3), set())
        self.assertEqual(repair_targets([returned(invalid), ModelRequest(parts=[UserPromptPart(content='Suite')])]), set())
        for item in [{'receipt': {'statut': 'a_verifier'}}, {'operation_id': 'op'}]:
            self.assertEqual(repair_targets([returned({**invalid, **item})]), set())

    def test_invalid_arguments_force_repair_before_final_text_without_replaying_success(self):
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not results:
                yield {0: DeltaToolCall(name='create_task', tool_call_id='ok', json_args='{"title":"Lire"}')}
            elif len(results) == 1:
                yield {0: DeltaToolCall(name='create_goal', tool_call_id='bad', json_args='{"titre":"Projet"}')}
            elif len(results) == 2:
                self.assertFalse(info.allow_text_output)
                self.assertIn('title', results[-1]['data']['allowed_fields'])
                self.assertNotIn('create_task', [t.name for t in info.function_tools])
                yield {0: DeltaToolCall(name='create_goal', tool_call_id='fix',
                                       json_args='{"title":"Projet","goal_type":"short_term"}')}
            else:
                self.assertTrue(info.allow_text_output)
                self.assertTrue(results[-1]['success'], results[-1])
                yield 'Terminé.'
        self.assertEqual(self.agent(stream).output, 'Terminé.')
        self.assertEqual(Task.objects.filter(user=self.user).count(), 1)
        self.assertEqual(self.run.operations.count(), 2)

    def test_invalid_checkbox_gets_specific_feedback_and_repaired_question(self):
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            field = {'id': 'days', 'label': 'Jours', 'type': 'checkbox'}
            if results:
                self.assertFalse(info.allow_text_output)
                self.assertIn('deux options', str(results[-1]))
                field['options'] = [{'label': d, 'value': d} for d in ('Lundi', 'Mardi')]
            yield {0: DeltaToolCall(name='ask_question_custom', tool_call_id='q'+str(len(results)),
                                    json_args=json.dumps({'kind': 'form', 'question': 'Quand ?', 'fields': [field]}))}
        self.assertIsInstance(self.agent(stream).output, DeferredToolRequests)
        self.assertEqual(self.run.interactions.count(), 1)

    def test_form_target_rejects_unknown_or_private_fields_and_checks_answers(self):
        def ask(target, field):
            return self.tool('ask_question_custom', kind='form', question='Précise', target_tool=target, fields=[field])
        for target, field in [('schedule_task_at', 'place_name'), ('schedule_task_at', 'place_id'),
                              ('create_task', 'depends_on'), ('delete_task', 'confirm'), ('unknown', 'title')]:
            self.assertEqual(ask(target, {'id': field, 'label': 'Valeur', 'type': 'text'})['cause'], 'invalid_arguments')
        self.assertFalse(self.run.interactions.exists())
        result = ask('create_task', {'id': 'priority', 'label': 'Priorité', 'type': 'number'})
        self.assertEqual(result['status'], 'waiting')
        bounds = result['question']['fields'][0]
        self.assertEqual((bounds['minimum'], bounds['maximum']), (1, 10))
        key = result['interaction_id']
        with self.assertRaises(store.InvalidAnswer):
            store.answer(self.user, key, {'fields': {'priority': 999}})
        store.answer(self.user, key, {'fields': {'priority': 3}})
        self.assertEqual(resume_interaction(key)['data']['arguments'], {'priority': 3})
        self.assertFalse(self.run.operations.exists())

    def test_scoped_preference_form_is_an_answer_without_action_or_approval(self):
        def ask(key):
            return self.tool('ask_question_custom', kind='form', question='Tes jours préférés ?',
                             scope='preferences', fields=[{'type': 'checkbox', 'id': key, 'label': 'Jours',
                             'options': [{'value': d, 'label': d} for d in ('Lundi', 'Mercredi', 'Vendredi')]}])
        for reserved in ('approved', 'confirm', 'task_id'):
            self.assertEqual(ask(reserved)['cause'], 'invalid_arguments')
        result = ask('days')
        self.assertEqual(result['status'], 'waiting')
        key = result['interaction_id']
        with self.assertRaises(store.InvalidAnswer):
            store.answer(self.user, key, {'fields': {'days': ['Samedi']}})
        answer = {'fields': {'days': ['Lundi', 'Vendredi']}}
        store.answer(self.user, key, answer)
        data = resume_interaction(key)['data']
        self.assertEqual(data['answer'], answer)
        self.assertNotIn('arguments', data)
        self.assertNotIn('target_tool', data)
        self.assertFalse(self.run.operations.exists())

    def test_linked_time_range_maps_to_both_parameters(self):
        result = self.tool('ask_question_custom', kind='form', scope='calendar',
                           target_tool='schedule_task_at', question='Quand ?',
                           fields=[{'id': 'hours', 'type': 'time_range', 'label': 'Plage'}])
        key = result['interaction_id']
        store.answer(self.user, key, {'fields': {'hours': {'start': '22:00', 'end': '01:00'}}})
        data = resume_interaction(key)['data']
        self.assertEqual(data['target_tool'], 'schedule_task_at')
        self.assertEqual(data['arguments'], {'start_time': '22:00', 'end_time': '01:00'})

    @patch('services.routing.enabled', return_value=False)
    def test_capabilities_and_activation_cards_are_honest(self, _):
        from services.agent_runtime.capabilities import snapshot
        caps = snapshot(self.user)
        self.assertFalse(caps['route_drive'])
        self.assertFalse(caps['confirmed_places'])
        self.assertFalse(caps['push_device'])
        self.assertFalse(caps['mail_readable'])
        self.assertNotIn('/profile', self.tool('search_places', query='Inconnu')['message'])
        missing = self.tool('send_notification', body='Salut')
        self.assertTrue(missing['notification_activation_required'])
        self.assertEqual(progress.outcome(missing)['state'], 'unavailable')
        mail = self.tool('search_mail')
        self.assertEqual(progress.outcome(mail)['state'], 'unavailable')
        self.assertIn('mail_card', store.public_card(mail))

    @patch('services.routing.estimate', return_value={'minutes': 48, 'metres': 51000})
    def test_trip_accepts_departure_and_crosses_midnight(self, estimate):
        a, b = [UserPlace.objects.create(user=self.user, name=n, confirmed=True) for n in ('A', 'B')]
        result = self.tool('estimate_trip', date='2027-01-02', origin_id=a.pk, destination_id=b.pk,
                           departure='23:45', mode='drive')
        self.assertTrue(result['success'], result)
        self.assertTrue(estimate.call_args.kwargs['depart'])
        self.assertEqual(result['data']['arrival'], '00:33')
        self.assertIn('2027-01-03', result['data']['arrive_at'])
