"""Web and iOS departure alerts. Called by the short tick worker, even when the app is closed."""

from datetime import timedelta
import logging

from django.contrib.auth import get_user_model
from django.db import transaction

from core.models import UserPlace, PushSendLog, RouteEstimate
from services.notification_delivery import has_device, send_visible
from services.scheduling.constraints import fixed_constraints
from services.scheduling.journeys import project

logger = logging.getLogger(__name__)


def notify_due(now):
    RouteEstimate.objects.filter(expires__lte=now).delete()
    ids = UserPlace.objects.filter(confirmed=True).values("user_id")
    for user in (
        get_user_model().objects.filter(pk__in=ids).select_related("profile").iterator()
    ):
        if not has_device(user):
            continue
        try:
            _notify_user(user, now)
        except Exception as exc:
            logger.warning("Departure check failed (%s)", type(exc).__name__)


def _notify_user(user, now):
    minute = now.hour * 60 + now.minute
    for offset in [0, 1] if minute >= 1260 else [0]:
        day = now.date() + timedelta(days=offset)
        due = minute - 1440 * offset
        spans, _ = project(
            user, day, fixed_constraints(user, day, routes=False), due=due
        )
        for span in spans:
            if (
                span.kind not in ("transport", "preparation")
                or not -2 <= span.start - due <= 0
            ):
                continue
            trip = span.source["journey"]
            prefix = "task" if span.source["type"] == "scheduled_task" else "block"
            kind = prefix + ("_prep" if span.kind == "preparation" else "_leave")
            ref = str(span.source["id"]) + span.direction
            with transaction.atomic():
                record, created = PushSendLog.objects.get_or_create(
                    user=user, kind=kind, ref=ref, date=day
                )
                if not created:
                    continue
                sent = send_visible(
                    user,
                    "Prépare-toi"
                    if span.kind == "preparation"
                    else "Départ recommandé",
                    f"{trip['origin']} → {trip['destination']} · {trip['minutes']} min. Départ prévu à {trip['departure']}.",
                    url="/schedule",
                )
                if not sent:
                    record.delete()
