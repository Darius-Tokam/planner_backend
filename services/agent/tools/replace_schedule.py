"""A single, reviewable change to one or more reservations, shared by V2 and V3."""
from datetime import date, time, timedelta
from hashlib import sha256
import json
from typing import Literal

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.models import (RecurringBlock, RecurringBlockException, RecurringBlockOverride,
                         ScheduledBlock, Task)
from services.commute import commute_parts
from services.scheduling.constraints import components, day_constraints, describe_data, on_day
from services.scheduling.overlap import time_to_min
from services.scheduling.placement import free_gaps
from . import schedule_task_at
from .base import ToolResult

NAME = 'replace_schedule'
DESCRIPTION = (
    "Remplace un ou plusieurs créneaux, déplace ou permute des réservations en une seule opération. "
    "Donne les placements finaux. Pour déplacer une réservation, reprends son scheduled_block_id et son titre. "
    "release libère les créneaux chevauchés et garde leurs tâches. keep refuse tout conflit restant. "
    "Une occurrence récurrente libérée ne touche pas la série. Le serveur présente le bilan à confirmer. "
    "Ne supprime rien séparément."
)


class Placement(schedule_task_at.Parametres):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    start_time: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    end_time: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')


class Parametres(BaseModel):
    model_config = ConfigDict(extra='forbid')
    placements: list[Placement] = Field(min_length=1, max_length=12)
    on_conflict: Literal['release', 'keep']


PARAMETERS = Parametres.model_json_schema()


class InvalidPlan(ValueError):
    pass


def _rows(qs, lock):
    return (qs.select_for_update() if lock else qs).order_by('pk')


def _signature(obj):
    return {field.attname: getattr(obj, field.attname) for field in obj._meta.concrete_fields}


def _slot(obj, tail):
    return dict(model='ScheduledBlock', id=obj.pk, title=obj.task.title, date=obj.date.isoformat(),
                start_time=obj.start_time.strftime('%H:%M'),
                end_time='00:00' if obj.ends_at_midnight else (tail or obj).end_time.strftime('%H:%M'))


def _head(user, pk, lock):
    qs = _rows(ScheduledBlock.objects.filter(user=user, task__user=user).select_related('task'), lock)
    obj = qs.filter(pk=pk).first()
    if not obj or obj.continuation_of_id or obj.actually_completed or obj.task.completed:
        raise InvalidPlan("Ce créneau n’est plus modifiable. Relis le planning.")
    tail = qs.filter(continuation_of=obj).first()
    if tail and (tail.task_id != obj.task_id or tail.actually_completed):
        raise InvalidPlan("La réservation de nuit a changé.")
    return obj, tail


def _windows(user, entry, task):
    try:
        day = date.fromisoformat(entry.date)
    except ValueError:
        raise InvalidPlan("Date invalide.") from None
    start, end = (time_to_min(time.fromisoformat(t)) for t in (entry.start_time, entry.end_time))
    if day < timezone.localdate() or day > date.max - timedelta(days=4) or start == end:
        raise InvalidPlan("Vérifie la date et la durée du placement.")
    place_id = entry.place_id or getattr(task,'place_id',None)
    source=dict(title=entry.title,type='requested_task',id=entry.scheduled_block_id or 0,
                date=entry.date,start_time=entry.start_time,end_time=entry.end_time)
    if place_id:
        from core.models import UserPlace
        venue=UserPlace.objects.filter(user=user,pk=place_id,confirmed=True).first()
        if entry.place_id and (not venue or task and task.place_id!=place_id):
            raise InvalidPlan("Vérifie le lieu de la réservation.")
        if venue:
            source.update(place_id=venue.pk,place_name=venue.name)
    spans = components(start, end if end > start else end + 1440, source,
                       **commute_parts(task, getattr(user, 'profile', None), recurring=False))
    for offset in range(min(c.start for c in spans)//1440, (max(c.end for c in spans)-1)//1440+1):
        yield day + timedelta(days=offset), on_day(spans, -offset*1440)


def prepare(user, params, *, lock=False):
    """Resolve only direct overlaps. A margin alone never authorizes removing its source."""
    try:
        plan = Parametres.model_validate({k: v for k, v in params.items() if k != 'depends_on'})
    except ValidationError:
        raise InvalidPlan("Vérifie les paramètres des placements.") from None
    targets, evidence, moving, requested = [], [], set(), {}
    for entry in plan.placements:
        task = None
        if entry.scheduled_block_id:
            head, tail = _head(user, entry.scheduled_block_id, lock)
            if head.pk in moving:
                raise InvalidPlan("Le même créneau figure deux fois dans le plan.")
            task = head.task
            targets.append({**_slot(head, tail), 'action': 'move'})
            for row in (head, tail):
                if row:
                    evidence.append(_signature(row))
                    moving.add(row.pk)
        if entry.task_id:
            if task and task.pk != entry.task_id:
                raise InvalidPlan("La tâche ne correspond pas au créneau.")
            task = _rows(Task.objects.filter(user=user, completed=False), lock).filter(pk=entry.task_id).first()
            if task is None:
                raise InvalidPlan("Tâche absente ou terminée.")
        if task:
            if task.title != entry.title:
                raise InvalidPlan("Le titre de la tâche a changé. Relis-la.")
            evidence.append(_signature(task))
        for day, parts in _windows(user, entry, task):
            evidence.extend(p.as_dict() for p in parts)
            other = requested.setdefault(day, [])
            if any(a.overlaps(b.start, b.end) for a in parts for b in other):
                raise InvalidPlan("Les nouveaux horaires ou leurs trajets se chevauchent.")
            other.extend(parts)

    # Normalize midnight continuations to the same reservation, even for an overlap on day two.
    conflicts = {}
    for day, spans in sorted(requested.items()):
        for c in day_constraints(user, day):
            if c.policy=='journey' and not c.source.get('spillover'):
                continue  # The incident edges are rebuilt after resolving the affected set.
            src = c.source
            if src['type'] == 'scheduled_task' and src['id'] in moving:
                continue
            hits = [s for s in spans if c.overlaps(s.start, s.end)]
            if not hits or (c.movable and plan.on_conflict == 'keep'):
                continue
            if c.kind == 'sleep':
                raise InvalidPlan("Le nouvel horaire empiète sur le sommeil protégé.")
            if plan.on_conflict != 'release':
                raise InvalidPlan(f"Le créneau de {src['title']} reste occupé. Choisis un autre horaire.")
            if src['type'] == 'scheduled_task':
                row = ScheduledBlock.objects.filter(user=user, task__user=user, pk=src['id']).first()
                if not row:
                    raise InvalidPlan("Le planning a changé.")
                key = ('scheduled', row.continuation_of_id or row.pk, None)
            else:
                key = ('recurring', src['id'], src['date'])
            direct = c.kind == 'activity' and any(s.kind == 'activity' for s in hits)
            if direct or key not in conflicts:
                conflicts[key] = (direct, src, c, hits[0])

    for (kind, pk, iso), (direct, src, c, hit) in conflicts.items():
        if not direct:
            buffer = c if c.kind != 'activity' else hit
            raise InvalidPlan(f"Conflit avec le {describe_data(buffer.as_dict())}. "
                              "Ce temps réservé ne peut pas être libéré séparément.")
        if kind == 'scheduled':
            head, tail = _head(user, pk, lock)
            targets.append({**_slot(head, tail), 'action': 'release', 'task_id': head.task_id,
                            'segments': [b.pk for b in (head, tail) if b]})
            evidence.extend(_signature(b) for b in (head, tail, head.task) if b)
            evidence.append(commute_parts(head.task, getattr(user, 'profile', None), recurring=False))
        else:
            block = _rows(RecurringBlock.objects.filter(user=user, active=True, pk=pk), lock).first()
            if not block:
                raise InvalidPlan("Cette occurrence a changé.")
            evidence.append(_signature(block))
            evidence.append(commute_parts(block, getattr(user, 'profile', None), recurring=True))
            overrides = RecurringBlockOverride.objects.filter(user=user, recurring_block=block, date=iso)
            evidence.extend(_signature(b) for b in _rows(overrides, lock))
            targets.append(dict(model='RecurringBlock', id=pk, action='skip', date=iso, title=block.title,
                                start_time=src['start_time'], end_time=src['end_time']))
    if not targets and len(plan.placements) == 1:
        raise InvalidPlan("Aucun créneau à remplacer. Relis le planning avant de réserver.")
    from services.scheduling.journeys import conflicts as route_conflicts
    reviewed=[]
    released = set(moving) | {pk for t in targets for pk in t.get('segments', [])}
    skipped = {(t['id'],t['date']) for t in targets if t['action']=='skip'}
    for day,spans in requested.items():
        remaining=[c for c in day_constraints(user,day,exclude_scheduled_id=list(released),hard_only=True)
                   if (c.policy!='journey' or c.source.get('spillover')) and not (c.source['type']=='recurring' and
                           (c.source['id'],c.source['date']) in skipped)]
        hits,facts=route_conflicts(user,day,remaining,spans)
        if hits:
            raise InvalidPlan("Le placement empiète sur le " + describe_data(hits[0]) + ".")
        reviewed.extend(dict(f,date=day.isoformat()) for f in facts)
    evidence.extend({k:v for k,v in f.items() if k!='checked'} for f in reviewed)
    payload = [user.pk, plan.model_dump(), targets, evidence]
    fingerprint = sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    return dict(fingerprint=fingerprint, targets=targets, moving=sorted(moving),journeys=reviewed)


def _minutes(value):
    return time_to_min(time.fromisoformat(value))


def _clock(minutes):
    return f'{minutes // 60:02d}:{minutes % 60:02d}'


def _buffers(start, parts):
    return [dict(kind=p.kind, policy=p.policy, offset=p.start-start, duration=p.end-p.start)
            for p in parts if p.kind != 'activity']


def _shift_rows(user, plan, snapshot):
    """Free gaps for a same-day shift. Each row retains its duration and travel buffers."""
    if any(t['action'] == 'move' for t in snapshot['targets']):
        return []
    busy, rows, projected = {}, [], {}
    for entry in plan.placements:
        task = Task.objects.get(user=user, pk=entry.task_id) if entry.task_id else None
        for day, parts in _windows(user, entry, task):
            projected.setdefault(day, []).extend(parts)
            busy.setdefault(day, []).extend((p.start, p.end) for p in parts)
    # The old commutes disappear with the slots. Only the new trips reserve time.
    scheduled = {pk for t in snapshot['targets'] for pk in t.get('segments', [])}
    occurrences = {(t['id'], t['date']) for t in snapshot['targets'] if t['action'] == 'skip'}

    def stays(c):
        source = c.source
        if source['type'] == 'scheduled_task':
            return source['id'] not in scheduled
        return (source['id'], source['date']) not in occurrences

    taken = {}
    for t in snapshot['targets']:
        day = date.fromisoformat(t['date'])
        duration = _minutes(t['end_time']) - _minutes(t['start_time'])
        if day < timezone.localdate() or duration <= 0 or not busy.get(day):
            return []
        if day not in taken:
            from services.scheduling.journeys import project
            existing=[c for c in day_constraints(user, day) if stays(c) and (c.policy!='journey' or c.source.get('spillover'))]
            projected[day].extend(existing)
            taken[day]=[(c.start,c.end) for c in projected[day]+project(user,day,projected[day])[0]]
        recurring = t['action'] == 'skip'
        item = (RecurringBlock.objects.get(user=user, pk=t['id']) if recurring else
                Task.objects.get(user=user, pk=t['task_id']))
        travel = {} if recurring and item.is_flexible else commute_parts(
            item, getattr(user, 'profile', None), recurring=recurring)
        parts = components(0, duration, {}, **travel)
        before = -min(c.start for c in parts)
        after = max(c.end for c in parts) - duration
        now = timezone.localtime()
        earliest = max(7*60, time_to_min(now.time()) + 1 if day == now.date() else 0)
        ranges = [(a+before, b-duration-after) for a, b in free_gaps(taken[day], earliest, 23*60)
                  if b-a >= duration+before+after]
        if item.place_id and item.place.confirmed:
            from services.scheduling.journeys import available
            ranges=[(start,start) for start,_ in available(user,day,projected[day],item.place,duration,earliest,23*60)]
        if not ranges:
            return []
        # Prefer directly after the new reservation. Earlier gaps remain available in the form.
        anchor = _minutes(t['end_time'])
        proposed = next((max(lo, anchor) for lo, hi in ranges if hi >= anchor), ranges[0][0])
        src=dict(title=t['title'],type='shift',id=t['id'],date=t['date'],start_time=_clock(proposed),end_time=_clock(proposed+duration))
        if item.place_id and item.place.confirmed:
            src.update(place_id=item.place_id)
        projected[day].extend(components(proposed,proposed+duration,src,**travel))
        trip_parts,facts=project(user,day,projected[day])
        taken[day]=[(c.start,c.end) for c in projected[day]+trip_parts]
        rows.append(dict(date=t['date'], start=_clock(proposed), duration=duration, ranges=ranges,
                         buffers=_buffers(0, parts), reservation_components=travel))
    if rows:
        rows[-1]['journeys']=[dict(f,date=d.isoformat()) for d,base in projected.items() for f in project(user,d,base)[1]]
    return rows


def card(user, params, snapshot):
    plan = Parametres.model_validate({k: v for k, v in params.items() if k != 'depends_on'})
    slots = [entry.model_dump(include={'date', 'title', 'start_time', 'end_time', 'scheduled_block_id'})
             for entry in plan.placements]
    for slot, entry in zip(slots, plan.placements):
        task = (Task.objects.get(user=user, scheduled_blocks__pk=entry.scheduled_block_id)
                if entry.scheduled_block_id else
                Task.objects.get(user=user, pk=entry.task_id) if entry.task_id else None)
        start, end = _minutes(entry.start_time), _minutes(entry.end_time)
        parts = components(start, end if end > start else end + 1440, {},
                           **commute_parts(task, getattr(user, 'profile', None), recurring=False))
        slot['buffers'] = _buffers(start, parts)
    old = [{k: v for k, v in t.items() if k not in ('segments', 'task_id')} for t in snapshot['targets']]
    return {'journeys':snapshot.get('journeys',[]), 'placements': slots, 'before': old, 'suggestions': _shift_rows(user, plan, snapshot),
            'fallback': question(params, snapshot['targets'])}


def validate_shifts(suggestions, starts):
    if not suggestions or not isinstance(starts, list) or len(starts) != len(suggestions):
        raise InvalidPlan("Il faut un horaire pour chaque activité.")
    occupied = {}
    for row, value in zip(suggestions, starts):
        try:
            minute = _minutes(value)
        except (TypeError, ValueError):
            raise InvalidPlan("Heure de décalage invalide.") from None
        if _clock(minute) != value or not any(lo <= minute <= hi for lo, hi in row['ranges']):
            raise InvalidPlan("Le décalage proposé n’est plus disponible. Vérifie les horaires.")
        spans = occupied.setdefault(row['date'], [])
        start = minute + min([0] + [b['offset'] for b in row['buffers']])
        end = minute + max([row['duration']] + [b['offset'] + b['duration'] for b in row['buffers']])
        if any(start < hi and lo < end for lo, hi in spans):
            raise InvalidPlan("Les nouveaux horaires ou leurs trajets se chevauchent.")
        spans.append((start, end))


def question(params, targets):
    def label(item):
        return f"« {item['title']} » le {item['date']} de {item['start_time']} à {item['end_time']}"
    placed = ', '.join(label(p) for p in params['placements'])
    removed = ', '.join(label(t) for t in targets if t['action'] != 'move')
    moves = ', '.join(label(t) for t in targets if t['action'] == 'move')
    detail = f" Libérer {removed}. Les tâches et les séries restent." if removed else ''
    if moves:
        detail += f" Déplacer {moves}."
    return f"Planifier {placed} ?{detail}"


def _failure(cause, message):
    return ToolResult(False, cause=cause, message=message, public=message, data={'mutated': False})


@transaction.atomic
def execute(user, *, _approved_fingerprint=None, _shifts=None, **params):
    if not _approved_fingerprint:
        return _failure('approval_required', "Ce changement exige une confirmation.")
    User.objects.select_for_update().get(pk=user.pk)
    try:
        current = prepare(user, params, lock=True)
    except InvalidPlan as exc:
        return _failure('target_changed', str(exc))
    if current['fingerprint'] != _approved_fingerprint:
        return _failure('target_changed', "Le planning a changé depuis la proposition. Rien n’a été modifié.")
    adjustments = []
    if _shifts is not None:
        rows = card(user, params, current)['suggestions']
        try:
            validate_shifts(rows, _shifts)
        except InvalidPlan as exc:
            return _failure('shift_unavailable', str(exc))
        for t, row, start in zip(current['targets'], rows, _shifts):
            shifted = dict(t, start_time=start, end_time=_clock(_minutes(start) + row['duration']))
            if row['buffers']:
                shifted['reservation_components'] = row['reservation_components']
            adjustments.append(shifted)
    removed = [] if adjustments else [t for t in current['targets'] if t['action'] != 'move']
    for target in removed:
        if target['action'] == 'release':
            ScheduledBlock.objects.filter(user=user, pk__in=target['segments']).delete()
        else:
            RecurringBlockException.objects.create(user=user, recurring_block_id=target['id'], date=target['date'])
    old_segments = {pk for target in adjustments for pk in target.get('segments', [])}
    for target in sorted(adjustments, key=lambda t: t['action'] != 'skip'):
        if target['action'] == 'skip':
            RecurringBlockOverride.objects.update_or_create(user=user, recurring_block_id=target['id'],
                date=target['date'], defaults={'start_time': target['start_time'], 'end_time': target['end_time']})
        else:
            move = dict(scheduled_block_id=target['id'], title=target['title'], date=target['date'],
                        start_time=target['start_time'], end_time=target['end_time'])
            moved = schedule_task_at.place(user, move, moving=old_segments)
            if not moved.success:
                transaction.set_rollback(True)
                return _failure('shift_unavailable', "Le décalage est impossible. Plan inchangé.")
    placed = []
    for entry in params['placements']:
        # Only previously reviewed reservations moving in this very batch may leave their old slots.
        result = schedule_task_at.place(user, entry, moving=current['moving'])
        if not result.success:
            transaction.set_rollback(True)
            return _failure(result.cause or 'placement_failed', f"Plan inchangé. {result.message}")
        placed.append(result.data['scheduled_block'])
    data = {'placed': placed, 'released': removed, 'shifted': adjustments}
    from services.agent_v2.reconciliation import batch_checks
    checks = batch_checks(user, params, data)
    if not checks or not all(check.conforme for check in checks):
        transaction.set_rollback(True)
        return _failure('verification_failed', "La relecture a échoué. Le planning initial est conservé.")
    return ToolResult(True, data=data, message="Tous les placements sont vérifiés. Les tâches libérées sont conservées.")
