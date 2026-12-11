"""Terrain horizon around a point (v2, V2-1).

For every DEM pixel within the search radius: great-circle distance and bearing from the observer,
the drop of the Earth's curvature corrected for refraction, d^2 (1 - k) / 2R, and the elevation angle
atan((z - drop - z0) / d). The horizon in a direction is the largest angle of the pixels in that
direction. Method, measurements and chosen values: docs/V2_PLAN.md 5.2, docs/V2_HORIZON_BENCHMARK.md.

Sources, decided per pixel (user rule, 11 Nov 2026):
- near zone (exclusion .. near radius): GLO-30, then GLO-90, then land/sea;
- far zone (near radius .. radius): GLO-90, then GLO-30, then land/sea.
A pixel without data in either is classified with the Natural Earth land polygon: sea counts as 0 m,
land and the uncertain coastal band are missing data. A direction is a lower bound when a missing pixel
there could raise the horizon even at the highest terrain in reach. Network and read errors are not
missing data: they are a 503, as in v1.

Angular coverage ("extent", the default): the horizon of a direction is the highest pixel whose
footprint, seen from the observer, contains that direction. Near pixels cover several degrees and far
ones a fraction of one, so the profile has no gaps close by and no spread-out heights far away. The
"center" method (each pixel counts only for the direction of its centre) is kept for the benchmark.

The DEM is a surface model (DSM): trees and roofs are in it. Pixels closer than the exclusion distance
are left out; near objects are not what this horizon describes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache

import numpy as np
import shapely
from shapely.geometry import box

from backend import boundaries, cache, config, pvgis, solar, terrain
from backend.errors import ApiError

log = logging.getLogger("gridlens.horizon")

CACHE_NAMESPACE = "horizon"
MSG_UNAVAILABLE = "Ufuk verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin."
MSG_LOWER_BOUND = "Bu yönlerde arazi verisi eksik; ufuk olduğundan düşük görünebilir: {sectors}."
MSG_NEAR_GLO90 = "Yakın alanın bir kısmında GLO-30 olmadığı için GLO-90 (90 m) kullanıldı; yakın ufuk daha kaba."
MSG_SEA_FILLED = "Arazi modeli olmayan deniz pikselleri 0 m kabul edildi."

NEAR, FAR = "near", "far"
SOURCE_ORDER = {NEAR: ("glo30", "glo90"), FAR: ("glo90", "glo30")}
METERS_PER_DEGREE = terrain.METERS_PER_DEGREE

# Pixel kinds (small integer codes; the names are used in the answer)
PRIMARY, FALLBACK, SEA, MISSING_LAND, MISSING_COAST = 0, 1, 2, 3, 4
KIND_NAMES = {PRIMARY: "primary", FALLBACK: "fallback", SEA: "sea", MISSING_LAND: "missing_land", MISSING_COAST: "missing_coast"}
LAND_CODE, SEA_CODE, UNCERTAIN_CODE = 1, 0, 2


# Parameters -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Params:
    radius_m: float
    near_radius_m: float
    exclusion_m: float
    observer_height_m: float
    refraction_k: float
    earth_radius_m: float
    bin_deg: float
    coast_band_m: float
    max_terrain_m: float
    angular: str = "extent"

    @classmethod
    def default(cls) -> "Params":
        return cls(
            radius_m=config.HORIZON_RADIUS_KM * 1000.0,
            near_radius_m=config.HORIZON_NEAR_RADIUS_KM * 1000.0,
            exclusion_m=config.HORIZON_NEAR_EXCLUSION_M,
            observer_height_m=config.HORIZON_OBSERVER_HEIGHT_M,
            refraction_k=config.HORIZON_REFRACTION_K,
            earth_radius_m=config.EARTH_RADIUS_M,
            bin_deg=config.HORIZON_BIN_DEG,
            coast_band_m=config.HORIZON_COAST_BAND_M,
            max_terrain_m=config.HORIZON_MAX_TERRAIN_M,
        )

    def key(self) -> str:
        return (
            f"r{self.radius_m:g}|n{self.near_radius_m:g}|x{self.exclusion_m:g}|o{self.observer_height_m:g}"
            f"|k{self.refraction_k:g}|R{self.earth_radius_m:g}|b{self.bin_deg:g}|c{self.coast_band_m:g}"
            f"|z{self.max_terrain_m:g}|{self.angular}"
        )

    @property
    def bins(self) -> int:
        n = round(360.0 / self.bin_deg)
        if abs(n * self.bin_deg - 360.0) > 1e-9:
            raise ValueError("bin_deg must divide 360")
        return n


# Profile --------------------------------------------------------------------------------------


@dataclass
class Profile:
    """Horizon elevation (degrees) at azimuths 0, bin, 2*bin, ... (clockwise from north)."""

    elevation_deg: np.ndarray
    bin_deg: float

    def at(self, azimuth_deg) -> np.ndarray:
        """Linear interpolation between bin directions, wrapping at north."""
        az = np.mod(np.asarray(azimuth_deg, dtype=float), 360.0)
        n = len(self.elevation_deg)
        pos = az / self.bin_deg
        lo = np.floor(pos).astype(int) % n
        hi = (lo + 1) % n
        frac = pos - np.floor(pos)
        return self.elevation_deg[lo] * (1.0 - frac) + self.elevation_deg[hi] * frac

    def sun_hidden(self, azimuth_deg, apparent_elevation_deg) -> np.ndarray:
        """True where the sun (centre) is below the terrain horizon or below the astronomical horizon."""
        el = np.asarray(apparent_elevation_deg, dtype=float)
        return (el <= 0.0) | (el < self.at(azimuth_deg))


@dataclass
class Result:
    profile: Profile
    lower_bound: np.ndarray
    ground_elevation_m: float
    observer_source: str
    pixels: dict = field(default_factory=dict)
    timings: dict = field(default_factory=dict)


# Geometry -------------------------------------------------------------------------------------


def distance_bearing(lat0: float, lon0: float, lat, lon, earth_radius_m: float):
    """Great-circle distance (m) and initial bearing (degrees clockwise from north) from (lat0, lon0)."""
    p1, l1 = math.radians(lat0), math.radians(lon0)
    p2, l2 = np.radians(lat), np.radians(lon)
    dl = l2 - l1
    a = np.sin((p2 - p1) / 2.0) ** 2 + math.cos(p1) * np.cos(p2) * np.sin(dl / 2.0) ** 2
    d = 2.0 * earth_radius_m * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))
    y = np.sin(dl) * np.cos(p2)
    x = math.cos(p1) * np.sin(p2) - math.sin(p1) * np.cos(p2) * np.cos(dl)
    az = np.mod(np.degrees(np.arctan2(y, x)), 360.0)
    return d, az


def curvature_drop(d, k: float, earth_radius_m: float):
    """How far a point at distance d appears lower because of the Earth's curvature, with refraction."""
    return np.asarray(d, dtype=float) ** 2 * (1.0 - k) / (2.0 * earth_radius_m)


def elevation_angle(z, d, z0: float, k: float, earth_radius_m: float):
    return np.degrees(np.arctan2(np.asarray(z, dtype=float) - curvature_drop(d, k, earth_radius_m) - z0, d))


def angular_extent(az_deg, d, res_deg: float, lat_deg) -> tuple[np.ndarray, np.ndarray]:
    """The directions a pixel covers seen from the observer, as offsets (degrees) from its centre azimuth.

    From the bearings of its four corners in a local plane (the pixel is res_deg on a side). The near
    half of a close pixel subtends more than its centre distance suggests, so corners and not the centre
    width are used (independent review, 11 Nov 2026). A pixel that holds the observer covers every direction.
    """
    a = np.radians(np.asarray(az_deg, dtype=float))
    d = np.asarray(d, dtype=float)
    hy = res_deg * METERS_PER_DEGREE / 2.0
    hx = hy * np.cos(np.radians(lat_deg))
    x, y = d * np.sin(a), d * np.cos(a)
    offsets = []
    for sx, sy in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
        corner = np.degrees(np.arctan2(x + sx * hx, y + sy * hy)) - np.degrees(a)
        offsets.append((corner + 180.0) % 360.0 - 180.0)
    lo, hi = np.minimum.reduce(offsets), np.maximum.reduce(offsets)
    inside = (np.abs(x) <= hx) & (np.abs(y) <= hy)
    lo = np.where(inside, -180.0, lo)
    hi = np.where(inside, 180.0, hi)
    return lo, hi


def bin_ranges(az, ext_lo, ext_hi, bin_deg: float, angular: str):
    """First and last bin index a pixel counts for (unwrapped; last < first means none).

    "extent": every bin whose direction lies within the pixel's angular extent; "center": the bin of
    the pixel centre only.
    """
    if angular == "center":
        idx = np.rint(np.asarray(az) / bin_deg).astype(np.int64)
        return idx, idx
    if angular != "extent":
        raise ValueError(f"unknown angular method {angular!r}")
    lo = np.ceil((az + ext_lo) / bin_deg - 1e-9).astype(np.int64)
    hi = np.floor((az + ext_hi) / bin_deg + 1e-9).astype(np.int64)
    return lo, hi


def accumulate_max(values, lo, hi, n_bins: int, initial: float) -> np.ndarray:
    """Per-bin maximum of values over each value's bin range [lo, hi], wrapping at n_bins."""
    out = np.full(n_bins, initial, dtype=float)
    span = hi - lo
    if len(values) == 0:
        return out
    for k in range(int(span.max(initial=-1)) + 1):
        sel = span >= k
        np.maximum.at(out, (lo[sel] + k) % n_bins, values[sel])
    return out


# DEM cells ------------------------------------------------------------------------------------


@dataclass
class Grid:
    """North-up grid. Row r has its centre at latitude (top - r) * res, column c at (left + c) * res,
    with top and left whole pixel indices (pixel centres sit on whole multiples of res)."""

    z: np.ndarray
    top: int
    left: int
    res: float
    source_id: str

    def lat(self) -> np.ndarray:
        return (self.top - np.arange(self.z.shape[0])) * self.res

    def lon(self) -> np.ndarray:
        return (self.left + np.arange(self.z.shape[1])) * self.res

    def nearest(self, lat, lon) -> np.ndarray:
        r = np.rint(self.top - np.asarray(lat) / self.res).astype(np.int64)
        c = np.rint(np.asarray(lon) / self.res - self.left).astype(np.int64)
        inside = (r >= 0) & (r < self.z.shape[0]) & (c >= 0) & (c < self.z.shape[1])
        out = np.full(r.shape, np.nan, dtype=np.float32)
        out[inside] = self.z[r[inside], c[inside]]
        return out


def _res(source_id: str) -> float:
    return terrain.SOURCES[source_id]["res_arcsec"] / 3600.0


_cell_guard = threading.Lock()
_cell_locks: dict[str, threading.Lock] = {}


def _source_lock(source_id: str) -> threading.Lock:
    with _cell_guard:
        return _cell_locks.setdefault(source_id, threading.Lock())


def _tiles_tag(tiles) -> str:
    """Short fingerprint of a tile list: a cell read with a tile missing is stored as NaN, so cells read
    with another list must not be reused (independent review, 11 Nov 2026)."""
    return hashlib.sha256(",".join(sorted(tiles)).encode()).hexdigest()[:10]


def _cell_path(source_id: str, n: int, tag: str, ci: int, cj: int):
    return config.CACHE_DIR / "dem_horizon" / f"{source_id}_{n}_{tag}_{ci}_{cj}.npz"


def _load_cell(path) -> np.ndarray | None:
    if not path.exists():
        return None
    try:
        with np.load(path) as data:
            return data["z"]
    except Exception as exc:  # noqa: BLE001  empty, truncated or garbled files
        log.warning("horizon cell %s unreadable, reading again: %s", path.name, exc)
        return None


def _store_cell(path, z: np.ndarray) -> None:
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp.npz")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(tmp, z=z)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("horizon cell write failed: %s", exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_grid(source_id: str, west: float, south: float, east: float, north: float, tiles) -> tuple[Grid, dict]:
    """The grid of whole cache cells covering the bounds; missing cells are read in one call and stored.

    Cells sit on a fixed grid (config.HORIZON_CELL_DEG, a whole number of pixels) so nearby points share
    them. Returns the grid and {"cells", "cells_read", "read_s"}.
    """
    res = _res(source_id)
    n = round(config.HORIZON_CELL_DEG[source_id] / res)
    k_lo, k_hi = math.ceil(west / res - 1e-9), math.floor(east / res + 1e-9)
    m_lo, m_hi = math.ceil(south / res - 1e-9), math.floor(north / res + 1e-9)
    cj_lo, cj_hi = k_lo // n, k_hi // n
    ci_lo, ci_hi = m_lo // n, m_hi // n
    stats = {"cells": (ci_hi - ci_lo + 1) * (cj_hi - cj_lo + 1), "cells_read": 0, "read_s": 0.0}
    mosaic = np.empty(((ci_hi - ci_lo + 1) * n, (cj_hi - cj_lo + 1) * n), dtype=np.float32)

    def place(ci: int, cj: int, z: np.ndarray) -> None:
        r0 = (ci_hi - ci) * n
        c0 = (cj - cj_lo) * n
        mosaic[r0 : r0 + n, c0 : c0 + n] = z

    tag = _tiles_tag(tiles)
    with _source_lock(source_id):
        missing = []
        for ci in range(ci_lo, ci_hi + 1):
            for cj in range(cj_lo, cj_hi + 1):
                z = _load_cell(_cell_path(source_id, n, tag, ci, cj))
                if z is None or z.shape != (n, n):
                    missing.append((ci, cj))
                else:
                    place(ci, cj, z)
        if missing:
            mi_lo, mi_hi = min(c[0] for c in missing), max(c[0] for c in missing)
            mj_lo, mj_hi = min(c[1] for c in missing), max(c[1] for c in missing)
            started = time.perf_counter()
            block = terrain.read_region(
                source_id,
                (mj_lo * n - 0.5) * res,
                (mi_lo * n - 0.5) * res,
                ((mj_hi + 1) * n - 0.5) * res,
                ((mi_hi + 1) * n - 0.5) * res,
                tiles,
            )
            stats["read_s"] = time.perf_counter() - started
            for ci, cj in missing:
                r0 = (mi_hi - ci) * n
                c0 = (cj - mj_lo) * n
                z = np.ascontiguousarray(block[r0 : r0 + n, c0 : c0 + n])
                _store_cell(_cell_path(source_id, n, tag, ci, cj), z)
                place(ci, cj, z)
            stats["cells_read"] = len(missing)
    return Grid(mosaic, (ci_hi + 1) * n - 1, cj_lo * n, res, source_id), stats


@lru_cache(maxsize=1)
def horizon_tiles() -> dict:
    data = json.loads((config.BOUNDARIES_DIR / "dem_tiles_tr.json").read_text(encoding="utf-8"))
    tiles = data.get("horizon_tiles")
    if not tiles:
        raise RuntimeError("dem_tiles_tr.json has no horizon_tiles: run scripts/prepare_boundaries.py")
    return {"glo30": frozenset(tiles["glo30"]), "glo90": frozenset(tiles["glo90"]), "margin_km": tiles["margin_km"]}


def _bounds_around(lat0: float, lon0: float, radius_m: float) -> tuple[float, float, float, float]:
    dlat = radius_m / METERS_PER_DEGREE + 1e-3
    dlon = radius_m / (METERS_PER_DEGREE * math.cos(math.radians(abs(lat0) + dlat))) + 1e-3
    return lon0 - dlon, lat0 - dlat, lon0 + dlon, lat0 + dlat


# Land and sea ---------------------------------------------------------------------------------


def classify_land(lat0: float, lon0: float, lat, lon, band_m: float, land=None) -> np.ndarray:
    """LAND_CODE, SEA_CODE or UNCERTAIN_CODE per point, from the Natural Earth land polygon.

    The polygon and the points share one local metric frame around (lat0, lon0) (an affine map, so
    inside/outside is exact); the band is applied by shrinking and growing the polygon by band_m.
    """
    lat, lon = np.asarray(lat, dtype=float), np.asarray(lon, dtype=float)
    if lat.size == 0:
        return np.zeros(0, dtype=np.int8)
    land = boundaries.land_polygon() if land is None else land
    kx = METERS_PER_DEGREE * math.cos(math.radians(lat0))
    ky = METERS_PER_DEGREE
    pad_lat = band_m / ky + 0.01
    pad_lon = band_m / kx + 0.01
    window = box(lon.min() - pad_lon, lat.min() - pad_lat, lon.max() + pad_lon, lat.max() + pad_lat)
    local = shapely.intersection(land, window)
    local = shapely.transform(local, lambda xy: np.column_stack(((xy[:, 0] - lon0) * kx, (xy[:, 1] - lat0) * ky)))
    x, y = (lon - lon0) * kx, (lat - lat0) * ky
    if band_m > 0:
        inner, outer = local.buffer(-band_m), local.buffer(band_m)
    else:
        inner = outer = local
    on_land = shapely.contains_xy(inner, x, y)
    off_land = ~shapely.contains_xy(outer, x, y)
    codes = np.full(lat.shape, UNCERTAIN_CODE, dtype=np.int8)
    codes[on_land] = LAND_CODE
    codes[off_land] = SEA_CODE
    return codes


# Computation ----------------------------------------------------------------------------------


def _zone(lat0, lon0, z0, zone, r_from, r_to, params: Params, tiles, timings, pixel_stats):
    """Pixels of one zone: (d, az, angle, half_w) for usable pixels and (d, az, half_w) for missing ones."""
    first, second = SOURCE_ORDER[zone]
    west, south, east, north = _bounds_around(lat0, lon0, r_to)
    grid, s1 = load_grid(first, west, south, east, north, tiles[first])
    timings[f"{zone}_{first}_read_s"] = round(s1["read_s"], 3)
    timings[f"{zone}_{first}_cells"] = [s1["cells_read"], s1["cells"]]

    lats, lons = grid.lat(), grid.lon()
    # Cheap row/column pre-filter before the full distance computation (generous by two pixels).
    dlat = r_to / METERS_PER_DEGREE
    rows = np.abs(lats - lat0) <= dlat + 2 * grid.res
    cols = np.abs(lons - lon0) <= r_to / (METERS_PER_DEGREE * math.cos(math.radians(abs(lat0) + dlat))) + 2 * grid.res
    sub = grid.z[np.ix_(rows, cols)]
    lat2d, lon2d = np.meshgrid(lats[rows], lons[cols], indexing="ij")
    d, az = distance_bearing(lat0, lon0, lat2d, lon2d, params.earth_radius_m)
    inside = (d >= r_from) & (d < r_to) if zone == NEAR else (d >= r_from) & (d <= r_to)
    d, az = d[inside], az[inside]
    plat, plon = lat2d[inside], lon2d[inside]
    z = sub[inside].astype(float)
    kind = np.full(z.shape, PRIMARY, dtype=np.int8)

    bad = ~np.isfinite(z)
    if bad.any():
        pad = 2 * _res(second)
        g2, s2 = load_grid(second, plon[bad].min() - pad, plat[bad].min() - pad, plon[bad].max() + pad, plat[bad].max() + pad, tiles[second])
        timings[f"{zone}_{second}_read_s"] = round(s2["read_s"], 3)
        timings[f"{zone}_{second}_cells"] = [s2["cells_read"], s2["cells"]]
        z2 = g2.nearest(plat[bad], plon[bad]).astype(float)
        idx = np.flatnonzero(bad)
        ok2 = np.isfinite(z2)
        z[idx[ok2]] = z2[ok2]
        kind[idx[ok2]] = FALLBACK
        bad = ~np.isfinite(z)
    if bad.any():
        idx = np.flatnonzero(bad)
        codes = classify_land(lat0, lon0, plat[idx], plon[idx], params.coast_band_m)
        sea = idx[codes == SEA_CODE]
        z[sea] = 0.0
        kind[sea] = SEA
        kind[idx[codes == LAND_CODE]] = MISSING_LAND
        kind[idx[codes == UNCERTAIN_CODE]] = MISSING_COAST

    counts = {KIND_NAMES[k]: int(c) for k, c in zip(*np.unique(kind, return_counts=True))}
    counts = {name: counts.get(name, 0) for name in KIND_NAMES.values()}
    pixel_stats[zone] = {"from_m": r_from, "to_m": r_to, "order": list(SOURCE_ORDER[zone]), **counts}

    ext_lo, ext_hi = angular_extent(az, d, grid.res, plat)
    usable = (kind != MISSING_LAND) & (kind != MISSING_COAST)
    angle = elevation_angle(z[usable], d[usable], z0, params.refraction_k, params.earth_radius_m)
    return (d[usable], az[usable], angle, ext_lo[usable], ext_hi[usable]), (d[~usable], az[~usable], ext_lo[~usable], ext_hi[~usable])


def observer_ground(lat0: float, lon0: float, params: Params, tiles) -> tuple[float, str]:
    """DEM height under the observer: bilinear in the first source of the zone around it, then the second."""
    order = SOURCE_ORDER[NEAR if params.near_radius_m > 0 else FAR]
    for source_id in order:
        res = _res(source_id)
        grid, _ = load_grid(source_id, lon0 - 2 * res, lat0 - 2 * res, lon0 + 2 * res, lat0 + 2 * res, tiles[source_id])
        r = grid.top - lat0 / res
        c = lon0 / res - grid.left
        r0, c0 = int(math.floor(r)), int(math.floor(c))
        if not (0 <= r0 < grid.z.shape[0] - 1 and 0 <= c0 < grid.z.shape[1] - 1):
            continue
        q = grid.z[r0 : r0 + 2, c0 : c0 + 2].astype(float)
        if not np.isfinite(q).all():
            continue
        fr, fc = r - r0, c - c0
        value = (q[0, 0] * (1 - fr) * (1 - fc) + q[0, 1] * (1 - fr) * fc + q[1, 0] * fr * (1 - fc) + q[1, 1] * fr * fc)
        return float(value), source_id
    raise RuntimeError("no DEM height under the observer")


def compute(lat0: float, lon0: float, params: Params | None = None, tiles=None) -> Result:
    """The horizon profile at a point. Raises on read errors (the API turns them into a 503)."""
    params = params or Params.default()
    tiles = tiles or horizon_tiles()
    if params.radius_m > horizon_tiles()["margin_km"] * 1000.0:
        raise ValueError("radius beyond the tile list margin; rebuild dem_tiles_tr.json")
    if params.radius_m <= params.exclusion_m:
        raise ValueError("radius must be larger than the exclusion distance")
    started = time.perf_counter()
    timings: dict = {}
    pixel_stats: dict = {}
    ground, ground_source = observer_ground(lat0, lon0, params, tiles)
    z0 = ground + params.observer_height_m

    usable_parts, missing_parts = [], []
    near_to = min(params.near_radius_m, params.radius_m)
    if near_to > params.exclusion_m:
        u, m = _zone(lat0, lon0, z0, NEAR, params.exclusion_m, near_to, params, tiles, timings, pixel_stats)
        usable_parts.append(u)
        missing_parts.append(m)
    far_from = max(near_to, params.exclusion_m)
    if params.radius_m > far_from:
        u, m = _zone(lat0, lon0, z0, FAR, far_from, params.radius_m, params, tiles, timings, pixel_stats)
        usable_parts.append(u)
        missing_parts.append(m)

    compute_started = time.perf_counter()
    n = params.bins
    d, az, angle, elo, ehi = (np.concatenate(parts) for parts in zip(*usable_parts))
    lo, hi = bin_ranges(az, elo, ehi, params.bin_deg, params.angular)
    raw = accumulate_max(angle, lo, hi, n, initial=-90.0)
    profile = np.maximum(raw, 0.0)  # below the astronomical horizon does not matter for the sun (PVGIS does the same)

    md, maz, mlo_ext, mhi_ext = (np.concatenate(parts) for parts in zip(*missing_parts))
    lower = np.zeros(n, dtype=bool)
    if len(md):
        potential = elevation_angle(np.full(md.shape, params.max_terrain_m), md, z0, params.refraction_k, params.earth_radius_m)
        mlo, mhi = bin_ranges(maz, mlo_ext, mhi_ext, params.bin_deg, params.angular)
        could = accumulate_max(potential, mlo, mhi, n, initial=-90.0)
        lower = could > profile
    timings["profile_s"] = round(time.perf_counter() - compute_started, 3)
    timings["total_s"] = round(time.perf_counter() - started, 3)
    return Result(Profile(profile, params.bin_deg), lower, ground, ground_source, pixel_stats, timings)


# Sun ------------------------------------------------------------------------------------------


def sun_positions(times, lat: float, lon: float, altitude_m: float):
    """pvlib solar position (apparent elevation with atmospheric refraction, azimuth from north)."""
    import pvlib

    return pvlib.solarposition.get_solarposition(times, lat, lon, altitude=altitude_m)


def visible_fraction(profile: Profile, lat: float, lon: float, altitude_m: float, interval_end, step_minutes: int = 5, interval_minutes: int = 60):
    """For V2-2: per interval ending at each timestamp, the share of the time the sun is up and the share
    it is up and above the terrain horizon (sampled at the middle of step_minutes sub-steps).

    Open-Meteo hourly values are means over the hour ending at the label, so interval_end is the label.
    Returns a DataFrame with columns daylight_fraction and visible_fraction.
    """
    import pandas as pd

    if interval_minutes % step_minutes:
        raise ValueError("step_minutes must divide interval_minutes")
    ends = pd.DatetimeIndex(interval_end)
    if ends.tz is None:
        raise ValueError("interval_end must be time-zone aware")
    steps = interval_minutes // step_minutes
    offsets = pd.to_timedelta([(i + 0.5) * step_minutes - interval_minutes for i in range(steps)], unit="min")
    samples = ends.repeat(steps) + pd.TimedeltaIndex(np.tile(offsets.values, len(ends)))
    pos = sun_positions(samples, lat, lon, altitude_m)
    el = pos["apparent_elevation"].to_numpy().reshape(len(ends), steps)
    az = pos["azimuth"].to_numpy().reshape(len(ends), steps)
    up = el > 0.0
    visible = ~profile.sun_hidden(az, el)
    return pd.DataFrame({"daylight_fraction": up.mean(axis=1), "visible_fraction": visible.mean(axis=1)}, index=ends)


def _local_range(start: date, end_exclusive: date, minutes: int):
    import pandas as pd

    return pd.date_range(
        datetime.combine(start, datetime.min.time()),
        datetime.combine(end_exclusive, datetime.min.time()),
        freq=f"{minutes}min",
        inclusive="left",
        tz=solar.ISTANBUL,
    )


def daylight_blocking(profile: Profile, lat: float, lon: float, altitude_m: float, period: solar.Period, step_minutes: int) -> dict:
    """Share of daylight (sun centre above 0 deg) during which the terrain hides the sun, in the period."""
    import pandas as pd

    starts = _local_range(period.start, period.end + timedelta(days=1), step_minutes)
    mid = starts + pd.Timedelta(minutes=step_minutes / 2)
    pos = sun_positions(mid, lat, lon, altitude_m)
    el, az = pos["apparent_elevation"].to_numpy(), pos["azimuth"].to_numpy()
    up = el > 0.0
    blocked = up & (el < profile.at(az))
    hours = step_minutes / 60.0
    months = np.asarray(starts.strftime("%Y-%m"))
    monthly = []
    for month in period.months():
        sel = months == month
        day_h = float(up[sel].sum() * hours)
        blk_h = float(blocked[sel].sum() * hours)
        monthly.append({"month": month, "daylight_h": round(day_h, 1), "blocked_h": round(blk_h, 1), "blocked_pct": round(100.0 * blk_h / day_h, 2) if day_h else None})
    day_total = float(up.sum() * hours)
    blk_total = float(blocked.sum() * hours)
    return {
        "daylight_h": round(day_total, 1),
        "blocked_h": round(blk_total, 1),
        "blocked_pct": round(100.0 * blk_total / day_total, 2) if day_total else None,
        "monthly": monthly,
        "step_minutes": step_minutes,
    }


def _hhmm(ts) -> str:
    return ts.strftime("%H:%M")


def solstice_day(profile: Profile, lat: float, lon: float, altitude_m: float, day: date, step_minutes: int) -> dict:
    """Sun path on one day: sunrise and sunset (centre at 0 deg), when the sun clears the terrain, and
    points for the chart every 10 minutes while the sun is up."""
    import pandas as pd

    times = _local_range(day, day + timedelta(days=1), step_minutes)
    pos = sun_positions(times, lat, lon, altitude_m)
    el, az = pos["apparent_elevation"].to_numpy(), pos["azimuth"].to_numpy()
    up = el > 0.0
    visible = ~profile.sun_hidden(az, el)

    def first_last(mask):
        idx = np.flatnonzero(mask)
        return (_hhmm(times[idx[0]]), _hhmm(times[idx[-1]])) if len(idx) else (None, None)

    sunrise, sunset = first_last(up)
    first_visible, last_visible = first_last(visible)
    every = max(1, round(10 / step_minutes))
    keep = np.flatnonzero(up)
    if len(keep):  # every 10 minutes, plus the first and last minute the sun is up
        keep = keep[(keep % every == 0) | (keep == keep[0]) | (keep == keep[-1])]
    return {
        "date": day.isoformat(),
        "sunrise": sunrise,
        "sunset": sunset,
        "first_visible": first_visible,
        "last_visible": last_visible,
        "daylight_min": int(up.sum() * step_minutes),
        "visible_min": int(visible.sum() * step_minutes),
        "path": [
            {"time": _hhmm(times[i]), "azimuth_deg": round(float(az[i]), 2), "elevation_deg": round(float(el[i]), 2), "visible": bool(visible[i])}
            for i in keep
        ],
    }


def _solstices(period: solar.Period) -> dict[str, date]:
    out = {}
    for name, (month, day) in (("winter", (12, 21)), ("summer", (6, 21))):
        for year in (period.start.year, period.end.year):
            candidate = date(year, month, day)
            if period.start <= candidate <= period.end:
                out[name] = candidate
                break
    return out


# Summaries ------------------------------------------------------------------------------------


def direction_label(azimuth_deg: float) -> str:
    return terrain.ASPECT_LABELS[int(((azimuth_deg % 360.0) + 22.5) // 45.0) % 8]


def sectors(flags: np.ndarray, bin_deg: float) -> list[list[float]]:
    """Contiguous runs of True bins as [from_deg, to_deg] (bin centres), joined across north."""
    n = len(flags)
    if not flags.any():
        return []
    if flags.all():
        return [[0.0, 360.0 - bin_deg]]
    start = int(np.flatnonzero(~flags)[0])  # rotate so that a run never wraps
    rolled = np.roll(flags, -start)
    runs, i = [], 0
    while i < n:
        if rolled[i]:
            j = i
            while j + 1 < n and rolled[j + 1]:
                j += 1
            runs.append([((i + start) % n) * bin_deg, ((j + start) % n) * bin_deg])
            i = j + 1
        else:
            i += 1
    return sorted(runs)


def south_mean(profile: Profile) -> float:
    az = np.arange(len(profile.elevation_deg)) * profile.bin_deg
    sel = (az >= 135.0) & (az <= 225.0)
    return float(profile.elevation_deg[sel].mean())


def compare_with_pvgis(profile: Profile, pv: dict) -> dict | None:
    """Differences GridLens minus PVGIS at PVGIS's directions (both clipped at 0 deg)."""
    if not pv.get("available"):
        return None
    az = np.asarray(pv["azimuth_deg"], dtype=float)
    theirs = np.maximum(np.asarray(pv["elevation_deg"], dtype=float), 0.0)
    ours = profile.at(az)
    diff = ours - theirs
    worst = int(np.argmax(np.abs(diff)))
    return {
        "directions": int(len(az)),
        "mean_abs_diff_deg": round(float(np.mean(np.abs(diff))), 2),
        "max_abs_diff_deg": round(float(np.abs(diff[worst])), 2),
        "max_diff_azimuth_deg": float(az[worst]),
        "bias_deg": round(float(np.mean(diff)), 2),
        "note": "Fark kendi başına hata değildir: PVGIS ~90 m arazi verisi ve kendi örneklemesini kullanır.",
    }


# API ------------------------------------------------------------------------------------------

_inflight_guard = threading.Lock()
_inflight: dict[str, threading.Lock] = {}
_pvgis_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pvgis")


def _key_lock(key: str) -> threading.Lock:
    with _inflight_guard:
        return _inflight.setdefault(key, threading.Lock())


def _check_point(lat: float, lon: float) -> None:
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or math.isnan(lat) or math.isnan(lon):
        from backend.geocode import MSG_OUT_OF_RANGE

        raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
    status = boundaries.classify(lat, lon)
    if status != boundaries.STATUS_OK:
        raise ApiError("not_in_turkey", terrain.MSG_NOT_IN_TURKEY[status])


def _source_label(source_id: str) -> str:
    return terrain.SOURCES[source_id]["label"]


def build(lat: float, lon: float, params: Params, period: solar.Period) -> dict:
    """The cached part of the answer: everything except PVGIS."""
    try:
        result = compute(lat, lon, params)
    except Exception:  # noqa: BLE001  network or GDAL errors: report, never a 500
        log.exception("horizon computation failed")
        raise ApiError("horizon_unavailable", MSG_UNAVAILABLE, 503) from None
    prof = result.profile
    observer_m = result.ground_elevation_m + params.observer_height_m
    i_max = int(np.argmax(prof.elevation_deg))
    max_az = i_max * prof.bin_deg

    def count(kind: int) -> int:
        return sum(z.get(KIND_NAMES[kind], 0) for z in result.pixels.values())

    missing_land, missing_coast, sea = count(MISSING_LAND), count(MISSING_COAST), count(SEA)
    total = sum(count(k) for k in KIND_NAMES)
    lower_sectors = sectors(result.lower_bound, prof.bin_deg)
    warnings = []
    if lower_sectors:
        text = ", ".join(f"{a:g}°-{b:g}°" if a != b else f"{a:g}°" for a, b in lower_sectors)
        warnings.append(MSG_LOWER_BOUND.format(sectors=text))
    if result.pixels.get(NEAR, {}).get(KIND_NAMES[FALLBACK], 0):
        warnings.append(MSG_NEAR_GLO90)
    if sea:
        warnings.append(MSG_SEA_FILLED)

    sources = []
    for zone in (NEAR, FAR):
        z = result.pixels.get(zone)
        if not z:
            continue
        sources.append(
            {
                "zone": zone,
                "from_km": round(z["from_m"] / 1000.0, 3),
                "to_km": round(z["to_m"] / 1000.0, 3),
                "order": [_source_label(s) for s in z["order"]],
                "pixels": {name: z[name] for name in KIND_NAMES.values()},
            }
        )

    sun = daylight_blocking(prof, lat, lon, observer_m, period, config.HORIZON_SUN_STEP_MINUTES)
    sun["period"] = {"start": period.start.isoformat(), "end": period.end.isoformat()}
    sun["definition"] = "Gündüz: güneşin merkezi 0°'nin üstünde. Kesilme: güneş arazi ufkunun altında."
    sun["paths"] = {
        name: solstice_day(prof, lat, lon, observer_m, day, config.HORIZON_PATH_STEP_MINUTES)
        for name, day in _solstices(period).items()
    }

    return {
        "lat": lat,
        "lon": lon,
        "observer": {
            "ground_elevation_m": round(result.ground_elevation_m, 1),
            "height_m": params.observer_height_m,
            "elevation_m": round(observer_m, 1),
            "source": _source_label(result.observer_source),
        },
        "profile": {
            "step_deg": prof.bin_deg,
            "elevation_deg": [round(float(v), 2) for v in prof.elevation_deg],
            "lower_bound": [bool(v) for v in result.lower_bound],
        },
        "max": {"elevation_deg": round(float(prof.elevation_deg[i_max]), 2), "azimuth_deg": max_az, "label": direction_label(max_az)},
        "south_mean_deg": round(south_mean(prof), 2),
        "params": {
            "radius_km": params.radius_m / 1000.0,
            "near_radius_km": params.near_radius_m / 1000.0,
            "near_exclusion_m": params.exclusion_m,
            "observer_height_m": params.observer_height_m,
            "refraction_k": params.refraction_k,
            "earth_radius_km": params.earth_radius_m / 1000.0,
            "azimuth_step_deg": params.bin_deg,
            "coast_band_m": params.coast_band_m,
            "max_terrain_m": params.max_terrain_m,
            "angular_method": params.angular,
            "negative_clipped_to_zero": True,
        },
        "sources": sources,
        "missing_data": {
            "land_pixels": missing_land,
            "coast_pixels": missing_coast,
            "sea_filled_pixels": sea,
            "share_pct": round(100.0 * (missing_land + missing_coast) / total, 3) if total else 0.0,
            "lower_bound_sectors": lower_sectors,
        },
        "sun": sun,
        "warnings": warnings,
        "timings": result.timings,
    }


def rounded(lat: float, lon: float) -> tuple[float, float]:
    return round(lat, config.HORIZON_COORD_DECIMALS), round(lon, config.HORIZON_COORD_DECIMALS)


def core(lat: float, lon: float) -> dict:
    """The cached horizon answer without PVGIS (also V2-2's entry point). The point must already be
    checked and rounded with rounded(). Kept for good: keyed by method version, parameters, point and
    the 12-month period of the sun statistics."""
    params = Params.default()
    period = solar.last_full_months(solar._today())
    key = f"{config.HORIZON_CACHE_VERSION}|{params.key()}|{lat:.4f},{lon:.4f}|{period.start}"
    with _key_lock(key):
        answer = cache.get(CACHE_NAMESPACE, key, None)
        if answer is cache.MISS or not isinstance(answer, dict) or "profile" not in answer:
            answer = build(lat, lon, params, period)
            cache.set(CACHE_NAMESPACE, key, answer)
    return answer


def profile_of(answer: dict) -> Profile:
    return Profile(np.asarray(answer["profile"]["elevation_deg"], dtype=float), answer["profile"]["step_deg"])


def horizon(lat: float, lon: float) -> dict:
    """GET /api/horizon: the cached core answer plus PVGIS, fetched alongside."""
    _check_point(lat, lon)
    lat_r, lon_r = rounded(lat, lon)
    pv_job = _pvgis_pool.submit(pvgis.horizon_profile, lat_r, lon_r)
    answer = core(lat_r, lon_r)
    try:
        pv = pv_job.result(timeout=config.PVGIS_WAIT_SECONDS)
    except FutureTimeout:
        pv = {"available": False, "api": pvgis.API_LABEL, "message": pvgis.MSG_UNAVAILABLE}
    except Exception:  # noqa: BLE001  PVGIS never breaks the answer
        log.exception("PVGIS horizon failed")
        pv = {"available": False, "api": pvgis.API_LABEL, "message": pvgis.MSG_UNAVAILABLE}
    profile = profile_of(answer)
    answer = dict(answer)
    answer["pvgis"] = {**pv, "comparison": compare_with_pvgis(profile, pv)}
    return answer
