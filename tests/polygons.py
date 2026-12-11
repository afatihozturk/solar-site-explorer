"""Test polygons built independently of backend.geometry: corners come from geodesic offsets (pyproj.Geod),
areas to compare with from the closed-form area of a latitude-longitude cell on the WGS84 ellipsoid."""

from __future__ import annotations

import math

from pyproj import Geod

GEOD = Geod(ellps="WGS84")

# WGS84
_A = 6378137.0
_F = 1 / 298.257223563
_B = _A * (1 - _F)
_E2 = _F * (2 - _F)
_E = math.sqrt(_E2)


def cell_area_m2(south: float, north: float, width_deg: float) -> float:
    """Exact area of the cell between two parallels and two meridians on the WGS84 ellipsoid
    (authalic formula): (b^2 dlon / 2) [q(north) - q(south)], q(p) = sin p / (1 - e^2 sin^2 p) + atanh(e sin p) / e."""

    def q(lat_deg: float) -> float:
        s = math.sin(math.radians(lat_deg))
        return s / (1 - _E2 * s * s) + math.atanh(_E * s) / _E

    return math.radians(width_deg) * _B * _B / 2 * (q(north) - q(south))


def cell(south: float, west: float, size_deg: float, clockwise: bool = False) -> dict:
    ring = [[west, south], [west + size_deg, south], [west + size_deg, south + size_deg], [west, south + size_deg]]
    if clockwise:
        ring.reverse()
    return {"type": "Polygon", "coordinates": [ring + [ring[0]]]}


def offset(lat: float, lon: float, east_m: float, north_m: float) -> list[float]:
    """[lon, lat] of the point reached by going north_m north, then east_m east (geodesics)."""
    lon1, lat1, _ = GEOD.fwd(lon, lat, 0.0 if north_m >= 0 else 180.0, abs(north_m))
    lon2, lat2, _ = GEOD.fwd(lon1, lat1, 90.0 if east_m >= 0 else 270.0, abs(east_m))
    return [lon2, lat2]


def ring(lat: float, lon: float, corners_m: list[tuple[float, float]]) -> list[list[float]]:
    """A closed ring from (east, north) offsets in metres around (lat, lon)."""
    points = [offset(lat, lon, e, n) for e, n in corners_m]
    return points + [points[0]]


def rect(lat: float, lon: float, width_m: float, height_m: float, south_offset_m: float | None = None) -> dict:
    """Rectangle centred on (lat, lon) unless south_offset_m puts its southern edge that far north of it."""
    s = -height_m / 2 if south_offset_m is None else south_offset_m
    corners = [(-width_m / 2, s), (width_m / 2, s), (width_m / 2, s + height_m), (-width_m / 2, s + height_m)]
    return {"type": "Polygon", "coordinates": [ring(lat, lon, corners)]}


def swapped(geojson: dict) -> dict:
    return {"type": "Polygon", "coordinates": [[[y, x] for x, y in r] for r in geojson["coordinates"]]}


def geodesic_area_m2(geojson: dict) -> tuple[float, float]:
    """(area, outer perimeter) on the ellipsoid with pyproj.Geod, after densifying the [lon, lat]-straight
    edges finely (so it measures the same RFC 7946 shape)."""
    import shapely
    from shapely.geometry import shape

    polygon = shapely.segmentize(shape(geojson), 0.00002)
    area, _ = GEOD.geometry_area_perimeter(polygon)
    perimeter = GEOD.geometry_length(polygon.exterior)
    return abs(area), perimeter


# Reference places (V1 test points and points next to Natural Earth's Turkey boundary, found with shapely)
HARRAN = (36.95, 38.95)
ANKARA = (39.92, 32.85)
ATHENS = (37.98, 23.73)
MARMARA = (40.75, 28.25)
LAKE_VAN = (38.65, 42.85)
AKCAKALE_BORDER = (36.6926, 38.95028)  # Syrian land border, Turkey to the north
MERSIN_COAST = (36.7979, 34.6508)  # Mediterranean coast, sea to the south
# Middle of Natural Earth's longest straight Turkey edge (38 km, Syrian border near Nusaybin, from 37.15428 N
# 41.89637 E to 37.07557 N 41.47977 E); Turkey to the north.
NUSAYBIN_BORDER = (37.114925, 41.68807)
