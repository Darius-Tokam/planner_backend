"""Lire les rappels autonomes."""
from django.contrib.auth.models import User
from django.utils import timezone
from django.db.models import Q
from pydantic import BaseModel, Field

from core.models import Reminder
from .base import ToolResult
from .commun import page_values

NAME = 'list_reminders'
DESCRIPTION = 'Liste les rappels vérifiés, y compris les manqués. Lis avant de reporter ou annuler une cible ambiguë.'


class Parametres(BaseModel):
    query: str | None = None
    upcoming: bool = Field(default=False, description="Seulement les rappels à venir, du plus proche au plus lointain.")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=30, ge=1, le=100)


PARAMETERS = Parametres.model_json_schema()


def execute(user: User, **kwargs) -> ToolResult:
    qs = Reminder.objects.filter(user=user).exclude(status='cancelled')
    if kwargs.get('upcoming'):
        qs = qs.filter(status='pending', due_at__gte=timezone.now())
    if kwargs.get('query'):
        qs = qs.filter(Q(title__icontains=kwargs['query']))
    entries = qs.order_by('due_at', 'pk').values(
        'id', 'title', 'due_at', 'status', 'recurrence_id', 'occurrence_date')
    page = page_values(entries, 'reminders', kwargs)
    return ToolResult(True, data=page, message=f"{page['count']} rappel(s) sur {page['total']}.")
