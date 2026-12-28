"""Optional legacy lookup. Only send addresses to an explicitly configured private endpoint."""

import os
import json
import logging
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)


_USER_AGENT = "PlannerAI/1.0 (+https://day-wise-bot.vercel.app)"
_TIMEOUT_SECONDS = 4


def geocode_address(address: str):
    """(latitude, longitude) floats pour `address`, ou None si indisponible."""
    address = (address or "").strip()
    endpoint = os.environ.get("PLANNER_LEGACY_GEOCODER", "")
    if not address or not endpoint.startswith("https://"):
        return None

    query = urllib.parse.urlencode(
        {
            "q": address,
            "format": "json",
            "limit": 2,
            "addressdetails": 0,
        }
    )
    url = f"{endpoint}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})

    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # réseau, timeout, JSON, HTTP...
        logger.warning("Geocoding failed (%s)", type(exc).__name__)
        return None

    if not isinstance(payload, list) or len(payload) != 1:
        return None

    try:
        lat = float(payload[0]["lat"])
        lon = float(payload[0]["lon"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    return lat, lon
