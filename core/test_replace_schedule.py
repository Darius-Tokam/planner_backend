from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from core.models import (AgentRun, Conversation, RecurringBlock, RecurringBlockException,
                         Reminder, ScheduledBlock, Task)
from core.test_agent_v2_gardes import HarnaisGardes, puces
from services.agent.tools import get_today_schedule, get_week_schedule, replace_schedule, schedule_task_at
from services.agent.tools.base import ToolResult
from services.agent_runtime import store
from services.agent_runtime.tools import execute_call, resume_interaction
from services.agent_v2 import outils, rendu
from services.agent_v2.reconciliation import reconcilier
from services.agent_v2.registre import Registre


def place(day, title, start='08:00', end='10:10', **kwargs):
    return dict(date=day.isoformat(), title=title, start_time=start, end_time=end, **kwargs)


def plan(*entries, mode='release'):
    return dict(placements=list(entries), on_conflict=mode)


class ReplacementTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('agenda-owner')
        self.user.profile.ai_consent_at = timezone.now()
        self.user.profile.save()
        self.day = timezone.localdate() + timedelta(days=3)
        self.run = AgentRun.objects.create(user=self.user, payload_hash='x',
            conversation=Conversation.objects.create(user=self.user, engine_version='v3'))
        self.a = self.reserve('A', '08:00', '09:00')
        self.b = self.reserve('B', '09:00', '10:00')
        self.params = plan(place(self.day, 'C'))

    def reserve(self, title, start, end, day=None, **kwargs):
        result = schedule_task_at.execute(self.user, **place(day or self.day, title, start, end, **kwargs))
        self.assertTrue(result.success, result.message)
        return result.data['scheduled_block']['id']

    def propose(self, params=None):
        res = execute_call(self.run.pk, 'change', 'replace_schedule', params or self.params)
        self.assertEqual(res.get('kind'), 'confirmation', res)
        return res

    def answer(self, question, approved=True):
        store.answer(self.user, question['interaction_id'], {'approved': approved})
        return resume_interaction(question['interaction_id'])

    def unchanged(self):
        self.assertEqual(list(ScheduledBlock.objects.order_by('pk').values_list('pk', flat=True)), [self.a, self.b])
        self.assertFalse(Task.objects.filter(user=self.user, title='C').exists())

    def test_grouped_confirm_and_replay(self):
        adjacent = self.reserve('D', '10:10', '10:30')
        q = self.propose()
        self.assertEqual({t['id'] for t in q['question']['targets']}, {self.a, self.b})
        self.assertEqual(ScheduledBlock.objects.count(), 3)
        result = self.answer(q)
        self.assertEqual(result['receipt']['statut'], 'confirme', result)
        self.assertEqual(resume_interaction(q['interaction_id']), result)
        self.assertEqual(ScheduledBlock.objects.count(), 2)
        self.assertTrue(ScheduledBlock.objects.filter(pk=adjacent).exists())
        self.assertEqual(Task.objects.filter(completed=False).count(), 4)

    def test_suggested_shifts_are_editable_and_preserve_duration(self):
        q = self.propose()
        card = q['question']['schedule_plan']
        self.assertEqual([s['start'] for s in card['suggestions']], ['10:10', '11:10'])
        with self.assertRaises(store.InvalidAnswer):
            store.answer(self.user, q['interaction_id'], {'approved': True, 'shifts': ['08:30', '12:00']})
        store.answer(self.user, q['interaction_id'], {'approved': True, 'shifts': ['10:15', '11:30']})
        result = resume_interaction(q['interaction_id'])
        self.assertEqual(result['receipt']['statut'], 'confirme', result)
        self.assertEqual(ScheduledBlock.objects.get(pk=self.a).start_time, time(10, 15))
        self.assertEqual(ScheduledBlock.objects.get(pk=self.b).end_time, time(12, 30))
        self.assertEqual(ScheduledBlock.objects.count(), 3)

    def test_another_appointment_taken_after_preview_aborts_shift(self):
        q = self.propose()
        self.reserve('D', '11:00', '12:00')
        store.answer(self.user, q['interaction_id'], {'approved': True, 'shifts': ['10:10', '11:10']})
        self.assertFalse(resume_interaction(q['interaction_id'])['success'])
        self.assertEqual(ScheduledBlock.objects.get(pk=self.a).start_time, time(8))
        self.assertFalse(Task.objects.filter(title='C').exists())

    def test_refusal_and_forged_approval(self):
        forged = execute_call(self.run.pk, 'bad', 'replace_schedule', dict(self.params, _approved_fingerprint='x'))
        self.assertEqual(forged['cause'], 'invalid_arguments')
        self.assertFalse(replace_schedule.execute(self.user, **self.params).success)
        self.assertEqual(self.answer(self.propose(), False)['cause'], 'user_declined')
        self.unchanged()

    def test_changed_and_new_targets_invalidate_consent(self):
        q = self.propose()
        self.reserve('Late', '10:00', '10:10')
        self.assertEqual(self.answer(q)['cause'], 'target_changed')
        self.assertEqual(ScheduledBlock.objects.count(), 3)

    def test_late_failure_rolls_back_even_first_placement(self):
        q = self.propose(plan(place(self.day, 'C'), place(self.day, 'D', '12:00', '13:00')))
        real = schedule_task_at.place
        def second_fails(user, kwargs, **options):
            if kwargs['title'] == 'D':
                return ToolResult(False, cause='failed', message='Erreur')
            return real(user, kwargs, **options)
        with patch.object(schedule_task_at, 'place', side_effect=second_fails):
            self.assertFalse(self.answer(q)['success'])
        self.unchanged()

    def test_missing_receipt_rolls_back(self):
        q = self.propose()
        with patch('services.agent_v2.reconciliation.batch_checks', return_value=[]):
            self.assertEqual(self.answer(q)['cause'], 'verification_failed')
        self.unchanged()

    def test_swap_retains_identities(self):
        q = self.propose(plan(place(self.day, 'B', '08:00', '09:00', scheduled_block_id=self.b),
                              place(self.day, 'A', '09:00', '10:00', scheduled_block_id=self.a), mode='keep'))
        self.assertEqual(self.answer(q)['receipt']['statut'], 'confirme')
        self.assertEqual(ScheduledBlock.objects.get(pk=self.a).start_time, time(9))
        self.assertEqual(ScheduledBlock.objects.get(pk=self.b).start_time, time(8))

    def test_move_conflicts_to_other_times_together(self):
        q = self.propose(plan(place(self.day, 'C'),
            place(self.day, 'B', '12:00', '13:00', scheduled_block_id=self.b),
            place(self.day, 'A', '13:00', '14:00', scheduled_block_id=self.a), mode='keep'))
        self.assertTrue(self.answer(q)['success'])
        self.assertEqual(ScheduledBlock.objects.get(pk=self.b).start_time, time(12))
        self.assertEqual(ScheduledBlock.objects.count(), 3)

    def test_mixed_series_exceptions_only(self):
        recurring = RecurringBlock.objects.create(user=self.user, day_of_week=self.day.weekday(),
            start_time=time(10), end_time=time(11), flexibility='fixed', title='Class', block_type='course')
        q = self.propose()
        self.assertEqual(len(q['question']['targets']), 3)
        self.assertEqual(self.answer(q)['receipt']['statut'], 'confirme')
        self.assertTrue(RecurringBlockException.objects.filter(recurring_block=recurring, date=self.day).exists())
        self.assertTrue(RecurringBlock.objects.filter(pk=recurring.pk, active=True).exists())

    def test_trip_margins_are_seen_and_rechecked(self):
        from core.models import UserPlace
        place_row = UserPlace.objects.create(user=self.user, name='Bureau', travel_minutes=20)
        Task.objects.filter(title='B').update(place=place_row)
        self.user.profile.prep_time_minutes = 5
        self.user.profile.safety_margin_minutes = 5
        self.user.profile.save()
        data = get_today_schedule.execute(self.user, date=self.day.isoformat()).data
        view = rendu._lecture_journee(data, self.day)
        self.assertIn("Trajet aller · B (lieu)", view)
        self.assertIn("Trajet retour · B (lieu)", view)
        self.assertIn("Préparation · B (profil)", view)
        self.assertIn("Marge de sécurité · B (profil)", view)
        with self.assertRaisesRegex(replace_schedule.InvalidPlan, 'transport du lieu'):
            replace_schedule.prepare(self.user, plan(place(self.day, 'X', '10:00', '10:12')))
        q = self.propose()
        suggestions = q['question']['schedule_plan']['suggestions']
        self.assertEqual(len(suggestions[1]['buffers']), 4)
        self.assertEqual(suggestions[0]['start'], '10:10')
        self.assertEqual(suggestions[1]['start'], '11:40')
        starts = [s['start'] for s in suggestions]
        with self.assertRaises(store.InvalidAnswer):
            store.answer(self.user, q['interaction_id'], {'approved': True, 'shifts': ['11:00', '11:45']})
        place_row.travel_minutes = 25
        place_row.save()
        store.answer(self.user, q['interaction_id'], {'approved': True, 'shifts': starts})
        self.assertEqual(resume_interaction(q['interaction_id'])['cause'], 'target_changed')
        self.unchanged()

    def test_shift_only_one_occurrence_and_show_profile_travel(self):
        from core.models import RecurringBlockOverride
        self.user.profile.use_fixed_transport = True
        self.user.profile.transport_time_minutes = 10
        self.user.profile.save()
        block = RecurringBlock.objects.create(user=self.user, day_of_week=self.day.weekday(),
            start_time=time(10, 20), end_time=time(11, 20), flexibility='fixed', title='Cours', block_type='course')
        q = self.propose(plan(place(self.day, 'C', '08:00', '10:30')))
        rows = q['question']['schedule_plan']['suggestions']
        self.assertEqual(rows[-1]['buffers'][0]['policy'], 'profile_transport')
        store.answer(self.user, q['interaction_id'], {'approved': True, 'shifts': [row['start'] for row in rows]})
        result = resume_interaction(q['interaction_id'])
        self.assertEqual(result['receipt']['statut'], 'confirme', result)
        self.assertTrue(RecurringBlockOverride.objects.filter(recurring_block=block, date=self.day).exists())
        self.assertFalse(RecurringBlockException.objects.filter(recurring_block=block).exists())

    def test_overnight_from_previous_day_is_one_target(self):
        head = self.reserve('Night', '23:00', '01:00', self.day - timedelta(days=1))
        q = self.propose(plan(place(self.day, 'Train', '00:15', '02:00')))
        self.assertEqual([t['id'] for t in q['question']['targets']], [head])
        self.assertTrue(self.answer(q)['success'])
        self.assertFalse(ScheduledBlock.objects.filter(task__title='Night').exists())
        self.assertTrue(Task.objects.filter(title='Night').exists())

    def test_no_user_crossover_or_overlapping_destinations(self):
        other = User.objects.create_user('other')
        task = Task.objects.create(user=other, title='C')
        for args in [plan(place(self.day, 'C', task_id=task.pk)),
                     plan(place(self.day, 'C'), place(self.day, 'D')),
                     plan(place(self.day, 'C'), mode='keep')]:
            with self.assertRaises(replace_schedule.InvalidPlan):
                replace_schedule.prepare(self.user, args)
        self.unchanged()

    def test_deadline_alarm_and_reminder_are_not_occupancy(self):
        stamp = timezone.make_aware(datetime.combine(self.day, time(17)))
        before = get_today_schedule.execute(self.user, date=self.day.isoformat()).data
        task = Task.objects.create(user=self.user, title='Courses', deadline=stamp, alert_at=stamp)
        Reminder.objects.create(user=self.user, title='Appel', due_at=stamp)
        tomorrow = stamp + timedelta(days=1)
        Task.objects.create(user=self.user, title='Payer', deadline=tomorrow, alert_at=stamp)
        Task.objects.create(user=self.user, title='Fini', deadline=stamp, completed=True)
        daily = get_today_schedule.execute(self.user, date=self.day.isoformat()).data
        self.assertEqual(daily['free_slots'], before['free_slots'])
        self.assertEqual(daily['blocks'], before['blocks'])
        self.assertEqual(len(daily['agenda']), 3)
        self.assertIn(dict(type='task', title='Courses', task_id=task.pk,
                           deadline='17:00', alert_at='17:00'), daily['agenda'])
        self.assertIn('Courses', rendu._lecture_journee(daily, self.day))
        weekly = get_week_schedule.execute(self.user, start_date=self.day.isoformat()).data
        self.assertEqual(weekly['days'][0]['agenda'], daily['agenda'])
        self.assertIn('Appel', rendu._lecture_semaine(weekly, self.day))


class LegacyReplacementTests(HarnaisGardes, TransactionTestCase):
    def request(self):
        day = timezone.localdate() + timedelta(days=1)
        for name, start, end in [('A', '08:00', '09:00'), ('B', '09:00', '10:00')]:
            self.assertTrue(schedule_task_at.execute(self.user, **place(day, name, start, end)).success)
        action = self.premier_tour('Remplace', 'replace_schedule', **plan(place(day, 'C')))
        demand = action.donnees['demande']
        self.assertIn('« A »', demand['cible']['question'])
        self.assertIn('« B »', demand['cible']['question'])
        self.assertEqual(ScheduledBlock.objects.count(), 2)
        return puces(demand)

    def apply(self, demand, reply='Oui, je confirme.'):
        self.attendre([demand], reply)
        registry = Registre()
        outils.appliquer_choix_en_attente(self.user, registry, reply, 'u:2')
        reconcilier(self.user, registry)
        return registry

    def test_confirmation(self):
        registry = self.apply(self.request())
        self.assertEqual(registry.actions[-1].recu['statut'], 'confirme')
        self.assertEqual(ScheduledBlock.objects.get().task.title, 'C')
        self.assertEqual(Task.objects.count(), 3)

    def test_shift_in_legacy_chat(self):
        demand = self.request()
        text = 'Décale et confirme.'
        self.attendre([demand], text)
        registry = Registre()
        outils.appliquer_choix_en_attente(self.user, registry, text, 'u:2',
            tap={'demande': demand['cle'], 'option': 'confirmer', 'shifts': ['10:10', '11:10']})
        reconcilier(self.user, registry)
        self.assertEqual(registry.actions[-1].recu['statut'], 'confirme')
        self.assertEqual(ScheduledBlock.objects.get(task__title='A').start_time, time(10, 10))
        self.assertEqual(ScheduledBlock.objects.count(), 3)

    def test_stale(self):
        demand = self.request()
        Task.objects.filter(title='B').update(title='B2')
        self.apply(demand)
        self.assertEqual(ScheduledBlock.objects.count(), 2)
        self.assertFalse(Task.objects.filter(user=self.user, title='C').exists())

    def test_refusal(self):
        self.apply(self.request(), 'Non, ne change rien.')
        self.assertEqual(ScheduledBlock.objects.count(), 2)
