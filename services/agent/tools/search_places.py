"""Resolve personal names without disclosing private coordinates to the model."""

from pydantic import BaseModel, Field
from core.models import UserPlace
from .base import ToolResult

NAME = "search_places"
DESCRIPTION = "Liste les lieux personnels confirmés et leurs identifiants. query recherche parmi leurs noms et surnoms. Si plusieurs correspondent, demande lequel avec ask_question_custom."


class Parametres(BaseModel):
    query: str = Field("", max_length=120)


PARAMETERS = Parametres.model_json_schema()


def execute(user, query="", **kwargs):
    needle = query.strip().casefold()
    places = []
    for p in UserPlace.objects.filter(user=user, confirmed=True).order_by("id"):
        keys = [p.name, *p.aliases.split(",")]
        if not needle or any(needle in v.casefold() for v in keys):
            places.append(
                dict(
                    place_id=p.pk,
                    name=p.name,
                    aliases=p.aliases,
                    kind=p.kind,
                    mode=p.travel_mode,
                )
            )
    return ToolResult(
        True,
        data={"places": places, "count": len(places)},
        message="Lieux confirmés."
        if places
        else "Aucun lieu correspondant. Propose ce lien pour ajouter le lieu : [Mes lieux](/profile#mes-lieux).",
    )
