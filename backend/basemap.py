"""Satellite basemap selection and the Esri tile proxy.

With ESRI_API_KEY in .env the default satellite basemap is Esri World Imagery; without it, EOX.
The key is sent to Esri as the token query parameter (the World Imagery service does not accept
the X-Esri-Authorization header), so tiles are fetched here and the browser never sees the key.
"""

from __future__ import annotations

from backend import config, http_client
from backend.errors import ApiError

MSG_TILE_UNAVAILABLE = "Esri uydu görüntüsü şu an alınamıyor. Sokak haritasına geçebilir ya da biraz sonra tekrar deneyebilirsiniz."


def esri_enabled() -> bool:
    return bool(config.ESRI_API_KEY)


def basemap_info() -> dict:
    """Describe the satellite source for the front end. Never includes the key."""
    if esri_enabled():
        return {
            "provider": "esri",
            "name": "Esri World Imagery",
            "tiles": ["/api/tiles/esri/{z}/{y}/{x}"],
            "tileSize": 256,
            "maxzoom": config.ESRI_IMAGERY_MAXZOOM,
            "attribution": config.ESRI_ATTRIBUTION,
        }
    return {
        "provider": "eox",
        "name": "EOxCloudless 2025",
        "tiles": [config.EOX_TILE_URL.replace("{layer}", config.EOX_LAYER)],
        "tileSize": 256,
        "maxzoom": config.EOX_MAXZOOM,
        "attribution": config.EOX_ATTRIBUTION,
    }


def fetch_esri_tile(z: int, y: int, x: int) -> tuple[bytes, str, str | None]:
    """Return (body, content type, cache-control) for one Esri tile."""
    if not esri_enabled():
        raise ApiError("basemap_not_configured", "Esri uydu altlığı yapılandırılmamış.", 404)
    if not (0 <= z <= config.ESRI_IMAGERY_MAXZOOM and 0 <= x < 2**z and 0 <= y < 2**z):
        raise ApiError("invalid_tile", "Geçersiz karo adresi.", 400)
    try:
        response = http_client.get(
            f"{config.ESRI_IMAGERY_SERVICE_URL}/tile/{z}/{y}/{x}",
            source="esri-imagery",
            params={"token": config.ESRI_API_KEY},
        )
    except http_client.ExternalServiceError:
        raise ApiError("basemap_unavailable", MSG_TILE_UNAVAILABLE, 502) from None
    content_type = response.headers.get("content-type", "")
    # ArcGIS reports errors (e.g. an invalid token) as JSON with HTTP 200, so check the type too.
    if response.status_code != 200 or not content_type.startswith("image/"):
        http_client.log.warning(
            "esri-imagery tile %d/%d/%d rejected: status %d, %s",
            z, y, x, response.status_code, http_client.redact(response.text[:200]),
        )
        raise ApiError("basemap_unavailable", MSG_TILE_UNAVAILABLE, 502)
    return response.content, content_type, response.headers.get("cache-control")
