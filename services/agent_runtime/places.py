"""Public Photon facts. References bind a selection to its search, not its rank."""
from pydantic import BaseModel, Field

from services import routing
from services.agent.tools.base import ToolResult
from .store import digest

NAME = "lookup_places"
DESCRIPTION = (
    "Recherche temporaire au Canada, y compris les secteurs et arrondissements. "
    "Renvoie les candidats, leur type, municipalité et région, sans coordonnées. "
    "Pour un trajet, reprends query et la ref du candidat voulu. Aucun enregistrement."
)


class Parametres(BaseModel):
    query: str = Field(min_length=2, max_length=240, description="Localité ou adresse fournie, sans texte du fil.")


PARAMETERS = Parametres.model_json_schema()


def candidate(query, row):
    # Recompute on use. A stale reference cannot silently select a different point.
    return {"ref": digest([query, row])[:16],
            **{key: row[key] for key in ("label", "kind", "feature", "municipality", "region")
               if row.get(key)}}


def execute(user, query):
    rows = routing.photon_search(query)
    if rows is None:
        return ToolResult(False, cause="route_unavailable", data={"stage": "geocoding"},
                          message="La recherche de lieux n’a pas répondu à cette requête.")
    return ToolResult(True, data={"query": query, "candidates": [candidate(query, row) for row in rows],
                                 "attribution": "© les contributeurs d’OpenStreetMap"})
