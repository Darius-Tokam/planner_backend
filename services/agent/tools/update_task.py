"""Outil update_task."""
from typing import Literal

from django.contrib.auth.models import User
from pydantic import Field

from core.models import Task
from . import commun
from .base import ToolResult

NAME = "update_task"
DESCRIPTION = "Modifie une tâche existante. Résous la tâche par son nom via list_tasks; ne demande jamais un identifiant à l'utilisateur."

# Source de verite : les choix du modele (via commun). Le Literal
# ci-dessous est le miroir type du schema ; l'assertion garde les
# deux synchronises (miroir du pattern PicProductivite de
# update_preferences.py).
TypeTache = Literal["deep_work", "shallow", "errand"]
assert set(TypeTache.__args__) == commun.VALID_TASK_TYPES, (
    "derive entre le schema type et Task.TASK_TYPE_CHOICES"
)


class Parametres(commun.ChampsLieu):
    task_id: int = Field(
        description="ID de la tâche à modifier",
    )
    title: str | None = Field(
        default=None, max_length=commun.TASK_TITLE_MAX_LENGTH,
        description="Nouveau titre",
    )
    priority: int | None = Field(
        default=None, ge=1, le=10,
    )
    deadline: str | None = Field(
        default=None,
        description="Échéance YYYY-MM-DD ou YYYY-MM-DDTHH:MM. Omettre pour garder, null pour retirer.",
    )
    alert_at: str | None = Field(default=None, description='Nouvelle alerte YYYY-MM-DDTHH:MM. null retire l’alerte.')
    description: str | None = Field(
        default=None,
    )
    task_type: TypeTache | None = Field(
        default=None,
    )


PARAMETERS = Parametres.model_json_schema()


def execute(user: User, **kwargs) -> ToolResult:
    task_id = kwargs["task_id"]
    try:
        task = Task.objects.get(id=task_id, user=user)
    except Task.DoesNotExist:
        return ToolResult(success=False, data={}, message=f"Tâche #{task_id} introuvable.",
                          public="Je n'ai pas modifié la tâche : je ne l'ai pas trouvée. Dis-moi laquelle.")

    # NB : le type et la longueur du titre sont valides par le harnais
    # contre le schema (Literal / max_length) avant execute ; plus de
    # validate_choice/validate_max_length ici.

    for field in ["title", "priority", "description", "task_type"]:
        if field in kwargs and kwargs[field] is not None:
            setattr(task, field, kwargs[field])
    if "deadline" in kwargs:
        explicit_alert = task.alert_at is not None and task.alert_at != task.deadline
        task.deadline = commun._parse_deadline(kwargs["deadline"])
        if kwargs["deadline"] is not None and task.deadline is None:
            return ToolResult(False, message='Échéance invalide.', public='Précise une date valide.')
        if 'alert_at' not in kwargs and (not explicit_alert or task.deadline is None):
            task.alert_at = task.deadline if commun.has_explicit_time(kwargs['deadline']) else None
    if 'alert_at' in kwargs:
        task.alert_at = commun._parse_deadline(kwargs['alert_at'])
        if kwargs['alert_at'] is not None and not commun.has_explicit_time(kwargs['alert_at']):
            return ToolResult(False, message='Alerte invalide.', public='Précise une heure valide.')
    if task.alert_at and (not task.deadline or task.alert_at > task.deadline):
        return ToolResult(False, message='Alerte après échéance.',
                          public="L’alerte doit arriver au plus tard à l’heure de la tâche.")

    minutes = kwargs.get('travel_minutes')
    if kwargs.get('place_id'):
        from core.models import UserPlace
        task.place = UserPlace.objects.filter(user=user,confirmed=True,pk=kwargs['place_id']).first()
        if task.place is None:
            return ToolResult(False,cause='invalid_place',message="Lieu inconnu. Utilise search_places.")
    elif minutes is not None and task.place_id and commun.same_place(task.place, kwargs):
        if task.place.user_id != user.pk:
            return ToolResult(False, cause='target_not_found', message="Lieu introuvable.")
        task.place.travel_minutes = minutes
        task.place.save(update_fields=['travel_minutes'])
    elif kwargs.get("place_name") or kwargs.get("place_address"):
        place = commun._resolve_place(
            user,
            place_name=kwargs.get("place_name"),
            place_address=kwargs.get("place_address"),
            travel_minutes=kwargs.get("travel_minutes"),
        )
        if place is not None:
            task.place = place
    elif minutes is not None:
        return ToolResult(False, cause='missing_place', message="Précise le lieu auquel ce trajet s’applique.")

    task.save()
    return ToolResult(
        success=True,
        data={"task": commun._task_to_dict(task)},
        message=f"Tâche '{task.title}' mise à jour.",
    )
