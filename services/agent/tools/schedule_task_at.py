"""Outil schedule_task_at."""
from datetime import datetime, time, timedelta
from typing import Literal

from django.contrib.auth.models import User
from django.db import transaction
from pydantic import BaseModel, ConfigDict, Field

from core.models import ScheduledBlock, Task
from services.scheduling.overlap import parse_time
from .base import ISSUE_ECHEC, ToolResult
from .commun import DAY_NAMES, _time_to_minutes, _reservation_conflict

NAME = "schedule_task_at"
DESCRIPTION = (
    "Réserve une activité unique, par exemple un rendez-vous sans mot de récurrence. Donne le titre, la date et les deux heures. "
    "Fin avant début signifie passage de minuit. Pour modifier une réservation, indique "
    "scheduled_block_id lu dans le planning. Pour planifier une tâche existante, donne task_id. "
    "Sans identifiant, crée un événement distinct. Demande les données indispensables manquantes."
)

# Source de verite : les choix du modele. Le Literal ci-dessous est le
# miroir type du schema ; l'assertion garde les deux synchronises.
VALID_TASK_TYPES = {c[0] for c in Task.TASK_TYPE_CHOICES}
TypeTache = Literal["deep_work", "shallow", "errand"]
assert set(TypeTache.__args__) == VALID_TASK_TYPES, (
    "derive entre le schema type et Task.TASK_TYPE_CHOICES"
)


class Parametres(BaseModel):
    model_config = ConfigDict(extra="ignore")

    place_id: int | None = Field(None, ge=1, description="Lieu confirmé issu de search_places, pour une nouvelle réservation.")
    scheduled_block_id: int | None = Field(None, ge=1, description="ID du créneau à déplacer, lu dans le planning.")
    task_id: int | None = Field(None, ge=1, description="ID de la tâche existante à planifier.")
    title: str = Field(
        description="Titre de l'événement (ex: 'Atelier').",
    )
    date: str = Field(
        description="Date de l'événement (YYYY-MM-DD). Déduis-la de la DATE du jour.",
    )
    start_time: str = Field(
        description="Heure de début (HH:MM).",
    )
    end_time: str = Field(
        description="Heure de fin (HH:MM). Peut passer minuit pour un événement ponctuel qui traverse la nuit (ex: 22:00 -> 06:00).",
    )
    task_type: TypeTache | None = Field(
        default=None,
        description="Type de tâche, par défaut shallow si omis.",
    )
    priority: int | None = Field(
        default=None, ge=1, le=10,
        description="Priorité 1-10 (optionnel).",
    )
    description: str | None = Field(
        default=None,
        description="Détails (optionnel).",
    )


PARAMETERS = Parametres.model_json_schema()


@transaction.atomic
def execute(user: User, **kwargs) -> ToolResult:
    User.objects.select_for_update().get(pk=user.pk)
    return place(user, kwargs)


def place(user, kwargs, *, moving=()):
    """Caller holds the user lock. Only the batch executor supplies moving IDs."""
    title = (kwargs.get("title") or "").strip()
    if not title:
        return ToolResult(success=False, data={}, message="Titre requis.",
                          public="Je n'ai rien planifié : le titre est manquant. Dis-moi le titre de l'événement.")

    try:
        target_date = datetime.strptime(kwargs["date"], "%Y-%m-%d").date()
    except (ValueError, KeyError, TypeError):
        # Audit 2026-10-13: une date illisible envoyee par le modele est
        # un probleme de preparation interne. Le message public ne doit
        # pas accuser l'utilisateur d'une date qu'il n'a pas saisie.
        return ToolResult(success=False, data={}, message="Format de date invalide. Utilise YYYY-MM-DD.",
                          issue=ISSUE_ECHEC, cause="date_illisible",
                          public="Je n'ai pas pu vérifier ce créneau : la date était illisible.")

    try:
        start_t = parse_time(kwargs["start_time"])
        end_t = parse_time(kwargs["end_time"])
    except (ValueError, KeyError):
        return ToolResult(success=False, data={}, message=(
            f"Heure invalide (attendu HH:MM) : début={kwargs.get('start_time')!r}, "
            f"fin={kwargs.get('end_time')!r}. Corrige le format et réessaie."),
            public=("Je n'ai pas planifié l'événement : l'heure indiquée est invalide. "
                    "Dis-moi l'heure de début et l'heure de fin."))

    s = _time_to_minutes(start_t)
    e = _time_to_minutes(end_t)
    if s == e:
        return ToolResult(success=False, data={}, message="La durée doit être non nulle (fin différente du début).",
                          public="Je n'ai pas planifié l'événement : la fin doit être différente du début. Dis-moi l'heure de fin.")

    task_type = kwargs.get("task_type") or "shallow"
    if task_type not in VALID_TASK_TYPES:
        return ToolResult(False, cause='invalid_arguments', message="Type de tâche inconnu.")

    next_date = target_date + timedelta(days=1)
    # Un événement qui traverse minuit (ex: quart de nuit 22h-06h) est stocké
    # en DEUX morceaux within-day, frontend-safe: [start, 23:59] sur la date +
    # [00:00, end] le lendemain. Chaque morceau garde fin > début (jamais
    # end<=start, que fixed_busy_intervals lirait comme un mur toute la
    # journée). "Fin à minuit exact" (end=00:00) n'est PAS un passage de
    # minuit: c'est un même-jour clampé à 23:59, sans morceau du lendemain.
    crosses_midnight = e < s and e > 0
    main_end_t = end_t if e > s else time(23, 59)

    # Resolve by identity only. A continuation always belongs to its own head.
    existing_main = existing_tail = task = None
    if kwargs.get('scheduled_block_id'):
        existing_main = ScheduledBlock.objects.select_for_update().filter(
            user=user, task__user=user, pk=kwargs['scheduled_block_id'],
            continuation_of__isnull=True, actually_completed=False, task__completed=False,
        ).first()
        if not existing_main:
            return ToolResult(False, cause='target_not_found', message="Créneau absent ou terminé. Relis le planning.")
        task = existing_main.task
        existing_tail = ScheduledBlock.objects.select_for_update().filter(
            user=user, task=task, continuation_of=existing_main).first()
    if kwargs.get('task_id'):
        if task and task.pk != kwargs['task_id']:
            return ToolResult(False, cause='target_mismatch', message="La tâche et le créneau ne correspondent pas.")
        task = Task.objects.select_for_update().filter(user=user, completed=False, pk=kwargs['task_id']).first()
        if task is None:
            return ToolResult(False, cause='target_not_found', message="Tâche absente ou terminée.")
    if task and title.casefold() != task.title.strip().casefold():
        return ToolResult(False, cause='target_mismatch', message="Le titre ne correspond pas à la cible. Relis le planning.")

    from services.commute import commute_parts
    source = dict(type='requested_task', id=getattr(task, 'pk', None), title=title,
        date=target_date.isoformat(), start_time=start_t.strftime('%H:%M'), end_time=end_t.strftime('%H:%M'))
    venue = getattr(task, 'place', None)
    if kwargs.get('place_id'):
        from core.models import UserPlace
        venue = UserPlace.objects.filter(user=user,pk=kwargs['place_id'],confirmed=True).first()
        if not venue or task and task.place_id != venue.pk:
            return ToolResult(False, cause='invalid_place',message="Vérifie le lieu avec search_places. Pour changer le lieu d’une tâche, utilise update_task.")
    if venue and venue.confirmed and venue.user_id==user.pk:
        source.update(place_id=venue.pk, place_name=venue.name)
    travel = commute_parts(task, getattr(user, "profile", None), recurring=False)
    c = _reservation_conflict(user, target_date, s, e if e > s else e+1440, source,
        commute=travel,
        exclude_ids=list(moving) + [b.pk for b in (existing_main, existing_tail) if b is not None])
    if c is not None:
        return c

    owns_task = task is None
    if task is None:
        task = Task.objects.create(
            user=user,
            title=title,
            task_type=task_type, place=venue,
            priority=kwargs.get("priority") or 5,
            description=kwargs.get("description") or "",
        )

    # Morceau principal (jour de départ): met à jour l'existant (garde l'id,
    # upsert N06) sinon crée.
    sb = existing_main
    if sb is not None:
        changed_fields = []
        if sb.date != target_date:
            sb.date = target_date
            changed_fields.append('date')
        if sb.ends_at_midnight != (e == 0):
            sb.ends_at_midnight = (e == 0)
            changed_fields.append('ends_at_midnight')
        if sb.start_time != start_t:
            sb.start_time = start_t
            changed_fields.append("start_time")
        if sb.end_time != main_end_t:
            sb.end_time = main_end_t
            changed_fields.append("end_time")
        if not sb.locked:
            sb.locked = True
            changed_fields.append("locked")
        if changed_fields:
            sb.save(update_fields=changed_fields)
    else:
        sb = ScheduledBlock.objects.create(
            user=user, task=task, date=target_date,
            start_time=start_t, end_time=main_end_t, locked=True,
            owns_task=owns_task, ends_at_midnight=e == 0,
        )

    # Morceau du lendemain UNIQUEMENT si l'événement traverse minuit. Sinon on
    # SUPPRIME une éventuelle queue orpheline d'une version overnight
    # précédente (sinon bloc fantôme verrouillé le matin suivant, immunisé au
    # replan).
    if crosses_midnight:
        if existing_tail is not None:
            if existing_tail.end_time != end_t or existing_tail.date != next_date:
                existing_tail.date = next_date
                existing_tail.end_time = end_t
                existing_tail.save(update_fields=["end_time", "date"])
        else:
            ScheduledBlock.objects.create(
                user=user, task=task, date=next_date,
                start_time=time(0, 0), end_time=end_t, locked=True, continuation_of=sb,
            )
    elif existing_tail is not None:
        existing_tail.delete()

    trips = {}
    if source.get('place_id'):
        from services.scheduling.journeys import for_date
        trips = {'place_id':venue.pk, 'journeys':for_date(user,target_date)[1]}
    span = f" (traverse minuit, jusqu'au {DAY_NAMES[next_date.weekday()]})" if crosses_midnight else ""
    return ToolResult(
        success=True,
        data={"scheduled_block": {
            "id": sb.id, "task_id": task.pk,
            "title": task.title,
            "date": target_date.isoformat(),
            "start_time": start_t.strftime("%H:%M"),
            "end_time": end_t.strftime("%H:%M"),
            "overnight": crosses_midnight, **trips,
            **({"reservation_components": travel} if travel else {}),
        }},
        message=(
            f"'{task.title}' planifié le {DAY_NAMES[target_date.weekday()]} "
            f"{target_date.isoformat()} de {start_t.strftime('%H:%M')} à "
            f"{end_t.strftime('%H:%M')}{span}."
        ),
    )
