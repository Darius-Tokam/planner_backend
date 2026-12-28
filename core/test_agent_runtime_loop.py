import asyncio
import json

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.utils import timezone
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.messages import ToolReturnPart, ModelMessagesTypeAdapter
from pydantic_ai.tools import DeferredToolResults
from pydantic_ai import DeferredToolRequests

from core.models import AgentEvent, AgentInteraction, AgentInvocation, AgentRun, Conversation, Task
from services.agent_runtime import store
from services.agent_runtime.engine import Dependencies, build_agent
from services.agent_runtime.tools import resume_interaction


class LoopTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('loop-owner')
        self.user.profile.ai_consent_at = timezone.now()
        self.user.profile.save()
        conv = Conversation.objects.create(user=self.user, engine_version='v3')
        self.run = AgentRun.objects.create(user=self.user, conversation=conv, payload_hash='x')
        self.invocation = AgentInvocation.objects.create(run=self.run, number=0)

    def deps(self):
        return Dependencies(str(self.run.pk), str(self.invocation.pk))

    def test_checklist_streams_with_first_read_without_authorizing_a_write(self):
        async def stream(messages, info):
            if any(isinstance(part, ToolReturnPart) for m in messages for part in m.parts):
                yield 'Voici ce que je propose.'
            else:
                yield {0: DeltaToolCall(name='plan_steps', tool_call_id='plan',
                                        json_args='{"tools":["list_tasks","delete_task"]}'),
                       1: DeltaToolCall(name='list_tasks', tool_call_id='read', json_args='{}')}
        result = async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)(
            'Propose un tri sans rien supprimer', deps=self.deps())
        self.assertIn('propose', result.output)
        self.assertEqual(list(self.run.operations.values_list('tool', flat=True)), ['list_tasks'])
        self.assertEqual(self.run.events.get(kind='plan').data['tools'], ['list_tasks', 'delete_task'])
        self.assertEqual(self.run.events.get(kind='tool_result').data['step']['state'], 'empty')

    def test_checked_options_allow_reporting_but_never_booking(self):
        from services.agent.tools import schedule_task_at
        from services.agent_runtime.decision import decision_pending, can_report_options
        from services.agent_runtime.tools import execute_call
        day = (timezone.localdate() + timezone.timedelta(days=3)).isoformat()
        args = dict(title='Appel', date=day, start_time='10:00', end_time='11:00')
        self.assertTrue(schedule_task_at.execute(self.user, **args).success)
        async def stream(messages, info):
            replies = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            n = len(replies)
            if n == 0:
                yield {0: DeltaToolCall(name='schedule_task_at', tool_call_id='conflict',
                                        json_args=json.dumps(dict(args, title='Réunion')))}
            elif n < 3:
                self.assertFalse(can_report_options(messages))
                yield {0: DeltaToolCall(name='find_free_slots', tool_call_id=f'read{n}',
                                        json_args=json.dumps(dict(date=day, min_duration_minutes=n*30)))}
            else:
                self.assertTrue(decision_pending(messages))
                self.assertTrue(can_report_options(messages))
                self.assertNotIn('schedule_task_at', [t.name for t in info.function_tools])
                yield 'Voici les autres horaires possibles.'
        result = async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Propose', deps=self.deps())
        self.assertIn('horaires', result.output)
        denied = execute_call(self.run.pk, 'extra', 'schedule_task_at',
                              dict(args, start_time='12:00', end_time='13:00'))
        self.assertEqual(denied['cause'], 'decision_pending')

    def test_language_instruction_survives_tool_roundtrip_without_rewriting_titles(self):
        from services.chat_language import CHAT_LANGUAGE
        title = 'Review launch plan'
        Task.objects.create(user=self.user, title=title)
        instructions = []

        async def stream(messages, info):
            instructions.append(info.instructions)
            if len(instructions) == 1:
                yield {0: DeltaToolCall(name='list_tasks', tool_call_id='tasks', json_args='{}')}
                return
            returns = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            self.assertIn(title, str(returns))
            yield f'Tu as une tâche, « {title} ».'

        agent = build_agent(FunctionModel(stream_function=stream))
        result = async_to_sync(agent.run)('What is on my list?', deps=self.deps(),
                                          instructions='Contexte de cette demande (données): {}')
        self.assertEqual(len(instructions), 2)
        for value in instructions:
            self.assertEqual(value.count(CHAT_LANGUAGE), 1)
        self.assertEqual(result.output, f'Tu as une tâche, « {title} ».')
        self.assertEqual(AgentEvent.objects.filter(kind='text').last().data['text'], result.output)

    def test_text_is_persisted_before_generation_finishes(self):
        async def stream(messages, info):
            yield 'Bonjour'
            await asyncio.sleep(.05)
            visible = await sync_to_async(lambda: AgentEvent.objects.filter(run=self.run, kind='text').exists())()
            self.assertTrue(visible)
            yield ' !'
        agent = build_agent(FunctionModel(stream_function=stream))
        result = async_to_sync(agent.run)('Salut', deps=self.deps())
        self.assertEqual(result.output, 'Bonjour !')
        self.assertEqual(AgentEvent.objects.filter(kind='text').last().data['text'], 'Bonjour !')

    def test_question_and_mutation_in_same_response_waits_before_any_write(self):
        async def stream(messages, info):
            yield {
                0: DeltaToolCall(name='create_task', tool_call_id='premature', json_args='{"title":"Unconfirmed interpretation"}'),
                1: DeltaToolCall(name='ask_question_custom', tool_call_id='clarify', json_args='{"kind":"text","question":"Quelle action veux-tu ?"}'),
            }
        result = async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Ambigu', deps=self.deps())
        self.assertIsInstance(result.output, DeferredToolRequests)
        self.assertFalse(Task.objects.filter(user=self.user).exists())

    def test_question_defers_only_the_declared_resource(self):
        async def stream(messages, info):
            yield {
                0: DeltaToolCall(name='create_task', tool_call_id='independent', json_args='{"title":"Révision"}'),
                1: DeltaToolCall(name='ask_question_custom', tool_call_id='q',
                    json_args='{"scope":"calendar","kind":"text","question":"Quand ?"}'),
            }
        result = async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Deux actions', deps=self.deps())
        self.assertIsInstance(result.output, DeferredToolRequests)
        self.assertEqual(Task.objects.filter(user=self.user).count(), 1)

    def test_same_response_cannot_book_an_unapproved_alternative(self):
        from core.models import ScheduledBlock
        day = (timezone.localdate() + timezone.timedelta(days=3)).isoformat()
        async def stream(messages, info):
            if not any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
                yield {i: DeltaToolCall(name='schedule_task_at', tool_call_id=f'slot{i}',
                    json_args=json.dumps(dict(title='Appel', date=day, start_time=start, end_time=end)))
                    for i,(start,end) in enumerate([('10:00','12:00'), ('11:00','12:00'), ('15:00','16:00')])}
                return
            replies = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            self.assertEqual(replies[-1]['cause'], 'decision_pending')
            yield {0: DeltaToolCall(name='ask_question_custom', tool_call_id='q',
                json_args=json.dumps(dict(kind='text', question='Quand ?', decision_ids=[replies[1]['operation_id']])))}
        result = async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Réserve', deps=self.deps())
        self.assertIsInstance(result.output, DeferredToolRequests)
        self.assertEqual(ScheduledBlock.objects.filter(user=self.user).count(), 1)

    def test_repeated_unproductive_calls_are_bounded(self):
        from services.agent_runtime.decision import NoProgress
        calls = []
        async def stream(messages, info):
            calls.append(len(calls))
            yield {0: DeltaToolCall(name='list_tasks', tool_call_id=str(len(calls)), json_args='{"task_id":999999}')}
        with self.assertRaises(NoProgress):
            async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Lis', deps=self.deps())
        self.assertEqual(len(calls), 3)

    def test_budget_interruption_has_precise_reason_and_reset(self):
        from services.agent_runtime.workflow import interruption_error
        from services.agent_v2.budget_tour import BudgetEpuise
        first = interruption_error(self.run.pk, BudgetEpuise('private', 'quota_mesure'))
        second = interruption_error(self.run.pk, BudgetEpuise('private', 'garde_cout'))
        self.assertEqual(first['code'], 'quota_mesure')
        self.assertNotEqual(first['message'], second['message'])
        self.assertIn('reprise_a', first)
        self.assertNotIn('private', str(first))

    def test_error_returns_to_model_then_corrected_tool_executes(self):
        calls = []
        async def stream(messages, info):
            calls.append(messages)
            if len(calls) == 1:
                yield {0: DeltaToolCall(name='create_task', json_args='{"title":"Réviser","priority":99}', tool_call_id='bad')}
            elif len(calls) == 2:
                returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
                self.assertEqual(returns[-1].content['cause'], 'invalid_arguments')
                yield {0: DeltaToolCall(name='create_task', json_args='{"title":"Réviser","priority":5}', tool_call_id='good')}
            else:
                returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
                self.assertEqual(returns[-1].content['receipt']['statut'], 'confirme')
                yield 'Ta tâche est créée.'
        result = async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Crée Réviser', deps=self.deps())
        self.assertEqual(len(calls), 3)
        self.assertEqual(result.output, 'Ta tâche est créée.')
        self.assertEqual(Task.objects.filter(user=self.user).count(), 1)

    def test_answer_resumes_same_tool_with_typed_history(self):
        from services.chat_language import CHAT_LANGUAGE
        calls = []
        async def stream(messages, info):
            self.assertIn(CHAT_LANGUAGE, info.instructions)
            calls.append(messages)
            if len(calls) == 1:
                yield {0: DeltaToolCall(name='ask_question_custom', tool_call_id='hours', json_args=json.dumps({
                    'kind': 'text', 'question': 'À quelles heures ?'}))}
            else:
                result = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)][-1]
                self.assertEqual(result.tool_call_id, 'hours')
                self.assertEqual(result.content['data']['answer']['text'], '15:00 - 17:00')
                yield 'Je retiens 15 h à 17 h.'
        agent = build_agent(FunctionModel(stream_function=stream))
        result = async_to_sync(agent.run)('Examen lundi', deps=self.deps())
        self.assertIsInstance(result.output, DeferredToolRequests)
        saved = ModelMessagesTypeAdapter.validate_json(result.all_messages_json())
        interaction = AgentInteraction.objects.get(run=self.run)
        store.answer(self.user, interaction.pk, {'text': '15:00 - 17:00'})
        resumed = async_to_sync(agent.run)(None, deps=self.deps(), message_history=saved,
            deferred_tool_results=DeferredToolResults(calls={'hours': resume_interaction(interaction.pk)}))
        self.assertEqual(resumed.output, 'Je retiens 15 h à 17 h.')
        self.assertEqual(len(calls), 2)

    def test_loaded_tool_has_complete_schema_on_next_request(self):
        calls = []
        async def stream(messages, info):
            calls.append(messages)
            if len(calls) == 1:
                self.assertNotIn('optimize_week', [t.name for t in info.function_tools])
                yield {0: DeltaToolCall(name='load_tools', tool_call_id='load', json_args='{"names":["optimize_week"]}')}
            else:
                tool = next(t for t in info.function_tools if t.name == 'optimize_week')
                self.assertIn('apply', tool.parameters_json_schema['properties'])
                yield 'Prêt.'
        async_to_sync(build_agent(FunctionModel(stream_function=stream)).run)('Optimiser', deps=self.deps())
        self.assertEqual(len(calls), 2)

    def test_completed_provider_checkpoint_is_not_billed_twice(self):
        from services.agent_runtime.model import AccountedModel
        from core.models import AgentModelAttempt
        from services.agent_v2.budget_tour import statut_usage
        calls = []
        async def stream(messages, info):
            calls.append(1)
            yield 'Bonjour.'
        agent = build_agent(AccountedModel(FunctionModel(stream_function=stream)))
        async_to_sync(agent.run)('Salut', deps=self.deps())
        before = statut_usage(self.user)
        async_to_sync(agent.run)('Salut', deps=self.deps())
        self.assertEqual(statut_usage(self.user), before)
        self.assertEqual(len(calls), 1)
        self.assertEqual(AgentModelAttempt.objects.count(), 1)

    def test_loaded_tools_survive_human_pause_with_fresh_dependencies(self):
        calls = []
        async def stream(messages, info):
            calls.append(1)
            if len(calls) == 1:
                yield {0: DeltaToolCall(name='load_tools', tool_call_id='load', json_args='{"names":["optimize_week"]}')}
            elif len(calls) == 2:
                yield {0: DeltaToolCall(name='ask_question_custom', tool_call_id='scope', json_args='{"kind":"text","question":"Quelle semaine ?"}')}
            else:
                self.assertIn('optimize_week', [tool.name for tool in info.function_tools])
                yield 'La semaine indiquée.'
        agent = build_agent(FunctionModel(stream_function=stream))
        first = async_to_sync(agent.run)('Optimise', deps=self.deps())
        question = AgentInteraction.objects.get(run=self.run)
        store.answer(self.user, question.pk, {'text': 'Cette semaine'})
        async_to_sync(agent.run)(None, deps=self.deps(), message_history=first.all_messages(),
            deferred_tool_results=DeferredToolResults(calls={'scope': resume_interaction(question.pk)}))
