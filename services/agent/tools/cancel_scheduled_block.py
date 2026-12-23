"""Outil cancel_scheduled_block."""
from datetime import datetime

from django.contrib.auth.models import User
from pydantic import BaseModel, ConfigDict, Field

from core.models import ScheduledBlock
from .base import ToolResult

NAME = "cancel_scheduled_block"
DESCRIPTION = (
    "Annule un événement ponctuel et ses segments liés. Choisis scheduled_block_id dans "
    "le planning du jour quand plusieurs créneaux correspondent. La confirmation est préparée par le serveur."
)


class Parametres(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scheduled_block_id: int | None = Field(None, ge=1, description="Identifiant du rendez-vous sélectionné.")
    date: str = Field(
        description="Date de l'événement (YYYY-MM-DD).",
    )
    title: str | None = Field(
        default=None,
        description="Titre pour lever l'ambiguïté si plusieurs événements ce jour-là (optionnel).",
    )


PARAMETERS = Parametres.model_json_schema()


def candidates(user, args):
    qs = ScheduledBlock.objects.filter(user=user, task__user=user, date=args['date'])
    if args.get('scheduled_block_id'):
        qs = qs.filter(pk=args['scheduled_block_id'])
    title = (args.get('title') or '').strip()
    if title:
        qs = qs.filter(task__title__icontains=title)
    return qs.order_by('pk')


def segments(user, head):
    return ScheduledBlock.objects.filter(user=user, task_id=head.task_id,
        continuation_of=head).order_by('pk')


def execute(user: User, **kwargs) -> ToolResult:
    try:
        target_date = datetime.strptime(kwargs["date"], "%Y-%m-%d").date()
    except (ValueError, KeyError, TypeError):
        return ToolResult(False, message="Date invalide. Utilise AAAA-MM-JJ.")
    matches = list(candidates(user, kwargs).select_related('task'))
    if not matches:
        return ToolResult(False, cause='target_not_found', message="Aucun événement à cette date pour cette cible.")
    approved = set(kwargs.get('_approved_heads', []))
    if approved and approved != {b.pk for b in matches}:
        return ToolResult(False, cause='target_changed', message="La sélection a changé.")
    if len(matches) != 1 and not approved:
        return ToolResult(False, data={'candidates': [
            {'id': b.pk, 'title': b.task.title, 'start_time': b.start_time.isoformat()}
            for b in matches]}, message="Plusieurs rendez-vous correspondent. Lequel veux-tu annuler ?")
    if any(b.continuation_of_id for b in matches):
        return ToolResult(False, message="Sélectionne le début du rendez-vous sur sa date de départ.")
    blocks = [part for head in matches for part in (head, *segments(user, head))]
    if '_target_ids' in kwargs and {b.pk for b in blocks} != set(kwargs['_target_ids'].get('ScheduledBlock', [])):
        return ToolResult(False, cause='target_changed', message="La réservation a changé.")
    owned = {head.task_id: head.task for head in matches if head.owns_task}
    cancelled = []
    for b in blocks:
        cancelled.append({
            "id": b.pk, "title": b.task.title,
            "date": b.date.isoformat(),
            "start_time": b.start_time.strftime("%H:%M"),
            "end_time": b.end_time.strftime("%H:%M"),
        })
        b.delete()

    for task in owned.values():
        if not task.completed and not ScheduledBlock.objects.filter(task=task).exists():
            task.delete()

    label = cancelled[0]["title"] or "événement"
    extra = f" ({len(cancelled)} créneaux)" if len(cancelled) > 1 else ""
    return ToolResult(
        success=True,
        data={"cancelled": cancelled},
        message=f"Annulé: {label} le {target_date.isoformat()}{extra}.",
    )
