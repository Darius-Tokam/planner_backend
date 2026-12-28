"""Policies use typed arguments and owned rows, never a lexical intent classifier."""
from datetime import date, timedelta
from django.forms.models import model_to_dict
from django.utils import timezone

from services.agent.tools import cancel_scheduled_block, commun

from core.models import (Task, RecurringBlock, Goal, Reminder, RecurrenceSeries,
                         UploadedDocument, ScheduledBlock,
                         RecurringBlockException, RecurringBlockOverride)
from services.agent_v2.registre import OUTILS_DE_MUTATION
from .store import digest
from .catalog import EXCLUDED

MUTATIONS = OUTILS_DE_MUTATION
TARGETS = {'task_id': Task, 'block_id': RecurringBlock, 'goal_id': Goal,
           'scheduled_block_id': ScheduledBlock, 'reminder_id': Reminder, 'series_id': RecurrenceSeries, 'document_id': UploadedDocument}


# Scope describes the resource, never the words in the user's request.
SCOPES = {
    'calendar': {'create_block', 'update_block', 'delete_block', 'clear_all_blocks',
                 'schedule_task_at', 'cancel_scheduled_block', 'skip_block_occurrence',
                 'restore_block_occurrence', 'replace_block_occurrence', 'replace_schedule', 'organize_day',
                 'optimize_week', 'import_document', 'resolve_document_entry'},
    'tasks': {'create_task', 'update_task', 'complete_task', 'delete_task'},
    'goals': {'create_goal', 'update_goal'},
    'alerts': {'manage_reminder', 'manage_recurrence', 'send_notification'},
    'preferences': {'update_preferences'},
}
TOOL_SCOPE = {tool: domain for domain, tools in SCOPES.items() for tool in tools}
EFFECTS = MUTATIONS | {'send_notification'}


def refresh_keys(name):
    # Query domains describe committed effects and travel with the receipt.
    if name == 'manage_recurrence':
        return ['reminders', 'reminderSeries', 'tasks', 'schedule']
    return {'tasks': ['tasks', 'schedule'], 'goals': ['goals'], 'preferences': ['profile', 'schedule'],
            'alerts': ['reminders'], 'calendar': ['schedule', 'tasks']}.get(TOOL_SCOPE.get(name), [])


def touches(name, args, scope):
    if name not in EFFECTS or (name in {'organize_day', 'optimize_week'} and args.get('apply') is not True):
        return False
    domain = TOOL_SCOPE.get(name, 'all')
    if scope in ('all', domain) or domain == 'all':
        return True
    # These actions can also change an existing reservation or a linked task.
    return (scope == 'calendar' and name in {'delete_task', 'manage_recurrence'}
            or scope == 'tasks' and name in {'schedule_task_at', 'replace_schedule', 'cancel_scheduled_block', 'manage_recurrence'})


# Every v3 risk decision, including the approval to send outside Planner, lives here.
CONFIRM_ALWAYS = frozenset({'delete_task', 'delete_block', 'clear_all_blocks',
                            'cancel_scheduled_block', 'skip_block_occurrence', 'replace_schedule', 'send_notification'})
PLANS = {'organize_day': 'date', 'optimize_week': 'start_date'}


def confirmation_required(name, args, snapshot=None):
    return (name in CONFIRM_ALWAYS or bool((snapshot or {}).get('shared_place'))
            or name == 'manage_reminder' and args.get('action') == 'cancel'
            or name == 'manage_recurrence' and args.get('action') in {'update', 'stop'}
            or name in PLANS and args.get('apply') is True)


def prerequisites_met(run, references):
    """Depend only on verified effects from this run. No natural-language inference."""
    if not references:
        return True
    results = run.operations.filter(pk__in=references).values_list('result', flat=True)
    return len(results) == len(references) and all(
        result.get('success') is True and
        (result.get('receipt') or {}).get('statut') in {'confirme', 'accepted'}
        for result in results
    )


class UnresolvedTarget(Exception):
    def __init__(self, candidates):
        self.candidates = candidates


def plan_snapshot(user, name, args, prepared):
    """Prepare once, then check the solver inputs again before applying the same rows."""
    try:
        start = date.fromisoformat(args[PLANS[name]])
    except (TypeError, ValueError):
        raise UnresolvedTarget([]) from None
    week = name == 'optimize_week'
    fingerprint = (commun.empreinte_entrees_semaine if week else commun.empreinte_entrees_jour)(user, start)
    if prepared is not None:
        return {**prepared, 'fingerprint': fingerprint}
    days = [start + timedelta(days=i) for i in range(7 if week else 1)]
    plan = [commun.solve_placement(user, day) for day in days]
    targets = [{'model': 'RecurringBlock', 'id': row['block_id'], 'title': row['title'],
                'date': day.isoformat(), 'start_time': row.get('start_time'), 'end_time': row.get('end_time')}
               for day, rows in zip(days, plan) for row in rows if not row.get('skipped')]
    return {'fingerprint': fingerprint, 'targets': targets, 'plan': plan}


def snapshot(user, name, args, *, prepared=None):
    """Fingerprint the affected set, recomputed under the same locks on approval."""
    if name == 'replace_schedule':
        from services.agent.tools.replace_schedule import prepare
        return prepare(user, args, lock=True)
    if name in PLANS and args.get('apply'):
        return plan_snapshot(user, name, args, prepared)
    rows = {}

    def add(obj):
        data = model_to_dict(obj)
        if isinstance(obj, ScheduledBlock):
            data.update(continuation_of=obj.continuation_of_id, owns_task=obj.owns_task,
                        ends_at_midnight=obj.ends_at_midnight)
        rows[(type(obj).__name__, obj.pk)] = data

    def include(qs):
        for obj in qs.select_for_update().order_by('pk'):
            add(obj)

    for key, model in TARGETS.items():
        if args.get(key) is not None:
            manager = getattr(model, 'all_objects', model.objects)
            add(manager.select_for_update().get(user=user, pk=args[key]))
    shared_place = False
    if name == 'update_task' and args.get('travel_minutes') is not None:
        task = Task.objects.select_related('place').get(user=user, pk=args['task_id'])
        if task.place_id and task.place.user_id == user.pk and commun.same_place(task.place, args):
            place = commun.UserPlace.objects.select_for_update().get(user=user, pk=task.place_id)
            if place.travel_minutes != args['travel_minutes']:
                related = Task.objects.filter(user=user, place=place).exclude(pk=task.pk)
                blocks = RecurringBlock.objects.filter(user=user, place=place)
                shared_place = related.exists() or blocks.exists()
                if shared_place:
                    add(place)
                    include(related)
                    include(blocks)
    if name == 'clear_all_blocks':
        include(RecurringBlock.objects.filter(user=user, active=True))
    elif name in ('skip_block_occurrence', 'cancel_scheduled_block'):
        try:
            day = date.fromisoformat(args['date'])
        except (ValueError, TypeError):
            raise UnresolvedTarget([]) from None
        if name == 'cancel_scheduled_block':
            matches = list(cancel_scheduled_block.candidates(user, args).select_for_update())
        else:
            matches = commun._resolve_day_blocks(user, day, args.get('block_type'),
                                                 args.get('title'), args.get('block_id'))
        if len(matches) != 1 or getattr(matches[0], 'continuation_of_id', None):
            raise UnresolvedTarget([
                {'id': b.pk, 'title': b.task.title if isinstance(b, ScheduledBlock) else b.title,
                 'start_time': str(b.start_time), 'end_time': str(b.end_time)}
                for b in matches])
        obj = matches[0]
        if isinstance(obj, ScheduledBlock):
            add(obj)
            include(cancel_scheduled_block.segments(user, obj))
            add(Task.objects.select_for_update().get(user=user, pk=obj.task_id))
        else:
            add(RecurringBlock.objects.select_for_update().get(user=user, pk=obj.pk))
            for model in (RecurringBlockException, RecurringBlockOverride):
                include(model.objects.filter(user=user, recurring_block=obj, date=day))
    elif name == 'delete_task' and args.get('task_id'):
        include(ScheduledBlock.objects.filter(user=user, task_id=args['task_id']))
    elif name == 'manage_recurrence' and args.get('series_id'):
        scope = dict(user=user, recurrence_id=args['series_id'], occurrence_date__gte=timezone.localdate())
        tasks = Task.objects.filter(**scope, completed=False)
        include(tasks)
        include(ScheduledBlock.objects.filter(user=user, task__in=tasks))
        include(Reminder.objects.filter(**scope, status='pending'))

    ordered = sorted(rows.items())
    public = ('title', 'name', 'date', 'start_time', 'end_time', 'day_of_week', 'due_at', 'occurrence_date')
    return {'fingerprint': digest(ordered), **({'shared_place': True} if shared_place else {}), 'targets': [
        {'model': model, 'id': pk, **{k: str(fields[k]) for k in public if fields.get(k) is not None}}
        for (model, pk), fields in ordered]}
