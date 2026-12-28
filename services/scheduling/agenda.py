"""Non-blocking commitments, grouped by local day without inventing reservations."""
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone

from core.models import Reminder, Task


def agenda_by_day(user, start, days=1):
    first = timezone.make_aware(datetime.combine(start, time.min))
    end = first + timedelta(days=days)
    result = defaultdict(list)
    tasks = Task.objects.filter(user=user, completed=False).filter(
        Q(deadline__gte=first, deadline__lt=end) | Q(alert_at__gte=first, alert_at__lt=end))
    for task in tasks.only('title', 'deadline', 'alert_at').order_by('pk'):
        times = {}
        for field in ('deadline', 'alert_at'):
            stamp = getattr(task, field)
            if stamp and first <= stamp < end:
                local = timezone.localtime(stamp)
                item = times.setdefault(local.date(), dict(type='task', task_id=task.pk, title=task.title))
                if field == 'deadline' and local.time() == time.min and not task.alert_at:
                    item['deadline_date'] = local.date().isoformat()
                else:
                    item[field] = local.strftime('%H:%M')
        for day, item in times.items():
            result[day].append(item)
    reminders = Reminder.objects.filter(user=user, status='pending', due_at__gte=first, due_at__lt=end)
    for reminder in reminders.order_by('due_at', 'pk'):
        local = timezone.localtime(reminder.due_at)
        result[local.date()].append(dict(type='reminder', reminder_id=reminder.pk,
                                         title=reminder.title, due_at=local.strftime('%H:%M')))
    return result
