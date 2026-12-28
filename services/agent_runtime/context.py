import json

from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, UserPromptPart


def prior_transcript(conversation):
    """Seed the first V3 turn with recent complete exchanges from this owner.

    Text only. A historical receipt, question or approval is never a live tool call.
    Subsequent invocations already contain their own bounded history.
    """
    rows = conversation.messages.filter(user_id=conversation.user_id).exclude(
        metadata__has_key='run_id',
    ).order_by('-created_at', '-pk').values_list('role', 'content')[:16]
    pairs, reply = [], None
    for role, content in rows:
        if role == 'assistant':
            reply = content
        elif role == 'user':
            if content and reply:
                pairs.append((content, reply))
            reply = None
    messages = []
    for prompt, response in reversed(pairs):
        messages.extend([
            ModelRequest(parts=[UserPromptPart(content=prompt[:2500])]),
            ModelResponse(parts=[TextPart(content=response[:2500])]),
        ])
    return messages


def bounded_history(raw, *, max_bytes=48000, max_turns=8):
    """Drop whole completed user turns, never a tool call without its result.

    Active deferred turns are supplied as an invocation's exact frozen history,
    and never pass through this compactor. This is selection, not a fake summary.
    """
    messages = ModelMessagesTypeAdapter.validate_python(raw)
    groups = []
    for message in messages:
        if isinstance(message, ModelRequest) and any(isinstance(p, UserPromptPart) for p in message.parts):
            groups.append([])
        if not groups:
            groups.append([])
        groups[-1].append(message)
    selected, size = [], 0
    for group in reversed(groups):
        cost = len(ModelMessagesTypeAdapter.dump_json(group))
        if len(selected) >= max_turns or size + cost > max_bytes:
            break
        selected.append(group)
        size += cost
    kept = [message for group in reversed(selected) for message in group]
    return json.loads(ModelMessagesTypeAdapter.dump_json(kept)), len(groups) - len(selected)
