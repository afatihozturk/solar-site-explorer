"""PVGIS (European Commission JRC), used only to compare with GridLens results (v2).

V2-1: the terrain horizon from PVGIS 5.3 `printhorizon`. PVGIS is never a dependency of a GridLens
result: every failure comes back as {"available": False, "message": ...} and the caller goes on.

Checked with real requests on 11 Nov 2026: /api/v5_3/printhorizon?lat=&lon=&outputformat=json answers
outputs.horizon_profile = 49 points {A, H_hor}, A from -180 to 180 in 7.5 degree steps (both ends are
north), with PVGIS's azimuth convention 0 = south, 90 = west, -90 = east. /api/v6 and /api/v6_0 answer 404.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from backend import cache, config, http_client

log = logging.getLogger("gridlens.pvgis")

CACHE_NAMESPACE = "pvgis_horizon"
SOURCE = "pvgis"
API_LABEL = "PVGIS 5.3 printhorizon"
MSG_UNAVAILABLE = "PVGIS ufuk verisi şu an alınamıyor. GridLens hesabı bundan etkilenmez."
MSG_NO_DATA = "PVGIS bu nokta için ufuk verisi döndürmedi. GridLens hesabı bundan etkilenmez."
PERMANENT_FAILURE_CACHE_SECONDS = 24 * 3600  # a 4xx answer will not change soon


def to_north_azimuth(pvgis_azimuth: float) -> float:
    """PVGIS azimuth (0 = south, 90 = west, -90 = east) to degrees clockwise from north."""
    return (pvgis_azimuth + 180.0) % 360.0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def parse_horizon(body: Any) -> dict:
    """The profile from a printhorizon JSON body, north-based and sorted; raises ValueError if unusable."""
    try:
        points = body["outputs"]["horizon_profile"]
    except (KeyError, TypeError):
        raise ValueError("no outputs.horizon_profile") from None
    if not isinstance(points, list):
        raise ValueError("horizon_profile is not a list")
    by_azimuth: dict[float, float] = {}
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("horizon point is not an object")
        a, h = _number(point.get("A")), _number(point.get("H_hor"))
        if a is None or h is None or not -180.0 <= a <= 180.0 or not -90.0 <= h <= 90.0:
            raise ValueError("horizon point out of range")
        az = round(to_north_azimuth(a), 6)
        by_azimuth[az] = max(h, by_azimuth.get(az, -90.0))  # A = -180 and 180 are both north
    if len(by_azimuth) < 8:
        raise ValueError(f"only {len(by_azimuth)} horizon directions")
    azimuths = sorted(by_azimuth)
    elevation = None
    try:
        elevation = _number(body["inputs"]["location"]["elevation"])
    except (KeyError, TypeError):
        pass
    return {
        "available": True,
        "api": API_LABEL,
        "azimuth_deg": azimuths,
        "elevation_deg": [by_azimuth[a] for a in azimuths],
        "ground_elevation_m": elevation,
    }


def _failure(message: str) -> dict:
    return {"available": False, "api": API_LABEL, "message": message}


def horizon_profile(lat: float, lon: float) -> dict:
    """PVGIS's horizon for the point, cached for 30 days (failures for 10 minutes, 4xx for a day)."""
    key = f"v1|{lat:.4f},{lon:.4f}"
    cached = cache.get(CACHE_NAMESPACE, key, config.PVGIS_CACHE_TTL_SECONDS)
    if cached is not cache.MISS and isinstance(cached, dict) and "available" in cached:
        return cached
    try:
        response = http_client.get(
            f"{config.PVGIS_BASE_URL}/printhorizon",
            source=SOURCE,
            params={"lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "outputformat": "json"},
        )
    except http_client.ExternalServiceError as exc:
        log.warning("PVGIS horizon unreachable: %s", exc)
        result = _failure(MSG_UNAVAILABLE)
        cache.set(CACHE_NAMESPACE, key, result, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS)
        return result
    if response.status_code != 200:
        log.warning("PVGIS horizon answered HTTP %d", response.status_code)
        transient = response.status_code == 429 or response.status_code >= 500
        result = _failure(MSG_UNAVAILABLE if transient else MSG_NO_DATA)
        expires = config.TRANSIENT_FAILURE_CACHE_SECONDS if transient else PERMANENT_FAILURE_CACHE_SECONDS
        cache.set(CACHE_NAMESPACE, key, result, expires_in=expires)
        return result
    try:
        result = parse_horizon(response.json())
    except ValueError as exc:  # json.JSONDecodeError is a ValueError too
        log.warning("PVGIS horizon body unusable: %s", exc)
        result = _failure(MSG_UNAVAILABLE)
        cache.set(CACHE_NAMESPACE, key, result, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS)
        return result
    cache.set(CACHE_NAMESPACE, key, result)
    return result


# V2-3: TMY and PVcalc for the validation (docs/V2_VALIDATION.md) -------------------------------
#
# Checked with real requests on 11 Nov 2026:
# - /tmy?lat=&lon=&usehorizon=0&outputformat=json: inputs.location.irradiance_time_offset (hours; the
#   SARAH radiation is the satellite value at timestamp + offset, about HH:10 UTC), outputs.tmy_hourly =
#   8760 rows {time(UTC) "YYYYMMDD:HHMM", T2m, G(h), Gb(n), Gd(h), WS10m, ...}, outputs.months_selected.
# - /PVcalc?...&outputformat=json: outputs.totals.fixed {E_y, H(i)_y, l_aoi, l_spec, l_tg, l_total, SD_y}
#   and outputs.monthly.fixed[{month, E_m, H(i)_m}]. userhorizon takes heights at equal steps from north,
#   clockwise; 360 values are accepted and a flat user horizon gives the no-horizon result exactly.

TMY_NAMESPACE = "pvgis_tmy"
PVCALC_NAMESPACE = "pvgis_pvcalc"


def _get(tool: str, params: dict, namespace: str, key: str, reuse_failures: bool = True) -> dict:
    """GET a PVGIS tool as JSON with the same caching and failure rules as the horizon. The validation
    script passes reuse_failures=False so a cached transient failure does not hide a point."""
    cached = cache.get(namespace, key, config.PVGIS_CACHE_TTL_SECONDS)
    if cached is not cache.MISS and isinstance(cached, dict) and "available" in cached and (reuse_failures or cached["available"]):
        return cached
    try:
        response = http_client.get(f"{config.PVGIS_BASE_URL}/{tool}", source=SOURCE, params={**params, "outputformat": "json"})
    except http_client.ExternalServiceError as exc:
        log.warning("PVGIS %s unreachable: %s", tool, exc)
        result = _failure(MSG_UNAVAILABLE)
        cache.set(namespace, key, result, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS)
        return result
    if response.status_code != 200:
        transient = response.status_code == 429 or response.status_code >= 500
        result = _failure(MSG_UNAVAILABLE if transient else MSG_NO_DATA)
        cache.set(namespace, key, result, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS if transient else PERMANENT_FAILURE_CACHE_SECONDS)
        return result
    try:
        body = response.json()
        if not isinstance(body, dict) or "outputs" not in body:
            raise ValueError("no outputs")
    except ValueError as exc:
        log.warning("PVGIS %s body unusable: %s", tool, exc)
        result = _failure(MSG_UNAVAILABLE)
        cache.set(namespace, key, result, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS)
        return result
    result = {"available": True, "api": f"PVGIS 5.3 {tool}", "body": body}
    cache.set(namespace, key, result)
    return result


def tmy(lat: float, lon: float, reuse_failures: bool = True, use_horizon: bool = False) -> dict:
    """PVGIS typical meteorological year, by default without horizon shading (the horizon is applied by
    the model). use_horizon=True asks for PVGIS's own DEM horizon (usehorizon=1, the API's default), for
    the horizon check of the validation only. Checked 11 Nov 2026 in the API documentation: the tmy tool
    takes usehorizon (default 1) and userhorizon like PVcalc."""
    h = 1 if use_horizon else 0
    return _get("tmy", {"lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "usehorizon": h}, TMY_NAMESPACE, f"v1|{lat:.4f},{lon:.4f}|h{h}", reuse_failures)


def horizon_param(elevation_deg, step_deg: float | None = None) -> str:
    """userhorizon: heights at equal steps starting north, clockwise (one decimal). A 1 deg profile is
    sampled every config.PVGIS_USERHORIZON_STEP_DEG degrees (PVGIS interpolates between them)."""
    import numpy as np

    values = np.asarray(elevation_deg, dtype=float)
    step = step_deg or config.PVGIS_USERHORIZON_STEP_DEG
    n_in = len(values)
    bin_deg = 360.0 / n_in
    k = round(step / bin_deg)
    if k > 1 and abs(k * bin_deg - step) < 1e-9 and n_in % k == 0:
        values = values[::k]
    return ",".join(f"{max(0.0, float(v)):.1f}" for v in values)


def pvcalc(lat: float, lon: float, angle: float, aspect: float, loss_pct: float, user_horizon=None, reuse_failures: bool = True, pvgis_horizon: bool = False) -> dict:
    """PVGIS grid-connected PV (crystalline Si, free-standing, 1 kWp). aspect uses PVGIS's convention
    (0 = south). With user_horizon None the horizon is off, or PVGIS's own DEM horizon with
    pvgis_horizon=True (validation horizon check); otherwise those heights are used."""
    params = {
        "lat": f"{lat:.4f}",
        "lon": f"{lon:.4f}",
        "peakpower": 1,
        "loss": f"{loss_pct:.2f}",
        "angle": f"{angle:.2f}",
        "aspect": f"{aspect:.2f}",
        "mountingplace": "free",
        "pvtechchoice": "crystSi",
        "usehorizon": 0 if user_horizon is None and not pvgis_horizon else 1,
    }
    if user_horizon is not None:
        params["userhorizon"] = horizon_param(user_horizon)
    import hashlib

    key = "v1|" + hashlib.sha256(repr(sorted(params.items())).encode()).hexdigest()[:24]
    return _get("PVcalc", params, PVCALC_NAMESPACE, key, reuse_failures)


def parse_tmy(body: dict):
    """The TMY as a DataFrame on the observation times (timestamp + irradiance_time_offset, UTC), with
    ghi, dni, dhi (W/m2), temp_air (degC) and wind_speed (m/s); plus the selected months."""
    import pandas as pd

    offset_h = float(body["inputs"]["location"].get("irradiance_time_offset") or 0.0)
    rows = body["outputs"]["tmy_hourly"]
    stamps = pd.to_datetime([r["time(UTC)"] for r in rows], format="%Y%m%d:%H%M", utc=True)
    df = pd.DataFrame(
        {
            "ghi": [float(r["G(h)"]) for r in rows],
            "dni": [float(r["Gb(n)"]) for r in rows],
            "dhi": [float(r["Gd(h)"]) for r in rows],
            "temp_air": [float(r["T2m"]) for r in rows],
            "wind_speed": [float(r["WS10m"]) for r in rows],
            "month": stamps.month,
        },
        index=stamps + pd.Timedelta(hours=offset_h),
    )
    return df, offset_h, body["outputs"].get("months_selected", [])


def parse_pvcalc(body: dict) -> dict:
    totals = body["outputs"]["totals"]["fixed"]

    def num(v):
        return float(v) if v is not None else None

    return {
        "E_y": num(totals["E_y"]),
        "H_i_y": num(totals["H(i)_y"]),
        "SD_y": num(totals.get("SD_y")),
        "l_aoi": num(totals.get("l_aoi")),
        "l_spec": num(totals.get("l_spec")),
        "l_tg": num(totals.get("l_tg")),
        "l_total": num(totals.get("l_total")),
        "E_m": [num(m["E_m"]) for m in body["outputs"]["monthly"]["fixed"]],
        "H_i_m": [num(m["H(i)_m"]) for m in body["outputs"]["monthly"]["fixed"]],
        "radiation_db": body["inputs"]["meteo_data"].get("radiation_db"),
        "years": [body["inputs"]["meteo_data"].get("year_min"), body["inputs"]["meteo_data"].get("year_max")],
        "elevation_m": body["inputs"]["location"].get("elevation"),
    }


SERIES_NAMESPACE = "pvgis_series"


def seriescalc(lat: float, lon: float, year: int, angle: float, aspect: float, loss_pct: float, reuse_failures: bool = True) -> dict:
    """One year of PVGIS hourly PV output and plane irradiance components, horizon off (V2-3, Test A on
    the TMY's own hours). Checked 11 Nov 2026: outputs.hourly rows {time "YYYYMMDD:HH10", P (W),
    Gb(i), Gd(i), Gr(i) (W/m2), H_sun, T2m, WS10m, Int}; about 1 MB per year. A TMY month equals the
    same month of this series to within 0.2 % (İkizdere, January 2006)."""
    params = {
        "lat": f"{lat:.4f}",
        "lon": f"{lon:.4f}",
        "startyear": year,
        "endyear": year,
        "pvcalculation": 1,
        "peakpower": 1,
        "loss": f"{loss_pct:.2f}",
        "angle": f"{angle:.2f}",
        "aspect": f"{aspect:.2f}",
        "mountingplace": "free",
        "pvtechchoice": "crystSi",
        "components": 1,
        "usehorizon": 0,
    }
    import hashlib

    key = "v1|" + hashlib.sha256(repr(sorted(params.items())).encode()).hexdigest()[:24]
    return _get("seriescalc", params, SERIES_NAMESPACE, key, reuse_failures)


def parse_series(body: dict):
    """PVGIS hourly series as a DataFrame on its observation times (UTC)."""
    import pandas as pd

    rows = body["outputs"]["hourly"]
    stamps = pd.to_datetime([r["time"] for r in rows], format="%Y%m%d:%H%M", utc=True)
    return pd.DataFrame(
        {
            "P": [float(r["P"]) for r in rows],
            "Gb_i": [float(r["Gb(i)"]) for r in rows],
            "Gd_i": [float(r["Gd(i)"]) for r in rows],
            "Gr_i": [float(r["Gr(i)"]) for r in rows],
            "H_sun": [float(r["H_sun"]) for r in rows],
            "T2m": [float(r["T2m"]) for r in rows],
            "WS10m": [float(r["WS10m"]) for r in rows],
        },
        index=stamps,
    )
