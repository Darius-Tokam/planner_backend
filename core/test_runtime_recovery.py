"""Contract regressions for V3, across independent tool families."""
import json
import os
from unittest.mock import Mock, patch
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from pydantic_ai import DeferredToolRequests
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from core.models import Conversation, Task, UserPlace
from services.agent_runtime import progress, store
from services.agent_runtime.admission import admit
from services.agent_runtime.engine import Dependencies, build_agent
from services.agent_runtime.tools import execute_call, recheck_read, resume_interaction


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

    def test_provider_exception_returns_evidence_then_model_selects_different_tool(self):
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not results:
                yield {0: DeltaToolCall(name='get_weather', tool_call_id='one', json_args='{"city":"A"}')}
            elif len(results) == 1:
                self.assertEqual(results[0]['cause'], 'provider_error')
                self.assertEqual(results[0]['outcome'], 'unavailable')
                self.assertEqual(results[0]['access'], 'read')
                self.assertTrue(results[0]['observed_at'])
                self.assertNotIn('secret', str(results))
                self.assertTrue(info.allow_text_output)
                yield {0: DeltaToolCall(name='list_tasks', tool_call_id='two', json_args='{}')}
            else:
                self.assertEqual(results[-1]['outcome'], 'empty')
                yield 'Résultat indépendant.'
        with patch('services.agent_runtime.weather.execute', side_effect=RuntimeError('secret')):
            self.assertEqual(self.agent(stream).output, 'Résultat indépendant.')
        self.assertEqual(self.run.operations.count(), 2)

    def test_every_tool_records_scope_and_time_without_adding_them_to_public_card(self):
        from services.agent_runtime import catalog, policy
        from services.agent_runtime.engine import compact_result
        for name in set(catalog.TOOL_MAP) - policy.EXCLUDED:
            with self.subTest(name=name):
                result = store.commit_operation(self.run.pk, 'call-' + name, name, {},
                    lambda: {'success': False, 'cause': 'service_error', 'data': {'large': 'x' * 17000}})
                shown = compact_result(result)
                self.assertEqual(shown['access'], 'effect' if name in policy.EFFECTS else 'read')
                self.assertTrue(shown['observed_at'])
                self.assertEqual(shown['cause'], 'service_error')
                self.assertTrue(shown['data']['truncated'])
                self.assertNotIn('large', str(store.public_card(result)))

    def test_oversize_last_turn_retains_failures_but_not_contents(self):
        from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, UserPromptPart
        self.run.status = 'completed'
        self.run.messages = json.loads(ModelMessagesTypeAdapter.dump_json([
            ModelRequest(parts=[UserPromptPart(content='x' * 50000)])]))
        self.run.save(update_fields=['messages', 'status'])
        store.commit_operation(self.run.pk, 'read', 'list_tasks', {'text': 'private'},
            lambda: {'success': False, 'cause': 'provider_error', 'data': {'text': 'private'}})
        turn = admit(self.user, self.run.conversation_id, uuid4(), 'Vérifie.', 'followup')
        facts = turn.context['last_observations']
        self.assertEqual(facts[0]['tool'], 'list_tasks')
        self.assertFalse(facts[0]['success'])
        self.assertEqual(facts[0]['outcome'], 'unavailable')
        self.assertNotIn('private', json.dumps(facts))

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_PHOTON_URL='https://geo.example.test',
                PLANNER_OSRM_DRIVE_URL='https://routes.example.test')
    @patch('services.routing.estimate')
    @patch('services.routing.photon_search')
    def test_no_automatic_homonym_selection_and_no_coordinates_in_candidates(self, lookup, estimate):
        from services.agent_runtime.capabilities import snapshot
        flags = snapshot(self.user)
        self.assertFalse(flags['profile_address_lookup'])
        self.assertTrue(flags['place_lookup'])
        district = dict(name='Nord', label='Nord, Ville, Québec', city=False, municipality='Ville',
                        region='Québec', kind='district', latitude=48.4, longitude=-71.2)
        other = dict(name='Nord', label='Nord', city=False, kind='other', latitude=50.3, longitude=-71.)
        end = dict(name='Sud', label='Sud', city=True, latitude=46., longitude=-70.)
        args = dict(origin_query='Nord', destination_query='Sud', departure='15:00',
                    date='2027-01-06', time_source='Essai')
        lookup.return_value = [other, district]
        result = self.tool('estimate_trip', **args)
        self.assertEqual(result['cause'], 'ambiguous_place')
        self.assertEqual(result['data']['field'], 'origin_query')
        options = self.tool('lookup_places', query='Nord')
        self.assertTrue(store.public_card(options)['osm'])
        self.assertNotIn('latitude', json.dumps(options))
        self.assertNotIn('longitude', json.dumps(result))
        selected = options['data']['candidates'][1]
        self.assertEqual(selected['municipality'], 'Ville')
        self.assertEqual(selected['kind'], 'district')
        args.update(origin_ref=selected['ref'])
        lookup.return_value = [other]
        stale = self.tool('estimate_trip', **args)
        self.assertEqual(stale['cause'], 'ambiguous_place')
        estimate.assert_not_called()
        lookup.side_effect = [[district, other], [end]]
        estimate.return_value = dict(minutes=25, metres=25000, traffic=False)
        route = self.tool('estimate_trip', **args)
        self.assertTrue(route['success'], route)
        self.assertEqual(estimate.call_args.args[0].latitude, district['latitude'])
        self.assertEqual(route['data']['arrival'], '15:25')
        self.assertFalse(self.user.places.exists())

    def test_unverified_external_reference_never_replaces_owned_place(self):
        args = dict(date='2027-01-02', origin_id=1, destination_id=2, origin_ref='f'*16, departure='12:00')
        self.assertEqual(self.tool('estimate_trip', **args)['cause'], 'invalid_arguments')

    def test_recheck_observes_new_data_and_replay_preserves_the_original_check(self):
        original = self.tool('list_tasks')
        self.assertEqual(original['outcome'], 'empty')
        Task.objects.create(user=self.user, title='Documenter')
        observed = recheck_read(self.run.pk, 'new', original['operation_id'])
        self.assertNotEqual(observed['operation_id'], original['operation_id'])
        self.assertEqual(len(observed['data']['tasks']), 1)
        Task.objects.create(user=self.user, title='Réviser')
        self.assertEqual(recheck_read(self.run.pk, 'new', original['operation_id']), observed)
        self.assertEqual(self.run.operations.count(), 2)

    def test_recheck_forbids_changes_other_chats_and_withdrawn_consent(self):
        from services.agent_runtime.policy import EFFECTS
        for name in EFFECTS:
            original = store.commit_operation(self.run.pk, str(uuid4()), name, {}, lambda: {'success': False})
            check = recheck_read(self.run.pk, str(uuid4()), original['operation_id'])
            self.assertEqual(check['cause'], 'not_a_read', name)
        read = self.tool('list_tasks')
        for owner in (self.user, get_user_model().objects.create_user('elsewhere')):
            other = Conversation.objects.create(user=owner)
            later = admit(owner, other.pk, uuid4(), 'Vérifie', 'follow')
            check = recheck_read(later.pk, 'bad', read['operation_id'])
            self.assertEqual(check['cause'], 'result_not_found')
            self.assertFalse(later.operations.exists())
        self.user.profile.ai_consent_at = None
        self.user.profile.save()
        self.assertEqual(recheck_read(self.run.pk, 'withdrawn', read['operation_id'])['cause'], 'ai_consent_required')

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_PHOTON_URL='https://geo.example.test',
                PLANNER_OSRM_DRIVE_URL='https://routes.example.test')
    @patch('services.agent_runtime.trip.execute')
    def test_model_can_recheck_validated_parameters_in_a_later_turn(self, execute):
        from services.agent.tools.base import ToolResult
        execute.return_value = ToolResult(True, data={'minutes': 42})
        args = dict(origin_query='A1', destination_query='B2', departure='15:00',
                    date='2027-01-06', time_source='Essai', city_centres=['destination'])
        first = self.tool('estimate_trip', **args)
        self.run.status = 'completed'
        self.run.save(update_fields=['status'])
        self.run = admit(self.user, self.run.conversation_id, uuid4(), 'Vérifie', 'check')
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not results:
                yield {0: DeltaToolCall(name='verify_read', tool_call_id='verify',
                    json_args=json.dumps({'operation_id': first['operation_id']}))}
            else:
                self.assertEqual(results[-1]['data']['minutes'], 42)
                yield 'Vérifié.'
        self.agent(stream)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(execute.call_args_list[0].kwargs, execute.call_args_list[1].kwargs)
        self.assertEqual(self.run.operations.get().arguments, args)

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

    def test_rejected_call_can_end_with_an_explanation_without_forced_tool_choice(self):
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not results:
                yield {0: DeltaToolCall(name='create_task', tool_call_id='bad', json_args='{"bad":"x"}')}
                return
            self.assertTrue(info.allow_text_output)
            self.assertFalse(results[-1]['repair']['executed'])
            self.assertNotIn('operation_id', results[-1])
            yield 'Aucune modification.'
        self.assertEqual(self.agent(stream).output, 'Aucune modification.')
        self.assertFalse(self.run.operations.exists())
        self.assertTrue(self.run.events.filter(kind='text').exists())

    def test_model_can_repair_without_replaying_success(self):
        async def stream(messages, info):
            results = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not results:
                yield {0: DeltaToolCall(name='create_task', tool_call_id='ok', json_args='{"title":"Lire"}')}
            elif len(results) == 1:
                yield {0: DeltaToolCall(name='create_goal', tool_call_id='bad', json_args='{"titre":"Projet"}')}
            elif len(results) == 2:
                self.assertTrue(info.allow_text_output)
                self.assertIn('title', results[-1]['data']['allowed_fields'])
                self.assertIn('create_task', [t.name for t in info.function_tools])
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
                self.assertTrue(info.allow_text_output)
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
        self.run.prompt = 'Pars à 23:45.'
        self.run.save(update_fields=['prompt'])
        a, b = [UserPlace.objects.create(user=self.user, name=n, confirmed=True) for n in ('A', 'B')]
        result = self.tool('estimate_trip', date='2027-01-02', origin_id=a.pk, destination_id=b.pk,
                           departure='23:45', mode='drive')
        self.assertTrue(result['success'], result)
        self.assertTrue(estimate.call_args.kwargs['depart'])
        self.assertEqual(result['data']['arrival'], '00:33')
        self.assertIn('2027-01-03', result['data']['arrive_at'])
        self.assertEqual(result['data']['time_scope'], 'travel_only')
        self.assertNotIn('preparation_minutes', result['data'])
        self.assertNotIn('safety_margin_minutes', result['data'])

    @patch('services.routing.estimate', return_value={'minutes': 93, 'metres': 98000})
    def test_arrival_constraint_only_returns_actual_travel_interval(self, estimate):
        self.run.prompt = 'Arriver à 00:45.'
        self.run.save(update_fields=['prompt'])
        profile = self.user.profile
        profile.prep_time_minutes, profile.safety_margin_minutes = 25, 12
        profile.save()
        a, b = [UserPlace.objects.create(user=self.user, name=n, confirmed=True) for n in ('A', 'B')]
        result = self.tool('estimate_trip', date='2027-01-02', origin_id=a.pk, destination_id=b.pk,
                           arrival='00:45', mode='drive')
        self.assertTrue(result['success'], result)
        self.assertFalse(estimate.call_args.kwargs['depart'])
        data = result['data']
        self.assertEqual(data['time_scope'], 'travel_only')
        self.assertEqual(data['leave_at'][:16], '2027-01-01T23:12')
        self.assertEqual(data['arrive_at'][:16], '2027-01-02T00:45')
        self.assertNotIn('preparation_minutes', data)
        self.assertNotIn('safety_margin_minutes', data)
        self.assertEqual(store.public_card(result)['trip']['leave_at'], data['leave_at'])

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_PHOTON_URL='http://photon.railway.internal:2322')
    @patch('services.routing.requests.get')
    def test_geocoder_retries_one_slow_read_but_not_other_errors(self, get):
        import requests
        from services import routing
        empty = Mock(status_code=200, json=Mock(return_value={'features': []}))
        get.side_effect = [requests.ReadTimeout(), empty]
        self.assertEqual(routing.photon_search('Ville'), [])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].args, get.call_args_list[1].args)
        self.assertEqual(get.call_args_list[0].kwargs['params'], get.call_args_list[1].kwargs['params'])
        get.reset_mock()
        get.side_effect = requests.ReadTimeout()
        self.assertIsNone(routing.photon_search('Ville'))
        self.assertEqual(get.call_count, 2)
        get.reset_mock()
        get.side_effect = [Mock(status_code=429)]
        self.assertIsNone(routing.photon_search('Ville'))
        self.assertEqual(get.call_count, 1)

    @override_settings(DEBUG=False)
    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_PHOTON_URL='https://photon.komoot.io',
                PLANNER_OSRM_DRIVE_URL='https://router.project-osrm.org')
    def test_public_demo_hosts_are_not_production_fallbacks(self):
        from services import routing
        for mode in ('osm', 'osrm-test'):
            with patch.dict(os.environ, PLANNER_ROUTING=mode):
                self.assertIsNone(routing.photon_url())
                self.assertIsNone(routing.osrm_url('drive'))

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_PHOTON_URL='https://geo.example.test',
                PLANNER_OSRM_DRIVE_URL='https://routes.example.test', PLANNER_OSRM_WALK_URL='')
    @patch('services.routing.requests.get')
    def test_departure_form_then_real_adapter_without_persisting_a_place(self, get):
        from services.agent_runtime.capabilities import snapshot, available
        flags = snapshot(self.user)
        self.assertTrue(available('estimate_trip', flags))
        self.assertFalse(flags['confirmed_places'])
        self.assertFalse(flags['route_walk'])
        args = dict(date='2027-01-02', origin_query='Saguenay', destination_query='Drummondville',
                    departure='16:00', city_centres=['destination'])
        self.assertFalse(self.tool('estimate_trip', **args)['repair']['executed'])
        self.assertFalse(self.tool('estimate_trip', **args, time_source='16 h')['repair']['executed'])
        self.assertFalse(self.run.operations.exists())
        get.assert_not_called()
        fields = [dict(type='time', id=name, label=name) for name in ('departure', 'arrival')]
        def ask(fields):
            return self.tool('ask_question_custom', kind='form', question='Tu pars quand ?',
                             fields=fields, target_tool='estimate_trip')
        self.assertEqual(ask(fields)['cause'], 'invalid_arguments')
        question = ask(fields[:1])
        store.answer(self.user, question['interaction_id'], {'fields': {'departure': '16:00'}})
        self.assertEqual(resume_interaction(question['interaction_id'])['data']['arguments'], {'departure': '16:00'})
        self.assertFalse(self.tool('estimate_trip', **{**args, 'departure': '09:00'})['repair']['executed'])
        def response(payload):
            return Mock(status_code=200, json=Mock(return_value=payload))
        def feature(name, x, y, kind='city'):
            return {'properties': {'name': name, 'type': kind, 'countrycode': 'CA', 'state': 'Québec'},
                    'geometry': {'type': 'Point', 'coordinates': [x, y]}}
        get.side_effect = [
            response({'features': [feature('Saguenay', -71.07, 48.41)]}),
            response({'features': [feature('Drummondville', -72.48, 45.88, 'house'),
                                   feature('Drummondville', -72.50, 45.89)]}),
            response({'code': 'Ok', 'routes': [{'duration': 16660, 'distance': 355879}]})]
        result = execute_call(self.run.pk, 'public', 'estimate_trip', args)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['data']['arrival'], '20:38')
        self.assertEqual(result['data']['city_centres'], ['origin', 'destination'])
        self.assertEqual(result['data']['metres'], 355879)
        self.assertFalse(result['data']['traffic'])
        self.assertEqual(get.call_args_list[1].kwargs['params']['layer'], 'city')
        self.assertNotIn('layer', get.call_args_list[0].kwargs['params'])
        self.assertEqual(get.call_args.kwargs['params']['radiuses'], '1000;1000')
        self.assertIn('routes.example.test/route/v1/driving/-71.0700000,48.4100000;-72.5000000,45.8900000',
                      get.call_args.args[0])
        self.assertTrue(store.public_card(result)['osm'])
        saved = store.history_metadata(self.run)['runtime_receipts'][result['operation_id']]
        self.assertTrue(saved['osm'])
        self.assertEqual(saved['trip'], store.public_card(result)['trip'])
        self.assertEqual(saved['trip']['minutes'], 278)
        self.assertEqual(saved['trip']['metres'], 355879)
        self.assertNotIn('Saguenay', json.dumps(saved))
        self.assertNotIn('Drummondville', json.dumps(saved))
        self.assertNotIn('latitude', json.dumps(result))
        self.assertFalse(self.user.places.exists())
        self.assertEqual(execute_call(self.run.pk, 'public', 'estimate_trip', args), result)
        self.assertEqual(get.call_count, 3)

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_OSRM_DRIVE_URL='http://osrm.railway.internal:5000')
    @patch('services.routing.requests.get')
    def test_never_snap_out_of_region_endpoint_to_a_remote_road(self, get):
        from services import routing
        get.return_value = Mock(status_code=400, json=Mock(return_value={'code': 'NoSegment'}))
        origin, destination = (-71.07, 48.41), (-123.12, 49.28)
        self.assertIsNone(routing._road(origin, destination, 'drive', timezone.now(), True))
        get.return_value = Mock(status_code=200, json=Mock(return_value={
            'code': 'Ok', 'routes': [{'duration': 10, 'distance': 200}],
            'waypoints': [{'distance': 13}, {'distance': 2500000}]}))
        self.assertIsNone(routing._road(origin, destination, 'drive', timezone.now(), True))

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_OSRM_DRIVE_URL='https://routes.example.test')
    @patch('services.routing.estimate')
    @patch('services.routing.photon_search')
    def test_ambiguous_absent_or_offline_locations_do_not_produce_a_duration(self, lookup, estimate):
        self.run.prompt = 'Je dois arriver à midi.'
        self.run.save(update_fields=['prompt'])
        args = dict(date='2027-01-02', origin_query='Ville', destination_query='Centre',
                    arrival='12:00', time_source='midi')
        lookup.return_value = [dict(name=x, label=x, city=False) for x in ('A', 'B')]
        result = self.tool('estimate_trip', **args)
        self.assertEqual(result['cause'], 'ambiguous_place')
        self.assertEqual(result['data']['choices'], ['A', 'B'])
        lookup.return_value = []
        self.assertEqual(self.tool('estimate_trip', **args)['outcome'], 'empty')
        lookup.return_value = None
        self.assertEqual(self.tool('estimate_trip', **args)['outcome'], 'unavailable')
        estimate.assert_not_called()

    @patch.dict(os.environ, PLANNER_ROUTING='osm', PLANNER_OSRM_DRIVE_URL='https://routes.example.test')
    @patch('services.routing.estimate', return_value={'minutes': 278, 'metres': 355879, 'traffic': False})
    @patch('services.routing.photon_search')
    def test_arrival_deadline_computes_the_previous_day_with_no_reservation(self, lookup, estimate):
        self.run.prompt = 'Arriver demain à 2 h.'
        self.run.save(update_fields=['prompt'])
        lookup.side_effect = [[dict(name=n, label=n, city=True, longitude=x, latitude=48.4)]
                              for n, x in [('Ville 1', -71.07), ('Ville 2', -72.50)]]
        result = self.tool('estimate_trip', date='2027-01-02', origin_query='Ville 1', destination_query='Ville 2',
                           arrival='02:00', time_source='à 2 h')
        self.assertTrue(result['success'], result)
        self.assertFalse(estimate.call_args.kwargs['depart'])
        self.assertTrue(result['data']['leave_at'].startswith('2027-01-01T21:22'))
        self.assertEqual(result['data']['arrival'], '02:00')
        self.assertFalse(self.run.operations.exclude(tool='estimate_trip').exists())
