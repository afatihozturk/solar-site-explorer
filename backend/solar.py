"""Solar irradiance for the last 12 full months: Open-Meteo satellite (MSG) with ERA5 for gaps and temperature.

Hourly values are W/m² averages over the preceding hour, so the sum of a series is Wh/m² and /1000 gives
kWh/m². Times are Europe/Istanbul (UTC+3 all year).

Per hour (Decisions 1, 2 and 13):
- satellite GHI present: GHI, DNI, DHI from MSG. DNI/DHI that come back empty count as 0 at night
  (GHI 0); at dawn and dusk (GHI > 0) DHI = GHI and DNI = 0, marked "eumetsat_lsa_saf_msg_derived" so v2
  can re-split those hours with a decomposition model.
- satellite GHI missing: all three from ERA5 (models=era5, ~25 km, coarser), marked "era5".
- both missing: empty, marked "missing".
Temperature (and wind, for v2) always come from ERA5.

hourly_dataframe() is the v2 entry point (pvlib simulation).
"""

from __future__ import annotations

import csv
import io
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from backend import boundaries, cache, config, http_client
from backend.errors import ApiError

log = logging.getLogger("gridlens.solar")

SOURCE_MSG = config.SOLAR_SATELLITE_MODEL
SOURCE_MSG_DERIVED = f"{config.SOLAR_SATELLITE_MODEL}_derived"
SOURCE_ERA5 = "era5"
SOURCE_MISSING = "missing"
SATELLITE_SOURCES = (SOURCE_MSG, SOURCE_MSG_DERIVED)

PRIMARY_LABEL = "EUMETSAT LSA SAF (MSG uydusu, ~5 km)"
ERA5_LABEL = "ERA5 reanaliz, ~25 km, daha kaba"

# Open-Meteo variable names (checked against the docs and with real requests, 7 Nov 2026).
GHI, DHI, DNI = "shortwave_radiation", "diffuse_radiation", "direct_normal_irradiance"
TEMP, WIND = "temperature_2m", "wind_speed_10m"
SATELLITE_VARIABLES = (GHI, DHI, DNI)
ERA5_VARIABLES = (TEMP, WIND, GHI, DHI, DNI)

CACHE_NAMESPACE = "solar"
CSV_COLUMNS = ("time", "ghi_wm2", "dni_wm2", "dhi_wm2", "temp_c", "source")
CSV_FORMATS = ("standard", "excel")

MSG_UNAVAILABLE = "Güneş verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin."
MSG_ERA5_UNAVAILABLE = "Sıcaklık verisi şu an alınamıyor. Işınım değerleri uydudan."
MSG_BAD_FORMAT = "İstek geçersiz. Girdiğiniz değerleri kontrol edin."
MSG_NOT_IN_TURKEY = {
    boundaries.STATUS_OUTSIDE: "Bu nokta Türkiye sınırları dışında. Türkiye içinde bir nokta seçin.",
    boundaries.STATUS_SEA: "Bu nokta denizde. Kara üzerinde bir nokta seçin.",
}

ISTANBUL = timezone(timedelta(seconds=config.SOLAR_UTC_OFFSET_SECONDS))


def _today_istanbul() -> date:
    return datetime.now(ISTANBUL).date()


_today: Callable[[], date] = _today_istanbul


def set_today(func: Callable[[], date] | None) -> None:
    """Fix 'today' in tests."""
    global _today
    _today = func or _today_istanbul


# Period ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    start: date
    end: date  # inclusive

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def expected_hours(self) -> int:
        return self.days * 24  # 8760, or 8784 when 29 February is inside

    def hours(self) -> list[str]:
        """Hour stamps in Open-Meteo's local format, e.g. 2025-11-01T00:00."""
        stamps = []
        for offset in range(self.days):
            day = (self.start + timedelta(days=offset)).isoformat()
            stamps.extend(f"{day}T{hour:02d}:00" for hour in range(24))
        return stamps

    def months(self) -> list[str]:
        result, index = [], self.start.year * 12 + self.start.month - 1
        while True:
            label = f"{index // 12:04d}-{index % 12 + 1:02d}"
            if label > self.end.isoformat()[:7]:
                return result
            result.append(label)
            index += 1


def last_full_months(today: date, months: int = 12) -> Period:
    """The last `months` complete calendar months before today (6 Nov 2026 -> 1 Nov 2025 .. 31 Oct 2026)."""
    end = today.replace(day=1) - timedelta(days=1)
    start_index = today.year * 12 + (today.month - 1) - months
    return Period(date(start_index // 12, start_index % 12 + 1, 1), end)


# Fetching -------------------------------------------------------------------------------------


class SourceUnavailable(Exception):
    """A source answered with an error or with a body we cannot trust."""


# The answer must be for the requested place: the MSG grid is about 0.05 deg, ERA5 is 0.25 deg
# (a cell centre is at most ~0.18 deg away). A farther grid point means some other product answered.
GRID_TOLERANCE_DEG = {"open-meteo-satellite": 0.1, "open-meteo-era5": 0.2}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _parse(
    response, variables: tuple[str, ...], source: str, hours: list[str], lat: float, lon: float, tolerance: float | None = None
) -> tuple[dict, dict[str, dict[str, float | None]]]:
    if response.status_code != 200:
        raise SourceUnavailable(f"{source}: HTTP {response.status_code}")
    try:
        body = response.json()
        hourly = body["hourly"]
        times = hourly["time"]
        offset = body["utc_offset_seconds"]
        grid = {"lat": float(body["latitude"]), "lon": float(body["longitude"])}
        if _number(body.get("elevation")) is not None:
            grid["point_elevation_m"] = _number(body.get("elevation"))  # Open-Meteo's DEM at the point
    except (ValueError, KeyError, TypeError) as exc:
        raise SourceUnavailable(f"{source}: unexpected body ({type(exc).__name__})") from None
    if offset != config.SOLAR_UTC_OFFSET_SECONDS:
        raise SourceUnavailable(f"{source}: utc_offset_seconds {offset}")
    if times != hours:  # another format or range would silently turn every hour into a gap
        raise SourceUnavailable(f"{source}: time stamps do not match the period")
    tolerance = GRID_TOLERANCE_DEG[source] if tolerance is None else tolerance
    if abs(grid["lat"] - lat) > tolerance or abs(grid["lon"] - lon) > tolerance:
        raise SourceUnavailable(f"{source}: grid point {grid} too far from {lat}, {lon}")
    series: dict[str, dict[str, float | None]] = {}
    for name in variables:
        values = hourly.get(name)
        if not isinstance(values, list) or len(values) != len(times):
            raise SourceUnavailable(f"{source}: variable {name} missing or wrong length")
        series[name] = {t: _number(v) for t, v in zip(times, values)}
    return grid, series


def _request(url: str, source: str, params: dict[str, Any], variables: tuple[str, ...], period: Period, tolerance: float | None = None):
    try:
        response = http_client.get(url, source=source, params=params)
    except http_client.ExternalServiceError as exc:
        raise SourceUnavailable(str(exc)) from None
    return _parse(response, variables, source, period.hours(), params["latitude"], params["longitude"], tolerance)


def _fetch_satellite(lat: float, lon: float, period: Period):
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": period.start.isoformat(),
        "end_date": period.end.isoformat(),
        "hourly": ",".join(SATELLITE_VARIABLES),
        # Always explicit: without models the endpoint silently returns model (IFS) data.
        "models": config.SOLAR_SATELLITE_MODEL,
        "timezone": config.SOLAR_TIMEZONE,
    }
    grid, series = _request(config.OPEN_METEO_SATELLITE_URL, "open-meteo-satellite", params, SATELLITE_VARIABLES, period)
    if all(v is None for v in series[GHI].values()):
        # No satellite GHI at all: the card must not become ERA5 only without saying so (Decision 14).
        raise SourceUnavailable("open-meteo-satellite: no GHI in the period")
    return grid, series


def _fetch_era5(lat: float, lon: float, period: Period):
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": period.start.isoformat(),
        "end_date": period.end.isoformat(),
        "hourly": ",".join(ERA5_VARIABLES),
        "models": config.ERA5_MODEL,  # the default best_match is ECMWF IFS here, not ERA5 (Decision 2)
        "wind_speed_unit": "ms",  # pvlib (v2) expects m/s
        "timezone": config.SOLAR_TIMEZONE,
    }
    grid, series = _request(
        config.OPEN_METEO_ARCHIVE_URL, "open-meteo-era5", params, ERA5_VARIABLES, period, config.ERA5_TEMP_WIND_MAX_OFFSET_DEG
    )
    offset = max(abs(grid["lat"] - lat), abs(grid["lon"] - lon))
    grid["distance_km"] = round(_distance_km(lat, lon, grid["lat"], grid["lon"]), 1)
    grid["irradiance_fill"] = offset <= GRID_TOLERANCE_DEG["open-meteo-era5"]
    if not grid["irradiance_fill"]:
        # Farther than v1's tolerance: temperature and wind only, never irradiance (user decision).
        series = {name: values for name, values in series.items() if name in (TEMP, WIND)}
        grid["cell_elevation_m"] = _era5_cell_elevation(grid["lat"], grid["lon"], period.start)
    return grid, series


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def _era5_cell_elevation(lat: float, lon: float, day: date) -> float | None:
    """The model elevation of an ERA5 cell: a one-day request at the cell itself with elevation=nan
    (no downscaling) and cell_selection=nearest returns it as "elevation". None when it fails."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        "hourly": TEMP,
        "models": config.ERA5_MODEL,
        "elevation": "nan",
        "cell_selection": "nearest",
    }
    try:
        response = http_client.get(config.OPEN_METEO_ARCHIVE_URL, source="open-meteo-era5", params=params)
        return _number(response.json().get("elevation")) if response.status_code == 200 else None
    except (http_client.ExternalServiceError, ValueError, AttributeError):
        return None


# Merging --------------------------------------------------------------------------------------


def merge(hours: list[str], satellite: dict, era5: dict | None) -> dict[str, list]:
    """One row per hour with the source of its irradiance (rules in the module docstring)."""
    rows: dict[str, list] = {key: [] for key in ("time", "ghi", "dni", "dhi", "temp", "wind", "source")}
    empty: dict[str, float | None] = {}
    era5 = era5 or {}
    for t in hours:
        ghi = satellite[GHI].get(t)
        if ghi is not None:
            dni, dhi = satellite[DNI].get(t), satellite[DHI].get(t)
            source = SOURCE_MSG
            if dni is None or dhi is None:
                if ghi > 0:  # dawn or dusk: all of it counted as diffuse (Decision 13)
                    dni, dhi, source = 0.0, ghi, SOURCE_MSG_DERIVED
                else:  # night
                    dni, dhi = dni or 0.0, dhi or 0.0
        elif era5.get(GHI) is not None and era5[GHI].get(t) is not None:
            ghi, dni, dhi, source = era5[GHI][t], era5[DNI].get(t), era5[DHI].get(t), SOURCE_ERA5
            if ghi == 0:
                dni, dhi = dni or 0.0, dhi or 0.0
        else:
            ghi = dni = dhi = None
            source = SOURCE_MISSING
        rows["time"].append(t)
        rows["ghi"].append(ghi)
        rows["dni"].append(dni)
        rows["dhi"].append(dhi)
        rows["temp"].append(era5.get(TEMP, empty).get(t))
        rows["wind"].append(era5.get(WIND, empty).get(t))
        rows["source"].append(source)
    return rows


# Loading with cache ---------------------------------------------------------------------------

_inflight_guard = threading.Lock()
_inflight: dict[str, threading.Lock] = {}


def _key_lock(key: str) -> threading.Lock:
    with _inflight_guard:
        return _inflight.setdefault(key, threading.Lock())


def _rounded(value: float) -> float:
    return round(value, config.SOLAR_COORD_DECIMALS)


def _check_point(lat: float, lon: float) -> None:
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or math.isnan(lat) or math.isnan(lon):
        from backend.geocode import MSG_OUT_OF_RANGE

        raise ApiError("coordinate_out_of_range", MSG_OUT_OF_RANGE)
    status = boundaries.classify(lat, lon)
    if status != boundaries.STATUS_OK:
        raise ApiError("not_in_turkey", MSG_NOT_IN_TURKEY[status])


def load(lat: float, lon: float) -> dict:
    """The merged hourly data for a point (validated, cached for a day)."""
    _check_point(lat, lon)
    period = last_full_months(_today())
    rlat, rlon = _rounded(lat), _rounded(lon)
    key = f"v2|{rlat:.2f},{rlon:.2f}|{config.SOLAR_SATELLITE_MODEL}|{period.start}|{period.end}"  # v2: ERA5 temperature from farther grids
    with _key_lock(key):  # parallel requests for one cell (card and CSV) make one set of calls
        cached = cache.get(CACHE_NAMESPACE, key, config.SOLAR_CACHE_TTL_SECONDS)
        if cached is not cache.MISS and isinstance(cached, dict) and "hourly" in cached:
            return cached
        data = _fetch(rlat, rlon, period)
        # Without ERA5 keep it only briefly, so temperature comes back soon (Decision 15).
        cache.set(CACHE_NAMESPACE, key, data, expires_in=None if data["era5_ok"] else config.TRANSIENT_FAILURE_CACHE_SECONDS)
        return data


def _fetch(lat: float, lon: float, period: Period) -> dict:
    with ThreadPoolExecutor(max_workers=2) as pool:
        satellite_job = pool.submit(_fetch_satellite, lat, lon, period)
        era5_job = pool.submit(_fetch_era5, lat, lon, period)
        try:
            satellite_grid, satellite = satellite_job.result()
        except Exception as exc:  # noqa: BLE001  never a 500; ERA5 does not replace the satellite (Decision 14)
            log.warning("satellite irradiance unavailable: %s", http_client.redact(exc))
            raise ApiError("solar_unavailable", MSG_UNAVAILABLE, 503) from None
        try:
            era5_grid, era5 = era5_job.result()
        except Exception as exc:  # noqa: BLE001
            log.warning("ERA5 unavailable, showing satellite irradiance only: %s", http_client.redact(exc))
            era5_grid, era5 = None, None
    return {
        "lat": lat,
        "lon": lon,
        "period": {"start": period.start.isoformat(), "end": period.end.isoformat()},
        "grid": {"satellite": satellite_grid, "era5": era5_grid},
        "era5_ok": era5 is not None,
        "hourly": merge(period.hours(), satellite, era5),
    }


# Summary --------------------------------------------------------------------------------------


def _kwh(values: list[float | None]) -> float:
    return sum(v for v in values if v is not None) / 1000.0


def _tr_number(value: float, decimals: int = 1) -> str:
    return f"{value:,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")


# Third-person possessive after a number, by how its last digit is read: "%94,3'ü", "%92,6'sı".
_POSSESSIVE_BY_LAST_DIGIT = {
    "0": "ı", "1": "i", "2": "si", "3": "ü", "4": "ü", "5": "i", "6": "sı", "7": "si", "8": "i", "9": "u",
}


def _floor1(value: float) -> float:
    return math.floor(value * 10 + 1e-9) / 10


def _tr_percent_possessive(value: float) -> str:
    text = _tr_number(value)
    return f"%{text}'{_POSSESSIVE_BY_LAST_DIGIT[text[-1]]}"


def era5_far_message(grid: dict) -> str:
    """Warning for an ERA5 grid point beyond v1's tolerance (used for temperature and wind only)."""
    text = f"Sıcaklık ve rüzgâr {_tr_number(grid['distance_km'])} km uzaktaki ERA5 ızgarasından alındı"
    cell, point = grid.get("cell_elevation_m"), grid.get("point_elevation_m")
    if cell is not None and point is not None:
        text += f" (ızgara rakımı {_tr_number(cell, 0)} m, nokta {_tr_number(point, 0)} m; fark {_tr_number(cell - point, 0)} m)"
    return text + ". Open-Meteo sıcaklığı nokta rakımına göre düzeltir. Bu ızgara ışınım tamamlamasında kullanılmadı."


def summarise(data: dict) -> dict:
    period = Period(date.fromisoformat(data["period"]["start"]), date.fromisoformat(data["period"]["end"]))
    hourly = data["hourly"]
    expected = period.expected_hours
    sources = hourly["source"]
    satellite_hours = sum(1 for s in sources if s in SATELLITE_SOURCES)
    filled = sources.count(SOURCE_ERA5)
    derived = sources.count(SOURCE_MSG_DERIVED)
    missing = sources.count(SOURCE_MISSING)
    completeness = 100.0 * satellite_hours / expected
    era5_ok = data["era5_ok"]

    by_month: dict[str, list[int]] = {month: [] for month in period.months()}
    for i, t in enumerate(hourly["time"]):
        by_month.setdefault(t[:7], []).append(i)
    monthly = []
    for month, idx in by_month.items():
        present = [i for i in idx if hourly["ghi"][i] is not None]
        from_satellite = sum(1 for i in idx if sources[i] in SATELLITE_SOURCES)
        temps = [hourly["temp"][i] for i in idx if hourly["temp"][i] is not None]
        has_data = bool(present)  # a month without data is "missing", never 0
        monthly.append({
            "month": month,
            "ghi": round(_kwh([hourly["ghi"][i] for i in present]), 1) if has_data else None,
            "dni": round(_kwh([hourly["dni"][i] for i in present]), 1) if has_data else None,
            "dhi": round(_kwh([hourly["dhi"][i] for i in present]), 1) if has_data else None,
            "temp_mean_c": round(sum(temps) / len(temps), 1) if temps else None,
            # Decision 16: completeness is satellite GHI completeness, also per month.
            "completeness_pct": round(100.0 * from_satellite / len(idx), 1) if idx else 0.0,
            "filled_hours": sum(1 for i in idx if sources[i] == SOURCE_ERA5),
            "missing": not has_data,
        })

    ghi_present = [v for v in hourly["ghi"] if v is not None]
    daily_mean = sum(ghi_present) / len(ghi_present) * 24 / 1000.0 if ghi_present else None

    # ERA5 may answer and still carry no temperature at all; then it counts as unavailable.
    temperature_ok = era5_ok and any(v is not None for v in hourly["temp"])

    warnings = []
    if completeness < config.SOLAR_MIN_COMPLETENESS_PCT:
        # Shown rounded down, so 94.97 % never reads as "95,0" next to a below-95 warning.
        text = f"Uydu verisinin yalnızca {_tr_percent_possessive(_floor1(completeness))} mevcut."
        if filled:
            text += " Eksik saatler ERA5 ile tamamlandı; sonuçlar daha kaba olabilir."
        warnings.append({"code": "low_completeness", "message": text})
    if not temperature_ok:
        warnings.append({"code": "era5_unavailable", "message": MSG_ERA5_UNAVAILABLE})
    else:
        trailing = 0
        for value in reversed(hourly["temp"]):
            if value is not None:
                break
            trailing += 1
        if trailing:  # ERA5 runs about 5.6 days behind (Decision 2)
            days = math.ceil(trailing / 24)
            warnings.append({
                "code": "era5_lag",
                "message": f"ERA5 dönemin son {days} gününü henüz yayımlamadı; bu günlerde sıcaklık boş.",
            })
    far = (data.get("grid") or {}).get("era5") or {}
    if temperature_ok and far and not far.get("irradiance_fill", True):
        warnings.append({"code": "era5_far_grid", "message": era5_far_message(far)})
    if missing:
        warnings.append({
            "code": "data_gaps",
            "message": f"{missing} saat için ışınım verisi yok; yıllık toplam bu saatler olmadan hesaplandı.",
        })

    description = PRIMARY_LABEL + "."
    if filled:
        description += f" Eksik {filled} saat ERA5 reanaliz (~25 km, daha kaba) ile tamamlandı."
    if temperature_ok:
        description += " Sıcaklık: ERA5." if not far or far.get("irradiance_fill", True) else f" Sıcaklık ve rüzgâr: ERA5, {_tr_number(far['distance_km'])} km uzaktaki ızgara."
    dominant, dominant_hours = max(
        ((SOURCE_MSG, satellite_hours), (SOURCE_ERA5, filled)), key=lambda item: item[1]
    )

    return {
        "lat": data["lat"],
        "lon": data["lon"],
        "period": {
            "start": period.start.isoformat(),
            "end": period.end.isoformat(),
            "expected_hours": expected,
            "timezone": config.SOLAR_TIMEZONE,
        },
        "source": {
            "primary": SOURCE_MSG,
            "primary_label": PRIMARY_LABEL,
            "primary_share_pct": round(completeness, 2),
            "dominant": dominant,  # the source of most hours and its share (normally the satellite)
            "dominant_share_pct": round(100.0 * dominant_hours / expected, 2),
            "filled_hours": filled,
            "fill_source": SOURCE_ERA5,
            "fill_label": ERA5_LABEL,
            "derived_hours": derived,
            "missing_hours": missing,
            "temperature": SOURCE_ERA5 if temperature_ok else None,
            "description": description,
        },
        "grid": data["grid"],
        "completeness_pct": round(completeness, 2),
        # Without a single hour of data the totals are unknown, not 0.
        "annual": {
            "ghi": round(_kwh(hourly["ghi"]), 1) if ghi_present else None,
            "dni": round(_kwh(hourly["dni"]), 1) if ghi_present else None,
            "dhi": round(_kwh(hourly["dhi"]), 1) if ghi_present else None,
        },
        "daily_mean_ghi": round(daily_mean, 2) if daily_mean is not None else None,
        "monthly": monthly,
        "warnings": warnings,
    }


def solar(lat: float, lon: float) -> dict:
    return summarise(load(lat, lon))


# CSV and DataFrame ----------------------------------------------------------------------------

_OFFSET_SUFFIX = "+03:00"


def _cell(value: float | None, decimal_comma: bool) -> str:
    if value is None:
        return ""
    text = f"{value:.1f}"
    return text.replace(".", ",") if decimal_comma else text


def to_csv(data: dict, fmt: str = "standard") -> tuple[bytes, str]:
    """Hourly CSV. standard: comma and decimal point. excel: semicolon, decimal comma, UTF-8 BOM (Decision 18)."""
    if fmt not in CSV_FORMATS:
        raise ApiError("invalid_request", MSG_BAD_FORMAT, 422)
    excel = fmt == "excel"
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";" if excel else ",", lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    h = data["hourly"]
    for i, t in enumerate(h["time"]):
        writer.writerow([
            t + _OFFSET_SUFFIX,
            _cell(h["ghi"][i], excel),
            _cell(h["dni"][i], excel),
            _cell(h["dhi"][i], excel),
            _cell(h["temp"][i], excel),
            h["source"][i],
        ])
    text = buffer.getvalue()
    start, end = data["period"]["start"][:7], data["period"]["end"][:7]
    name = f"gridlens_gunes_{data['lat']:.2f}_{data['lon']:.2f}_{start}_{end}{'_excel' if excel else ''}.csv"
    return (("﻿" + text) if excel else text).encode("utf-8"), name


def csv_export(lat: float, lon: float, fmt: str = "standard") -> tuple[bytes, str]:
    if fmt not in CSV_FORMATS:  # before any network call
        raise ApiError("invalid_request", MSG_BAD_FORMAT, 422)
    return to_csv(load(lat, lon), fmt)


def hourly_dataframe(lat: float, lon: float):
    """v2 entry point: hourly pandas DataFrame indexed by local time (UTC+03:00).

    Columns: ghi_wm2, dni_wm2, dhi_wm2, temp_c, wind_ms (ERA5, 10 m), source. Rows whose source is
    "eumetsat_lsa_saf_msg_derived" carry DHI = GHI and DNI = 0 and should be re-split in v2.

    The label marks the END of the hour for irradiance: the row at 12:00 is the mean over 11:00-12:00, so
    solar position for pvlib belongs at label - 30 min. Temperature and wind are instantaneous at the label.
    """
    import pandas as pd

    h = load(lat, lon)["hourly"]
    index = pd.to_datetime([t + _OFFSET_SUFFIX for t in h["time"]])
    index.name = "time"
    return pd.DataFrame(
        {
            "ghi_wm2": h["ghi"],
            "dni_wm2": h["dni"],
            "dhi_wm2": h["dhi"],
            "temp_c": h["temp"],
            "wind_ms": h["wind"],
            "source": h["source"],
        },
        index=index,
    ).astype({"ghi_wm2": "float64", "dni_wm2": "float64", "dhi_wm2": "float64", "temp_c": "float64", "wind_ms": "float64"})
