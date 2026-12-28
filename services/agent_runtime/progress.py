"""Public progress is derived from tool calls. The model can only propose a plan."""
from . import policy, store
from .catalog import TOOL_MAP, EXCLUDED
from .capabilities import read_outcome


VISIBLE = set(TOOL_MAP) - EXCLUDED - {'ask_question_custom', 'read_planning_skill'}


def plan(run_id, names):
    if not 2 <= len(names) <= 8 or any(name not in VISIBLE for name in names):
        return {'success': False, 'cause': 'invalid_plan',
                'message': 'Indique de 2 à 8 outils métier disponibles, sans questions ni arguments.'}
    event = store.emit(run_id, 'plan', {'tools': names}, key='progress:plan')
    return {'success': event.data['tools'] == names, 'planned': event.data['tools']}


def step(call_id, name, state):
    # No arguments, free text, document names or provider identifiers in this projection.
    return {'id': store.digest([call_id, name])[:24], 'tool': name, 'state': state}


def update(run_id, call_id, name, state):
    if name in VISIBLE:
        data = step(call_id, name, state)
        store.emit(run_id, 'step', data, key=f"progress:{data['id']}:{state}")


def outcome(result):
    name = result.get('tool')
    if name not in VISIBLE or not result.get('tool_call_id'):
        return None
    status = (result.get('receipt') or {}).get('statut')
    if result.get('cause') == 'delivery_pending':
        state = 'running'
    elif status == 'partiel':
        state = 'partial'
    elif status in ('a_verifier', 'contradictoire') or result.get('issue') == 'effet_a_verifier':
        state = 'unverified'
    elif read_state := read_outcome(name, result):
        state = read_state
    elif result.get('success') is not True:
        state = 'failed'
    elif status == 'sans_mutation':
        state = 'unchanged'
    elif status == 'accepted':
        state = 'accepted'
    elif status == 'confirme' or (name not in policy.EFFECTS and not status):
        state = 'done'
    else:
        state = 'unverified'
    return step(result['tool_call_id'], name, state)


def history(run):
    """Rebuild the same compact projection as the live stream, in first-seen order."""
    tools, steps = [], {}
    events = run.events.filter(kind__in=('plan', 'step', 'tool_result')).order_by('seq')
    for kind, data in events.values_list('kind', 'data'):
        if kind == 'plan':
            tools = data['tools']
        else:
            item = data if kind == 'step' else data.get('step')
            if item:
                steps[item['id']] = item
    if max(len(tools), len(steps)) < 2 and not any(
            item['state'] in ('empty', 'unavailable', 'failed', 'partial', 'unverified', 'rejected') for item in steps.values()):
        return {}
    return {'runtime_progress': {'tools': tools, 'steps': list(steps.values())}}
