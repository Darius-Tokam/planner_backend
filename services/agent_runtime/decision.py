"""A tool-requested human decision is protocol state, never prose detection."""
from contextlib import asynccontextmanager
from dataclasses import replace

from pydantic_ai.messages import ToolCallPart, ToolReturnPart, UserPromptPart

from . import policy
from pydantic_ai.models.wrapper import WrapperModel


def pending_decisions(messages):
    """Project stored conflict identities into the model's current conversation turn."""
    pending = {}
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                pending.clear()
            elif isinstance(part, ToolReturnPart) and isinstance(part.content, dict):
                data = part.content.get('data')
                if not isinstance(data, dict):
                    data = {}
                if part.tool_name in policy.EFFECTS and (
                        data.get('requires_user_decision') or part.content.get('requires_user_decision')):
                    key = part.content.get('operation_id') or part.tool_call_id
                    pending[key] = policy.TOOL_SCOPE.get(part.tool_name, 'all')
                elif part.tool_name == 'ask_question_custom' and part.content.get('success') and 'answer' in data:
                    for key in data.get('decision_ids', []):
                        pending.pop(key, None)
    return pending


def decision_pending(messages):
    return bool(pending_decisions(messages))


def can_report_options(messages, pending=None):
    """Allow an answer about checked alternatives. Never release a write lock."""
    pending = pending_decisions(messages) if pending is None else pending
    if not pending:
        return False
    conflicts, checked = {}, set()
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                conflicts.clear()
                checked.clear()
            if not isinstance(part, ToolReturnPart) or not isinstance(part.content, dict):
                continue
            result = part.content
            data = result.get('data')
            if not isinstance(data, dict):
                continue
            key = result.get('operation_id') or part.tool_call_id
            spec = data.get('reservation_check')
            if not isinstance(spec, dict) or not spec.get('date') or not spec.get('duration'):
                continue
            if (key in pending and result.get('cause') == 'planning_conflict'
                    and data.get('mutated') is False):
                conflicts[key] = spec
            elif (part.tool_name == 'find_free_slots' and result.get('success')
                  and isinstance(data.get('free_slots'), list)):
                checked.update(k for k, requested in conflicts.items() if requested == spec)
    return set(pending) == checked


def open_decisions(run):
    """Run lock held by caller. Include earlier operations in the same model response."""
    unresolved = {str(pk): policy.TOOL_SCOPE.get(name, 'all')
                  for pk, name in run.operations.filter(
                      result__data__requires_user_decision=True).values_list('pk', 'tool')}
    if unresolved:
        for question in run.interactions.filter(status='answered').exclude(
                kind='confirmation').values_list('question', flat=True):
            for key in question.get('decision_ids', []):
                unresolved.pop(key, None)
    return unresolved


def waits_for_question(messages, name, args):
    if not messages:
        return False
    for part in messages[-1].parts:
        if isinstance(part, ToolCallPart) and part.tool_name == 'ask_question_custom':
            try:
                scope = part.args_as_dict().get('scope', 'all')
            except (ValueError, TypeError, AssertionError):
                scope = 'all'
            if policy.touches(name, args, scope if isinstance(scope, str) and scope in policy.SCOPES else 'all'):
                return True
    return False


class NoProgress(RuntimeError):
    """Consecutive identical failures without a new observation or user answer."""


def check_progress(messages):
    calls = {}
    last, streak = None, 0
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                last, streak = None, 0
            elif isinstance(part, ToolCallPart):
                try:
                    calls[part.tool_call_id] = part.args_as_dict()
                except (ValueError, TypeError, AssertionError):
                    calls[part.tool_call_id] = part.args
            elif isinstance(part, ToolReturnPart):
                content = part.content
                if not isinstance(content, dict) or content.get('success') is not False:
                    last, streak = None, 0
                    continue
                signature = (part.tool_name, calls.get(part.tool_call_id),
                             content.get('cause'), content.get('message'))
                streak = streak + 1 if last == signature else 1
                last = signature
    if streak >= 3:
        raise NoProgress(last[0], last[2])


def repair_targets(messages):
    """At most two repair rounds per turn, reconstructed across checkpoints.

    Only explicit pre-execution rejections qualify. A completed tool, a refusal,
    an uncertain receipt or an empty lookup never authorizes an automatic replay.
    """
    rounds, targets = 0, set()
    for message in messages:
        # A model step spent on a lookup also consumes a repair round. A
        # missing dependency must not trap the model in forced-tool mode.
        if targets and any(isinstance(part, ToolReturnPart) for part in message.parts):
            rounds += 1
        rejected = set()
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                rounds, targets = 0, set()
            elif isinstance(part, ToolReturnPart) and isinstance(part.content, dict):
                result = part.content
                repair = result.get('repair')
                if (isinstance(repair, dict) and repair.get('tool') == part.tool_name
                        and repair.get('executed') is False and result.get('success') is False
                        and not result.get('operation_id') and not result.get('receipt')):
                    rejected.add(part.tool_name)
                elif part.tool_name == 'ask_question_custom' and result.get('success'):
                    targets.clear()
                elif result.get('outcome') in ('empty', 'unavailable') or result.get('cause') == 'capability_unavailable':
                    targets.clear()
                elif part.tool_name in targets:
                    targets.discard(part.tool_name)
        if rejected:
            targets.update(rejected)
    return targets if rounds < 2 else set()


def previous_effect(messages, name, arguments):
    """A repair must not replay a matching completed or uncertain action in this turn."""
    matches = set()
    def public_args(values):
        return {key: value for key, value in values.items() if key not in ('depends_on', 'confirm')}
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                matches.clear()
            elif isinstance(part, ToolCallPart) and part.tool_name == name:
                try:
                    previous = part.args_as_dict()
                except (ValueError, TypeError, AssertionError):
                    continue
                if isinstance(previous, dict) and public_args(previous) == public_args(arguments):
                    matches.add(part.tool_call_id)
    for message in reversed(messages):
        for part in reversed(message.parts):
            if isinstance(part, UserPromptPart):
                return None
            if (isinstance(part, ToolReturnPart) and part.tool_name == name
                    and part.tool_call_id in matches and isinstance(part.content, dict)):
                result = part.content
                if result.get('operation_id') and (result.get('success') or result.get('issue') == 'effet_a_verifier'
                        or (result.get('receipt') or {}).get('statut') in {'partiel', 'a_verifier', 'contradictoire'}):
                    return result
    return None


class DecisionModel(WrapperModel):
    def parameters(self, messages, settings, parameters):
        check_progress(messages)
        pending = pending_decisions(messages)
        repair = repair_targets(messages)
        if not pending and not repair:
            return settings, parameters
        # Offering tools is a hint. The executor checks again before every effect.
        available = [tool for tool in parameters.function_tools
                     if (not repair or tool.name not in policy.EFFECTS or tool.name in repair)
                     and not any(policy.touches(tool.name, {}, scope) for scope in pending.values())]
        settings = dict(settings or {})
        report = not repair and can_report_options(messages, pending)
        if self.system == 'deepseek' and not report:
            # DeepSeek only supports required tool choice without thinking.
            settings['extra_body'] = {**settings.get('extra_body', {}), 'thinking': {'type': 'disabled'}}
            settings['extra_body'].pop('reasoning_effort', None)
        return settings, replace(parameters, allow_text_output=report and parameters.allow_text_output,
                                 function_tools=available)

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        settings, params = self.parameters(messages, model_settings, model_request_parameters)
        async with self.wrapped.request_stream(messages, settings, params, run_context) as stream:
            yield stream

    async def request(self, messages, model_settings, model_request_parameters):
        settings, params = self.parameters(messages, model_settings, model_request_parameters)
        return await self.wrapped.request(messages, settings, params)
