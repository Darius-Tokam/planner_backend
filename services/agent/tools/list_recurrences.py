"""Lire les series de taches et rappels."""
from django.contrib.auth.models import User
from pydantic import BaseModel, Field

from core.models import RecurrenceSeries
from .base import ToolResult
from .commun import page_values

NAME = 'list_recurrences'
DESCRIPTION = 'Liste les séries récurrentes vérifiées avant une modification ou un arrêt.'


class Parametres(BaseModel):
    query: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=30, ge=1, le=100)


PARAMETERS = Parametres.model_json_schema()


def execute(user: User, **kwargs) -> ToolResult:
    qs = RecurrenceSeries.objects.filter(user=user, active=True)
    if kwargs.get('query'):
        qs = qs.filter(title__icontains=kwargs['query'])
    entries = qs.order_by('start_date', 'pk').values(
        'id', 'title', 'kind', 'start_date', 'end_date', 'frequency',
        'interval', 'weekdays', 'day_of_month', 'due_time', 'alert_time')
    page = page_values(entries, 'series', kwargs)
    return ToolResult(True, data=page, message=f"{page['count']} série(s) sur {page['total']}.")
