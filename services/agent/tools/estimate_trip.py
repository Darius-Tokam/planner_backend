"""One trip or a preview of the actual journey chain on a date."""

from datetime import date, time
from typing import Literal
from pydantic import BaseModel, Field
from core.models import UserPlace
from services import routing
from services.scheduling.journeys import at, for_date
from .base import ToolResult

NAME = "estimate_trip"
DESCRIPTION = "Durée brute entre deux lieux ou trajets déjà planifiés. Pour proposer un créneau avec trajet et marges, utilise find_free_slots avec place_id et la durée de l’activité."


class Parametres(BaseModel):
    date: str
    origin_id: int | None = Field(None, ge=1)
    destination_id: int | None = Field(None, ge=1)
    arrival: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    mode: Literal["walk", "drive", "transit"] | None = None


PARAMETERS = Parametres.model_json_schema()


def execute(user, **kw):
    try:
        day = date.fromisoformat(kw["date"])
        if not any(kw.get(k) for k in ("origin_id", "destination_id", "arrival")):
            return ToolResult(
                True,
                data={"journeys": for_date(user, day)[1]},
                message="Trajets du jour, avec les éventuelles incertitudes.",
            )
        arrival = time.fromisoformat(kw["arrival"])
        places = UserPlace.objects.filter(user=user, confirmed=True)
        a, b = (places.get(pk=kw[k]) for k in ("origin_id", "destination_id"))
    except (ValueError, TypeError, KeyError, UserPlace.DoesNotExist):
        return ToolResult(
            False,
            cause="invalid_arguments",
            message="Précise le départ, la destination, la date et l’heure d’arrivée.",
        )
    minute = arrival.hour * 60 + arrival.minute
    result = routing.estimate(a, b, at(day, minute), mode=kw.get("mode"))
    if result is None:
        return ToolResult(
            False,
            cause="route_unavailable",
            message="Durée indisponible. Demande une estimation à l’utilisateur.",
        )
    return ToolResult(
        True,
        data=dict(
            result,
            origin=a.name,
            destination=b.name,
            arrival=kw["arrival"],
            leave_at=at(day, minute - result["minutes"]).isoformat(),
            preparation_minutes=user.profile.prep_time_minutes,
            safety_margin_minutes=user.profile.safety_margin_minutes,
            validates_appointment=False,
        ),
        message="Trajet brut. Pour vérifier un rendez-vous avec ses marges, appelle find_free_slots avec place_id et la durée.",
    )
