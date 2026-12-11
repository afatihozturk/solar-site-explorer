import csv
import io
import json
import threading
import time
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, http_client, solar
from backend.main import app

client = TestClient(app)
TODAY = date(2026, 11, 7)
PERIOD = solar.last_full_months(TODAY)  # 1 Nov 2025 .. 31 Oct 2026
HOURS = PERIOD.hours()
HARRAN = (36.95, 38.95)


def daylight(t):
    """Synthetic sun: 500 W/m² from 09:00 to 14:00 (six hours), 0 otherwise."""
    return 500.0 if 9 <= int(t[11:13]) <= 14 else 0.0


def satellite_body(ghi=daylight, dni=lambda t, g: g * 1.2, dhi=lambda t, g: g * 0.3, hours=HOURS, offset=10800):
    g = [ghi(t) for t in hours]
    return {
        "latitude": 36.950005,
        "longitude": 38.950005,
        "utc_offset_seconds": offset,
        "hourly": {
            "time": hours,
            "shortwave_radiation": g,
            "diffuse_radiation": [None if v is None else dhi(t, v) for t, v in zip(hours, g)],
            "direct_normal_irradiance": [None if v is None else dni(t, v) for t, v in zip(hours, g)],
        },
    }


def era5_body(ghi=lambda t: 400.0 if 9 <= int(t[11:13]) <= 14 else 0.0, temp=lambda t: 20.0, hours=HOURS):
    g = [ghi(t) for t in hours]
    return {
        "latitude": 37.0,
        "longitude": 39.0,
        "utc_offset_seconds": 10800,
        "hourly": {
            "time": hours,
            "temperature_2m": [temp(t) for t in hours],
            "wind_speed_10m": [3.0 for _ in hours],
            "shortwave_radiation": g,
            "diffuse_radiation": [None if v is None else v * 0.25 for v in g],
            "direct_normal_irradiance": [None if v is None else v * 1.1 for v in g],
        },
    }


@pytest.fixture
def openmeteo(tmp_path):
    """Offline Open-Meteo. Set answers["satellite"] / answers["era5"] to a body or an HTTP status."""
    cache.configure(root=tmp_path)
    solar.set_today(lambda: TODAY)
    answers = {"satellite": satellite_body(), "era5": era5_body()}
    calls = []

    def handler(request):
        kind = "satellite" if request.url.host == "satellite-api.open-meteo.com" else "era5"
        calls.append((kind, request))
        answer = answers[kind]
        if kind == "era5" and "era5_picker" in answers:  # a test may answer by request
            answer = answers["era5_picker"](request)
        if isinstance(answer, int):
            return httpx.Response(answer, request=request)
        if isinstance(answer, bytes):  # raw JSON, e.g. with Infinity in it
            return httpx.Response(200, content=answer, headers={"Content-Type": "application/json"}, request=request)
        return httpx.Response(200, json=answer, request=request)

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield answers, calls
    http_client.set_client(None)
    solar.set_today(None)
    cache.configure()


# Period ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "today, start, end, hours",
    [
        (date(2026, 11, 6), date(2025, 11, 1), date(2026, 10, 31), 8760),  # the spec's example
        (date(2026, 1, 15), date(2025, 1, 1), date(2025, 12, 31), 8760),  # year boundary
        (date(2026, 12, 1), date(2025, 12, 1), date(2026, 11, 30), 8760),  # first day of a month
        (date(2024, 3, 10), date(2023, 3, 1), date(2024, 2, 29), 8784),  # ends on 29 February
        (date(2028, 11, 7), date(2027, 11, 1), date(2028, 10, 31), 8784),  # 29 Feb 2028 inside
    ],
)
def test_last_full_months(today, start, end, hours):
    period = solar.last_full_months(today)
    assert (period.start, period.end, period.expected_hours) == (start, end, hours)
    stamps = period.hours()
    assert len(stamps) == hours
    assert stamps[0] == f"{start.isoformat()}T00:00" and stamps[-1] == f"{end.isoformat()}T23:00"
    assert len(period.months()) == 12


def test_period_months_cross_the_year():
    assert PERIOD.months()[:3] == ["2025-11", "2025-12", "2026-01"]
    assert PERIOD.months()[-1] == "2026-10"


# Merging and summary --------------------------------------------------------------------------


def test_units_annual_daily_and_monthly(openmeteo):
    result = client.get("/api/solar", params={"lat": HARRAN[0], "lon": HARRAN[1]}).json()
    # 500 W/m² for six hours a day = 3 kWh/m² a day; 365 days.
    assert result["annual"]["ghi"] == pytest.approx(1095.0)
    assert result["annual"]["dni"] == pytest.approx(1095.0 * 1.2)
    assert result["annual"]["dhi"] == pytest.approx(1095.0 * 0.3)
    assert result["daily_mean_ghi"] == pytest.approx(3.0)
    months = {m["month"]: m for m in result["monthly"]}
    assert months["2026-02"]["ghi"] == pytest.approx(28 * 3.0)
    assert months["2025-12"]["ghi"] == pytest.approx(31 * 3.0)
    assert months["2026-07"]["temp_mean_c"] == pytest.approx(20.0)
    assert result["completeness_pct"] == 100.0
    assert result["source"]["primary"] == "eumetsat_lsa_saf_msg"
    assert result["source"]["filled_hours"] == 0
    assert result["source"]["description"] == "EUMETSAT LSA SAF (MSG uydusu, ~5 km). Sıcaklık: ERA5."
    assert result["period"] == {"start": "2025-11-01", "end": "2026-10-31", "expected_hours": 8760, "timezone": "Europe/Istanbul"}
    assert result["warnings"] == []


def test_monthly_sums_use_local_time_stamps(openmeteo):
    answers, _ = openmeteo
    # Only the very last local hour of the period has sun: it belongs to October, not November.
    answers["satellite"] = satellite_body(ghi=lambda t: 1000.0 if t == "2026-10-31T23:00" else 0.0)
    result = solar.solar(*HARRAN)
    months = {m["month"]: m["ghi"] for m in result["monthly"]}
    assert months["2026-10"] == pytest.approx(1.0)
    assert sum(months.values()) == pytest.approx(1.0)


def test_missing_satellite_hours_filled_from_era5(openmeteo):
    answers, _ = openmeteo
    gap = set(HOURS[:240])  # the first ten days of November
    answers["satellite"] = satellite_body(ghi=lambda t: None if t in gap else daylight(t))
    result = solar.solar(*HARRAN)
    assert result["completeness_pct"] == pytest.approx(100 * (8760 - 240) / 8760, abs=0.01)
    assert result["source"]["filled_hours"] == 240
    assert "Eksik 240 saat ERA5 reanaliz (~25 km, daha kaba) ile tamamlandı." in result["source"]["description"]
    november = result["monthly"][0]
    assert november["ghi"] == pytest.approx(10 * 2.4 + 20 * 3.0)  # ERA5's 400 W/m² for the gap days
    assert november["completeness_pct"] == pytest.approx(66.7)  # satellite share of November (Decision 16)
    assert november["filled_hours"] == 240
    assert result["source"]["dominant"] == "eumetsat_lsa_saf_msg"
    data = solar.load(*HARRAN)
    assert data["hourly"]["source"][9] == "era5" and data["hourly"]["source"][240 + 9] == "eumetsat_lsa_saf_msg"


def test_dawn_and_dusk_hours_are_derived_and_marked(openmeteo):
    answers, _ = openmeteo

    def dni(t, g):
        return None if t[11:13] in ("09", "14", "02") else g * 1.2

    answers["satellite"] = satellite_body(dni=dni, dhi=lambda t, g: None if t[11:13] in ("09", "14", "02") else g * 0.3)
    data = solar.load(*HARRAN)
    h = data["hourly"]
    nine, two_am, ten = HOURS.index("2026-06-01T09:00"), HOURS.index("2026-06-01T02:00"), HOURS.index("2026-06-01T10:00")
    assert (h["ghi"][nine], h["dni"][nine], h["dhi"][nine], h["source"][nine]) == (500.0, 0.0, 500.0, "eumetsat_lsa_saf_msg_derived")
    assert (h["dni"][two_am], h["dhi"][two_am], h["source"][two_am]) == (0.0, 0.0, "eumetsat_lsa_saf_msg")  # night
    assert h["source"][ten] == "eumetsat_lsa_saf_msg"
    result = solar.summarise(data)
    assert result["source"]["derived_hours"] == 2 * 365
    assert result["completeness_pct"] == 100.0  # derived hours still have satellite GHI


def test_month_without_data_is_missing_not_zero(openmeteo):
    answers, _ = openmeteo
    answers["satellite"] = satellite_body(ghi=lambda t: None if t.startswith("2025-12") else daylight(t))
    answers["era5"] = era5_body(ghi=lambda t: None if t.startswith("2025-12") else 0.0)
    result = solar.solar(*HARRAN)
    december = result["monthly"][1]
    assert december["month"] == "2025-12"
    assert december["missing"] is True and december["ghi"] is None and december["dni"] is None
    assert december["completeness_pct"] == 0.0
    assert result["annual"]["ghi"] == pytest.approx((365 - 31) * 3.0)
    assert result["daily_mean_ghi"] == pytest.approx(3.0)  # the mean of the days that have data
    assert result["source"]["missing_hours"] == 31 * 24
    codes = [w["code"] for w in result["warnings"]]
    assert "data_gaps" in codes and "low_completeness" in codes


def test_low_completeness_warning_text(openmeteo):
    answers, _ = openmeteo
    gap = set(HOURS[: int(8760 * 0.074)])  # 92.6 % left
    answers["satellite"] = satellite_body(ghi=lambda t: None if t in gap else daylight(t))
    result = solar.solar(*HARRAN)
    assert result["completeness_pct"] == pytest.approx(92.6, abs=0.01)
    assert result["warnings"][0] == {
        "code": "low_completeness",
        "message": "Uydu verisinin yalnızca %92,6'sı mevcut. Eksik saatler ERA5 ile tamamlandı; sonuçlar daha kaba olabilir.",
    }


@pytest.mark.parametrize(
    "value, text",
    [(94.27, "%94,3'ü"), (92.6, "%92,6'sı"), (90.0, "%90,0'ı"), (91.1, "%91,1'i"), (89.9, "%89,9'u"), (88.2, "%88,2'si")],
)
def test_turkish_percent_suffix(value, text):
    assert solar._tr_percent_possessive(value) == text


def test_era5_lag_warning(openmeteo):
    answers, _ = openmeteo
    late = set(HOURS[-40:])  # the last 1 day and 16 hours
    answers["era5"] = era5_body(temp=lambda t: None if t in late else 20.0)
    result = solar.solar(*HARRAN)
    assert {"code": "era5_lag", "message": "ERA5 dönemin son 2 gününü henüz yayımlamadı; bu günlerde sıcaklık boş."} in result["warnings"]
    assert result["monthly"][-1]["temp_mean_c"] == pytest.approx(20.0)


def test_era5_without_any_temperature_counts_as_unavailable(openmeteo):
    answers, _ = openmeteo
    answers["era5"] = era5_body(temp=lambda t: None)
    result = solar.solar(*HARRAN)
    codes = [w["code"] for w in result["warnings"]]
    assert "era5_unavailable" in codes and "era5_lag" not in codes
    assert result["source"]["temperature"] is None
    assert "Sıcaklık" not in result["source"]["description"]


def test_completeness_just_below_threshold_is_not_shown_as_95(openmeteo):
    answers, _ = openmeteo
    gap = set(HOURS[:440])
    answers["satellite"] = satellite_body(ghi=lambda t: None if t in gap else daylight(t))
    result = solar.solar(*HARRAN)
    assert result["completeness_pct"] == pytest.approx(94.98, abs=0.01)
    assert result["warnings"][0]["message"].startswith("Uydu verisinin yalnızca %94,9'u mevcut.")


def test_mostly_era5_reports_era5_as_dominant(openmeteo):
    answers, _ = openmeteo
    answers["satellite"] = satellite_body(ghi=lambda t: daylight(t) if t.startswith("2026-07") else None)
    result = solar.solar(*HARRAN)
    assert result["source"]["dominant"] == "era5"
    assert result["source"]["dominant_share_pct"] == pytest.approx(100 * (8760 - 31 * 24) / 8760, abs=0.01)


def test_no_data_at_all_gives_unknown_totals_not_zero():
    satellite = {name: {t: None for t in HOURS} for name in solar.SATELLITE_VARIABLES}
    data = {
        "lat": 36.95, "lon": 38.95, "grid": {"satellite": None, "era5": None}, "era5_ok": False,
        "period": {"start": PERIOD.start.isoformat(), "end": PERIOD.end.isoformat()},
        "hourly": solar.merge(HOURS, satellite, None),
    }
    result = solar.summarise(data)
    assert result["annual"] == {"ghi": None, "dni": None, "dhi": None}
    assert result["daily_mean_ghi"] is None
    assert all(m["missing"] for m in result["monthly"])


def test_non_finite_values_count_as_missing(openmeteo):
    answers, _ = openmeteo
    body = satellite_body()
    body["hourly"]["shortwave_radiation"][10] = float("inf")
    body["hourly"]["shortwave_radiation"][11] = True
    answers["satellite"] = json.dumps(body).encode()  # Python writes inf as Infinity
    data = solar.load(*HARRAN)
    assert data["hourly"]["source"][10] == "era5" and data["hourly"]["source"][11] == "era5"


# Failures -------------------------------------------------------------------------------------


def test_satellite_failure_is_an_error_and_not_cached(openmeteo):
    answers, calls = openmeteo
    answers["satellite"] = 503
    response = client.get("/api/solar", params={"lat": HARRAN[0], "lon": HARRAN[1]})
    assert response.status_code == 503
    assert response.json() == {
        "error_code": "solar_unavailable",
        "message": "Güneş verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin.",
    }
    sat_calls = sum(1 for kind, _ in calls if kind == "satellite")
    assert sat_calls == config.HTTP_MAX_ATTEMPTS  # retried on 5xx
    answers["satellite"] = satellite_body()
    assert client.get("/api/solar", params={"lat": HARRAN[0], "lon": HARRAN[1]}).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"error": True, "reason": "x"},  # no hourly block
        satellite_body(offset=7200),  # wrong time zone
        {**satellite_body(), "hourly": {**satellite_body()["hourly"], "shortwave_radiation": [1.0]}},  # wrong length
        satellite_body(ghi=lambda t: None),  # no GHI at all: must not silently become ERA5 only
        satellite_body(hours=[h.replace("T", " ") for h in HOURS]),  # other time format
        satellite_body(hours=HOURS[24:] + ["2026-11-01T00:00"] * 24),  # shifted range
        {**satellite_body(), "latitude": 40.0, "longitude": 30.0},  # grid point far away
    ],
)
def test_untrustworthy_satellite_body_is_an_error(openmeteo, body):
    answers, _ = openmeteo
    answers["satellite"] = body
    response = client.get("/api/solar", params={"lat": HARRAN[0], "lon": HARRAN[1]})
    assert response.status_code == 503 and response.json()["error_code"] == "solar_unavailable"


def test_era5_from_a_far_grid_point_is_not_used(openmeteo):
    answers, _ = openmeteo
    answers["era5"] = {**era5_body(), "latitude": 38.0}
    result = solar.solar(*HARRAN)
    assert result["source"]["temperature"] is None and result["grid"]["era5"] is None


def test_era5_beyond_the_irradiance_tolerance_gives_temperature_only(openmeteo):
    """Regression (user decision, 11 Nov 2026): an ERA5 grid point 0.2-0.375 deg away (Open-Meteo picks
    a land cell that suits the point's elevation, e.g. the İkizdere valley) gives temperature and wind,
    reports its distance and elevation, and never fills irradiance gaps."""
    answers, calls = openmeteo
    gap_day = "2026-06-01"
    answers["satellite"] = satellite_body(ghi=lambda t: None if t.startswith(gap_day) else daylight(t))
    answers["era5"] = {**era5_body(), "latitude": 37.17, "longitude": 39.0, "elevation": 378.0}  # 0.22 deg north
    result = solar.solar(*HARRAN)
    grid = result["grid"]["era5"]
    assert grid["irradiance_fill"] is False and grid["distance_km"] == pytest.approx(24.9, abs=0.1)  # 0.22 deg N, 0.05 deg E
    assert result["source"]["temperature"] == "era5" and result["source"]["filled_hours"] == 0
    assert result["source"]["missing_hours"] == 24  # the gap day stays a gap
    codes = [w["code"] for w in result["warnings"]]
    assert "era5_far_grid" in codes and "data_gaps" in codes
    far = next(w for w in result["warnings"] if w["code"] == "era5_far_grid")["message"]
    assert "24,9 km" in far and "ışınım tamamlamasında kullanılmadı" in far
    frame = solar.hourly_dataframe(*HARRAN)
    assert frame["temp_c"].notna().all() and frame.loc[frame["source"] == "missing"].shape[0] == 24
    # the extra one-day request asked for the cell's own model elevation
    assert any(c[1].url.params.get("elevation") == "nan" for c in calls if c[0] == "era5")


def test_era5_far_grid_reports_the_cell_elevation_and_survives_its_failure(openmeteo):
    """The cell elevation comes from the extra one-day request; if that request fails, temperature
    and wind are kept and only the elevation is left out of the warning."""
    answers, calls = openmeteo
    answers["era5"] = {**era5_body(), "latitude": 37.17, "longitude": 39.0, "elevation": 522.0}
    real = answers["era5"]

    def elevation_answer(cell_elevation):
        def pick(request):
            if request.url.params.get("elevation") == "nan":
                return cell_elevation
            return real
        return pick

    answers["era5_picker"] = elevation_answer({**era5_body(), "latitude": 37.17, "longitude": 39.0, "elevation": 668.0})
    result = solar.solar(*HARRAN)
    far = next(w for w in result["warnings"] if w["code"] == "era5_far_grid")["message"]
    assert "ızgara rakımı 668 m, nokta 522 m; fark 146 m" in far
    cache.configure(root=cache._root / "second")
    answers["era5_picker"] = elevation_answer(500)  # the elevation request fails
    result = solar.solar(*HARRAN)
    assert result["source"]["temperature"] == "era5"
    far = next(w for w in result["warnings"] if w["code"] == "era5_far_grid")["message"]
    assert "ızgara rakımı" not in far and "km uzaktaki ERA5" in far


def test_era5_near_grid_makes_no_extra_request(openmeteo):
    answers, calls = openmeteo
    solar.solar(*HARRAN)
    assert not any(c[1].url.params.get("elevation") == "nan" for c in calls)


def test_era5_offset_is_checked_per_axis(openmeteo):
    """0.15 deg north and 0.15 deg east (0.21 deg diagonally) is still within v1's per-axis rule."""
    answers, _ = openmeteo
    answers["era5"] = {**era5_body(), "latitude": 37.1, "longitude": 39.1}
    assert solar.solar(*HARRAN)["grid"]["era5"]["irradiance_fill"] is True


def test_era5_within_the_irradiance_tolerance_still_fills_gaps(openmeteo):
    answers, _ = openmeteo
    answers["satellite"] = satellite_body(ghi=lambda t: None if t.startswith("2026-06-01") else daylight(t))
    answers["era5"] = {**era5_body(), "latitude": 37.1, "longitude": 39.0}  # 0.15 deg: v1 rule
    result = solar.solar(*HARRAN)
    assert result["grid"]["era5"]["irradiance_fill"] is True
    assert result["source"]["filled_hours"] == 24 and result["source"]["missing_hours"] == 0
    assert "era5_far_grid" not in [w["code"] for w in result["warnings"]]


def test_era5_beyond_a_neighbouring_cell_is_still_rejected(openmeteo):
    answers, _ = openmeteo
    answers["era5"] = {**era5_body(), "latitude": 37.35}  # 0.4 deg: not a neighbour of the nearest cell
    result = solar.solar(*HARRAN)
    assert result["source"]["temperature"] is None and result["grid"]["era5"] is None


def test_era5_failure_keeps_irradiance_and_caches_briefly(openmeteo, tmp_path):
    answers, calls = openmeteo
    now = [1_000_000.0]
    cache.configure(root=tmp_path, clock=lambda: now[0])
    answers["era5"] = 500
    result = solar.solar(*HARRAN)
    assert result["annual"]["ghi"] == pytest.approx(1095.0)
    assert all(m["temp_mean_c"] is None for m in result["monthly"])
    assert result["source"]["temperature"] is None
    assert result["source"]["description"] == "EUMETSAT LSA SAF (MSG uydusu, ~5 km)."
    assert {"code": "era5_unavailable", "message": "Sıcaklık verisi şu an alınamıyor. Işınım değerleri uydudan."} in result["warnings"]
    answers["era5"] = era5_body()
    count = len(calls)
    solar.solar(*HARRAN)
    assert len(calls) == count  # still cached
    now[0] += config.TRANSIENT_FAILURE_CACHE_SECONDS + 1
    assert solar.solar(*HARRAN)["source"]["temperature"] == "era5"  # fetched again after ten minutes


def test_points_outside_turkey_are_rejected_without_calls(openmeteo):
    _, calls = openmeteo
    response = client.get("/api/solar", params={"lat": 37.98, "lon": 23.73})  # Athens
    assert response.status_code == 400 and response.json()["error_code"] == "not_in_turkey"
    response = client.get("/api/solar", params={"lat": 40.75, "lon": 28.25})  # Sea of Marmara
    assert response.json()["message"] == "Bu nokta denizde. Kara üzerinde bir nokta seçin."
    response = client.get("/api/solar", params={"lat": 95, "lon": 30})
    assert response.status_code == 400 and response.json()["error_code"] == "coordinate_out_of_range"
    assert calls == []


# Requests and cache ---------------------------------------------------------------------------


def test_requests_are_explicit_and_rounded(openmeteo):
    _, calls = openmeteo
    solar.solar(36.95321, 38.94678)
    params = {kind: dict(request.url.params) for kind, request in calls}
    assert params["satellite"]["models"] == "eumetsat_lsa_saf_msg"
    assert params["satellite"]["hourly"] == "shortwave_radiation,diffuse_radiation,direct_normal_irradiance"
    assert params["era5"]["models"] == "era5"
    assert params["era5"]["wind_speed_unit"] == "ms"
    for p in params.values():
        assert (p["latitude"], p["longitude"]) == ("36.95", "38.95")
        assert (p["start_date"], p["end_date"], p["timezone"]) == ("2025-11-01", "2026-10-31", "Europe/Istanbul")


def test_cache_hit_for_same_cell(openmeteo):
    _, calls = openmeteo
    solar.solar(36.95, 38.95)
    solar.solar(36.951, 38.949)  # same 0.01 deg cell after rounding
    client.get("/api/solar.csv", params={"lat": 36.95, "lon": 38.95})
    assert len(calls) == 2  # one satellite and one ERA5 request in total


def test_cache_expires_after_a_day(openmeteo, tmp_path):
    _, calls = openmeteo
    now = [1_000_000.0]
    cache.configure(root=tmp_path, clock=lambda: now[0])
    solar.solar(*HARRAN)
    now[0] += config.SOLAR_CACHE_TTL_SECONDS - 10
    solar.solar(*HARRAN)
    assert len(calls) == 2
    now[0] += 20
    solar.solar(*HARRAN)
    assert len(calls) == 4


def test_new_month_uses_a_new_period(openmeteo):
    _, calls = openmeteo
    solar.solar(*HARRAN)
    solar.set_today(lambda: date(2026, 12, 2))
    assert len(calls) == 2
    hours_dec = solar.last_full_months(date(2026, 12, 2)).hours()
    openmeteo[0]["satellite"] = satellite_body(hours=hours_dec)
    openmeteo[0]["era5"] = era5_body(hours=hours_dec)
    result = solar.solar(*HARRAN)
    assert result["period"]["start"] == "2025-12-01" and len(calls) == 4


def test_concurrent_requests_make_one_fetch(openmeteo):
    answers, calls = openmeteo
    results = []

    def worker():
        results.append(solar.solar(*HARRAN)["annual"]["ghi"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [pytest.approx(1095.0)] * 4
    assert len(calls) == 2


# CSV and DataFrame ----------------------------------------------------------------------------


def test_csv_standard(openmeteo):
    response = client.get("/api/solar.csv", params={"lat": HARRAN[0], "lon": HARRAN[1]})
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"] == 'attachment; filename="gridlens_gunes_36.95_38.95_2025-11_2026-10.csv"'
    assert not response.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == ["time", "ghi_wm2", "dni_wm2", "dhi_wm2", "temp_c", "source"]
    assert len(rows) == 1 + 8760
    assert rows[1] == ["2025-11-01T00:00+03:00", "0.0", "0.0", "0.0", "20.0", "eumetsat_lsa_saf_msg"]
    assert rows[10] == ["2025-11-01T09:00+03:00", "500.0", "600.0", "150.0", "20.0", "eumetsat_lsa_saf_msg"]


def test_csv_excel_variant(openmeteo):
    answers, _ = openmeteo
    answers["era5"] = era5_body(temp=lambda t: -3.25)
    response = client.get("/api/solar.csv", params={"lat": HARRAN[0], "lon": HARRAN[1], "format": "excel"})
    assert response.status_code == 200
    assert response.headers["content-disposition"].endswith('_2025-11_2026-10_excel.csv"')
    assert response.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM so Excel reads the file as UTF-8
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig")), delimiter=";"))
    assert rows[0] == ["time", "ghi_wm2", "dni_wm2", "dhi_wm2", "temp_c", "source"]
    assert rows[10] == ["2025-11-01T09:00+03:00", "500,0", "600,0", "150,0", "-3,2", "eumetsat_lsa_saf_msg"]


def test_csv_marks_derived_era5_and_missing_hours(openmeteo):
    answers, _ = openmeteo
    answers["satellite"] = satellite_body(
        ghi=lambda t: None if t.startswith("2025-11-01") or t.startswith("2025-11-02") else daylight(t),
        dni=lambda t, g: None if t[11:13] == "09" else g,
        dhi=lambda t, g: None if t[11:13] == "09" else g,
    )
    answers["era5"] = era5_body(ghi=lambda t: None if t.startswith("2025-11-02") else 400.0, temp=lambda t: None if t.startswith("2025-11-02") else 1.0)
    rows = list(csv.reader(io.StringIO(client.get("/api/solar.csv", params={"lat": 36.95, "lon": 38.95}).text)))
    by_time = {r[0]: r for r in rows[1:]}
    assert by_time["2025-11-01T10:00+03:00"][1:] == ["400.0", "440.0", "100.0", "1.0", "era5"]
    assert by_time["2025-11-02T10:00+03:00"][1:] == ["", "", "", "", "missing"]
    assert by_time["2025-11-03T09:00+03:00"][1:] == ["500.0", "0.0", "500.0", "1.0", "eumetsat_lsa_saf_msg_derived"]


def test_csv_unknown_format_rejected_without_calls(openmeteo):
    _, calls = openmeteo
    response = client.get("/api/solar.csv", params={"lat": HARRAN[0], "lon": HARRAN[1], "format": "xlsx"})
    assert response.status_code == 422 and response.json()["error_code"] == "invalid_request"
    assert calls == []


def test_hourly_dataframe(openmeteo):
    answers, _ = openmeteo
    answers["satellite"] = satellite_body(dni=lambda t, g: None if t[11:13] == "09" else g, dhi=lambda t, g: None if t[11:13] == "09" else g)
    df = solar.hourly_dataframe(*HARRAN)
    assert list(df.columns) == ["ghi_wm2", "dni_wm2", "dhi_wm2", "temp_c", "wind_ms", "source"]
    assert len(df) == 8760 and df.index.name == "time"
    assert df.index[0].isoformat() == "2025-11-01T00:00:00+03:00"
    assert str(df["ghi_wm2"].dtype) == "float64"
    derived = df[df["source"] == "eumetsat_lsa_saf_msg_derived"]
    assert len(derived) == 365 and (derived["dni_wm2"] == 0).all() and (derived["dhi_wm2"] == derived["ghi_wm2"]).all()
    assert df["wind_ms"].iloc[0] == 3.0


# Real services (pytest -m network) --------------------------------------------------------------


@pytest.fixture(scope="module")
def real_results(tmp_path_factory):
    cache.configure(root=tmp_path_factory.mktemp("solar-cache"))
    try:
        started = time.perf_counter()
        harran = solar.solar(*HARRAN)
        first = time.perf_counter() - started
        started = time.perf_counter()
        solar.solar(*HARRAN)
        cached = time.perf_counter() - started
        rize = solar.solar(41.02, 40.52)
        erciyes = solar.solar(38.56, 35.447)
        yield {"harran": harran, "rize": rize, "erciyes": erciyes, "first": first, "cached": cached}
    finally:
        cache.configure()


@pytest.mark.network
def test_harran_well_above_turkey_average(real_results):
    assert real_results["harran"]["annual"]["ghi"] > 1600  # GEPA Turkey average about 1,527 kWh/m²


@pytest.mark.network
def test_rize_clearly_below_harran(real_results):
    assert real_results["rize"]["annual"]["ghi"] < 0.85 * real_results["harran"]["annual"]["ghi"]


@pytest.mark.network
@pytest.mark.parametrize("name", ["harran", "rize", "erciyes"])
def test_seasonal_shape_and_completeness(real_results, name):
    result = real_results[name]
    months = [m for m in result["monthly"] if not m["missing"]]
    highest = max(months, key=lambda m: m["ghi"])["month"]
    lowest = min(months, key=lambda m: m["ghi"])["month"]
    assert int(highest[5:]) in (6, 7, 8)
    assert int(lowest[5:]) in (12, 1)
    assert result["completeness_pct"] >= 95


@pytest.mark.network
def test_solar_performance(real_results):
    assert real_results["first"] < 10
    assert real_results["cached"] < 1
