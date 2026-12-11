"""Turkey / sea / abroad classification from the offline Natural Earth files.

The country decision never comes from reverse geocoding: OSM country boundaries include
territorial waters, so a point at sea can come back as Turkey.
"""

from __future__ import annotations

import json
from functools import lru_cache

import shapely
from shapely.geometry import Point, box, shape

from backend import config

STATUS_OK = "ok"
STATUS_OUTSIDE = "outside_turkey"
STATUS_SEA = "sea"

# Points outside this box are always "outside Turkey"; land is clipped to it.
REGION_BOX = box(18.0, 30.0, 52.0, 48.0)


def _load(name: str):
    data = json.loads((config.BOUNDARIES_DIR / name).read_text(encoding="utf-8"))
    geometry = shapely.union_all([shape(f["geometry"]) for f in data["features"]])
    shapely.prepare(geometry)
    return geometry


@lru_cache(maxsize=1)
def _geometries():
    try:
        return _load("turkey.geojson"), _load("land_clip.geojson")
    except FileNotFoundError as exc:
        raise RuntimeError("Sınır dosyaları yok. Önce `python scripts/prepare_boundaries.py` çalıştırın.") from exc


def land_polygon():
    """The Natural Earth land polygon clipped to REGION_BOX (v2: land/sea for pixels without DEM data)."""
    return _geometries()[1]


def classify(lat: float, lon: float) -> str:
    turkey, land = _geometries()
    point = Point(lon, lat)  # shapely takes x=lon, y=lat
    if turkey.contains(point):
        return STATUS_OK
    if not REGION_BOX.contains(point) or land.contains(point):
        return STATUS_OUTSIDE
    return STATUS_SEA


def swap_suggested(lat: float, lon: float, status: str) -> bool:
    """Suggest swapping only for rejected points whose swapped version lands in Turkey."""
    if status == STATUS_OK or not (-90.0 <= lon <= 90.0):
        return False
    return classify(lon, lat) == STATUS_OK


def turkey_polygon():
    """Turkey's Natural Earth polygon (v2: site polygons are checked against it, docs/V2_GEOMETRY.md)."""
    return _geometries()[0]
