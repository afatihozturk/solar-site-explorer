"""Terrain from the Copernicus DEM: elevation, slope and aspect at a point and over a ~100 m disc.

The DEM is a surface model (DSM): buildings and trees are included.

Windows are read over HTTP with rasterio (only the needed blocks), snapped to a fixed grid so nearby
points reuse them, and stored permanently in data/cache/dem/. read_dem_window() returns the raw window
for v2 (horizon, PV simulation).
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from backend import boundaries, config
from backend.errors import ApiError

log = logging.getLogger("gridlens.terrain")

METERS_PER_DEGREE = 111_320.0
FLAT_SLOPE_DEG = 2.0
AREA_RADIUS_M = 100.0
ASPECT_LABELS = ["Kuzey", "Kuzeydoğu", "Doğu", "Güneydoğu", "Güney", "Güneybatı", "Batı", "Kuzeybatı"]
FLAT_LABEL = "Düz"

SOURCES = {
    "glo30": {"code": "10", "res_arcsec": 1, "base": config.DEM_GLO30_BASE_URL, "label": "Copernicus GLO-30, 30 m"},
    "glo90": {"code": "30", "res_arcsec": 3, "base": config.DEM_GLO90_BASE_URL, "label": "Copernicus GLO-90, 90 m"},
}

MSG_UNAVAILABLE = "Arazi verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin."
MSG_NOT_IN_TURKEY = {
    boundaries.STATUS_OUTSIDE: "Bu nokta Türkiye sınırları dışında. Türkiye içinde bir nokta seçin.",
    boundaries.STATUS_SEA: "Bu nokta denizde. Kara üzerinde bir nokta seçin.",
}


@dataclass
class DemWindow:
    """A north-up elevation grid. Row 0 is the northern edge; pixel (r, c) has its centre at
    lat = north - (r + 0.5) * res_deg, lon = west + (c + 0.5) * res_deg."""

    z: np.ndarray
    west: float
    north: float
    res_deg: float
    source_id: str

    def pixel_of(self, lat: float, lon: float) -> tuple[int, int]:
        return int(math.floor((self.north - lat) / self.res_deg)), int(math.floor((lon - self.west) / self.res_deg))


# Tile bookkeeping -------------------------------------------------------------------------


def tile_name(lat_floor: int, lon_floor: int) -> str:
    return f"N{lat_floor:02d}_00_E{lon_floor:03d}_00"


def tile_url(source_id: str, name: str) -> str:
    src = SOURCES[source_id]
    stem = f"Copernicus_DSM_COG_{src['code']}_{name}_DEM"
    return f"{src['base']}/{stem}/{stem}.tif"


@lru_cache(maxsize=1)
def _tile_lists() -> tuple[frozenset, frozenset]:
    data = json.loads((config.BOUNDARIES_DIR / "dem_tiles_tr.json").read_text(encoding="utf-8"))
    return frozenset(data["glo30_available"]), frozenset(data["glo30_missing_use_glo90"])


def _tiles_for_bounds(west: float, south: float, east: float, north: float) -> list[str]:
    names = []
    for lat in range(math.floor(south), math.floor(north) + 1):
        for lon in range(math.floor(west), math.floor(east) + 1):
            names.append(tile_name(lat, lon))
    return names


# Window reading and caching -----------------------------------------------------------------

_window_locks: dict[str, threading.Lock] = {}
_window_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _window_locks_guard:
        return _window_locks.setdefault(key, threading.Lock())


def _cache_path(key: str):
    return config.CACHE_DIR / "dem" / f"{key}.npz"


def _snap(value: float, res: float, edge: str) -> float:
    """Snap a bound to the source pixel edges, which sit half a pixel off whole arc-seconds."""
    steps = value / res + 0.5
    steps = math.floor(steps) if edge == "low" else math.ceil(steps)
    return (steps - 0.5) * res


def _read_from_source(source_id: str, west: float, south: float, east: float, north: float) -> np.ndarray:
    import rasterio
    from rasterio.merge import merge

    res = SOURCES[source_id]["res_arcsec"] / 3600.0
    available, missing = _tile_lists()
    names = _tiles_for_bounds(west, south, east, north)
    if source_id == "glo30":
        names = [n for n in names if n in available]
    else:
        names = [n for n in names if n in available or n in missing]  # GLO-90 covers every land tile
    if not names:
        raise ApiError("terrain_unavailable", MSG_UNAVAILABLE, 503)

    started = time.perf_counter()
    with rasterio.Env(**config.GDAL_ENV):
        datasets = []
        try:
            for name in names:  # opened one by one inside try, so a failed open closes the others
                datasets.append(rasterio.open(tile_url(source_id, name)))
            # Tiles not listed (open sea) are filled with 0, as the Copernicus readme suggests.
            mosaic, _transform = merge(datasets, bounds=(west, south, east, north), res=res, nodata=0.0)
        finally:
            for ds in datasets:
                ds.close()
    log.info("dem %s read %s in %.2fs (%d x %d px)", source_id, ",".join(names), time.perf_counter() - started, mosaic.shape[2], mosaic.shape[1])
    return mosaic[0].astype(np.float32)


def region_tiles(source_id: str, west: float, south: float, east: float, north: float) -> list[str]:
    """Tiles holding the pixel centres inside the bounds (v2).

    Pixel centres sit on whole multiples of the pixel size. A tile N{L} E{M} holds the longitude
    centres M .. M+1-res and the latitude centres L+res .. L+1: its top row is the whole degree
    (measured on the tiles, 11 Nov 2026), so a centre exactly on latitude 39.0 is in N38.
    """
    res = SOURCES[source_id]["res_arcsec"] / 3600.0
    eps = res / 4
    lat_lo = math.ceil(south + res / 2 - eps) - 1
    lat_hi = math.ceil(north - res / 2 - eps) - 1
    lon_lo = math.floor(west + res / 2 + eps)
    lon_hi = math.floor(east - res / 2 + eps)
    return [tile_name(lat, lon) for lat in range(lat_lo, lat_hi + 1) for lon in range(lon_lo, lon_hi + 1)]


def read_region(source_id: str, west: float, south: float, east: float, north: float, tiles) -> np.ndarray:
    """Read a north-up grid from the listed tiles only (v2, horizon); pixels outside them are NaN.

    Unlike v1's _read_from_source, nothing is filled with 0: the caller decides what a pixel
    without data means. The bounds must sit on source pixel edges; the grid has exactly
    round((east - west) / res) columns and round((north - south) / res) rows.
    """
    import rasterio
    from rasterio.merge import merge

    res = SOURCES[source_id]["res_arcsec"] / 3600.0
    shape = (round((north - south) / res), round((east - west) / res))
    wanted = set(tiles)
    names = [n for n in region_tiles(source_id, west, south, east, north) if n in wanted]
    if not names:
        return np.full(shape, np.nan, dtype=np.float32)

    started = time.perf_counter()
    with rasterio.Env(**config.GDAL_ENV):
        datasets = []
        try:
            for name in names:
                datasets.append(rasterio.open(tile_url(source_id, name)))
            mosaic, _transform = merge(datasets, bounds=(west, south, east, north), res=res, nodata=np.nan, dtype="float32")
        finally:
            for ds in datasets:
                ds.close()
    z = mosaic[0].astype(np.float32)
    log.info("dem %s region %s in %.2fs (%d x %d px)", source_id, ",".join(names), time.perf_counter() - started, z.shape[1], z.shape[0])
    if z.shape != shape:  # guard the cell arithmetic of the caller
        raise RuntimeError(f"dem region shape {z.shape}, expected {shape}")
    return z


def read_dem_window(lat: float, lon: float) -> DemWindow:
    """The cached DEM window around a point (about 1.6 km on a side). Also the v2 entry point."""
    _, missing = _tile_lists()
    cell = config.DEM_WINDOW_CELL_DEG
    margin = config.DEM_WINDOW_MARGIN_DEG
    cell_lat, cell_lon = math.floor(lat / cell), math.floor(lon / cell)
    west, south = cell_lon * cell - margin, cell_lat * cell - margin
    east, north = (cell_lon + 1) * cell + margin, (cell_lat + 1) * cell + margin

    # Use GLO-90 for the whole window when any tile it touches is missing from GLO-30.
    source_id = "glo90" if any(n in missing for n in _tiles_for_bounds(west, south, east, north)) else "glo30"
    res = SOURCES[source_id]["res_arcsec"] / 3600.0
    west, south = _snap(west, res, "low"), _snap(south, res, "low")
    east, north = _snap(east, res, "high"), _snap(north, res, "high")

    key = f"{source_id}_{cell_lat}_{cell_lon}"
    path = _cache_path(key)
    with _lock_for(key):
        if path.exists():
            try:
                with np.load(path) as data:
                    return DemWindow(data["z"], float(data["west"]), float(data["north"]), float(data["res"]), source_id)
            except Exception as exc:  # noqa: BLE001  empty, truncated or garbled files (EOFError, BadZipFile...)
                log.warning("dem cache file %s unreadable, reading again: %s", path.name, exc)
        z = _read_from_source(source_id, west, south, east, north)
        window = DemWindow(z, west, north, res, source_id)
        _store(path, window)
        return window


def _store(path, window: DemWindow) -> None:
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp.npz")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(tmp, z=window.z, west=window.west, north=window.north, res=window.res_deg)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("dem cache write failed: %s", exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# Slope and aspect -------------------------------------------------------------------------------


def pixel_size_m(res_deg: float, lat: float) -> tuple[float, float]:
    """(dx, dy) in metres: longitude spacing shrinks with cos(latitude)."""
    dy = res_deg * METERS_PER_DEGREE
    return dy * math.cos(math.radians(lat)), dy


def horn(z: np.ndarray, dx: float, dy: float) -> tuple[np.ndarray, np.ndarray]:
    """Slope (deg) and aspect (deg clockwise from north, pointing downslope) for interior pixels.

    Horn (1981) 3x3 weights. Row 0 is north. Outputs have shape (rows - 2, cols - 2).
    """
    a, b, c = z[:-2, :-2], z[:-2, 1:-1], z[:-2, 2:]
    d, f = z[1:-1, :-2], z[1:-1, 2:]
    g, h, i = z[2:, :-2], z[2:, 1:-1], z[2:, 2:]
    dz_east = ((c + 2 * f + i) - (a + 2 * d + g)) / (8.0 * dx)
    dz_north = ((a + 2 * b + c) - (g + 2 * h + i)) / (8.0 * dy)
    slope = np.degrees(np.arctan(np.hypot(dz_east, dz_north)))
    aspect = np.degrees(np.arctan2(-dz_east, -dz_north)) % 360.0
    return slope, aspect


def aspect_label(aspect_deg: float | None, slope_deg: float) -> str:
    if aspect_deg is None or slope_deg < FLAT_SLOPE_DEG:
        return FLAT_LABEL
    return ASPECT_LABELS[int(((aspect_deg % 360.0) + 22.5) // 45.0) % 8]


def vector_mean_deg(angles_deg: np.ndarray) -> float | None:
    """Circular mean: 350 and 10 give 0, not 180. None when the directions cancel out."""
    radians = np.radians(np.asarray(angles_deg, dtype=float))
    s, c = np.sin(radians).mean(), np.cos(radians).mean()
    if math.hypot(s, c) < 1e-9:
        return None
    value = math.degrees(math.atan2(s, c)) % 360.0
    return 0.0 if value > 360.0 - 1e-9 else value  # -1e-15 deg would otherwise print as 360


def _describe(elevation: float, slope: float, aspect: float | None) -> dict:
    flat = slope < FLAT_SLOPE_DEG or aspect is None
    return {
        "elevation_m": round(float(elevation), 1),
        "slope_deg": round(float(slope), 2),
        "aspect_deg": None if flat else round(float(aspect), 1) % 360.0,  # 359.96 must not read as 360
        "aspect_label": FLAT_LABEL if flat else aspect_label(aspect, slope),
    }


def analyse(window: DemWindow, lat: float, lon: float) -> dict:
    dx, dy = pixel_size_m(window.res_deg, lat)
    slope, aspect = horn(window.z.astype(np.float64), dx, dy)
    row, col = window.pixel_of(lat, lon)
    rows, cols = window.z.shape
    if not (1 <= row < rows - 1 and 1 <= col < cols - 1):
        raise ApiError("terrain_unavailable", MSG_UNAVAILABLE, 503)  # cannot happen with the window margin

    point = _describe(window.z[row, col], slope[row - 1, col - 1], aspect[row - 1, col - 1])

    # Pixels whose centres lie within ~100 m of the point (interior pixels only, so Horn is defined).
    r_idx, c_idx = np.mgrid[1 : rows - 1, 1 : cols - 1]
    centre_lat = window.north - (r_idx + 0.5) * window.res_deg
    centre_lon = window.west + (c_idx + 0.5) * window.res_deg
    dist = np.hypot((centre_lat - lat) * dy / window.res_deg, (centre_lon - lon) * dx / window.res_deg)
    disc = dist <= AREA_RADIUS_M
    if not disc.any():  # GLO-90 pixels are coarse: fall back to the point pixel
        disc[row - 1, col - 1] = True
    area = _describe(
        window.z[1:-1, 1:-1][disc].mean(),
        slope[disc].mean(),
        vector_mean_deg(aspect[disc]),
    )
    area["radius_m"] = AREA_RADIUS_M
    area["pixel_count"] = int(disc.sum())
    return {**point, "area_mean": area}


def terrain(lat: float, lon: float) -> dict:
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        from backend.geocode import MSG_OUT_OF_RANGE

        raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
    status = boundaries.classify(lat, lon)
    if status != boundaries.STATUS_OK:
        raise ApiError("not_in_turkey", MSG_NOT_IN_TURKEY[status])
    try:
        window = read_dem_window(lat, lon)
    except ApiError:
        raise
    except Exception:  # noqa: BLE001  network or GDAL errors: report, never a 500
        log.exception("DEM read failed")
        raise ApiError("terrain_unavailable", MSG_UNAVAILABLE, 503) from None
    result = analyse(window, lat, lon)
    result["source"] = SOURCES[window.source_id]["label"]
    result["source_id"] = window.source_id
    result["surface_model"] = True  # DSM: buildings and trees included
    return result
