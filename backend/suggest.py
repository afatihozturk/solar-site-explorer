"""Suggestions while typing, from Photon (komoot) (Decision 20).

Nominatim's usage policy forbids autocomplete, so the address box asks Photon while the user types and
Nominatim only when the user presses Enter. Calls go through the server (one User-Agent, a cache, a
small rate limit); after a failure Photon is left alone for a minute and the box says so.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

from backend import cache, config, geocode, http_client
from backend.errors import ApiError

log = logging.getLogger("gridlens.suggest")

MSG_SUGGEST_FAILED = "Öneriler şu an alınamıyor. Enter ile arayabilirsiniz."
CACHE_NAMESPACE = "photon_suggest"
CACHE_VERSION = "v1"

photon_limiter = geocode.RateLimiter(config.PHOTON_MIN_INTERVAL_SECONDS)
_clock: Callable[[], float] = time.monotonic
_paused_until = 0.0
_pause_lock = threading.Lock()


def set_clock(clock: Callable[[], float] | None) -> None:
    """Swap the clock (tests) and clear the pause."""
    global _clock, _paused_until
    _clock = clock or time.monotonic
    _paused_until = 0.0


def _pause() -> None:
    global _paused_until
    with _pause_lock:
        _paused_until = _clock() + config.PHOTON_PAUSE_AFTER_FAILURE_SECONDS


def _paused() -> bool:
    return _clock() < _paused_until


def suggestion_name(props: dict) -> str:
    """"Bilkent, Çankaya, Ankara": name (or street and number), district, province without repeats.

    In Photon's Turkish data the province is "state" and the district (ilçe) is usually "city".
    """
    first = props.get("name")
    if not (isinstance(first, str) and first.strip()):
        street, number = props.get("street"), props.get("housenumber")
        first = f"{street} {number}" if street and number else street
    parts: list[str] = []
    for part in (first, props.get("city"), props.get("state")):
        if isinstance(part, str) and part.strip() and part.strip().casefold() not in {p.casefold() for p in parts}:
            parts.append(part.strip())
    return ", ".join(parts)


def parse_features(body: dict) -> list[dict]:
    west, south, east, north = config.TURKEY_BBOX
    items = []
    for feature in body.get("features") or []:
        if not isinstance(feature, dict):
            continue
        props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
        if str(props.get("countrycode", "")).upper() != "TR":
            continue
        try:
            lon, lat = (float(v) for v in feature["geometry"]["coordinates"][:2])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lon) and south <= lat <= north and west <= lon <= east):
            continue
        name = suggestion_name(props)
        if name:
            priority = 0 if props.get("osm_key") in geocode.PLACE_CATEGORIES else 1
            items.append({"name": name, "lat": lat, "lon": lon, "kind": "address", "priority": priority})
    return geocode.dedupe_candidates(items, config.SEARCH_MAX_RESULTS)


def suggest(query: str) -> dict:
    """Up to 5 distinct suggestions for what the user has typed so far."""
    text = " ".join((query or "").split())
    # Too short, too long or a coordinate: nothing to suggest, and no call is made.
    if (
        not config.PHOTON_ENABLED
        or len(text) < config.SUGGEST_MIN_CHARS
        or len(text) > config.SEARCH_MAX_LENGTH
        or geocode.looks_like_coordinates(text)
        or geocode.parse_coordinates(text) is not None
    ):
        return {"suggestions": []}
    key = f"{CACHE_VERSION}|{cache.normalize_text_key(text)}"
    cached = cache.get(CACHE_NAMESPACE, key, config.SUGGEST_CACHE_TTL_SECONDS)
    if cached is not cache.MISS and isinstance(cached, list):
        return {"suggestions": cached}
    if _paused():
        raise ApiError("suggest_unavailable", MSG_SUGGEST_FAILED, 503)
    suggestions = _fetch(text)
    cache.set(CACHE_NAMESPACE, key, suggestions)
    return {"suggestions": suggestions}


def _fetch(text: str) -> list[dict]:
    west, south, east, north = config.TURKEY_BBOX
    try:
        response = http_client.get(
            f"{config.PHOTON_BASE_URL}/api/",
            source="photon",
            params={"q": text, "limit": config.SUGGEST_FETCH_LIMIT, "bbox": f"{west},{south},{east},{north}"},
            throttle=photon_limiter.wait,
        )
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("unexpected body")
        return parse_features(body)
    except Exception as exc:  # noqa: BLE001  network, status or body errors: tell the user, never a 500
        log.warning("Photon suggestions failed: %s", http_client.redact(exc))
        _pause()
        raise ApiError("suggest_unavailable", MSG_SUGGEST_FAILED, 503) from None
