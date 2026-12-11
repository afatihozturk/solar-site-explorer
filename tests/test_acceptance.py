"""The acceptance table of the project instructions, one test per row.

| Input                          | Expected                                                                  |
|--------------------------------|---------------------------------------------------------------------------|
| 36.95, 38.95 (Harran)          | valid; area slope < 3 deg; annual GHI clearly above GEPA's ~1,527 kWh/m²  |
| 41.02, 40.52 (Rize)            | valid; annual GHI clearly below Harran                                    |
| 38.56, 35.447 (Erciyes north)  | slope > 10 deg; area aspect North, North-east or North-west               |
| 38.50, 35.447 (Erciyes south)  | area slope > 10 deg; area aspect South, South-east or South-west          |
| 37.98, 23.73 (Athens)          | "outside Turkey"                                                          |
| 40.75, 28.25 (Sea of Marmara)  | "at sea"                                                                  |
| 32.85, 39.92                   | outside Turkey; swap suggested (it lands in Ankara)                       |
| 39,92 32,85                    | parsed correctly                                                          |
| "Kızılay, Ankara"              | a candidate in central Ankara                                             |
| every valid point              | monthly GHI highest in summer, lowest in Dec-Jan; completeness >= 95 %    |
| Harran                         | DEM elevation within ±30 m of the Open-Meteo Elevation API                |
| performance                    | first query < 10 s, from cache < 1 s                                      |

Rows that need the network are marked and run with `pytest -m network`; the rest run offline every time.
Network rows check relations, not fixed numbers, because the 12-month window moves every month.
"""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend import cache, config, geocode, http_client, imagery, solar, terrain
from backend.main import app

client = TestClient(app)

HARRAN = (36.95, 38.95)
RIZE = (41.02, 40.52)
ERCIYES_NORTH = (38.56, 35.447)
ERCIYES_SOUTH = (38.50, 35.447)
GEPA_TURKEY_MEAN_GHI = 1527.0  # kWh/m² per year
CLEARLY = 1.05  # "clearly above/below": at least 5 %


# Offline rows -------------------------------------------------------------------------------------


def test_row_comma_decimal_coordinates_parse():
    assert geocode.parse_coordinates("39,92 32,85") == (39.92, 32.85)
    body = client.get("/api/geocode", params={"q": "39,92 32,85"}).json()
    assert body["candidates"][0]["lat"] == 39.92 and body["candidates"][0]["lon"] == 32.85


@pytest.mark.parametrize(
    "lat, lon, status",
    [
        (*HARRAN, "ok"), (*RIZE, "ok"), (*ERCIYES_NORTH, "ok"), (*ERCIYES_SOUTH, "ok"),
        (37.98, 23.73, "outside_turkey"),  # Athens
        (40.75, 28.25, "sea"),  # Sea of Marmara
    ],
)
def test_row_turkey_check(lat, lon, status, monkeypatch):
    monkeypatch.setattr(config, "NOMINATIM_ENABLED", False)  # the status never depends on Nominatim
    body = client.get("/api/location", params={"lat": lat, "lon": lon}).json()
    assert body["status"] == status


def test_row_swapped_coordinates_get_a_swap_offer(monkeypatch):
    monkeypatch.setattr(config, "NOMINATIM_ENABLED", False)
    body = client.get("/api/location", params={"lat": 32.85, "lon": 39.92}).json()
    assert body["status"] == "outside_turkey" and body["swap_suggested"] is True
    athens = client.get("/api/location", params={"lat": 37.98, "lon": 23.73}).json()
    assert athens["swap_suggested"] is False


@pytest.mark.parametrize(
    "message, lat, lon",
    [
        ("Bu nokta Türkiye sınırları dışında. Türkiye içinde bir nokta seçin.", 37.98, 23.73),
        ("Bu nokta denizde. Kara üzerinde bir nokta seçin.", 40.75, 28.25),
    ],
)
def test_row_rejected_points_have_clear_messages_on_every_card(message, lat, lon):
    for path in ("/api/terrain", "/api/solar", "/api/imagery"):
        response = client.get(path, params={"lat": lat, "lon": lon})
        assert response.status_code == 400
        assert response.json() == {"error_code": "not_in_turkey", "message": message}


# Network rows -------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fresh_cache(tmp_path_factory):
    """Caches nobody has filled, the DEM windows included: the first query below is a real first query."""
    root = tmp_path_factory.mktemp("acceptance-cache")
    original_cache_dir = config.CACHE_DIR
    config.CACHE_DIR = root  # terrain keeps its DEM windows under config.CACHE_DIR / "dem"
    cache.configure(root=root)
    yield
    config.CACHE_DIR = original_cache_dir
    cache.configure()


def _point(lat, lon):
    """What the front end does: the location check first, then terrain, solar and imagery date in parallel."""
    location = geocode.location(lat, lon)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {
            "terrain": pool.submit(terrain.terrain, lat, lon),
            "solar": pool.submit(solar.solar, lat, lon),
            "imagery": pool.submit(imagery.imagery, lat, lon),
        }
        return {"location": location, **{name: job.result() for name, job in jobs.items()}}


@pytest.fixture(scope="module")
def results(fresh_cache):
    started = time.perf_counter()
    harran = _point(*HARRAN)
    first = time.perf_counter() - started
    started = time.perf_counter()
    _point(*HARRAN)
    cached = time.perf_counter() - started
    return {
        "harran": harran,
        "rize": _point(*RIZE),
        "erciyes_north": _point(*ERCIYES_NORTH),
        "erciyes_south": _point(*ERCIYES_SOUTH),
        "first_seconds": first,
        "cached_seconds": cached,
    }


@pytest.mark.network
def test_row_harran(results):
    r = results["harran"]
    assert r["location"]["status"] == "ok"
    assert r["terrain"]["area_mean"]["slope_deg"] < 3
    assert r["solar"]["annual"]["ghi"] > GEPA_TURKEY_MEAN_GHI * CLEARLY


@pytest.mark.network
def test_row_rize(results):
    assert results["rize"]["location"]["status"] == "ok"
    assert results["rize"]["solar"]["annual"]["ghi"] * CLEARLY < results["harran"]["solar"]["annual"]["ghi"]


@pytest.mark.network
def test_row_erciyes_north(results):
    t = results["erciyes_north"]["terrain"]
    assert t["slope_deg"] > 10
    assert t["area_mean"]["aspect_label"] in ("Kuzey", "Kuzeydoğu", "Kuzeybatı")


@pytest.mark.network
def test_row_erciyes_south(results):
    area = results["erciyes_south"]["terrain"]["area_mean"]  # Decision 8: the condition is on the area mean
    assert area["slope_deg"] > 10
    assert area["aspect_label"] in ("Güney", "Güneydoğu", "Güneybatı")


@pytest.mark.network
@pytest.mark.parametrize("name", ["harran", "rize", "erciyes_north", "erciyes_south"])
def test_row_every_valid_point_monthly_shape_and_completeness(results, name):
    s = results[name]["solar"]
    months = [m for m in s["monthly"] if not m["missing"]]
    highest = max(months, key=lambda m: m["ghi"])["month"]
    lowest = min(months, key=lambda m: m["ghi"])["month"]
    assert int(highest[5:]) in (6, 7, 8)  # summer: every 12 consecutive full months contain June to August
    assert int(lowest[5:]) in (12, 1)
    assert s["completeness_pct"] >= config.SOLAR_MIN_COMPLETENESS_PCT


@pytest.mark.network
def test_row_harran_elevation_matches_open_meteo(results):
    response = http_client.get(
        config.OPEN_METEO_ELEVATION_URL, source="open-meteo-elevation", params={"latitude": HARRAN[0], "longitude": HARRAN[1]}
    )
    open_meteo = response.json()["elevation"][0]
    assert abs(results["harran"]["terrain"]["elevation_m"] - open_meteo) <= 30


@pytest.mark.network
def test_row_kizilay_search(fresh_cache):
    candidates = client.get("/api/geocode", params={"q": "Kızılay, Ankara"}).json()["candidates"]
    assert any(abs(c["lat"] - 39.92) < 0.02 and abs(c["lon"] - 32.85) < 0.02 for c in candidates)


@pytest.mark.network
def test_row_performance(results):
    assert results["first_seconds"] < 10
    assert results["cached_seconds"] < 1
