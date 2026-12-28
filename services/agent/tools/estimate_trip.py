"""One trip or a preview of the actual journey chain on a date."""

from datetime import date, time
from typing import Literal
from pydantic import BaseModel, Field
from core.models import UserPlace
from services import routing
from services.scheduling.journeys import at, for_date
from .base import ToolResult

NAME = "estimate_trip"
DESCRIPTION = "Trajets déjà prévus (date seule) ou durée entre deux lieux confirmés avec departure OU arrival. Pour une insertion avec marges, utilise find_free_slots."


class Parametres(BaseModel):
    date: str
    origin_id: int | None = Field(None, ge=1)
    destination_id: int | None = Field(None, ge=1)
    arrival: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    departure: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    mode: Literal["walk", "drive", "transit"] | None = None


PARAMETERS = Parametres.model_json_schema()


def execute(user, **kw):
    try:
        day = date.fromisoformat(kw["date"])
        if not any(kw.get(k) for k in ("origin_id", "destination_id", "arrival", "departure")):
            return ToolResult(
                True,
                data={"journeys": for_date(user, day)[1]},
                message="Trajets du jour, avec les éventuelles incertitudes.",
            )
        depart = bool(kw.get("departure"))
        if depart == bool(kw.get("arrival")):
            raise ValueError
        anchor = time.fromisoformat(kw["departure" if depart else "arrival"])
        places = UserPlace.objects.filter(user=user, confirmed=True)
        a, b = (places.get(pk=kw[k]) for k in ("origin_id", "destination_id"))
    except (ValueError, TypeError, KeyError, UserPlace.DoesNotExist):
        return ToolResult(
            False,
            cause="invalid_arguments",
            message="Précise les deux lieux confirmés, la date et une seule heure de départ ou d’arrivée.",
        )
    return timed_estimate(a, b, day, anchor, depart, kw.get("mode"))


def timed_estimate(a, b, day, anchor, depart, mode, *, temporary=False):
    """Return only the routed interval. Appointment buffers belong to scheduling."""
    minute = anchor.hour * 60 + anchor.minute
    result = routing.estimate(a, b, at(day, minute), depart=depart, mode=mode, gps=temporary)
    if result is None:
        return ToolResult(
            False,
            cause="route_unavailable",
            message="Durée indisponible. Demande une estimation à l’utilisateur.",
        )
    start = minute if depart else minute - result["minutes"]
    end = minute + result["minutes"] if depart else minute
    return ToolResult(
        True,
        data=dict(
            result,
            origin=a.name,
            destination=b.name,
            arrival=at(day, end).strftime("%H:%M"),
            arrive_at=at(day, end).isoformat(),
            leave_at=at(day, start).isoformat(),
            time_scope="travel_only",
            validates_appointment=False,
        ),
        message="Départ et arrivée du trajet seul, sans préparation ni marge. Pour vérifier un rendez-vous avec ses marges, appelle find_free_slots avec place_id et la durée.",
    )
