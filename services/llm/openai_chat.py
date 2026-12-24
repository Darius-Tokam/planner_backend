"""OpenAI chat transport for Planner and the legacy document adapter."""
from django.conf import settings
from openai import OpenAI
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIStreamedResponse
from pydantic_ai.usage import RequestUsage

from .deepseek import DeepSeekProvider


def chat_usage(response):
    # genai-prices can supply fields unknown to PydanticAI 1.30, which then
    # silently discards the entire usage. Use the actual Chat Completions counters.
    u = response.usage
    if u is None:
        return RequestUsage()
    return RequestUsage(
        input_tokens=u.prompt_tokens, output_tokens=u.completion_tokens,
        cache_read_tokens=getattr(u.prompt_tokens_details, "cached_tokens", 0) or 0,
        details={"reasoning_tokens": getattr(u.completion_tokens_details, "reasoning_tokens", 0) or 0},
    )


class PlannerStream(OpenAIStreamedResponse):
    def _map_usage(self, response):
        return chat_usage(response)


class PlannerChatModel(OpenAIChatModel):
    @property
    def _streamed_response_cls(self):
        return PlannerStream

    def _map_usage(self, response):
        return chat_usage(response)


class OpenAIProvider(DeepSeekProvider):
    """Reuse message, tool and stream codecs only. Never reuse DeepSeek credentials."""

    def __init__(self):
        self.api_key = settings.OPENAI_API_KEY
        self.model = settings.OPENAI_MODEL
        self.max_tokens = 8192
        self._client = (OpenAI(api_key=self.api_key, base_url=settings.OPENAI_API_BASE,
                               timeout=60, max_retries=0) if self.api_key else None)

    @property
    def name(self):
        return "openai"

    def _request_kwargs(self, openai_messages, openai_tools, stream=False):
        request = dict(model=self.model, messages=openai_messages,
                       max_completion_tokens=self.max_tokens, reasoning_effort="none", store=False)
        if openai_tools:
            request["tools"] = openai_tools
        if stream:
            request.update(stream=True, stream_options={"include_usage": True})
        return request
