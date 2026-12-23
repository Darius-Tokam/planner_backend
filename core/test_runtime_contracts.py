"""Cross-tool invariants in the v3 execution path, including replay and deferral."""
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from core.models import (AgentRun, Conversation, RecurringBlock, RecurringBlockException,
                         ScheduledBlock, Task, Reminder, Goal)
from services.agent_runtime import store
from services.agent_runtime.engine import compact_result
from services.agent_runtime.tools import execute_call, resume_interaction


class RuntimeContracts(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('owner')
        self.user.profile.ai_consent_at = timezone.now()
        self.user.profile.transport_time_minutes = 0
        self.user.profile.save()
        conv = Conversation.objects.create(user=self.user, engine_version='v3')
        self.run = AgentRun.objects.create(user=self.user, conversation=conv, payload_hash='x')
        self.seq = 0
        self.day = timezone.localdate() + timedelta(days=10)
        self.d = self.day.isoformat()

    def call(self, name, **kwargs):
        self.seq += 1
        return execute_call(self.run.pk, str(self.seq), name, kwargs)

    def approve(self, waiting):
        self.assertEqual(waiting.get('status'), 'waiting', waiting)
        store.answer(self.user, waiting['interaction_id'], {'approved': True})
        return resume_interaction(waiting['interaction_id'])

    def place(self, start, end, day=None, **kwargs):
        return self.call('schedule_task_at', title='Groupe', date=day or self.d,
                         start_time=start, end_time=end, **kwargs)

    def test_independent_midnight_and_namesakes(self):
        other = self.place('00:00', '02:00', (self.day + timedelta(days=1)).isoformat())
        first = self.place('09:00', '10:00')
        second = self.place('14:00', '15:00')
        self.assertEqual(ScheduledBlock.objects.count(), 3)
        self.assertFalse(self.call('cancel_scheduled_block', title='Grou', date=self.d)['success'])
        self.assertEqual(self.run.interactions.count(), 0)
        ident = first['data']['scheduled_block']['id']
        self.approve(self.call('cancel_scheduled_block', scheduled_block_id=ident, date=self.d))
        self.assertSetEqual(set(ScheduledBlock.objects.values_list('pk', flat=True)),
                            {x['data']['scheduled_block']['id'] for x in (other, second)})

    def test_explicit_task_survives_night_move_and_cancellation(self):
        t = Task.objects.create(user=self.user, title='Groupe')
        item = self.place('21:00', '03:00', task_id=t.pk)
        self.assertEqual(item['receipt']['statut'], 'confirme')
        pk = item['data']['scheduled_block']['id']
        self.assertEqual(t.scheduled_blocks.count(), 2)
        self.assertTrue(self.place('11:00', '12:00', scheduled_block_id=pk)['success'])
        self.assertEqual(t.scheduled_blocks.count(), 1)
        result = self.approve(self.call('cancel_scheduled_block', date=self.d, scheduled_block_id=pk))
        self.assertEqual(result['receipt']['statut'], 'confirme')
        self.assertTrue(Task.objects.filter(pk=t.pk).exists())
        self.assertFalse(t.scheduled_blocks.exists())

    def test_independent_edit_does_not_invalidate_clear(self):
        RecurringBlock.objects.create(user=self.user, title='Atelier', day_of_week=1,
                                     start_time='13:00', end_time='15:00')
        pending = self.call('clear_all_blocks')
        Task.objects.create(user=self.user, title='Hors calendrier')
        self.assertTrue(self.approve(pending)['success'])

    def test_conflicts_bind_only_their_decision(self):
        self.place('13:00', '15:00')
        conflict = self.place('14:00', '15:00')
        self.assertFalse(conflict['success'])
        self.assertTrue(self.call('create_task', title='Photocopies')['success'])
        self.assertEqual(self.place('16:00', '17:00')['cause'], 'decision_pending')
        wrong = self.call('ask_question_custom', kind='text', scope='goals', question='Quel objectif ?',
                          decision_ids=[conflict['operation_id']])
        self.assertEqual(wrong['cause'], 'invalid_decision')
        q = self.call('ask_question_custom', kind='text', question='Quel horaire ?',
                      decision_ids=[conflict['operation_id']])
        store.answer(self.user, q['interaction_id'], {'text': '16 h'})
        result = resume_interaction(q['interaction_id'])
        self.assertEqual(result['data']['decision_ids'], [conflict['operation_id']])
        self.assertTrue(self.place('16:00', '17:00')['success'])

    def test_series_list_and_date_precision(self):
        self.assertTrue(self.call('manage_recurrence', action='create', title='Trajet',
            kind='reminder', frequency='weekly', weekdays=[self.day.weekday()],
            start_date=self.d, due_time='08:30')['success'])
        res = self.call('list_recurrences')
        self.assertTrue(res['success'], res)
        self.assertEqual(res['data']['series'][0]['start_date'], self.d)
        res = self.call('manage_reminder', action='create', title='Sans heure', due_at=self.d)
        self.assertFalse(res['success'])
        self.assertFalse(Reminder.objects.filter(title='Sans heure').exists())
        self.call('create_task', title='Simple', deadline=' '+self.d+' ')
        self.assertIsNone(Task.objects.get(title='Simple').alert_at)

    def test_delete_fields_explicitly(self):
        self.call('create_task', title='Exposé', deadline=self.d+'T15:00')
        task = Task.objects.get()
        self.call('update_task', task_id=task.pk, priority=7)
        task.refresh_from_db()
        self.assertIsNotNone(task.deadline)
        self.call('update_task', task_id=task.pk, deadline=None, alert_at=None)
        task.refresh_from_db()
        self.assertIsNone(task.deadline)
        self.assertIsNone(task.alert_at)
        self.call('create_goal', title='Trimestre', goal_type='short_term', deadline=self.d)
        goal = Goal.objects.get()
        self.call('update_goal', goal_id=goal.pk, deadline=None)
        goal.refresh_from_db()
        self.assertIsNone(goal.deadline)

    def test_period_and_invalid_day(self):
        opts = dict(title='Cours', start_time='10:00', end_time='11:00', block_type='course')
        bad = self.call('create_block', days=['lundi', 'absurde'], **opts)
        self.assertFalse(bad['success'])
        self.assertFalse(RecurringBlock.objects.exists())
        for i in (0, 42):
            ok = self.call('create_block', days=[self.day.weekday()], **opts,
                start_date=(self.day + timedelta(days=i)).isoformat(),
                end_date=(self.day + timedelta(days=i+14)).isoformat())
            self.assertTrue(ok['success'], ok)
        miss = self.call('skip_block_occurrence', title='Cours',
                         date=(self.day + timedelta(days=28)).isoformat())
        self.assertFalse(miss.get('success'))
        self.assertFalse(RecurringBlockException.objects.exists())

    def test_rejection_releases_cost_reservation_without_faking_measurement(self):
        from core.models import AgentInvocation, BudgetJetonsJournalier
        from services.agent_runtime.model import start_attempt, finish_attempt
        inv = AgentInvocation.objects.create(run=self.run, number=0)
        att, trace, call = start_attempt(inv.pk, 'reject', 'planning', 'deepseek', 100, 50)
        finish_attempt(att.pk, trace, call, None, 40, rejected=True)
        ledger = BudgetJetonsJournalier.objects.get(user=self.user)
        self.assertEqual((ledger.jetons, ledger.jetons_reserves, ledger.jetons_mesures), (0, 0, 0))

    def test_partial_creation_and_history_keep_per_item_result(self):
        from services.agent_runtime.store import history_metadata
        first = dict(title='Atelier', block_type='course', start_time='11:00', end_time='12:00')
        self.call('create_block', days=[1], **first)
        result = self.call('create_block', days=[1, 4], **first)
        self.assertEqual(result['receipt']['statut'], 'partiel', result)
        card = history_metadata(self.run)['runtime_receipts'][result['operation_id']]
        self.assertEqual(card['receipt']['summary'], {'created': 1, 'skipped': 1})
        self.assertNotIn('data', card)

    def test_conditional_actions_need_own_verified_predecessors(self):
        failed = self.call('manage_reminder', action='create', title='Date seule', due_at=self.d)
        done = self.call('create_task', title='Préparer')
        for dep in (failed['operation_id'], '00000000-0000-0000-0000-000000000000'):
            result = self.call('create_task', title='Publier', depends_on=[dep])
            self.assertEqual(result['cause'], 'dependency_unverified')
        self.assertTrue(self.call('create_task', title='Publier', depends_on=[done['operation_id']])['success'])
        self.assertEqual(Task.objects.filter(title='Publier').count(), 1)

    def test_rejected_call_has_a_redacted_trace_only(self):
        args = {'task_id': 999999, 'title': 'Private'}
        for _ in range(2):
            result = execute_call(self.run.pk, 'same', 'update_task', args)
            self.assertEqual(result['cause'], 'target_not_found')
        self.assertEqual(self.run.events.get(kind='tool_rejected').data,
                         {'tool': 'update_task', 'cause': 'target_not_found'})
        self.assertFalse(self.run.operations.exists())

    def test_checking_twice_keeps_the_original_completion_time(self):
        task = Task.objects.create(user=self.user, title='Relire')
        self.call('complete_task', task_id=task.pk)
        task.refresh_from_db()
        at = task.completed_at
        self.assertEqual(self.call('complete_task', task_id=task.pk)['receipt']['statut'], 'sans_mutation')
        task.refresh_from_db()
        self.assertEqual(at, task.completed_at)

    def test_import_receipt_pages_keep_all_dates_and_the_missing_fields(self):
        from core.models import UploadedDocument
        from services.agent_runtime.engine import _read_result
        events = [{'name': f'Atelier {i}', 'date': (self.day + timedelta(days=i)).isoformat(),
                   'start_time': '11:00', 'end_time': '12:00'} for i in range(48)]
        events.append({'name': 'À compléter', 'date': self.d, 'start_time': '14:00'})
        doc = UploadedDocument.objects.create(user=self.user, file_name='calendrier.pdf', processed=True,
            extracted_data={'_runtime_extraction_only': True, 'events': events})
        result = self.call('import_document', document_id=doc.pk)
        self.assertEqual(ScheduledBlock.objects.filter(source_document=doc).count(), 48)
        small = compact_result(result)
        event = self.run.events.get(kind='tool_result')
        self.assertEqual(event.data, store.history_metadata(self.run)['runtime_receipts'][result['operation_id']])
        self.assertNotIn('data', event.data)
        self.assertEqual(small['receipt']['statut'], 'partiel')
        self.assertEqual(small['receipt']['summary'], {'created': 48, 'pending': 1, 'skipped': 0})
        page = _read_result(self.run.pk, result['operation_id'], ['dates'], 47, 1)
        self.assertEqual(page['data'][0]['titre'], 'Atelier 47')
        proof = _read_result(self.run.pk, result['operation_id'], ['postconditions'], 48, 1, 'receipt')
        self.assertEqual(len(proof['data']), 1)
        self.assertEqual(store.history_metadata(self.run)['runtime_receipts'][result['operation_id']]
                         ['receipt']['summary'], small['receipt']['summary'])

    def test_plan_uses_approved_solution_only_and_rechecks_relevant_data(self):
        from unittest.mock import patch
        from services.agent.tools import commun
        with patch.object(commun, 'solve_placement', wraps=commun.solve_placement) as solver:
            waiting = self.call('organize_day', date=self.d, apply=True)
            self.place('10:00', '11:00', (self.day + timedelta(days=20)).isoformat())
            self.assertTrue(self.approve(waiting)['success'])
            self.assertEqual(solver.call_count, 1)
            waiting = self.call('optimize_week', start_date=self.d, apply=True)
            self.place('12:00', '13:00')
            self.assertEqual(self.approve(waiting)['cause'], 'target_changed')
            self.assertEqual(solver.call_count, 8)

    def test_rename_does_not_resurrect_a_reminder(self):
        reminder = Reminder.objects.create(user=self.user, title='Ancien', due_at=timezone.now(),
                                           status='cancelled')
        result = self.call('manage_reminder', action='update', reminder_id=reminder.pk, title='Nouveau')
        self.assertEqual(result['receipt']['statut'], 'confirme')
        reminder.refresh_from_db()
        self.assertEqual((reminder.title, reminder.status), ('Nouveau', 'cancelled'))
        self.assertFalse(result.get('notification_activation_required'))

    def test_incomplete_analysis_never_widens_a_read(self):
        for name in ('list_blocks', 'detect_conflicts'):
            self.assertEqual(self.call(name, day_of_week='invalide')['cause'], 'invalid_days')
        result = self.call('check_feasibility', date=self.d, activities=[
            {'title': 'Valide', 'duration_minutes': 15}, {'title': 'Invalide', 'duration_minutes': 0}])
        self.assertFalse(result['success'])

    def test_tool_boundary_encodes_dates_and_rolls_back_invalid_values(self):
        result = store.commit_operation(self.run.pk, 'date', 'list_tasks', {},
            lambda: {'success': True, 'data': [{'date': self.day}]})
        self.assertEqual(result['data'][0]['date'], self.d)

        def invalid():
            Task.objects.create(user=self.user, title='Invalid')
            return {'success': True, 'data': object()}

        result = store.commit_operation(self.run.pk, 'bad', 'create_task', {}, invalid)
        self.assertEqual(result['cause'], 'invalid_tool_result')
        self.assertFalse(Task.objects.filter(title='Invalid').exists())

    def test_unverified_effect_cannot_be_repeated_by_changing_call_id(self):
        from unittest.mock import patch
        with patch('services.agent_runtime.tools.reconcilier'):
            first = self.call('create_task', title='Ne pas doubler')
        self.assertEqual(first['cause'], 'receipt_unverified')
        second = self.call('create_task', title='Ne pas doubler')
        self.assertEqual(second['operation_id'], first['operation_id'])
        self.assertEqual(Task.objects.filter(title='Ne pas doubler').count(), 1)

    def test_dependency_metadata_does_not_override_a_refusal(self):
        done = self.call('create_task', title='Cible')
        task = Task.objects.get()
        denied = self.call('delete_task', task_id=task.pk)
        store.answer(self.user, denied['interaction_id'], {'approved': False})
        retried = self.call('delete_task', task_id=task.pk, depends_on=[done['operation_id']])
        self.assertEqual(retried.get('cause'), 'user_declined')
        self.assertEqual(self.run.interactions.count(), 1)
        self.assertTrue(Task.objects.filter(pk=task.pk).exists())

    def test_travel_update_does_not_require_repeating_the_place(self):
        from core.models import UserPlace
        place = UserPlace.objects.create(user=self.user, name='Campus', travel_minutes=25)
        task = Task.objects.create(user=self.user, title='Réviser', place=place)
        change = self.call('update_task', task_id=task.pk, travel_minutes=0)
        place.refresh_from_db()
        self.assertEqual(place.travel_minutes, 0)
        self.assertEqual(change['receipt']['statut'], 'confirme')

    def test_shared_travel_is_shown_once_before_changing_multiple_tasks(self):
        from core.models import UserPlace
        place = UserPlace.objects.create(user=self.user, name='École', travel_minutes=15)
        first = Task.objects.create(user=self.user, title='Rapport', place=place)
        second = Task.objects.create(user=self.user, title='Étude', place=place)
        ask = self.call('update_task', task_id=first.pk, travel_minutes=5)
        place.refresh_from_db()
        self.assertEqual(place.travel_minutes, 15)
        self.assertIn(second.pk, [t['id'] for t in ask['question']['targets'] if t['model'] == 'Task'])
        self.assertTrue(self.approve(ask)['success'])
        place.refresh_from_db()
        self.assertEqual(place.travel_minutes, 5)

    def test_non_object_pages_are_not_decision_signals(self):
        from pydantic_ai.messages import ModelRequest, ToolReturnPart
        from services.agent_runtime.decision import pending_decisions
        for data in ([{'requires_user_decision': True}], {'requires_user_decision': True}, 'extrait', None):
            part = ToolReturnPart('read_tool_result', compact_result({'data': data}), 'page')
            self.assertEqual(pending_decisions([ModelRequest(parts=[part])]), {})

    def test_large_result_preserves_proof(self):
        res = compact_result(dict(operation_id='ref', success=True,
            receipt={'statut':'confirme', 'postconditions':[{'large':'x'*20000}]},
            data={'requires_user_decision':True}))
        self.assertTrue(res['requires_user_decision'])
        self.assertEqual(res['receipt']['statut'], 'confirme')
