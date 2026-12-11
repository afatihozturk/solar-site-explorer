"""Terrain statistics over a site and the suitability score (v2, V2-5). Formulas, thresholds and reasons:
docs/V2_SUITABILITY.md; the constants live in backend/config.py (SUITABILITY_*).

Sampling
- Polygon mode: every DEM pixel whose centre lies inside the site polygon. Slope and aspect by Horn's 3x3
  method on a grid with a two-pixel margin, the east pixel size per row (cos of the row's latitude). The
  grid comes from horizon.load_grid, so the cells are shared with the horizon (persistent, per tile list).
  Decision 3: when any tile the polygon touches is missing from GLO-30, the whole polygon is read from
  GLO-90. Pixels without data (NaN, or a 3x3 neighbourhood with NaN) are counted and left out.
- Point mode: V1's ~100 m disc on V1's cached DEM window (terrain.read_dem_window), the same pixels as the
  terrain card's "100 m çevre" column.

Score (0-100) = sum of w_i * score_i over slope, aspect and energy; weights from config or the request,
summing to 1. Energy is the annual kWh/kWp of V2-2's south-facing fixed rack with the horizon (pv.load,
shared with the production card) at the site's representative point. Without energy there is no total
score (weights are never redistributed); slope and aspect are still returned. Confidence is a separate
field with a reason for every lowering.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import shapely
from shapely.geometry import Point, box

from backend import cache, config, geometry, horizon, pv, store, terrain
from backend.errors import ApiError

log = logging.getLogger("gridlens.suitability")

CACHE_NAMESPACE = "suitability_terrain"
KEYS = ("slope", "aspect", "energy")
LEVELS = ("yüksek", "orta", "düşük")
LEVEL_CODES = {"yüksek": "high", "orta": "medium", "düşük": "low"}

DISCLAIMER = "Bu skor hukuki uygunluk, imar izni ya da yatırım garantisi değildir."
MSG_WEIGHTS_INVALID = (
    "Ağırlıklar eğim (slope), bakı (aspect) ve enerji (energy) için 0 ile 1 arasında birer sayı olmalı; "
    "başka anahtar kabul edilmez."
)
MSG_WEIGHTS_SUM = "Ağırlıkların toplamı 1 olmalı; gönderilen ağırlıkların toplamı {total}."
MSG_BODY = "Bir saha geometrisi (geometry) ya da enlem ve boylam (lat, lon) gönderin; ikisi birden gönderilemez."
MSG_POINT_NOTE = (
    "Poligon yok: istatistikler noktanın çevresindeki yaklaşık 100 m yarıçaplı alandan (V1 arazi kartının "
    "\"100 m çevre\" sütunu) hesaplandı."
)
MSG_FALLBACK_PIXEL = "Hiçbir DEM pikselinin merkezi poligonun içinde değil; konum noktasının pikseli kullanıldı."
MSG_NO_SCORE_ENERGY = "Enerji bileşeni hesaplanamadığı için toplam puan verilmedi; ağırlıklar yeniden dağıtılmaz."
MSG_NO_SCORE_DEM = "Saha içinde geçerli arazi verisi (DEM) olmadığı için eğim ve bakı puanı, dolayısıyla toplam puan yok."
CONF_MESSAGES = {
    "no_dem": "Saha içinde geçerli DEM pikseli yok; eğim ve bakı hesaplanamadı.",
    "few_samples": "Yalnızca {n} geçerli DEM pikseli var (yüksek güven için en az {medium}); istatistikler çok az örneğe dayanıyor.",
    "borderline_samples": "Geçerli DEM pikseli sayısı sınırda: {n} (yüksek güven için en az {medium}).",
    "glo90_fallback": "Bu bölgede GLO-30 karosu olmadığı için arazi 90 m çözünürlüklü GLO-90'dan okundu.",
    "missing_dem": "DEM piksellerinin %{pct} kadarında veri yok; bu pikseller hesaba girmedi.",
    "energy_missing": "Enerji bileşeni hesaplanamadı: {message}",
    "low_weather_coverage": "Gündüz saatlerinin yalnızca %{pct} kadarı üretim hesabına girebildi (en az %{min} beklenir).",
    "missing_months": "{n} ay için hiç kullanılabilir veri yok; yıllık üretim eksik kalır.",
    "era5_share": "Işınımın %{pct} kadarı ERA5 ile tamamlandı (ERA5 daha kaba, ~25 km).",
    "heterogeneous_terrain": (
        "Arazi çeşitli: p90 eğim medyandan {d}° fazla; tek ortalama ve tek temsilî nokta sahayı daha az iyi anlatır."
    ),
}


def _tr(value: float, decimals: int = 1) -> str:
    text = geometry.tr_number(value, decimals)
    return text.rstrip("0").rstrip(",") if "," in text else text


# --- Normalisation ------------------------------------------------------------------------------------


def _ramp_down(x, full: float, zero: float):
    """100 for x <= full, 0 for x >= zero, linear in between."""
    x = np.asarray(x, dtype=float)
    return np.clip((zero - x) / (zero - full), 0.0, 1.0) * 100.0


def slope_score(slope_deg):
    """Per-pixel slope score: 100 up to SLOPE_FULL_DEG, 0 from SLOPE_ZERO_DEG, linear in between."""
    return _ramp_down(slope_deg, config.SUITABILITY_SLOPE_FULL_DEG, config.SUITABILITY_SLOPE_ZERO_DEG)


def aspect_score(aspect_deg, slope_deg):
    """Per-pixel aspect score 100 (1 - p(d) g(s)).

    d: angular distance of the aspect from south (0..180). p(d) = 0 up to ASPECT_FREE_DEG, then linear to 1
    at 180. g(s) = 0 below terrain.FLAT_SLOPE_DEG (flat: full score, aspect undefined), linear to 1 at
    ASPECT_SLOPE_FULL_DEG.
    """
    aspect = np.asarray(aspect_deg, dtype=float)
    slope = np.asarray(slope_deg, dtype=float)
    d = np.abs((aspect - 180.0 + 180.0) % 360.0 - 180.0)
    free = config.SUITABILITY_ASPECT_FREE_DEG
    p = np.clip((d - free) / (180.0 - free), 0.0, 1.0)
    flat = terrain.FLAT_SLOPE_DEG
    g = np.clip((slope - flat) / (config.SUITABILITY_ASPECT_SLOPE_FULL_DEG - flat), 0.0, 1.0)
    g = np.where(slope < flat, 0.0, g)
    penalty = np.where(g > 0.0, np.nan_to_num(p, nan=0.0) * g, 0.0)
    return 100.0 * (1.0 - penalty)


def energy_score(kwh_per_kwp: float) -> float:
    """0 up to ENERGY_ZERO, 100 from ENERGY_FULL (kWh/kWp per year), linear in between."""
    lo, hi = config.SUITABILITY_ENERGY_ZERO_KWH_KWP, config.SUITABILITY_ENERGY_FULL_KWH_KWP
    return float(np.clip((kwh_per_kwp - lo) / (hi - lo), 0.0, 1.0) * 100.0)


def thresholds() -> dict:
    return {
        "slope": {
            "full_deg": config.SUITABILITY_SLOPE_FULL_DEG,
            "zero_deg": config.SUITABILITY_SLOPE_ZERO_DEG,
            "source": (
                "Tam puan sınırı (≈ %5): yer seçimi çalışmalarında GES zemini için sık kullanılan üst sınıra yakın "
                "(ikincil kaynak: doi:10.1155/2017/7452715, tam metin okunmadı); sıfır sınırı GridLens varsayımı. "
                "Standart değil."
            ),
        },
        "aspect": {
            "free_deg": config.SUITABILITY_ASPECT_FREE_DEG,
            "slope_full_deg": config.SUITABILITY_ASPECT_SLOPE_FULL_DEG,
            "flat_deg": terrain.FLAT_SLOPE_DEG,
            "source": (
                "Cezasız sapma sınırı (" + _tr(config.SUITABILITY_ASPECT_FREE_DEG) + "°) formülden gelmez, GridLens "
                "varsayımıdır: sıra aralığı formülü güneyden 90°'ye kadar sapmada öğle için ceza gerektirmez; daha "
                "dar sınır doğu ve batı yamaçlardaki sıra boyunca eğimi kabaca hesaba katmak için seçildi. Ceza "
                "ölçeği: 39° K'de kış gündönümü öğle güneşinde 10°'lik kuzey yamaçta sıra aralığı düz araziye göre "
                "yaklaşık %50 büyür. Standart değil."
            ),
        },
        "energy": {
            "zero_kwh_per_kwp": config.SUITABILITY_ENERGY_ZERO_KWH_KWP,
            "full_kwh_per_kwp": config.SUITABILITY_ENERGY_FULL_KWH_KWP,
            "source": (
                "Tam puan: Dünya Bankası/ESMAP (2020) 'mükemmel' eşiği, günde 4,5 kWh/kWp × 365. Sıfır: GridLens "
                "varsayımı, Türkiye'de ölçülen en düşük GridLens sonucunun (İkizdere ≈ 1.020) hemen altı."
            ),
        },
    }


NORMALISATION_TEXT = {
    "slope": "Piksel başına: eğim ≤ {full}° ise 100, ≥ {zero}° ise 0, arada doğrusal; bileşen piksellerin ortalaması.",
    "aspect": (
        "Piksel başına 100 × (1 − p × g): p güneyden sapma {free}°'ye kadar 0, 180°'de 1 (doğrusal); g eğim "
        "{flat}°'nin altında 0 (düz arazi tam puan), {sfull}°'de 1 (doğrusal); bileşen piksellerin ortalaması."
    ),
    "energy": "Yıllık kWh/kWp (güneye bakan sabit sehpa, ufuk dahil): ≤ {lo} ise 0, ≥ {hi} ise 100, arada doğrusal.",
}


def _normalisation(key: str) -> str:
    return NORMALISATION_TEXT[key].format(
        full=_tr(config.SUITABILITY_SLOPE_FULL_DEG), zero=_tr(config.SUITABILITY_SLOPE_ZERO_DEG),
        free=_tr(config.SUITABILITY_ASPECT_FREE_DEG), flat=_tr(terrain.FLAT_SLOPE_DEG),
        sfull=_tr(config.SUITABILITY_ASPECT_SLOPE_FULL_DEG),
        lo=_tr(config.SUITABILITY_ENERGY_ZERO_KWH_KWP), hi=_tr(config.SUITABILITY_ENERGY_FULL_KWH_KWP),
    )


# --- Weights ------------------------------------------------------------------------------------------


def _is_number(value) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float (e.g. 10**400) is not a weight
        return False


def check_weights(weights) -> dict:
    """The weights to use: config defaults for None; otherwise exactly slope, aspect and energy, each a number
    in [0, 1], summing to 1 within SUITABILITY_WEIGHT_SUM_TOLERANCE. Anything else is a 422."""
    if weights is None:
        return dict(config.SUITABILITY_DEFAULT_WEIGHTS)
    if not isinstance(weights, dict) or set(weights) != set(KEYS):
        raise ApiError("invalid_weights", MSG_WEIGHTS_INVALID, 422)
    if not all(_is_number(weights[k]) and 0.0 <= weights[k] <= 1.0 for k in KEYS):
        raise ApiError("invalid_weights", MSG_WEIGHTS_INVALID, 422)
    total = sum(float(weights[k]) for k in KEYS)
    if abs(total - 1.0) > config.SUITABILITY_WEIGHT_SUM_TOLERANCE:
        raise ApiError("weights_sum", MSG_WEIGHTS_SUM.format(total=_tr(total, 6)), 422)
    return {k: float(weights[k]) + 0.0 for k in KEYS}  # + 0.0 turns -0.0 into 0.0


# --- Sampling -----------------------------------------------------------------------------------------


EDGE_SHIFT_DEG = (1e-9, 7e-10)  # about 0.1 mm: decides only centres lying exactly on an edge


@dataclass
class Samples:
    z: np.ndarray  # valid pixels only
    slope: np.ndarray
    aspect: np.ndarray
    inside: int  # pixels sampled (centres inside, or the fallback pixel)
    source_id: str
    pixel_area_m2: float
    fallback: bool = False


def polygon_source(polygon) -> str:
    """Decision 3 for a polygon: GLO-90 for all of it when any tile it touches (with Horn's margin) is
    missing from GLO-30."""
    _, missing = terrain._tile_lists()
    m = 2 * terrain.SOURCES["glo30"]["res_arcsec"] / 3600.0
    west, south, east, north = polygon.bounds
    touched = terrain._tiles_for_bounds(west - m, south - m, east + m, north + m)
    return "glo90" if any(t in missing for t in touched) else "glo30"


def sample_grid(grid: horizon.Grid, polygon, location: tuple[float, float]) -> Samples:
    """Pixels of a horizon.Grid whose centres lie inside the polygon (degrees, x = lon)."""
    res = grid.res
    west, south, east, north = polygon.bounds
    lats, lons = grid.lat(), grid.lon()
    rows = np.flatnonzero((lats >= south - 2 * res) & (lats <= north + 2 * res))
    cols = np.flatnonzero((lons >= west - 2 * res) & (lons <= east + 2 * res))
    if len(rows) < 3 or len(cols) < 3:
        raise RuntimeError("DEM grid does not cover the polygon")
    z = grid.z[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1].astype(np.float64)
    lat_c = lats[rows[0] : rows[-1] + 1]
    lon_c = lons[cols[0] : cols[-1] + 1]
    dy = res * terrain.METERS_PER_DEGREE
    dx = (dy * np.cos(np.radians(lat_c[1:-1])))[:, np.newaxis]  # per row: cos of its own latitude
    with np.errstate(invalid="ignore"):
        slope, aspect = terrain.horn(z, dx, dy)
    lat2, lon2 = np.meshgrid(lat_c[1:-1], lon_c[1:-1], indexing="ij")
    # Half-open rule: a centre exactly on the polygon's edge counts on the west and south edges, not on the
    # east and north ones (shift far below the 7-decimal vertex rounding; unequal steps avoid a 45 deg edge).
    inside = shapely.contains_xy(polygon, lon2 + EDGE_SHIFT_DEG[0], lat2 + EDGE_SHIFT_DEG[1])
    zi = z[1:-1, 1:-1]
    fallback = False
    if not inside.any():
        lat0, lon0 = location
        r = int(np.argmin(np.abs(lat_c[1:-1] - lat0)))
        c = int(np.argmin(np.abs(lon_c[1:-1] - lon0)))
        inside = np.zeros_like(inside)
        inside[r, c] = True
        fallback = True
    valid = inside & np.isfinite(zi) & np.isfinite(slope)
    pixel_area = float(dy * dy * math.cos(math.radians(location[0])))
    return Samples(zi[valid], slope[valid], aspect[valid], int(inside.sum()), grid.source_id, pixel_area, fallback)


def polygon_samples(site: geometry.SiteGeometry) -> Samples:
    source_id = polygon_source(site.polygon)
    res = terrain.SOURCES[source_id]["res_arcsec"] / 3600.0
    west, south, east, north = site.polygon.bounds
    pad = 3 * res
    grid, _ = horizon.load_grid(source_id, west - pad, south - pad, east + pad, north + pad, horizon.horizon_tiles()[source_id])
    return sample_grid(grid, site.polygon, site.location)


def point_samples(lat: float, lon: float) -> Samples:
    """V1's ~100 m disc (terrain.analyse) on V1's cached window: the same pixels as the terrain card."""
    window = terrain.read_dem_window(lat, lon)
    dx, dy = terrain.pixel_size_m(window.res_deg, lat)
    z = window.z.astype(np.float64)
    slope, aspect = terrain.horn(z, dx, dy)
    rows, cols = z.shape
    r_idx, c_idx = np.mgrid[1 : rows - 1, 1 : cols - 1]
    centre_lat = window.north - (r_idx + 0.5) * window.res_deg
    centre_lon = window.west + (c_idx + 0.5) * window.res_deg
    dist = np.hypot((centre_lat - lat) * dy / window.res_deg, (centre_lon - lon) * dx / window.res_deg)
    disc = dist <= terrain.AREA_RADIUS_M
    fallback = False
    if not disc.any():
        row, col = window.pixel_of(lat, lon)
        disc[row - 1, col - 1] = True
        fallback = True
    zi = z[1:-1, 1:-1]
    valid = disc & np.isfinite(zi) & np.isfinite(slope)
    return Samples(zi[valid], slope[valid], aspect[valid], int(disc.sum()), window.source_id, float(dx * dy), fallback)


# --- Statistics ---------------------------------------------------------------------------------------


def _r(value, digits: int = 2):
    return None if value is None else round(float(value), digits)


def statistics(samples: Samples) -> dict:
    n = int(samples.slope.size)
    missing = samples.inside - n
    out = {
        "samples": {
            "pixel_count": n,
            "inside_pixels": samples.inside,
            "missing_pixels": missing,
            "missing_pct": round(100.0 * missing / samples.inside, 2) if samples.inside else 100.0,
            "pixel_area_m2": round(samples.pixel_area_m2, 1),
            "fallback_pixel": samples.fallback,
        },
        "dem": {
            "source_id": samples.source_id,
            "source": terrain.SOURCES[samples.source_id]["label"],
            "surface_model": True,
        },
        "method_version": config.SUITABILITY_METHOD_VERSION,
    }
    if samples.fallback:
        out["samples"]["note"] = MSG_FALLBACK_PIXEL
    if n == 0:
        out.update({
            "slope_deg": {"mean": None, "median": None, "p90": None, "min": None, "max": None},
            "elevation_m": {"min": None, "max": None, "mean": None},
            "aspect": {"mean_deg": None, "label": None, "flat_share_pct": None, "resultant_length": None},
            "slope_classes": [],
            "component_scores": {"slope": None, "aspect": None},
        })
        return out
    s, a, z = samples.slope, samples.aspect, samples.z
    sloped = s >= terrain.FLAT_SLOPE_DEG
    mean_aspect, resultant = None, None
    if sloped.any():
        rad = np.radians(a[sloped])
        resultant = float(math.hypot(np.sin(rad).mean(), np.cos(rad).mean()))
        mean_aspect = terrain.vector_mean_deg(a[sloped])
    mean_slope = float(s.mean())
    edges = (0.0, *config.SUITABILITY_SLOPE_CLASSES_DEG, None)
    classes = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        sel = (s >= lo) & ((s < hi) if hi is not None else True)
        classes.append({"from_deg": lo, "to_deg": hi, "share_pct": round(100.0 * float(np.count_nonzero(sel)) / n, 2)})
    # V1 rule (terrain.aspect_label): a mean slope below FLAT_SLOPE_DEG is "Düz" even when a few pixels are
    # sloped; mean_deg still gives the vector mean of the sloped pixels (flat_share_pct says how many).
    label = terrain.aspect_label(mean_aspect, mean_slope)
    out.update({
        "slope_deg": {
            "mean": _r(mean_slope), "median": _r(np.median(s)), "p90": _r(np.percentile(s, 90)),
            "min": _r(s.min()), "max": _r(s.max()),
        },
        "elevation_m": {"min": _r(z.min(), 1), "max": _r(z.max(), 1), "mean": _r(z.mean(), 1)},
        "aspect": {
            "mean_deg": None if mean_aspect is None else round(mean_aspect, 1) % 360.0,
            "label": label,
            "flat_share_pct": round(100.0 * float(np.count_nonzero(~sloped)) / n, 2),
            "resultant_length": _r(resultant, 3),  # 1: all pixels face one way, 0: no common direction
        },
        "slope_classes": classes,
        "component_scores": {
            "slope": float(slope_score(s).mean()),
            "aspect": float(aspect_score(a, s).mean()),
        },
    })
    return out


def _thresholds_tag() -> str:
    text = json.dumps([
        config.SUITABILITY_SLOPE_FULL_DEG, config.SUITABILITY_SLOPE_ZERO_DEG, config.SUITABILITY_ASPECT_FREE_DEG,
        config.SUITABILITY_ASPECT_SLOPE_FULL_DEG, terrain.FLAT_SLOPE_DEG, list(config.SUITABILITY_SLOPE_CLASSES_DEG),
    ])
    return hashlib.sha256(text.encode()).hexdigest()[:10]


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _cached(key: str, compute) -> tuple[dict, bool]:
    """Single flight per key: identical cold requests compute once, the others read the cached result."""
    full = f"{config.SUITABILITY_METHOD_VERSION}|{_thresholds_tag()}|{key}"
    with _lock_for(full):
        return _cached_locked(full, compute)


def _cached_locked(full: str, compute) -> tuple[dict, bool]:
    hit = cache.get(CACHE_NAMESPACE, full, None)  # the DEM is permanent; the key carries method and thresholds
    if hit is not cache.MISS and isinstance(hit, dict) and "samples" in hit:
        return hit, True
    try:
        value = compute()
    except ApiError:
        raise
    except Exception:  # noqa: BLE001  network or GDAL errors: report, never a 500
        log.exception("terrain statistics failed")
        raise ApiError("terrain_unavailable", terrain.MSG_UNAVAILABLE, 503) from None
    cache.set(CACHE_NAMESPACE, full, value)
    return value, False


def _site_terrain(site: geometry.SiteGeometry) -> tuple[dict, bool]:
    source_id = polygon_source(site.polygon)
    tag = horizon._tiles_tag(horizon.horizon_tiles()[source_id])
    key = f"polygon|{site.hash}|{source_id}|{tag}"
    stats, hit = _cached(key, lambda: statistics(polygon_samples(site)))
    return {"mode": "polygon", **stats}, hit


def _point_terrain(lat: float, lon: float) -> tuple[dict, bool]:
    key = f"point|{lat!r},{lon!r}"
    stats, hit = _cached(key, lambda: statistics(point_samples(lat, lon)))
    return {"mode": "point", "radius_m": terrain.AREA_RADIUS_M, "note": MSG_POINT_NOTE, **stats}, hit


def site_terrain(site: geometry.SiteGeometry) -> dict:
    return _site_terrain(site)[0]


def point_terrain(lat: float, lon: float) -> dict:
    horizon._check_point(lat, lon)
    return _point_terrain(lat, lon)[0]


# --- Energy -------------------------------------------------------------------------------------------


def energy_points(site: geometry.SiteGeometry, n: int) -> list[tuple[float, float]]:
    """The location point, then (n > 1) one interior point per quadrant around it: the polygon is cut into
    four quadrants at the location point (in the site's AEQD plane) and each piece gives its
    point_on_surface, largest pieces first. Deterministic; every point lies inside the polygon."""
    points = [site.location]
    if n <= 1:
        return points
    to_local, to_lonlat = geometry.local_transformers(*site.center)
    lx, ly = to_local.transform(site.location[1], site.location[0])
    big = 4.0 * config.SITE_MAX_EXTENT_M
    pieces = []
    for sx, sy in ((1, 1), (-1, 1), (-1, -1), (1, -1)):
        quad = box(min(lx, lx + sx * big), min(ly, ly + sy * big), max(lx, lx + sx * big), max(ly, ly + sy * big))
        part = shapely.intersection(site.local, quad)
        if not part.is_empty and part.area > 0:
            pieces.append((part.area, part))
    pieces.sort(key=lambda item: -item[0])
    decimals = config.GEOMETRY_COORD_DECIMALS
    for _, part in pieces:
        if len(points) >= n:
            break
        p = part.point_on_surface()
        lon, lat = to_lonlat.transform(p.x, p.y)
        candidate = (round(lat, decimals), round(lon, decimals))
        if candidate not in points and site.polygon.contains(Point(candidate[1], candidate[0])):
            points.append(candidate)
    return points


def energy(points: list[tuple[float, float]]) -> dict:
    """The energy component's raw value at the representative points (pv.load, cached and shared with the
    production card). Any point without a result makes the component missing."""
    with ThreadPoolExecutor(max_workers=min(len(points), 5)) as pool:
        jobs = [pool.submit(pv.load, lat, lon) for lat, lon in points]
        results, failure = [], None
        for job in jobs:
            try:
                results.append(job.result())
            except ApiError as exc:
                failure = failure or exc
    if failure is not None:
        return {"available": False, "error_code": failure.error_code, "message": failure.message, "representative_points": len(points)}
    values = [r["mounts"]["fixed_south"]["annual_kwh_per_kwp"] for r in results]
    first = results[0]
    mount = first["mounts"]["fixed_south"]
    quality = [r.get("data_quality", {}) for r in results]
    missing_months = max(sum(1 for m in r["mounts"]["fixed_south"].get("monthly", []) if m.get("missing")) for r in results)
    mean = float(np.mean(values))
    return {
        "available": True,
        "kwh_per_kwp": round(mean, 1),
        "points": [{"lat": lat, "lon": lon, "kwh_per_kwp": v} for (lat, lon), v in zip(points, values)],
        "representative_points": len(points),
        "spread_kwh_per_kwp": round(float(max(values) - min(values)), 1),
        "mount": {"name": pv.FIXED, "tilt_deg": mount.get("tilt_deg"), "azimuth_deg": mount.get("azimuth_deg")},
        "horizon_included": True,
        "horizon_loss_pct": mount.get("horizon_loss_pct"),
        "dc_model": first.get("model", {}).get("dc_model"),
        "period": first.get("period"),
        "data_quality": {
            "used_daylight_pct": min(q.get("used_daylight_pct", 100.0) for q in quality),
            "era5_ghi_share_pct": max(q.get("ghi_share_pct_by_basis", {}).get("era5", 0.0) for q in quality),
            "missing_months": missing_months,
        },
    }


# --- Confidence ---------------------------------------------------------------------------------------


def confidence(stats: dict, en: dict) -> dict:
    reasons = []

    def add(code: str, level: str, **kw) -> None:
        reasons.append({"code": code, "level": level, "message": CONF_MESSAGES[code].format(**kw)})

    smp = stats["samples"]
    n = smp["pixel_count"]
    low, medium = config.SUITABILITY_CONF_PIXELS_LOW, config.SUITABILITY_CONF_PIXELS_MEDIUM
    if n == 0:
        add("no_dem", "düşük")
    elif n < low:
        add("few_samples", "düşük", n=n, medium=medium)
    elif n < medium:
        add("borderline_samples", "orta", n=n, medium=medium)
    if stats["dem"]["source_id"] == "glo90":
        add("glo90_fallback", "düşük")
    if 0 < smp["missing_pixels"] and n > 0:
        level = "düşük" if smp["missing_pct"] > config.SUITABILITY_CONF_MISSING_DEM_LOW_PCT else "orta"
        add("missing_dem", level, pct=_tr(smp["missing_pct"], 1))
    if not en.get("available"):
        add("energy_missing", "düşük", message=en.get("message", ""))
    else:
        q = en["data_quality"]
        if q["used_daylight_pct"] < config.SUITABILITY_CONF_COVERAGE_LOW_PCT:
            add("low_weather_coverage", "düşük", pct=_tr(q["used_daylight_pct"], 1), min=_tr(config.SUITABILITY_CONF_COVERAGE_LOW_PCT))
        if q["missing_months"]:
            add("missing_months", "düşük", n=q["missing_months"])
        if q["era5_ghi_share_pct"] > config.SUITABILITY_CONF_ERA5_SHARE_MEDIUM_PCT:
            add("era5_share", "orta", pct=_tr(q["era5_ghi_share_pct"], 1))
    if n > 0:
        spread = stats["slope_deg"]["p90"] - stats["slope_deg"]["median"]
        if spread > config.SUITABILITY_CONF_HETEROGENEITY_MEDIUM_DEG:
            add("heterogeneous_terrain", "orta", d=_tr(spread, 1))
    level = max((r["level"] for r in reasons), key=LEVELS.index, default="yüksek")
    return {
        "level": level,
        "level_code": LEVEL_CODES[level],
        "reasons": reasons,
        "criteria": {
            "pixels_low": low,
            "pixels_medium": medium,
            "missing_dem_low_pct": config.SUITABILITY_CONF_MISSING_DEM_LOW_PCT,
            "glo90": "düşük",
            "weather_coverage_low_pct": config.SUITABILITY_CONF_COVERAGE_LOW_PCT,
            "era5_share_medium_pct": config.SUITABILITY_CONF_ERA5_SHARE_MEDIUM_PCT,
            "heterogeneity_medium_deg": config.SUITABILITY_CONF_HETEROGENEITY_MEDIUM_DEG,
        },
    }


# --- Score --------------------------------------------------------------------------------------------


def _components(stats: dict, en: dict, weights: dict) -> dict:
    cs = stats["component_scores"]
    scores = {"slope": cs["slope"], "aspect": cs["aspect"], "energy": energy_score(en["kwh_per_kwp"]) if en.get("available") else None}
    raw = {
        "slope": {"mean_deg": stats["slope_deg"]["mean"], "median_deg": stats["slope_deg"]["median"], "p90_deg": stats["slope_deg"]["p90"]},
        "aspect": {"mean_deg": stats["aspect"]["mean_deg"], "label": stats["aspect"]["label"], "flat_share_pct": stats["aspect"]["flat_share_pct"]},
        "energy": {"kwh_per_kwp": en.get("kwh_per_kwp")},
    }
    out = {}
    for k in KEYS:
        value = scores[k]
        out[k] = {
            "score": None if value is None else round(value, 2),
            "weight": weights[k],
            "weighted": None if value is None else round(weights[k] * value, 2),
            "raw": raw[k],
            "normalisation": _normalisation(k),
        }
    if not en.get("available"):
        out["energy"]["error_code"] = en.get("error_code")
        out["energy"]["message"] = en.get("message")
    return out, scores


def _assemble(stats: dict, en: dict, weights: dict, weights_source: str) -> dict:
    components, scores = _components(stats, en, weights)
    score, reason = None, None
    if scores["slope"] is None:
        reason = MSG_NO_SCORE_DEM
    elif scores["energy"] is None:
        reason = MSG_NO_SCORE_ENERGY
    else:
        score = round(sum(weights[k] * scores[k] for k in KEYS), 1)
    terrain_out = {k: v for k, v in stats.items() if k != "component_scores"}
    return {
        "method_version": config.SUITABILITY_METHOD_VERSION,
        "score": score,
        "score_missing_reason": reason,
        "confidence": confidence(stats, en),
        "components": components,
        "weights": weights,
        "weights_source": weights_source,
        "weights_default": dict(config.SUITABILITY_DEFAULT_WEIGHTS),
        "thresholds": thresholds(),
        "terrain": terrain_out,
        "energy": en,
        "period": en.get("period") if en.get("available") else None,
        "disclaimer": DISCLAIMER,
    }


def evaluate(geometry=None, lat: float | None = None, lon: float | None = None, weights=None, energy_points: int | None = None) -> dict:
    """The full answer for an unsaved site (GeoJSON polygon) or a point. Weights are checked first, then the
    geometry or point; terrain statistics and energy run side by side."""
    started = time.perf_counter()
    checked = check_weights(weights)
    n = energy_points or config.SUITABILITY_ENERGY_POINTS
    site = None
    if geometry is not None:  # the parameter shadows the module here: _geo is backend.geometry
        site = _geo.analyse(geometry)
        points = _energy_points(site, n)
    else:
        horizon._check_point(lat, lon)
        points = [(lat, lon)]
    timings = {}

    def run_terrain():
        t0 = time.perf_counter()
        result = _site_terrain(site) if site is not None else _point_terrain(lat, lon)
        timings["terrain_s"] = round(time.perf_counter() - t0, 3)
        return result

    def run_energy():
        t0 = time.perf_counter()
        result = energy(points)
        timings["energy_s"] = round(time.perf_counter() - t0, 3)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        t_job, e_job = pool.submit(run_terrain), pool.submit(run_energy)
        stats, hit = t_job.result()
        en = e_job.result()
    answer = {"mode": "polygon" if site is not None else "point", **_assemble(stats, en, checked, "default" if weights is None else "request")}
    if site is not None:
        answer["site"] = {
            "area_m2": round(site.area_m2, 1),
            "area_donum": round(site.area_m2 / 1000.0, 4),
            "location": {"lat": site.location[0], "lon": site.location[1], "kind": site.location_kind},
            "geometry_hash": site.hash,
        }
    timings["terrain_cached"] = hit
    timings["total_s"] = round(time.perf_counter() - started, 3)
    answer["timings"] = timings
    return answer


_geo = geometry  # evaluate() takes parameters named geometry and energy_points
_energy_points = energy_points


# --- Saved sites --------------------------------------------------------------------------------------


def _stored_site(site_id: int) -> tuple[dict, geometry.SiteGeometry]:
    row = store.get_site(site_id)
    if row is None:
        from backend.projects import MSG_SITE_NOT_FOUND

        raise ApiError("site_not_found", MSG_SITE_NOT_FOUND, 404)
    return row, geometry.analyse(row["geometry"])


def stored_site_terrain(site_id: int) -> dict:
    """GET /api/sites/{id}/terrain: polygon statistics only (no energy, nothing stored)."""
    row, site = _stored_site(site_id)
    stats, _ = _site_terrain(site)
    out = {k: v for k, v in stats.items() if k != "component_scores"}
    return {"site_id": site_id, "geometry_hash": row["geometry_hash"], **out}


def stored_site_suitability(site_id: int, weights=None) -> dict:
    """POST /api/sites/{id}/suitability: the score for a saved site; its metadata goes to site_result."""
    row, _ = _stored_site(site_id)  # an unknown site is a 404 before any weight error
    checked = check_weights(weights)
    answer = evaluate(geometry=row["geometry"], weights=weights)
    answer["weights"] = checked
    period = answer["period"]
    record = store.add_result(
        site_id,
        "suitability",
        config.SUITABILITY_METHOD_VERSION,
        params={"weights": checked, "energy_points": answer["energy"]["representative_points"]},
        summary={
            "score": answer["score"],
            "confidence": answer["confidence"]["level"],
            "components": {k: answer["components"][k]["score"] for k in KEYS},
            "weights": checked,
            "energy_kwh_per_kwp": answer["energy"].get("kwh_per_kwp"),
            "slope_mean_deg": answer["terrain"]["slope_deg"]["mean"],
            "slope_p90_deg": answer["terrain"]["slope_deg"]["p90"],
            "dem_source": answer["terrain"]["dem"]["source_id"],
        },
        period=(period["start"], period["end"]) if period else None,
        geometry_hash=row["geometry_hash"],  # the geometry scored, even if a PATCH landed meanwhile
    )
    if record is None:  # deleted while computing
        from backend.projects import MSG_SITE_NOT_FOUND

        raise ApiError("site_not_found", MSG_SITE_NOT_FOUND, 404)
    return {"site_id": site_id, **answer, "result_record": {"id": record["id"], "created_at": record["created_at"]}}
