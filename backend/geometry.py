"""Site polygons (V2-4a): GeoJSON parsing, validation, canonical area and the Turkey check.

The API speaks RFC 7946 GeoJSON, positions in [lon, lat] order. Every metric step runs in a site-centred
azimuthal equidistant projection (AEQD, pyproj with always_xy=True, so x = east, y = north). The method,
the thresholds and what each test checks: docs/V2_GEOMETRY.md.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
import shapely
from pyproj import CRS, Transformer
from shapely.geometry import Point, Polygon, box

from backend import boundaries, config
from backend.errors import ApiError

LOCATION_CENTROID = "centroid"
LOCATION_POINT_ON_SURFACE = "point_on_surface"

# Slivers smaller than this along a shared boundary are floating-point noise, not area outside Turkey.
_AREA_EPS_M2 = 1.0

MSG_INVALID_GEOJSON = "Geometri okunamadı. GeoJSON Polygon gönderin; koordinat sırası [boylam, enlem]."
MSG_UNSUPPORTED = "Saha bir alan olmalı (GeoJSON Polygon). Gönderilen tür: {kind}."
MSG_MULTIPOLYGON = (
    "Saha tek parça olmalı; MultiPolygon kabul edilmez ve bu çizim {n} parçadan oluşuyor. "
    "Her parçayı ayrı saha olarak kaydedin."
)
MSG_OUT_OF_RANGE = "Koordinat geçersiz. Enlem -90 ile 90, boylam -180 ile 180 arasında olmalı."  # as V1
MSG_NOT_CLOSED = "Poligonun halkası kapalı değil: ilk ve son köşe aynı olmalı."
MSG_TOO_FEW = "Poligonun en az 3 farklı köşesi olmalı."
MSG_TOO_MANY = "Poligonun köşe sayısı çok fazla ({n}); en fazla {max} olabilir."
MSG_ZERO_AREA = "Poligonun alanı sıfır: köşeler aynı doğru üzerinde."
MSG_ZERO_AREA_HOLE = "Poligon geçerli değil: bir deliğin alanı sıfır, köşeleri aynı doğru üzerinde."
MSG_SELF_INTERSECTION = "Poligon geçerli değil: kenarlar kesişiyor ({where})."
MSG_HOLE_OUTSIDE = "Poligon geçerli değil: bir delik dış sınırın dışında kalıyor ({where})."
MSG_HOLES_NESTED = "Poligon geçerli değil: delikler iç içe ({where})."
MSG_INTERIOR_DISCONNECTED = "Poligon geçerli değil: delikler alanı ayrı parçalara bölüyor ({where})."
MSG_INVALID = "Poligon geçerli değil ({where})."
MSG_NO_INTERIOR_POINT = "Poligon geçerli değil: içinde sahayı temsil edecek bir nokta bulunamadı."
MSG_TOO_SMALL = "Saha alanı çok küçük ({area} m²). En az {min} m² ({donum} dönüm) olmalı."
MSG_TOO_LARGE = "Saha alanı çok büyük ({area} km²). En fazla {max} km² olabilir."
MSG_TOO_WIDE = "Saha çok geniş: bir köşesi merkezden {d} km uzakta; en fazla {max} km olabilir."
# V1's two outcomes. A site outside Turkey whose swapped lat and lon would be in Turkey gets the same text
# under the code coordinates_swapped (V1's swap_suggested); the swap offer itself belongs to the front end,
# and only for typed or pasted coordinates: a drawn polygon cannot have its axes swapped (V1 rule).
MSG_NOT_IN_TURKEY = {
    boundaries.STATUS_OUTSIDE: "Saha Türkiye sınırları dışında. Türkiye içinde bir alan seçin.",
    boundaries.STATUS_SEA: "Saha denizde. Kara üzerinde bir alan seçin.",
}
MSG_CROSSES = {
    boundaries.STATUS_SEA: (
        "Sahanın bir kısmı denizde, haritadaki kıyının {tol} m'den fazla ötesinde kalıyor. "
        "Sınırı kara üzerinde kalacak şekilde düzeltin."
    ),
    boundaries.STATUS_OUTSIDE: (
        "Sahanın bir kısmı Türkiye sınırları dışında, haritadaki sınırın {tol} m'den fazla ötesinde kalıyor. "
        "Sınırı Türkiye içinde kalacak şekilde düzeltin."
    ),
}
MSG_NEAR_BOUNDARY = (
    "Sahanın {area} m²'si (%{pct}) haritadaki Türkiye sınırının dışında ({where}). Sınır verisi 1:10m "
    "ölçekli ve kaba olduğundan sınırın en fazla {tol} m ötesine taşan saha kabul edilir; sınırı yerinde "
    "doğrulayın."
)
MSG_VERTICES_MERGED = "Üst üste gelen {n} köşe birleştirildi."
MSG_EXTRA_DIMENSIONS = "Koordinatlardaki yükseklik değerleri kullanılmadı."


def tr_number(value: float, decimals: int = 0) -> str:
    """Turkish number format for messages: 1.234,5."""
    text = f"{value:,.{decimals}f}"
    return text.replace(",", "\u0000").replace(".", ",").replace("\u0000", ".")


def _trimmed(value: float, decimals: int = 3) -> str:
    """Turkish number without trailing zeros: 1 -> "1", 1.5 -> "1,5"."""
    text = tr_number(value, decimals)
    return text.rstrip("0").rstrip(",") if "," in text else text


def _past_limit(value: float, limit: float, decimals: int) -> str:
    """A rejected value as text that never reads as the limit it failed (999.6 m² is not "1.000 m²"): up to
    three more decimals next to the limit, then rounded away from it."""
    below = value < limit
    for d in range(decimals, decimals + 4):
        shown = round(value, d)
        if (shown < limit) if below else (shown > limit):
            return tr_number(shown, d)
    scale = 10**d
    return tr_number((math.floor if below else math.ceil)(value * scale) / scale, d)


def _where(lon: float, lat: float) -> str:
    return f"enlem {tr_number(lat, 5)}, boylam {tr_number(lon, 5)} yakınında"


# --- Projection -----------------------------------------------------------------------------------------


@lru_cache(maxsize=256)
def local_transformers(lat0: float, lon0: float) -> tuple[Transformer, Transformer]:
    """(to_local, to_lonlat) for the AEQD centred at (lat0, lon0). Both take and return (x, y) = (lon, lat)
    or (east, north): always_xy=True, so EPSG:4326's own lat-first axis order never applies."""
    local = CRS.from_proj4(f"+proj=aeqd +lat_0={lat0} +lon_0={lon0} +datum=WGS84 +units=m +no_defs")
    wgs84 = CRS.from_epsg(4326)
    return (
        Transformer.from_crs(wgs84, local, always_xy=True),
        Transformer.from_crs(local, wgs84, always_xy=True),
    )


def _apply(transformer: Transformer, geom):
    def fn(coords: np.ndarray) -> np.ndarray:
        x, y = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geom, fn)


# --- Parsing --------------------------------------------------------------------------------------------


def _is_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


@dataclass
class _Parsed:
    rings: list[list[tuple[float, float]]]  # rounded, consecutive duplicates removed, closed
    merged_vertices: int = 0
    extra_dimensions: bool = False


def _encodable(text: str) -> bool:
    """False for text JSON can carry but UTF-8 cannot (a lone surrogate such as \\ud800): echoing it in a
    message would fail while the answer is written."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _polygon_coordinates(obj):
    if not isinstance(obj, dict):
        raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
    kind = obj.get("type")
    if kind == "Feature":  # a Feature holding a geometry (Terra Draw's output); its properties are ignored
        obj = obj.get("geometry")
        if not isinstance(obj, dict) or obj.get("type") == "Feature":
            raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
        kind = obj.get("type")
    if kind == "MultiPolygon":
        parts = obj.get("coordinates")
        n = len(parts) if isinstance(parts, list) else 0
        raise ApiError("multipolygon_not_supported", MSG_MULTIPOLYGON.format(n=n))
    if kind != "Polygon":
        if not isinstance(kind, str) or not _encodable(kind):
            raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
        raise ApiError("unsupported_geometry", MSG_UNSUPPORTED.format(kind=kind[:40]))
    coordinates = obj.get("coordinates")
    if not isinstance(coordinates, list) or not coordinates:
        raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
    return coordinates


def parse(obj) -> _Parsed:
    """GeoJSON Polygon (or a Feature holding one) to cleaned rings; raises ApiError with a Turkish message."""
    coordinates = _polygon_coordinates(obj)
    total = sum(len(ring) if isinstance(ring, list) else 0 for ring in coordinates)
    if total > config.SITE_MAX_VERTICES + len(coordinates):  # each ring repeats its first position
        raise ApiError(
            "polygon_too_many_vertices",
            MSG_TOO_MANY.format(n=tr_number(total - len(coordinates)), max=tr_number(config.SITE_MAX_VERTICES)),
        )
    parsed = _Parsed(rings=[])
    decimals = config.GEOMETRY_COORD_DECIMALS
    for ring in coordinates:
        if not isinstance(ring, list):
            raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
        points = []
        for position in ring:
            if not isinstance(position, (list, tuple)) or len(position) < 2:
                raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
            if not all(_is_number(v) for v in position):
                raise ApiError("invalid_geojson", MSG_INVALID_GEOJSON)
            lon, lat = float(position[0]), float(position[1])
            if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
            if len(position) > 2:
                parsed.extra_dimensions = True
            points.append((round(lon, decimals), round(lat, decimals)))
        # RFC 7946: a linear ring has four or more positions and its first and last are equivalent.
        if len(points) < 4:
            raise ApiError("polygon_too_few_vertices", MSG_TOO_FEW)
        if points[0] != points[-1]:
            raise ApiError("polygon_not_closed", MSG_NOT_CLOSED)
        cleaned = [points[0]]
        for point in points[1:]:
            if point != cleaned[-1]:
                cleaned.append(point)
        parsed.merged_vertices += len(points) - len(cleaned)
        if len(cleaned) < 4 or len(set(cleaned)) < 3:
            raise ApiError("polygon_too_few_vertices", MSG_TOO_FEW)
        parsed.rings.append(cleaned)
    return parsed


def _validity_error(polygon: Polygon) -> ApiError | None:
    reason = shapely.is_valid_reason(polygon)
    if reason == "Valid Geometry":
        return None
    where = "konumu belirlenemedi"
    if "[" in reason and reason.endswith("]"):
        try:
            x, y = (float(v) for v in reason[reason.index("[") + 1 : -1].split()[:2])
            where = _where(x, y)
        except ValueError:
            pass
    if "Self-intersection" in reason:  # "Self-intersection" and "Ring Self-intersection"
        return ApiError("polygon_self_intersection", MSG_SELF_INTERSECTION.format(where=where))
    if reason.startswith("Hole lies outside shell"):
        return ApiError("polygon_invalid_hole", MSG_HOLE_OUTSIDE.format(where=where))
    if reason.startswith("Holes are nested"):
        return ApiError("polygon_invalid_hole", MSG_HOLES_NESTED.format(where=where))
    if reason.startswith("Interior is disconnected"):
        return ApiError("polygon_invalid_hole", MSG_INTERIOR_DISCONNECTED.format(where=where))
    return ApiError("polygon_invalid", MSG_INVALID.format(where=where))


# --- Analysis -------------------------------------------------------------------------------------------


@dataclass
class SiteGeometry:
    """A validated site polygon. `polygon` is in degrees (x = lon), `local` in metres in the AEQD centred
    at `center` (the area centroid, rounded like the coordinates so the projection can be rebuilt from
    the stored values), with edges densified to follow RFC 7946's straight [lon, lat] lines."""

    geojson: dict
    polygon: Polygon
    local: Polygon
    center: tuple[float, float]  # (lat, lon)
    location: tuple[float, float]  # (lat, lon)
    location_kind: str
    area_m2: float
    perimeter_m: float
    max_extent_m: float
    vertex_count: int
    hole_count: int
    warnings: list[dict] = field(default_factory=list)
    boundary: dict = field(default_factory=dict)

    @property
    def hash(self) -> str:
        return geometry_hash(self.geojson)

    def summary(self) -> dict:
        west, south, east, north = self.polygon.bounds
        return {
            "geometry": self.geojson,
            "area_m2": round(self.area_m2, 1),
            "area_donum": round(self.area_m2 / 1000.0, 4),
            "perimeter_m": round(self.perimeter_m, 1),
            "centroid": {"lat": self.center[0], "lon": self.center[1]},
            "location": {"lat": self.location[0], "lon": self.location[1], "kind": self.location_kind},
            "bbox": [west, south, east, north],
            "vertex_count": self.vertex_count,
            "hole_count": self.hole_count,
            "boundary": self.boundary,
            "warnings": self.warnings,
            "geometry_method": config.GEOMETRY_METHOD_VERSION,
        }


def geometry_hash(geojson: dict) -> str:
    text = json.dumps(geojson, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _to_geojson(polygon: Polygon) -> dict:
    rings = [polygon.exterior, *polygon.interiors]
    return {"type": "Polygon", "coordinates": [[[x, y] for x, y in ring.coords] for ring in rings]}


def _project(polygon: Polygon, lat0: float, lon0: float) -> Polygon:
    to_local, _ = local_transformers(lat0, lon0)
    return _apply(to_local, shapely.segmentize(polygon, config.GEOMETRY_DENSIFY_DEG))


def analyse(obj) -> SiteGeometry:
    """Validate a GeoJSON polygon and compute its canonical metrics; raises ApiError when it is rejected."""
    parsed = parse(obj)
    shell, holes = parsed.rings[0], parsed.rings[1:]
    if Polygon(shell).convex_hull.area == 0.0:
        raise ApiError("polygon_zero_area", MSG_ZERO_AREA)
    for hole in holes:
        if Polygon(hole).convex_hull.area == 0.0:
            raise ApiError("polygon_invalid_hole", MSG_ZERO_AREA_HOLE)
    polygon = Polygon(shell, holes)
    error = _validity_error(polygon)
    if error is not None:
        raise error
    polygon = shapely.orient_polygons(polygon, exterior_cw=False)  # RFC 7946 right-hand rule

    # Centre: the area centroid, found in an AEQD at the planar centroid of the degrees and rounded.
    first = polygon.centroid
    to_lonlat = local_transformers(first.y, first.x)[1]
    c = _project(polygon, first.y, first.x).centroid
    lon_c, lat_c = to_lonlat.transform(c.x, c.y)
    decimals = config.GEOMETRY_COORD_DECIMALS
    lat0, lon0 = round(lat_c, decimals), round(lon_c, decimals)
    to_local, to_lonlat = local_transformers(lat0, lon0)
    local = _project(polygon, lat0, lon0)

    location, kind = _location(polygon, local, (lat0, lon0), to_lonlat, decimals)
    # Where the site is comes before how big it is: a polygon written [lat, lon] lands where cos(lat) differs,
    # so its area may cross a size limit, and "make it bigger" would be the wrong advice.
    check_location(location)

    area = float(local.area)
    if area < config.SITE_MIN_AREA_M2:
        raise ApiError(
            "polygon_too_small",
            MSG_TOO_SMALL.format(
                area=_past_limit(area, config.SITE_MIN_AREA_M2, 1 if area < 10 else 0),
                min=tr_number(config.SITE_MIN_AREA_M2),
                donum=_trimmed(config.SITE_MIN_AREA_M2 / 1000.0),
            ),
        )
    if area > config.SITE_MAX_AREA_M2:
        raise ApiError(
            "polygon_too_large",
            MSG_TOO_LARGE.format(
                area=_past_limit(area / 1e6, config.SITE_MAX_AREA_M2 / 1e6, 1),
                max=_trimmed(config.SITE_MAX_AREA_M2 / 1e6),
            ),
        )
    xy = shapely.get_coordinates(local.exterior)
    max_extent = float(np.hypot(xy[:, 0], xy[:, 1]).max())
    if max_extent > config.SITE_MAX_EXTENT_M:
        raise ApiError(
            "polygon_too_wide",
            MSG_TOO_WIDE.format(
                d=_past_limit(max_extent / 1000, config.SITE_MAX_EXTENT_M / 1000, 1),
                max=_trimmed(config.SITE_MAX_EXTENT_M / 1000),
            ),
        )

    warnings = []
    if parsed.merged_vertices:
        warnings.append({"code": "vertices_merged", "message": MSG_VERTICES_MERGED.format(n=parsed.merged_vertices)})
    if parsed.extra_dimensions:
        warnings.append({"code": "extra_dimensions_dropped", "message": MSG_EXTRA_DIMENSIONS})
    boundary = check_boundary(polygon, local, to_local, warnings)

    return SiteGeometry(
        geojson=_to_geojson(polygon),
        polygon=polygon,
        local=local,
        center=(lat0, lon0),
        location=location,
        location_kind=kind,
        area_m2=area,
        perimeter_m=float(local.exterior.length),
        max_extent_m=max_extent,
        vertex_count=sum(len(ring) - 1 for ring in parsed.rings),
        hole_count=len(holes),
        warnings=warnings,
        boundary=boundary,
    )


# --- Turkey check ---------------------------------------------------------------------------------------


def _location(
    polygon: Polygon, local: Polygon, center: tuple[float, float], to_lonlat, decimals: int
) -> tuple[tuple[float, float], str]:
    """The site's location point, always strictly inside the polygon (not on its edge, not in a hole).

    The centroid when it lies inside (a U- or L-shaped site, or one with a hole in the middle, may have it
    outside), otherwise shapely's point_on_surface. Every candidate is checked after rounding against the
    stored polygon in [lon, lat], where RFC 7946 edges are straight, so the point that is stored is the point
    that was checked. point_on_surface in [lon, lat] is the last candidate; if even that fails (not seen in
    any test shape), the site is refused rather than given a point outside itself.
    """
    candidates: list[tuple[tuple[float, float], str]] = []
    lat0, lon0 = center
    if local.contains(Point(0.0, 0.0)):
        candidates.append(((lat0, lon0), LOCATION_CENTROID))
    p = local.point_on_surface()
    lon_p, lat_p = to_lonlat.transform(p.x, p.y)
    candidates.append(((round(lat_p, decimals), round(lon_p, decimals)), LOCATION_POINT_ON_SURFACE))
    q = polygon.point_on_surface()
    candidates.append(((round(q.y, decimals), round(q.x, decimals)), LOCATION_POINT_ON_SURFACE))
    for (lat, lon), kind in candidates:
        if polygon.contains(Point(lon, lat)):
            return (lat, lon), kind
    raise ApiError("polygon_invalid", MSG_NO_INTERIOR_POINT)


def check_location(location: tuple[float, float]) -> None:
    """V1's rule at the site's location point: it must be "ok" by boundaries.classify, otherwise V1's
    outcome, abroad or sea, with V1's two texts in a site wording. When lat and lon swapped would put the
    point in Turkey (V1's boundaries.swap_suggested) the code is coordinates_swapped instead of
    not_in_turkey, with the same text: the polygon is never swapped silently, and whether to offer the swap
    is the front end's call, as in V1 (typed coordinates only; a drawn polygon is never in the wrong order)."""
    lat, lon = location
    status = boundaries.classify(lat, lon)
    if status != boundaries.STATUS_OK:
        code = "coordinates_swapped" if boundaries.swap_suggested(lat, lon, status) else "not_in_turkey"
        raise ApiError(code, MSG_NOT_IN_TURKEY[status])


def _boundary(outside_m2: float = 0.0, sea_m2: float = 0.0, abroad_m2: float = 0.0, inside_pct: float = 100.0) -> dict:
    return {
        "inside_turkey_pct": inside_pct,
        "outside_m2": outside_m2,
        "sea_m2": sea_m2,
        "abroad_m2": abroad_m2,
        "tolerance_m": config.SITE_BOUNDARY_TOLERANCE_M,  # the assumption the site was accepted under
    }


def check_boundary(polygon: Polygon, local: Polygon, to_local: Transformer, warnings: list) -> dict:
    """How far a site whose location point is in Turkey (check_location) reaches past the boundary.

    1. Wholly inside Turkey's polygon: accepted. Lakes count as Turkey, as in V1.
    2. Partly outside: every point within SITE_BOUNDARY_TOLERANCE_M of Turkey: accepted with a warning
       giving the outside area and whether it is sea or abroad. Anything farther: rejected.

    Natural Earth's edges are straight in [lon, lat], as V1's classify reads them (one is 38 km long near
    Nusaybin), so the clipped Turkey and land polygons are densified like the site before projecting:
    projected as they are, each long edge would turn into a chord and count a strip V1 calls Turkey as
    outside.
    """
    turkey, land = boundaries.turkey_polygon(), boundaries.land_polygon()
    if turkey.contains(polygon):
        return _boundary()

    # Only the neighbourhood matters: clip to the polygon's box grown by more than the tolerance.
    west, south, east, north = polygon.bounds
    margin_lat = 2.0 * config.SITE_BOUNDARY_TOLERANCE_M / 111_000.0 + 0.01
    margin_lon = margin_lat / max(math.cos(math.radians(max(abs(south), abs(north)))), 0.1)
    clip = box(west - margin_lon, south - margin_lat, east + margin_lon, north + margin_lat)
    step = config.GEOMETRY_DENSIFY_DEG
    turkey_local = _apply(to_local, shapely.segmentize(shapely.intersection(turkey, clip), step))
    land_local = _apply(to_local, shapely.segmentize(shapely.intersection(land, clip), step))

    tolerance = config.SITE_BOUNDARY_TOLERANCE_M
    outside = shapely.difference(local, turkey_local)
    if outside.area <= _AREA_EPS_M2:
        return _boundary()
    beyond = shapely.difference(local, shapely.buffer(turkey_local, tolerance))
    if beyond.area > _AREA_EPS_M2:
        abroad = shapely.intersection(beyond, land_local).area
        kind = boundaries.STATUS_OUTSIDE if abroad >= beyond.area / 2 else boundaries.STATUS_SEA
        raise ApiError("polygon_crosses_border", MSG_CROSSES[kind].format(tol=tr_number(tolerance)))

    abroad_m2 = float(shapely.intersection(outside, land_local).area)
    sea_m2 = float(outside.area) - abroad_m2
    parts = []
    if sea_m2 > _AREA_EPS_M2:
        parts.append("denizde")
    if abroad_m2 > _AREA_EPS_M2:
        parts.append("yurt dışında")
    pct = 100.0 * outside.area / local.area
    warnings.append({
        "code": "near_boundary",
        "message": MSG_NEAR_BOUNDARY.format(
            area=tr_number(outside.area), pct=tr_number(pct, 1), where=" ve ".join(parts) or "sınırda",
            tol=tr_number(tolerance),
        ),
    })
    return _boundary(
        outside_m2=round(float(outside.area), 1),
        sea_m2=round(max(sea_m2, 0.0), 1),
        abroad_m2=round(abroad_m2, 1),
        inside_pct=round(100.0 - pct, 2),
    )
