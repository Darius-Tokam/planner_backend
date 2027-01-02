"""Canadian public weather reports. Only a public station ID leaves Planner."""
import re
import unicodedata
from datetime import timedelta
from typing import Literal

import requests
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from pydantic import BaseModel, Field, StringConstraints
from typing_extensions import Annotated

from services.agent.tools.base import ToolResult

NAME = 'get_weather'
DESCRIPTION = (
    "Météo officielle au Canada. current pour maintenant, hourly pour choisir une heure "
    "dans les prochaines 24 h, forecast pour les prochains jours. Lecture seule."
)
URL = 'https://api.weather.gc.ca/collections/citypageweather-realtime/items'
RELAY = 'https://planneria.app/api/weather/'
PREFER_RELAY = 'weather:eccc:prefer_relay'
SOURCE = 'Environnement et Changement climatique Canada'


class Parametres(BaseModel):
    city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] = Field(
        description="Municipalité canadienne uniquement, sans adresse ni province.")
    province: str | None = Field(None, pattern='^[A-Za-z]{2}$', description="Code postal provincial, ex. QC.")
    view: Literal['current', 'hourly', 'forecast'] = 'forecast'


PARAMETERS = Parametres.model_json_schema()


def _download(site):
    # Some worker networks time out connecting to ECCC. The alternate path serves
    # the same public documents, never a user-supplied URL or a different forecast.
    params = {'f': 'json'}
    if not site:
        params.update(properties='name.fr,name.en', skipGeometry='true', limit=2000)
    direct = (URL + ('/' + site if site else ''), params)
    relay = (RELAY + (site or 'cities'), None)
    preferred, backup = (relay, direct) if cache.get(PREFER_RELAY) else (direct, relay)

    def read(target):
        url, query = target
        response = requests.get(url, params=query,
                                headers={'User-Agent': 'PlannerAI/1.0 (https://planneria.app)'},
                                timeout=(2, 7 if target == relay else 5), allow_redirects=False)
        if target == relay and response.status_code >= 500:
            raise requests.ConnectionError('weather relay unavailable')
        if response.status_code != 200:
            raise ValueError('weather provider unavailable')
        return response.json()

    try:
        return read(preferred)
    except (requests.ConnectionError, requests.Timeout):
        payload = read(backup)
        cache.set(PREFER_RELAY, backup == relay, timeout=600)
        return payload


def _fetch(site=None):
    # Cache public documents only. Never send model text, GPS or account data.
    key = 'weather:eccc:v1:' + (site or 'cities')
    document = cache.get(key)
    if document is not None:
        return document
    payload = _download(site)
    if site:
        document = payload['properties']
        if document['identifier'] != site:
            raise ValueError('unexpected station')
    else:
        rows = payload['features']
        if not rows or len(rows) != payload['numberMatched']:
            raise ValueError('incomplete city catalogue')
        document = [(row['id'], row['properties']['name']) for row in rows
                    if re.fullmatch('[a-z]{2}-[a-z0-9]+', row['id'])]
    cache.set(key, document, timeout=300 if site else 86400)
    return document


def _key(name):
    return ''.join(c for c in unicodedata.normalize('NFKD', name.casefold()) if c.isalnum())


def _fr(obj, *path):
    for key in (*path, 'fr'):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _time(value):
    stamp = parse_datetime(value) if isinstance(value, str) else None
    if stamp and timezone.is_aware(stamp):
        return timezone.localtime(stamp)


def _conditions(row, stamp):
    values = {
        'at': stamp.isoformat(timespec='minutes'),
        'conditions': _fr(row, 'condition'),
        'temp_c': _fr(row, 'temperature', 'value'),
        'wind_chill_c': _fr(row, 'windChill', 'value'),
        'wind_kmh': _fr(row, 'wind', 'speed', 'value'),
        'humidity_pct': _fr(row, 'relativeHumidity', 'value'),
        'precipitation_probability_pct': _fr(row, 'lop', 'value'),
    }
    return {k: v for k, v in values.items() if v is not None}


def _report(doc, view, now):
    data = {'source': SOURCE, 'city': _fr(doc, 'name'), 'province': doc['identifier'][:2].upper(),
            'timezone': timezone.get_current_timezone_name()}
    current = doc.get('currentConditions') or {}
    observed = _time(_fr(current, 'timestamp'))
    if observed and now - timedelta(hours=3) <= observed <= now:
        observation = _conditions(current, observed)
        if len(observation) > 1:
            data['observation'] = observation
    if view != 'current':
        group = doc.get('hourlyForecastGroup' if view == 'hourly' else 'forecastGroup') or {}
        issued = _time(_fr(group, 'timestamp'))
        if issued and now - timedelta(hours=18) <= issued <= now:
            data['issued_at'] = issued.isoformat(timespec='minutes')
            if view == 'hourly':
                data['hourly'] = [
                    _conditions(row, stamp) for row in group.get('hourlyForecasts', [])
                    if (stamp := _time(row.get('timestamp'))) and now <= stamp <= now + timedelta(days=1)
                ][:24]
            else:
                # Keep the provider's period names instead of assigning arbitrary dates to nights.
                data['forecast'] = [
                    {'period': _fr(row, 'period', 'textForecastName'), 'summary': _fr(row, 'textSummary')}
                    for row in group.get('forecasts', []) if _fr(row, 'textSummary')
                ][:14]
    alerts = []
    for warning in doc.get('warnings') or []:
        expiry = _time(_fr(warning, 'expiryTime'))
        if expiry and expiry > now and _fr(warning, 'description'):
            alerts.append({'title': _fr(warning, 'description'), 'expires_at': expiry.isoformat(timespec='minutes')})
    if alerts:
        data['active_alerts'] = alerts
    return data


def execute(user, city, province=None, view='forecast'):
    try:
        query = _key(city)
        matches = [(site, names['fr']) for site, names in _fetch()
                   if (not province or site[:2] == province.lower())
                   and query and query in {_key(n) for n in names.values() if n}]
        if not matches:
            return ToolResult(False, cause='place_not_found',
                              data={'city': city, 'province': province, 'source': SOURCE},
                              message="Aucune station à ce nom dans ce périmètre. lookup_places fournit la municipalité d’un secteur.")
        if len(matches) > 1:
            return ToolResult(False, cause='ambiguous_place',
                              data={'choices': [f'{name}, {site[:2].upper()}' for site, name in matches]},
                              message="Plusieurs villes correspondent. Fais préciser la province.")
        doc = _fetch(matches[0][0])
        data = _report(doc, view, timezone.now())
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError):
        return ToolResult(False, cause='weather_unavailable', message="Le service météo canadien est indisponible.")
    if not data.get('observation' if view == 'current' else view):
        return ToolResult(False, cause='weather_unavailable',
                          message="Aucune donnée récente pour cette période. Ne déduis pas la météo manquante.")
    return ToolResult(True, data=data, message="Données météo canadiennes. Signale toute alerte active pertinente.")
