"""Location input: coordinate parsing (M1a), the Turkey check with a place name (M1b); search in M2."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable

from backend import boundaries, cache, config, http_client
from backend.errors import ApiError

log = logging.getLogger("gridlens.geocode")

MSG_EMPTY_QUERY = "Bir adres ya da koordinat yazın."
MSG_INVALID_FORMAT = "Koordinat biçimi tanınmadı. Önce enlemi, sonra boylamı yazın; ör. 39.92, 32.85 ya da 39,92 32,85."
MSG_OUT_OF_RANGE = "Koordinat geçersiz. Enlem -90 ile 90, boylam -180 ile 180 arasında olmalı."
MSG_NOT_FOUND = "Adres bulunamadı. İl ve ilçe adını ekleyerek tekrar deneyin."
MSG_SEARCH_FAILED = "Adres araması şu an yapılamıyor. Birkaç dakika sonra tekrar deneyin."
MSG_SEARCH_DISABLED = "Adres araması şu an kapalı. Koordinat yazın ya da haritaya tıklayın."
MSG_QUERY_TOO_LONG = "Arama metni çok uzun. Daha kısa bir adres yazın."

# One number with an optional sign and either a decimal point or a decimal comma.
_NUMBER = r"[+-]?\d+(?:[.,]\d+)?"
_DOT_NUMBER = r"[+-]?\d+(?:\.\d+)?"

# "39.92, 32.85" or "39.92,32.85": decimal points, comma separator.
_COMMA_SEPARATED = re.compile(rf"^({_DOT_NUMBER})\s*,\s*({_DOT_NUMBER})$")
# "39,92; 32,85" or "39.92;32.85": semicolon separator, either decimal mark.
_SEMICOLON_SEPARATED = re.compile(rf"^({_NUMBER})\s*;\s*({_NUMBER})$")
# "39.92 32.85" or "39,92 32,85": whitespace separator, either decimal mark.
_SPACE_SEPARATED = re.compile(rf"^({_NUMBER})\s+({_NUMBER})$")

# A lone five-digit number cannot be a coordinate; in Turkey it is a postal code, so it is searched.
_POSTAL_CODE = re.compile(r"^\d{5}$")

# Text made only of characters that appear in coordinates is treated as a coordinate attempt.
_NUMERIC_LOOKING = re.compile(r"^[\d\s.,;+\-°]+$")


def _to_float(token: str) -> float:
    return float(token.replace(",", "."))


def looks_like_coordinates(text: str) -> bool:
    if _POSTAL_CODE.match(text.strip()):
        return False
    return bool(_NUMERIC_LOOKING.match(text)) and any(ch.isdigit() for ch in text)


def parse_coordinates(text: str) -> tuple[float, float] | None:
    """Return (lat, lon) for the accepted formats, or None if the text is not one of them.

    The order is always latitude, longitude. Ranges are not checked here.
    """
    cleaned = text.strip().replace("−", "-")  # Unicode minus sign
    match = _COMMA_SEPARATED.match(cleaned)
    if match:
        # "39,92" could be one number with a decimal comma: two integers need a space after the comma.
        has_point = "." in match.group(1) or "." in match.group(2)
        if has_point or re.search(r",\s", cleaned):
            return _to_float(match.group(1)), _to_float(match.group(2))
        return None
    for pattern in (_SEMICOLON_SEPARATED, _SPACE_SEPARATED):
        match = pattern.match(cleaned)
        if match:
            return _to_float(match.group(1)), _to_float(match.group(2))
    return None


def format_coordinate(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def geocode(query: str) -> dict:
    """Resolve the single input box: coordinates now, addresses from M2 on."""
    text = (query or "").strip()
    if not text:
        raise ApiError("empty_query", MSG_EMPTY_QUERY)

    coords = parse_coordinates(text)
    if coords is not None:
        lat, lon = coords
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
        return {
            "candidates": [
                {"name": f"{format_coordinate(lat)}, {format_coordinate(lon)}", "lat": lat, "lon": lon, "kind": "coordinate"}
            ]
        }

    if looks_like_coordinates(text):
        raise ApiError("invalid_coordinate_format", MSG_INVALID_FORMAT)

    if len(text) > config.SEARCH_MAX_LENGTH:
        raise ApiError("query_too_long", MSG_QUERY_TOO_LONG)
    candidates = search(text)
    if not candidates:
        raise ApiError("address_not_found", MSG_NOT_FOUND, 404)
    return {"candidates": candidates}


# Reverse geocoding (Nominatim) -------------------------------------------------

EMPTY_NAMES = {"display_name": None, "province": None, "district": None}


class RateLimiter:
    """Allow one call per min_interval seconds across all threads."""

    def __init__(
        self,
        min_interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            if now < self._next_allowed:
                self._sleep(self._next_allowed - now)
                now = self._next_allowed
            self._next_allowed = now + self.min_interval


nominatim_limiter = RateLimiter(config.NOMINATIM_MIN_INTERVAL_SECONDS)


def place_names(address: dict) -> dict:
    """Map a Nominatim jsonv2 address to province, district and a short "İlçe, İl" name."""
    province = address.get("province") or address.get("state")
    city = address.get("city")
    district = address.get("town") or (city if city and city != province else None) or address.get("county")
    if district == province:
        district = None
    display = ", ".join(part for part in (district, province) if part) or None
    return {"display_name": display, "province": province, "district": district}


def reverse_cache_key(lat: float, lon: float) -> tuple[str, str]:
    decimals = config.REVERSE_CACHE_DECIMALS
    return f"{lat:.{decimals}f}", f"{lon:.{decimals}f}"


_inflight_lock = threading.Lock()
_inflight: dict[str, threading.Lock] = {}


def _key_lock(key: str) -> threading.Lock:
    with _inflight_lock:
        return _inflight.setdefault(key, threading.Lock())


def nominatim_available() -> bool:
    if not config.NOMINATIM_ENABLED:
        return False
    if not config.CONTACT_EMAIL:
        log.warning("CONTACT_EMAIL is empty; skipping Nominatim (its policy requires an identifying User-Agent)")
        return False
    return True


def _nominatim_get(path: str, params: dict):
    return http_client.get(
        f"{config.NOMINATIM_BASE_URL}/{path}",
        source="nominatim",
        params={**params, "format": "jsonv2", "accept-language": "tr"},
        headers={"User-Agent": config.NOMINATIM_USER_AGENT, "Accept-Language": "tr"},
        throttle=nominatim_limiter.wait,
    )


def _remember_failure(key: str) -> dict:
    cache.set("nominatim_reverse", key, dict(EMPTY_NAMES), expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS)
    return dict(EMPTY_NAMES)


def reverse_geocode(lat: float, lon: float) -> dict:
    """Province and district for a point in Turkey. Never raises: on failure the names stay empty."""
    rlat, rlon = reverse_cache_key(lat, lon)
    key = f"{rlat},{rlon}"
    cached = cache.get("nominatim_reverse", key, config.REVERSE_CACHE_TTL_SECONDS)
    if cached is not cache.MISS:
        return cached
    if not nominatim_available():
        return dict(EMPTY_NAMES)

    # Single flight per cell: concurrent lookups of the same cell send one query, the rest read the cache.
    with _key_lock(key):
        cached = cache.get("nominatim_reverse", key, config.REVERSE_CACHE_TTL_SECONDS)
        if cached is not cache.MISS:
            return cached
        try:
            return _fetch_reverse(key, rlat, rlon)
        except Exception:  # noqa: BLE001  the endpoint must never fail because of the name lookup
            log.exception("Nominatim reverse lookup failed unexpectedly")
            return _remember_failure(key)


def _fetch_reverse(key: str, rlat: str, rlon: str) -> dict:
    try:
        response = _nominatim_get("reverse", {"lat": rlat, "lon": rlon, "zoom": 10})
    except http_client.ExternalServiceError as exc:
        log.warning("Nominatim reverse failed: %s", exc)
        return _remember_failure(key)

    if response.status_code != 200:
        log.warning("Nominatim reverse returned HTTP %d", response.status_code)
        return _remember_failure(key)

    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not ("error" in body or isinstance(body.get("address"), dict)):
        # A maintenance or proxy page sent with HTTP 200 is a transient failure, not an answer.
        log.warning("Nominatim reverse returned an unexpected body")
        return _remember_failure(key)

    # {"error": "Unable to geocode"} is a real, stable answer: cache it like any other.
    names = dict(EMPTY_NAMES) if "error" in body else place_names(body["address"])
    cache.set("nominatim_reverse", key, names)
    return names


def location(lat: float, lon: float) -> dict:
    """Turkey check from the boundary files; the place name is looked up only for valid points."""
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
    status = boundaries.classify(lat, lon)
    names = reverse_geocode(lat, lon) if status == boundaries.STATUS_OK else dict(EMPTY_NAMES)
    return {
        "status": status,
        "swap_suggested": boundaries.swap_suggested(lat, lon, status),
        "lat": lat,
        "lon": lon,
        **names,
    }


# Address search (Nominatim) -----------------------------------------------------------

_SEARCH_FAILED = {"failed": True}


def _first_part(item: dict, address: dict) -> str:
    """The most specific readable label: the name, else street and house number, else the locality."""
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    road, number = address.get("road"), address.get("house_number")
    if road:
        return f"{road} {number}" if number else road  # Turkish order: "Atatürk Bulvarı 12"
    for field in ("neighbourhood", "quarter", "suburb", "village", "hamlet"):
        if address.get(field):
            return address[field]
    first = str(item.get("display_name") or "").split(",")[0].strip()
    return "" if first.isdigit() else first  # a bare house number says nothing on its own


def candidate_name(item: dict) -> str:
    """"Kızılay Mahallesi, Çankaya, Ankara": name, district and province without repeats."""
    address = item.get("address") if isinstance(item.get("address"), dict) else {}
    names = place_names(address)
    first = _first_part(item, address)
    parts: list[str] = []
    for part in (first, names["district"], names["province"]):
        if part and part.casefold() not in {p.casefold() for p in parts}:
            parts.append(part)
    return ", ".join(parts)


# Places and administrative units outrank stations, parks, junctions... with the same name (Decision 19).
PLACE_CATEGORIES = frozenset({"place", "boundary"})


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def _same_place(a: dict, b: dict) -> bool:
    d = distance_km(a["lat"], a["lon"], b["lat"], b["lon"])
    if d <= config.DEDUPE_ANY_NAME_KM:
        return True
    return d <= config.DEDUPE_SAME_NAME_KM and a["name"].casefold() == b["name"].casefold()


def dedupe_candidates(items: list[dict], limit: int) -> list[dict]:
    """Merge candidates that point at the same place and keep the best of each group.

    items keep the service's order (most relevant first) and carry a "priority" (0 = place or
    administrative unit, 1 = anything else). The merged row stays where its group first appeared;
    within a same-name group the place-like item's point is used.
    """
    kept: list[dict] = []
    for item in items:
        match = next((k for k in kept if _same_place(k, item)), None)
        if match is None:
            kept.append(dict(item))
        # Only a same-name duplicate may take the row over (the district instead of its station);
        # a nearby place with another name never replaces what the service ranked higher
        # ("Bilkent Üniversitesi" must not turn into the dormitory quarter next to it).
        elif item["priority"] < match["priority"] and item["name"].casefold() == match["name"].casefold():
            match.update(lat=item["lat"], lon=item["lon"], priority=item["priority"])
    return [{key: value for key, value in c.items() if key != "priority"} for c in kept[:limit]]


def _parse_candidates(body: list) -> list[dict]:
    candidates = []
    for item in body:
        if not isinstance(item, dict):
            continue
        try:
            lat, lon = float(item["lat"]), float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        name = candidate_name(item)
        if name:
            priority = 0 if item.get("category") in PLACE_CATEGORIES else 1
            candidates.append({"name": name, "lat": lat, "lon": lon, "kind": "address", "priority": priority})
    return dedupe_candidates(candidates, config.SEARCH_MAX_RESULTS)


def search(text: str) -> list[dict]:
    """Up to 5 distinct candidates in Turkey for a free-text address. Raises ApiError when the service fails."""
    if not config.NOMINATIM_ENABLED:
        raise ApiError("search_disabled", MSG_SEARCH_DISABLED, 503)
    if not nominatim_available():
        raise ApiError("search_disabled", MSG_SEARCH_DISABLED, 503)

    key = f"{config.SEARCH_CACHE_VERSION}|{cache.normalize_text_key(text)}"
    cached = cache.get("nominatim_search", key, config.SEARCH_CACHE_TTL_SECONDS)
    if cached is cache.MISS:
        with _key_lock(f"search:{key}"):
            cached = cache.get("nominatim_search", key, config.SEARCH_CACHE_TTL_SECONDS)
            if cached is cache.MISS:
                cached = _fetch_search(key, " ".join(text.split()))
    if cached == _SEARCH_FAILED:
        raise ApiError("search_unavailable", MSG_SEARCH_FAILED, 503)
    return cached


def _fetch_search(key: str, query: str):
    """Query Nominatim once with the user's text; cache by the normalised key (empty lists too)."""
    try:
        response = _nominatim_get(
            "search", {"q": query, "countrycodes": "tr", "addressdetails": 1, "limit": config.SEARCH_FETCH_LIMIT}
        )
        body = response.json() if response.status_code == 200 else None
    except Exception as exc:  # noqa: BLE001  network, redirect or JSON errors are all transient here
        log.warning("Nominatim search failed: %s", http_client.redact(exc))
        body = None
    try:
        candidates = _parse_candidates(body) if isinstance(body, list) else None
    except Exception:  # noqa: BLE001  an unexpected item shape must not turn into a 500
        log.exception("Nominatim search answer could not be parsed")
        candidates = None
    if candidates is None:
        cache.set("nominatim_search", key, _SEARCH_FAILED, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS)
        return _SEARCH_FAILED
    cache.set("nominatim_search", key, candidates)
    return candidates
