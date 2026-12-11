"""Send one request to every external source for the Harran test point and print what came back.

Run by hand only (never on a schedule or in CI):
    python scripts/check_sources.py            # summary table
    python scripts/check_sources.py --verbose  # also log every HTTP attempt

Exit code is 1 when any check fails.
"""

from __future__ import annotations

import argparse
import logging
import math
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, http_client  # noqa: E402

LAT, LON = 36.95, 38.95  # Harran Ovası, Şanlıurfa
SARAH3_MIN_COMPLETENESS = 95.0
SATELLITE_MODELS = ["eumetsat_sarah3", "eumetsat_lsa_saf_msg", "satellite_radiation_seamless"]
SOLAR_VARIABLES = ["shortwave_radiation", "direct_radiation", "diffuse_radiation", "direct_normal_irradiance"]
# GLO-30 tiles with Turkish land that are not published (they return 404 like sea tiles).
GLO30_MISSING_TR = ["N39_00_E044_00", "N40_00_E043_00", "N40_00_E044_00", "N41_00_E043_00"]


@dataclass
class Result:
    name: str
    ok: bool
    status: str
    seconds: float
    detail: str


results: list[Result] = []
notes: list[str] = []


def record(name: str, ok: bool, status: object, seconds: float, detail: str) -> None:
    results.append(Result(name, ok, str(status), seconds, detail))


def run_check(name: str, func) -> object:
    started = time.perf_counter()
    try:
        return func()
    except Exception as exc:  # report every failure, keep checking the other sources
        record(name, False, "error", time.perf_counter() - started, http_client.redact(f"{type(exc).__name__}: {exc}"))
        return None


def last_full_months(today: date, months: int = 12) -> tuple[date, date]:
    end = today.replace(day=1) - timedelta(days=1)
    start_index = today.year * 12 + (today.month - 1) - months
    start = date(start_index // 12, start_index % 12 + 1, 1)
    return start, end


def tile_xy(lat: float, lon: float, zoom: int) -> tuple[int, int]:
    n = 2**zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return x, y


def dem_tile_name(lat: float, lon: float) -> str:
    return f"N{math.floor(lat):02d}_00_E{math.floor(lon):03d}_00"


def dem_url(base: str, resolution_code: str, tile: str) -> str:
    stem = f"Copernicus_DSM_COG_{resolution_code}_{tile}_DEM"
    return f"{base}/{stem}/{stem}.tif"


def elapsed(response) -> float:
    return response.elapsed.total_seconds()


# Nominatim ---------------------------------------------------------------

def check_nominatim() -> None:
    name = "Nominatim ters geocoding"
    if not config.CONTACT_EMAIL:
        record(name, False, "-", 0.0, ".env içinde CONTACT_EMAIL boş; kullanım politikası tanıtıcı User-Agent istiyor")
        return
    r = http_client.get(
        f"{config.NOMINATIM_BASE_URL}/reverse",
        source="nominatim",
        params={"lat": LAT, "lon": LON, "format": "jsonv2", "zoom": 10, "accept-language": "tr"},
        headers={"User-Agent": config.NOMINATIM_USER_AGENT, "Accept-Language": "tr"},
    )
    body = r.json() if r.status_code == 200 else {}
    address = body.get("address", {})
    province = address.get("province")
    district = address.get("town") or (address.get("city") if address.get("city") != province else None) or address.get(
        "county"
    )
    ok = r.status_code == 200 and bool(province)
    record(name, ok, r.status_code, elapsed(r), f"il={province}, ilçe={district}; alanlar: {', '.join(address)}")


# Copernicus DEM -------------------------------------------------------------

dem_elevation: float | None = None


def check_dem() -> None:
    global dem_elevation
    tile = dem_tile_name(LAT, LON)
    url = dem_url(config.DEM_GLO30_BASE_URL, "10", tile)

    r = http_client.head(url, source="copernicus-dem")
    size = int(r.headers.get("Content-Length", 0))
    record("Copernicus GLO-30 karosu", r.status_code == 200, r.status_code, elapsed(r), f"{tile}, {size:,} B")

    r = http_client.get(f"{config.DEM_GLO30_BASE_URL}/tileList.txt", source="copernicus-dem")
    names = set(r.text.split()) if r.status_code == 200 else set()
    has_harran = f"Copernicus_DSM_COG_10_{tile}_DEM" in names
    missing_listed = [t for t in GLO30_MISSING_TR if f"Copernicus_DSM_COG_10_{t}_DEM" in names]
    record(
        "Copernicus karo listesi",
        r.status_code == 200 and has_harran and not missing_listed,
        r.status_code,
        elapsed(r),
        f"{len(names):,} karo; Harran listede: {has_harran}; doğu sınırındaki 4 karo listede yok: {not missing_listed}",
    )

    r = http_client.head(dem_url(config.DEM_GLO30_BASE_URL, "10", "N34_00_E030_00"), source="copernicus-dem")
    record("Copernicus eksik karo (deniz)", r.status_code == 404, r.status_code, elapsed(r), "N34_00_E030, 404 bekleniyor")

    r = http_client.head(dem_url(config.DEM_GLO90_BASE_URL, "30", GLO30_MISSING_TR[0]), source="copernicus-dem")
    record("Copernicus GLO-90 yedeği", r.status_code == 200, r.status_code, elapsed(r), "N39_00_E044 (Iğdır/Ağrı)")

    # v2 horizon: tiles beyond the border are read too (Armenia is GLO-90 only).
    r = http_client.head(dem_url(config.DEM_GLO90_BASE_URL, "30", "N40_00_E045_00"), source="copernicus-dem")
    record("Copernicus GLO-90 komşu ülke karosu", r.status_code == 200, r.status_code, elapsed(r), "N40_00_E045 (Ermenistan), ufuk hesabı için")

    import rasterio  # imported here so the other checks still run if rasterio is broken

    started = time.perf_counter()
    with rasterio.Env(**config.GDAL_ENV), rasterio.open(url) as ds:
        row, col = ds.index(LON, LAT)
        value = ds.read(1, window=((row, row + 1), (col, col + 1)))[0, 0]
        res = ds.res[0]
    dem_elevation = float(value)
    record(
        "Copernicus pencere okuma",
        math.isfinite(dem_elevation),
        "rasterio",
        time.perf_counter() - started,
        f"rakım {dem_elevation:.2f} m; piksel {res:.10f}°; satır {row}, sütun {col}",
    )


# Open-Meteo -----------------------------------------------------------------

selected_model: str | None = None


def _series_stats(times: list[str], values: list[float | None], expected: int) -> dict:
    present = [(t, v) for t, v in zip(times, values) if v is not None]
    return {
        "completeness": 100.0 * len(present) / expected,
        "first": present[0][0] if present else "-",
        "last": present[-1][0] if present else "-",
        "annual_kwh": sum(v for _, v in present) / 1000.0,
    }


def check_satellite(start: date, end: date, expected: int) -> None:
    global selected_model
    r = http_client.get(
        config.OPEN_METEO_SATELLITE_URL,
        source="open-meteo-satellite",
        params={
            "latitude": LAT,
            "longitude": LON,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "hourly": "shortwave_radiation",
            "models": ",".join(SATELLITE_MODELS),
            "timezone": config.SOLAR_TIMEZONE,
        },
    )
    if r.status_code != 200:
        record("Open-Meteo uydu kapsamı", False, r.status_code, elapsed(r), r.text[:200])
        return
    body = r.json()
    hourly = body["hourly"]
    times = hourly["time"]
    stats = {m: _series_stats(times, hourly.get(f"shortwave_radiation_{m}", []), expected) for m in SATELLITE_MODELS}
    for model, s in stats.items():
        record(
            f"Uydu GHI: {model}",
            s["completeness"] > 0,
            r.status_code,
            elapsed(r),
            f"eksiksizlik %{s['completeness']:.2f}; yıllık GHI {s['annual_kwh']:.1f} kWh/m²; ilk {s['first']}, son {s['last']}",
        )
    sarah3 = stats["eumetsat_sarah3"]["completeness"]
    selected_model = "eumetsat_sarah3" if sarah3 >= SARAH3_MIN_COMPLETENESS else "eumetsat_lsa_saf_msg"
    notes.append(
        f"Karar 1 kuralı: SARAH3 eksiksizliği %{sarah3:.2f} (eşik %{SARAH3_MIN_COMPLETENESS:.0f}) "
        f"-> ana ışınım kaynağı: {selected_model}"
    )
    notes.append(
        f"Dönem {start} - {end}, beklenen {expected} saat; çağrı ağırlığı {r.headers.get('X-RateLimit-Cost', '?')}"
    )

    # Shape check for the selected model with all four variables over the last 14 days (weight 1).
    shape_start = end - timedelta(days=13)
    r = http_client.get(
        config.OPEN_METEO_SATELLITE_URL,
        source="open-meteo-satellite",
        params={
            "latitude": LAT,
            "longitude": LON,
            "start_date": shape_start.isoformat(),
            "end_date": end.isoformat(),
            "hourly": ",".join(SOLAR_VARIABLES),
            "models": selected_model,
            "timezone": config.SOLAR_TIMEZONE,
        },
    )
    body = r.json() if r.status_code == 200 else {}
    units = body.get("hourly_units", {})
    has_all = all(v in body.get("hourly", {}) for v in SOLAR_VARIABLES)
    record(
        f"Uydu 4 değişken: {selected_model}",
        r.status_code == 200 and has_all,
        r.status_code,
        elapsed(r),
        f"ızgara {body.get('latitude')}/{body.get('longitude')}; utc_offset {body.get('utc_offset_seconds')}; "
        f"birimler {sorted(set(units.get(v, '?') for v in SOLAR_VARIABLES))}",
    )


def check_era5(start: date, end: date, expected: int) -> None:
    r = http_client.get(
        config.OPEN_METEO_ARCHIVE_URL,
        source="open-meteo-era5",
        params={
            "latitude": LAT,
            "longitude": LON,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "hourly": "temperature_2m,wind_speed_10m,shortwave_radiation",
            "models": config.ERA5_MODEL,
            "timezone": config.SOLAR_TIMEZONE,
        },
    )
    if r.status_code != 200:
        record("Open-Meteo ERA5", False, r.status_code, elapsed(r), r.text[:200])
        return
    body = r.json()
    hourly = body["hourly"]
    temp = _series_stats(hourly["time"], hourly["temperature_2m"], expected)
    temps = [v for v in hourly["temperature_2m"] if v is not None]
    on_grid = abs(body["latitude"] * 4 - round(body["latitude"] * 4)) < 1e-6
    record(
        "Open-Meteo ERA5 (models=era5)",
        temp["completeness"] >= 95 and on_grid,
        r.status_code,
        elapsed(r),
        f"ızgara {body['latitude']}/{body['longitude']} (0,25°: {on_grid}); sıcaklık eksiksizliği %{temp['completeness']:.2f}, "
        f"son veri {temp['last']}, ortalama {sum(temps) / len(temps):.2f} °C",
    )


def check_elevation() -> None:
    r = http_client.get(
        config.OPEN_METEO_ELEVATION_URL, source="open-meteo-elevation", params={"latitude": LAT, "longitude": LON}
    )
    value = r.json()["elevation"][0] if r.status_code == 200 else None
    detail = f"{value} m"
    ok = value is not None
    if value is not None and dem_elevation is not None:
        diff = value - dem_elevation
        ok = abs(diff) <= 30
        detail += f"; GLO-30 ile fark {diff:+.2f} m (±30 m)"
    record("Open-Meteo Elevation", ok, r.status_code, elapsed(r), detail)


# Map layers and front-end libraries ----------------------------------------

def check_tiles() -> None:
    x, y = tile_xy(LAT, LON, 12)
    origin = {"Origin": "http://localhost:8000", "Referer": "http://localhost:8000/"}

    r = http_client.get(config.TERRARIUM_TILE_URL.format(z=12, x=x, y=y), source="terrarium", headers=origin)
    record(
        "Terrarium karosu",
        r.status_code == 200 and r.headers.get("Access-Control-Allow-Origin") is not None,
        r.status_code,
        elapsed(r),
        f"12/{x}/{y}; {r.headers.get('Content-Type')}; CORS {r.headers.get('Access-Control-Allow-Origin')}",
    )

    r = http_client.get(config.EOX_CAPABILITIES_URL, source="eox")
    years = sorted({int(m) for m in re.findall(r"<ows:Identifier>s2cloudless-(\d{4})_3857</ows:Identifier>", r.text)})
    if r.status_code != 200 or not years:
        record("EOX katman listesi", False, r.status_code, elapsed(r), "s2cloudless-YYYY_3857 bulunamadı")
    else:
        layer = f"s2cloudless-{years[-1]}_3857"
        record("EOX katman listesi", True, r.status_code, elapsed(r), f"en yeni katman {layer}")
        notes.append(f"EOX atıf yılı: {years[-1]}")
        r = http_client.get(config.EOX_TILE_URL.format(layer=layer, z=12, x=x, y=y), source="eox", headers=origin)
        record(
            "EOX uydu karosu",
            r.status_code == 200 and r.headers.get("Access-Control-Allow-Origin") is not None,
            r.status_code,
            elapsed(r),
            f"{r.headers.get('Content-Type')}; CORS {r.headers.get('Access-Control-Allow-Origin')}",
        )

    r = http_client.get(config.OSM_TILE_URL.format(z=12, x=x, y=y), source="osm", headers=origin)
    record(
        "OSM karosu",
        r.status_code == 200,
        r.status_code,
        elapsed(r),
        f"{r.headers.get('Content-Type')}; CORS {r.headers.get('Access-Control-Allow-Origin')}",
    )


def check_esri() -> None:
    if not config.ESRI_API_KEY:
        record("Esri World Imagery", True, "-", 0.0, "ESRI_API_KEY yok, atlandı (altlık EOX)")
        return
    token = {"token": config.ESRI_API_KEY}
    r = http_client.get(config.ESRI_IMAGERY_SERVICE_URL, source="esri-imagery", params={**token, "f": "json"})
    body = r.json() if r.status_code == 200 else {}
    live = body.get("copyrightText", "")
    record(
        "Esri atıf metni (copyrightText)",
        live == config.ESRI_IMAGERY_COPYRIGHT,
        r.status_code,
        elapsed(r),
        "koddaki metinle aynı" if live == config.ESRI_IMAGERY_COPYRIGHT else f"DEĞİŞMİŞ: {http_client.redact(live or body)}",
    )
    x, y = tile_xy(LAT, LON, 12)
    r = http_client.get(f"{config.ESRI_IMAGERY_SERVICE_URL}/tile/12/{y}/{x}", source="esri-imagery", params=token)
    content_type = r.headers.get("content-type", "")
    record(
        "Esri World Imagery karosu",
        r.status_code == 200 and content_type.startswith("image/"),
        r.status_code,
        elapsed(r),
        f"12/{y}/{x}; {content_type}; {len(r.content):,} B"
        + ("" if content_type.startswith("image/") else f"; {http_client.redact(r.text[:120])}"),
    )


def check_photon() -> None:
    """Suggestions while typing (Decision 20): one query, Turkish results with province and district fields."""
    if not config.PHOTON_ENABLED:
        record("Photon önerileri", True, "-", 0.0, "PHOTON_BASE_URL boş, atlandı")
        return
    west, south, east, north = config.TURKEY_BBOX
    r = http_client.get(
        f"{config.PHOTON_BASE_URL}/api/",
        source="photon",
        params={"q": "harran", "limit": 5, "bbox": f"{west},{south},{east},{north}"},
    )
    features = r.json().get("features", []) if r.status_code == 200 else []
    first = features[0]["properties"] if features else {}
    ok = r.status_code == 200 and first.get("countrycode") == "TR" and bool(first.get("state"))
    record("Photon önerileri", ok, r.status_code, elapsed(r), f"{len(features)} sonuç; ilk: {first.get('name')}, {first.get('state')}")


def check_esri_metadata() -> None:
    """Imagery capture date (Decision 21): the newest Wayback release and one identify at Harran."""
    r = http_client.get(config.ESRI_WAYBACK_CONFIG_URL, source="esri-wayback")
    releases = []
    for item in (r.json().values() if r.status_code == 200 else []):
        match = re.search(r"Wayback (\d{4}-\d{2}-\d{2})", str(item.get("itemTitle", "")))
        if match and item.get("metadataLayerUrl"):
            releases.append((match.group(1), item["metadataLayerUrl"].rstrip("/")))
    if not releases:
        record("Esri Wayback yapılandırması", False, r.status_code, elapsed(r), "metadata katmanı olan sürüm yok")
        return
    newest, url = max(releases)
    record("Esri Wayback yapılandırması", True, r.status_code, elapsed(r), f"{len(releases)} sürüm; en yeni {newest}")
    pad = 0.01
    r = http_client.get(
        f"{url}/identify",
        source="esri-metadata",
        params={
            "f": "json", "geometry": f"{LON},{LAT}", "geometryType": "esriGeometryPoint", "sr": 4326,
            "layers": "all", "tolerance": 0, "mapExtent": f"{LON - pad},{LAT - pad},{LON + pad},{LAT + pad}",
            "imageDisplay": "400,400,96", "returnGeometry": "false",
        },
    )
    results_ = r.json().get("results", []) if r.status_code == 200 else []
    dates = sorted({res["attributes"].get("SRC_DATE") for res in results_ if str(res["attributes"].get("SRC_DATE", "")).isdigit()})
    record("Esri görüntü tarihi (identify)", bool(dates), r.status_code, elapsed(r), f"Harran çekim tarihleri: {', '.join(dates) or '-'}")


def check_pvgis() -> None:
    """V2-1: PVGIS 5.3 printhorizon answers 48 directions (A = -180 .. 180, 0 = south)."""
    r = http_client.get(
        f"{config.PVGIS_BASE_URL}/printhorizon", source="pvgis", params={"lat": LAT, "lon": LON, "outputformat": "json"}
    )
    ok, detail = False, f"HTTP {r.status_code}"
    if r.status_code == 200:
        try:
            points = r.json()["outputs"]["horizon_profile"]
            azimuths = sorted({p["A"] for p in points})
            ok = len(points) == 49 and azimuths[0] == -180.0 and azimuths[-1] == 180.0
            detail = f"{len(points)} nokta, A {azimuths[0]:g} .. {azimuths[-1]:g}, en yüksek ufuk {max(p['H_hor'] for p in points):g}°"
        except (KeyError, TypeError, ValueError) as exc:
            detail = f"yanıt beklenen biçimde değil: {exc}"
    record("PVGIS 5.3 printhorizon", ok, r.status_code, elapsed(r), detail)


def check_cdn() -> None:
    files = [
        f"https://cdn.jsdelivr.net/npm/maplibre-gl@{config.MAPLIBRE_VERSION}/dist/maplibre-gl.mjs",
        f"https://cdn.jsdelivr.net/npm/maplibre-gl@{config.MAPLIBRE_VERSION}/dist/maplibre-gl-worker.mjs",
        f"https://cdn.jsdelivr.net/npm/maplibre-gl@{config.MAPLIBRE_VERSION}/dist/maplibre-gl.css",
        f"https://cdn.jsdelivr.net/npm/chart.js@{config.CHARTJS_VERSION}/dist/chart.umd.min.js",
    ]
    for url in files:
        r = http_client.head(url, source="jsdelivr")
        record(f"jsDelivr {url.split('/npm/')[1]}", r.status_code == 200, r.status_code, elapsed(r), "")


def check_natural_earth() -> None:
    for name in ["ne_10m_admin_0_countries.geojson", "ne_10m_land.geojson"]:
        r = http_client.head(
            config.NATURAL_EARTH_RAW_URL.format(name=name), source="natural-earth", headers={"Accept-Encoding": "identity"}
        )
        size = int(r.headers.get("Content-Length", 0))
        record(f"Natural Earth {name}", r.status_code == 200, r.status_code, elapsed(r), f"{size:,} B (sabit commit)")


# Output ---------------------------------------------------------------------

def print_table() -> None:
    width = max(len(r.name) for r in results)
    print()
    for r in results:
        mark = "OK  " if r.ok else "HATA"
        print(f"{mark}  {r.name:<{width}}  {r.status:>7}  {r.seconds:6.2f} s  {r.detail}")
    print()
    for note in notes:
        print(f"- {note}")
    failed = [r for r in results if not r.ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} kontrol başarılı.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--verbose", action="store_true", help="log every HTTP attempt")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(name)s: %(message)s")

    today = datetime.now(ZoneInfo(config.SOLAR_TIMEZONE)).date()
    start, end = last_full_months(today)
    expected = ((end - start).days + 1) * 24

    run_check("Nominatim", check_nominatim)
    run_check("Copernicus DEM", check_dem)
    run_check("Open-Meteo uydu", lambda: check_satellite(start, end, expected))
    run_check("Open-Meteo ERA5", lambda: check_era5(start, end, expected))
    run_check("Open-Meteo Elevation", check_elevation)
    run_check("Harita karoları", check_tiles)
    run_check("Esri", check_esri)
    run_check("Photon", check_photon)
    run_check("Esri metadata", check_esri_metadata)
    run_check("PVGIS", check_pvgis)
    run_check("jsDelivr", check_cdn)
    run_check("Natural Earth", check_natural_earth)

    print_table()
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
