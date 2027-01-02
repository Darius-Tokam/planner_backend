"""V3 one-off route queries. No user place is created or changed."""
from datetime import date, time
from typing import Literal
from unicodedata import normalize

from pydantic import Field, model_validator

from core.models import UserPlace
from services import routing
from services.agent.tools import estimate_trip
from services.agent.tools.base import ToolResult
from .places import candidate

NAME = estimate_trip.NAME
DESCRIPTION = (
    "Estime distance, durée et arrivée depuis departure, ou départ depuis arrival. "
    "Par lieu, utilise un identifiant confirmé ou une recherche temporaire au Canada si trip_lookup. "
    "Sans heure fournie demande departure par formulaire avant le calcul. Date seule pour lire le planning."
)
EXCLUSIVE_INPUTS = (("departure", "arrival"), ("origin_id", "origin_query"),
                    ("destination_id", "destination_query"))


class Parametres(estimate_trip.Parametres):
    city_centres: list[Literal["origin", "destination"]] = Field(default_factory=list, max_length=2,
        description="Pour chaque ville sans adresse précise, cherche la municipalité plutôt qu'un établissement.")
    time_source: str | None = Field(None, min_length=1, max_length=160, description=(
        "Citation exacte donnant l’heure ou déléguant explicitement son choix. Jamais une date seule. "
        "Après un formulaire horaire, omets ce champ. Sans heure, demande le départ par ask_question_custom."))
    origin_query: str | None = Field(None, min_length=2, max_length=240, description="Ville ou adresse de départ fournie.")
    destination_query: str | None = Field(None, min_length=2, max_length=240, description="Ville ou adresse d’arrivée fournie.")
    origin_ref: str | None = Field(None, pattern="^[a-f0-9]{16}$", description="Candidat vérifié pour origin_query.")
    destination_ref: str | None = Field(None, pattern="^[a-f0-9]{16}$", description="Candidat vérifié pour destination_query.")

    @model_validator(mode="after")
    def validate_inputs(self):
        for side in ("origin", "destination"):
            if getattr(self, side + "_ref") and not getattr(self, side + "_query"):
                raise ValueError("Une référence exige la requête de lieu correspondante.")
        if any(getattr(self, k) is not None for pair in EXCLUSIVE_INPUTS for k in pair):
            for pair in EXCLUSIVE_INPUTS:
                if sum(bool(getattr(self, k)) for k in pair) != 1:
                    raise ValueError("Indique exactement un paramètre parmi " + ", ".join(pair))
        date.fromisoformat(self.date)
        return self


PARAMETERS = Parametres.model_json_schema()


def _key(text):
    return " ".join(normalize("NFC", text).casefold().replace(",", " ").split())


def supplied_time(run, args):
    """An exact source is evidence of provenance, not a semantic proof of intent."""
    key = "departure" if args.get("departure") else "arrival"
    clock = args.get(key)
    if not clock:
        return True  # Agenda read without endpoints.
    sources = [run.prompt]
    for question, answer in run.interactions.filter(status="answered").exclude(
            kind="confirmation").order_by("-created_at").values_list("question", "answer"):
        if question.get("target_tool") == NAME and {"departure", "arrival"}.intersection(answer.get("fields", {})):
            return answer["fields"].get(key) == clock
        sources.append(answer.get("text", ""))
        for field in question.get("fields", []):
            if field.get("type") == "time" and answer.get("fields", {}).get(field["id"]) == clock:
                return True
    quote = (args.get("time_source") or "").strip()
    if any(clock in text for text in sources if text):
        return True
    sources.extend(turn.get("request", "") for turn in run.context.get("recent_turns", []))
    return bool(quote) and any(quote.casefold() in text.casefold() for text in sources if text)


def resolve(user, which, args):
    if key := args.get(which + "_id"):
        place = UserPlace.objects.filter(user=user, confirmed=True, pk=key).first()
        return (place, False) if place else ToolResult(False, cause="invalid_place",
            message="Lieu personnel inconnu. Vérifie les lieux enregistrés.")
    query = args[which + "_query"]
    ref = args.get(which + "_ref")
    city_only = which in args.get("city_centres", [])
    rows = routing.photon_search(query, city_only=city_only)
    facts = {"field": which + "_query", "query": query, "city_only": city_only, "stage": "geocoding"}
    if rows is None:
        return ToolResult(False, cause="route_unavailable", data=facts,
                          message="La recherche de ce lieu n’a pas abouti lors de cet appel.")
    if not rows:
        return ToolResult(False, cause="place_not_found", data=facts,
                          message="Aucun résultat avec ces filtres. lookup_places inclut les secteurs.")
    candidates = [candidate(query, row) for row in rows]
    # Only a single exact result or an explicitly selected reference binds a point.
    # Never prefer a short homonymous label merely because it matches verbatim.
    if ref:
        rows = [row for row, item in zip(rows, candidates) if item["ref"] == ref]
    elif len(rows) == 1 and _key(query) not in {_key(rows[0]["name"]), _key(rows[0]["label"])}:
        rows = []
    if len(rows) != 1:
        return ToolResult(False, cause="ambiguous_place", data={**facts, "candidates": candidates,
                          "choices": list(dict.fromkeys(item["label"] for item in candidates))},
                          message="Aucun point sélectionné. Vérifie les candidats et réutilise la requête, le filtre et la référence.")
    row = rows[0]
    point = UserPlace(user=user, name=row["label"], latitude=row["latitude"], longitude=row["longitude"])
    return point, row["city"]


def execute(user, **args):
    if not args.get("origin_query") and not args.get("destination_query"):
        return estimate_trip.execute(user, **args)
    mode = args.get("mode") or "drive"
    if mode != "transit" and not routing.osrm_url(mode):
        return ToolResult(False, cause="route_unavailable", message="Calcul indisponible pour ce mode de transport.")
    places, centres = [], []
    for which in ("origin", "destination"):
        resolved = resolve(user, which, args)
        if isinstance(resolved, ToolResult):
            return resolved
        place, centre = resolved
        places.append(place)
        if centre:
            centres.append(which)
    depart = bool(args.get("departure"))
    anchor = time.fromisoformat(args["departure" if depart else "arrival"])
    result = estimate_trip.timed_estimate(*places, date.fromisoformat(args["date"]), anchor,
                                         depart, mode, temporary=True)
    if result.success:
        result.data.update(city_centres=centres, temporary=True, attribution="© les contributeurs d’OpenStreetMap")
    else:
        result.data.update(stage="routing", origin=places[0].name, destination=places[1].name, mode=mode)
        result.message = "Les deux points ont été trouvés. Aucun itinéraire vérifié pour ces points et ce mode."
    return result
