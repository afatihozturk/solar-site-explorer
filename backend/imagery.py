"""When was the satellite image at a point taken? (Decision 21)

Esri World Imagery: Esri's keyless World Imagery Metadata service answers an identify request with the
capture date (SRC_DATE, yyyymmdd), resolution and provider of the image under a point. The service
address changes with every Wayback release, so the newest release is read from the Wayback config once
a day. A Wayback release can lag the live map by a few weeks; its date goes into the answer.

EOX: the basemap is a yearly cloudless composite, so the year of the layer is the answer.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date

from backend import basemap, boundaries, cache, config, http_client
from backend.errors import ApiError

log = logging.getLogger("gridlens.imagery")

MSG_UNAVAILABLE = "Görüntü tarihi şu an alınamıyor."
MSG_NOT_IN_TURKEY = {
    boundaries.STATUS_OUTSIDE: "Bu nokta Türkiye sınırları dışında. Türkiye içinde bir nokta seçin.",
    boundaries.STATUS_SEA: "Bu nokta denizde. Kara üzerinde bir nokta seçin.",
}
_RELEASE_TITLE = re.compile(r"Wayback (\d{4}-\d{2}-\d{2})")


def latest_release() -> dict:
    """{"date": "2026-10-29", "url": ".../World_Imagery_Metadata_2026_r10/MapServer"}, cached for a day."""
    cached = cache.get("esri_wayback", "latest", config.ESRI_WAYBACK_CACHE_TTL_SECONDS)
    if isinstance(cached, dict) and cached.get("url"):
        return cached
    response = http_client.get(config.ESRI_WAYBACK_CONFIG_URL, source="esri-wayback")
    if response.status_code != 200:
        raise ValueError(f"wayback config HTTP {response.status_code}")
    best = None
    for item in response.json().values():
        if not isinstance(item, dict):
            continue
        match = _RELEASE_TITLE.search(str(item.get("itemTitle", "")))
        url = item.get("metadataLayerUrl")
        if match and isinstance(url, str) and url.startswith("https://"):
            if best is None or match.group(1) > best["date"]:
                best = {"date": match.group(1), "url": url.rstrip("/")}
    if best is None:
        raise ValueError("no release with a metadata layer in the wayback config")
    cache.set("esri_wayback", "latest", best)
    return best


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _capture_date(value) -> str | None:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{8}", text):
        return None  # "Null" for the coarse world-wide layers
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:])).isoformat()
    except ValueError:
        return None


def pick_source(results: list) -> dict | None:
    """The most detailed dated image under the point (the layer used at the closest zoom levels)."""
    best = None
    for result in results:
        attrs = result.get("attributes") if isinstance(result, dict) else None
        if not isinstance(attrs, dict):
            continue
        captured = _capture_date(attrs.get("SRC_DATE"))
        if captured is None:
            continue
        candidate = {
            "date": captured,
            "source": (attrs.get("NICE_DESC") or "").strip() or None,
            "sensor": (attrs.get("SRC_DESC") or "").strip() or None,
            "resolution_m": _number(attrs.get("SRC_RES")),
            "_level": _number(attrs.get("MaxMapLevel")) or 0,
        }
        rank = (candidate["_level"], -(candidate["resolution_m"] or 1e9))
        if best is None or rank > best[0]:
            best = (rank, candidate)
    if best is None:
        return None
    return {key: value for key, value in best[1].items() if not key.startswith("_")}


def _identify(release: dict, lat: float, lon: float) -> dict | None:
    pad = 0.01
    response = http_client.get(
        f"{release['url']}/identify",
        source="esri-metadata",
        params={
            "f": "json",
            "geometry": f"{lon},{lat}",
            "geometryType": "esriGeometryPoint",
            "sr": 4326,
            "layers": "all",
            "tolerance": 0,
            "mapExtent": f"{lon - pad},{lat - pad},{lon + pad},{lat + pad}",
            "imageDisplay": "400,400,96",
            "returnGeometry": "false",
        },
    )
    body = response.json() if response.status_code == 200 else None
    # ArcGIS reports errors as JSON with HTTP 200, so the shape is checked, not only the status.
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise ValueError(f"identify answer without results (HTTP {response.status_code})")
    return pick_source(body["results"])


def imagery(lat: float, lon: float) -> dict:
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        from backend.geocode import MSG_OUT_OF_RANGE

        raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
    status = boundaries.classify(lat, lon)
    if status != boundaries.STATUS_OK:
        raise ApiError("not_in_turkey", MSG_NOT_IN_TURKEY[status])

    if not basemap.esri_enabled():
        return {"provider": "eox", "year": int(config.EOX_YEAR), "source": "Sentinel-2", "resolution_m": 10.0}

    try:
        release = latest_release()
        key = f"{release['date']}|{lat:.4f},{lon:.4f}"
        cached = cache.get("esri_imagery_date", key, config.IMAGERY_DATE_CACHE_TTL_SECONDS)
        if cached is cache.MISS:
            cached = _identify(release, lat, lon)
            cache.set("esri_imagery_date", key, cached)
    except Exception as exc:  # noqa: BLE001  network, JSON or shape errors: a message, never a 500
        log.warning("imagery date unavailable: %s", http_client.redact(exc))
        raise ApiError("imagery_unavailable", MSG_UNAVAILABLE, 503) from None
    return {"provider": "esri", "release": release["date"], **(cached or {"date": None})}
