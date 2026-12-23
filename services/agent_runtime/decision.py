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


class DecisionModel(WrapperModel):
    def parameters(self, messages, settings, parameters):
        check_progress(messages)
        pending = pending_decisions(messages)
        if not pending:
            return settings, parameters
        # Offering tools is a hint. The executor checks again before every effect.
        available = [tool for tool in parameters.function_tools
                     if not any(policy.touches(tool.name, {}, scope) for scope in pending.values())]
        settings = dict(settings or {})
        if self.system == 'deepseek':
            # DeepSeek only supports required tool choice without thinking.
            settings['extra_body'] = {**settings.get('extra_body', {}), 'thinking': {'type': 'disabled'}}
            settings['extra_body'].pop('reasoning_effort', None)
        return settings, replace(parameters, allow_text_output=False, function_tools=available)

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        settings, params = self.parameters(messages, model_settings, model_request_parameters)
        async with self.wrapped.request_stream(messages, settings, params, run_context) as stream:
            yield stream

    async def request(self, messages, model_settings, model_request_parameters):
        settings, params = self.parameters(messages, model_settings, model_request_parameters)
        return await self.wrapped.request(messages, settings, params)
