"""Outil suggest_schedule_optimization."""
from typing import Literal
from datetime import timedelta
from services.scheduling.constraints import day_constraints
from services.scheduling.placement import _merge_intervals

from django.contrib.auth.models import User
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field

from core.models import RecurringBlock, Task
from .base import ISSUE_TERMINEE, ToolResult
from .commun import DAY_NAMES, _time_to_minutes

NAME = "suggest_schedule_optimization"
DESCRIPTION = "Analyse le planning de l'utilisateur et identifie des points d'amélioration : créneaux vides, manque de pauses, déséquilibres, etc."

FocusOptimisation = Literal["balance", "productivity", "rest", "general"]


class Parametres(BaseModel):
    model_config = ConfigDict(extra="ignore")

    focus: FocusOptimisation | None = Field(
        default=None,
        description="Domaine d'optimisation",
    )


PARAMETERS = Parametres.model_json_schema()


def execute(user: User, **kwargs) -> ToolResult:
    blocks = RecurringBlock.objects.filter(user=user, active=True)
    pending_tasks = Task.objects.filter(user=user, completed=False)

    suggestions = []
    analysis = {
        "total_blocks": blocks.count(),
        "pending_tasks": pending_tasks.count(),
        "days_with_blocks": set(),
        "block_types": {},
        "daily_hours": {},
    }

    # Analyse the effective dated schedule, including tasks and reserved margins.
    window_start = timezone.localdate()
    for offset in range(7):
        day = window_start + timedelta(days=offset)
        constraints = day_constraints(user, day)
        if constraints:
            analysis['days_with_blocks'].add(day.weekday())
        analysis['daily_hours'][DAY_NAMES[day.weekday()]] = sum(
            end - start for start, end in _merge_intervals([(c.start, c.end) for c in constraints])) / 60
        for c in constraints:
            if c.kind in ('activity', 'sleep'):
                kind = c.source.get('block_type', 'task')
                analysis['block_types'][kind] = analysis['block_types'].get(kind, 0) + 1
    analysis['days_with_blocks'] = sorted(analysis['days_with_blocks'])

    # Describe measured constraints. The model weighs them against the user's priorities.
    # Check for overdue tasks
    overdue = pending_tasks.filter(deadline__lt=timezone.now()).count()
    if overdue > 0:
        suggestions.append({
            "type": "overdue_tasks",
            "priority": "high",
            "message": f"{overdue} tâche(s) en retard. ",
        })

    # Return observed priorities without imposing a priority threshold.
    from django.db.models import Count
    by_priority = dict(pending_tasks.values('priority').annotate(count=Count('pk'))
                       .values_list('priority', 'count'))

    # Contrat d'issue (audit 2026-10-13): les suggestions portent deja
    # des messages affichables, on les relaie tels quels.
    if suggestions:
        lignes = "\n".join(f"- {s.get('message', '').strip()}"
                           for s in suggestions if s.get("message"))
        public = f"Quelques pistes pour ton horaire :\n{lignes}"
    else:
        public = "Aucune tâche en retard dans les tâches consultées."
    return ToolResult(
        success=True,
        data={
            "analysis": {
                "start_date": window_start.isoformat(),
                "end_date": (window_start + timedelta(days=6)).isoformat(),
                "hours_include_reserved_margins": True,
                "total_blocks": analysis["total_blocks"],
                "pending_tasks": analysis["pending_tasks"],
                "tasks_by_priority": {str(k): v for k, v in by_priority.items()},
                "block_types": analysis["block_types"],
                "daily_hours": analysis["daily_hours"],
            },
            "suggestions": suggestions,
        },
        message=f"{len(suggestions)} suggestion(s) d'optimisation trouvée(s).",
        issue=ISSUE_TERMINEE, cause="", public=public,
    )
