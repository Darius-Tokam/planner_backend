"""Only this adapter may send coordinates outside Planner. Public OSRM is test-only."""

from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from math import ceil
import os
import logging
import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

log = logging.getLogger(__name__)


@lru_cache(maxsize=2)
def aws(service):
    import boto3
    from botocore.config import Config

    return boto3.client(
        service,
        region_name=os.environ.get("PLANNER_LOCATION_REGION", "ca-central-1"),
        config=Config(
            connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1}
        ),
    )


def enabled():
    return os.getenv("PLANNER_ROUTING") == "aws"


def candidates(query):
    """A lookup does not save an address. GetPlace(Storage) follows explicit selection."""
    if not enabled():
        return []
    try:
        rows = aws("geo-places").search_text(
            QueryText=query,
            Language="fr",
            MaxResults=4,
            Filter={"IncludeCountries": ["CAN"]},
            IntendedUse="SingleUse",
        )["ResultItems"]
        return [
            {"id": r["PlaceId"], "label": r["Address"]["Label"]}
            for r in rows
            if r.get("PlaceId")
        ]
    except Exception as exc:
        log.warning("Place search failed (%s)", type(exc).__name__)
        return []


def selected(key):
    try:
        if not enabled():
            return None
        result = aws("geo-places").get_place(
            PlaceId=key, Language="fr", IntendedUse="Storage"
        )
        lon, lat = result["Position"]
        return dict(
            address=result["Address"]["Label"],
            latitude=lat,
            longitude=lon,
            confirmed=True,
        )
    except Exception as exc:
        log.warning("Place lookup failed (%s)", type(exc).__name__)
        return None


def _point(coords):
    return {"location": {"latLng": {"latitude": coords[1], "longitude": coords[0]}}}


def _transit(origin, destination, when, depart=False):
    key = os.environ.get("GOOGLE_ROUTES_API_KEY")
    if not key:
        return None
    response = requests.post(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        json={
            "origin": _point(origin),
            "destination": _point(destination),
            "travelMode": "TRANSIT",
            ("departureTime" if depart else "arrivalTime"): when.isoformat(),
            "languageCode": "fr-CA",
        },
        headers={
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": "routes.duration,routes.distanceMeters,routes.legs.steps.staticDuration,routes.legs.steps.transitDetails.stopDetails.departureTime",
        },
        timeout=(2, 4),
    )
    response.raise_for_status()
    from django.utils.dateparse import parse_datetime

    for route in response.json().get("routes", []):
        walk = 0
        for step in route["legs"][0]["steps"]:
            if "transitDetails" in step:
                bus = parse_datetime(
                    step["transitDetails"]["stopDetails"]["departureTime"]
                )
                if depart:
                    # Google's duration starts at the first step, not at the requested instant.
                    initial_wait = max(0, (bus - when).total_seconds() - walk)
                    seconds = initial_wait + float(route["duration"][:-1])
                else:
                    seconds = (when - bus).total_seconds() + walk
                if seconds > 0:
                    return {
                        "minutes": ceil(seconds / 60),
                        "metres": route["distanceMeters"],
                        "provider": "Google Maps",
                        "includes_wait": True,
                    }
                break
            walk += float(step.get("staticDuration", "0s")[:-1])
    return None


def _road(origin, destination, mode, when, depart):
    if enabled():
        req = dict(
            Origin=origin,
            Destination=destination,
            TravelMode="Pedestrian" if mode == "walk" else "Car",
            LegAdditionalFeatures=["Summary"],
        )
        req["DepartureTime" if depart else "ArrivalTime"] = when.isoformat()
        if mode == "drive":
            req["Traffic"] = {"Usage": "UseTrafficData"}
        route = aws("geo-routes").calculate_routes(**req)["Routes"][0]["Summary"]
        return route["Duration"], route["Distance"], "Amazon Location"
    # No silent fall-through from AWS to a public endpoint.
    if (
        settings.DEBUG
        and mode == "drive"
        and os.getenv("PLANNER_ROUTING") == "osrm-test"
    ):
        points = ";".join(
            f"{float(lon):.7f},{float(lat):.7f}" for lon, lat in (origin, destination)
        )
        response = requests.get(
            "https://router.project-osrm.org/route/v1/driving/" + points,
            params={"overview": "false"},
            headers={
                "User-Agent": "PlannerAI-Saguenay-validation/1.0 (https://planneria.app)"
            },
            timeout=(2, 6),
        )
        response.raise_for_status()
        route = response.json()["routes"][0]
        return route["duration"], route["distance"], "OSRM · OpenStreetMap"
    return None


def estimate(a, b, when, *, depart=False, mode=None, gps=False):
    """Directed duration at a specific instant. Unknown is never a zero-minute route."""
    mode = mode or b.travel_mode
    if a and a.pk and a.pk == b.pk:
        return dict(minutes=0, metres=0, provider="Même lieu", mode=mode)
    if not a or not a.has_coordinates or not b.has_coordinates:
        return None
    origin, destination = [a.longitude, a.latitude], [b.longitude, b.latitude]
    if origin == destination:
        return dict(minutes=0, metres=0, provider="Même lieu", mode=mode)
    now = timezone.now()
    near = (when - now).total_seconds() <= 3600
    key = (
        "journey:"
        + sha256(
            repr(
                (
                    b.user_id,
                    os.getenv("PLANNER_ROUTING"),
                    origin,
                    destination,
                    mode,
                    depart,
                    int(when.timestamp()),
                    near,
                )
            ).encode()
        ).hexdigest()
    )
    try:
        if mode == "transit":
            path = os.getenv("PLANNER_STS_GTFS")
            if path is None:
                from pathlib import Path
                bundled = Path(__file__).with_name("sts.gtfs.zip")
                if bundled.is_file():
                    path = str(bundled)
            if path:
                from services.sts_transit import direct

                try:
                    result = direct(path, origin, destination, when, depart)
                except (OSError, ValueError, KeyError) as exc:
                    log.warning("Local timetable unavailable (%s)", type(exc).__name__)
                    result = None
                if result:
                    return result
            result = _transit(origin, destination, when, depart)
            return dict(result, mode=mode) if result else None
        cached = None if gps else cache.get(key)
        if cached is None and enabled() and not gps:
            from core.models import RouteEstimate

            cached = (
                RouteEstimate.objects.filter(user_id=b.user_id, pk=key, expires__gt=now)
                .values_list("value", flat=True)
                .first()
            )
        if cached is not None:
            return cached or None
        route = _road(origin, destination, mode, when, depart)
        if not route:
            return None
        seconds, metres, provider = route
        if seconds <= 0 or metres < 0:
            return None
        result = dict(
            minutes=ceil(seconds / 60),
            metres=round(metres),
            provider=provider,
            mode=mode,
            traffic=provider == "Amazon Location" and mode == "drive",
            checked=now.isoformat(),
        )
        if not gps:
            ttl = 180 if near else 1800
            if enabled():
                RouteEstimate.objects.update_or_create(
                    key=key,
                    defaults=dict(
                        value=result,
                        user_id=b.user_id,
                        expires=now + timedelta(seconds=ttl),
                    ),
                )
            else:
                cache.set(key, result, ttl)
        return result
    except Exception as exc:
        log.warning("Route unavailable (%s)", type(exc).__name__)
        if not gps and mode != "transit":
            cache.set(key, {}, 30)
        return None
