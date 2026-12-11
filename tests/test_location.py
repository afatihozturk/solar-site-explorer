import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, geocode, http_client
from backend.main import app

FIXTURES = Path(__file__).parent / "fixtures" / "nominatim"
# Saved real Nominatim jsonv2 answers (6 Nov 2026), keyed by the rounded query coordinates.
RECORDED = {
    ("36.950", "38.950"): "reverse_harran.json",
    ("41.020", "40.520"): "reverse_rize.json",
    ("38.560", "35.447"): "reverse_erciyes_north.json",
    ("39.920", "32.850"): "reverse_ankara_kizilay.json",
    ("40.750", "28.250"): "reverse_marmara_sea.json",
}

client = TestClient(app)


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def nominatim(tmp_path, monkeypatch):
    """Offline Nominatim: replays recorded answers, counts calls, no real waiting."""
    cache.configure(root=tmp_path)
    monkeypatch.setattr(config, "CONTACT_EMAIL", "test@example.org")
    monkeypatch.setattr(geocode, "nominatim_limiter", geocode.RateLimiter(0.0))
    calls = []
    behaviour = {"status": 200}

    def handler(request):
        calls.append(request)
        if behaviour["status"] != 200:
            return httpx.Response(behaviour["status"], request=request)
        key = (request.url.params["lat"], request.url.params["lon"])
        body = load(RECORDED[key]) if key in RECORDED else {"error": "Unable to geocode"}
        return httpx.Response(200, json=body, request=request)

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield calls, behaviour
    http_client.set_client(None)
    cache.configure()


@pytest.mark.parametrize(
    "fixture, expected",
    [
        ("reverse_harran.json", ("Harran", "Şanlıurfa", "Harran, Şanlıurfa")),  # district in town
        ("reverse_rize.json", ("Rize Merkez", "Rize", "Rize Merkez, Rize")),  # district in city
        ("reverse_erciyes_north.json", ("Hacılar", "Kayseri", "Hacılar, Kayseri")),
        ("reverse_ankara_kizilay.json", ("Çankaya", "Ankara", "Çankaya, Ankara")),  # city == province is skipped
        ("reverse_marmara_sea.json", (None, "Balıkesir", "Balıkesir")),  # province only
    ],
)
def test_place_names_from_recorded_answers(fixture, expected):
    names = geocode.place_names(load(fixture)["address"])
    assert (names["district"], names["province"], names["display_name"]) == expected


def test_place_names_county_fallback_and_empty():
    assert geocode.place_names({"province": "Sivas", "county": "Zara"})["display_name"] == "Zara, Sivas"
    assert geocode.place_names({})["display_name"] is None


def test_location_ok_with_name(nominatim):
    calls, _ = nominatim
    response = client.get("/api/location", params={"lat": 36.95, "lon": 38.95})
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "swap_suggested": False,
        "lat": 36.95,
        "lon": 38.95,
        "display_name": "Harran, Şanlıurfa",
        "province": "Şanlıurfa",
        "district": "Harran",
    }
    request = calls[0]
    assert request.url.params["zoom"] == "10" and request.url.params["accept-language"] == "tr"
    assert request.headers["User-Agent"] == config.NOMINATIM_USER_AGENT
    assert request.headers["User-Agent"].startswith("gridlens-solar-demo/0.1 (")


@pytest.mark.parametrize(
    "lat, lon, status, swap",
    [(37.98, 23.73, "outside_turkey", False), (40.75, 28.25, "sea", False), (32.85, 39.92, "outside_turkey", True)],
)
def test_rejected_points_never_call_nominatim(nominatim, lat, lon, status, swap):
    calls, _ = nominatim
    body = client.get("/api/location", params={"lat": lat, "lon": lon}).json()
    assert (body["status"], body["swap_suggested"], body["display_name"]) == (status, swap, None)
    assert calls == []  # the sea point would come back as "Balıkesir" if we asked


def test_reverse_is_cached_per_100_m(nominatim):
    calls, _ = nominatim
    first = client.get("/api/location", params={"lat": 36.95, "lon": 38.95}).json()
    second = client.get("/api/location", params={"lat": 36.9502, "lon": 38.9498}).json()  # same 0.001 deg cell
    assert len(calls) == 1
    assert first["display_name"] == second["display_name"] == "Harran, Şanlıurfa"
    assert second["lat"] == 36.9502  # the user's coordinate is kept, not Nominatim's


def test_unable_to_geocode_is_cached_too(nominatim):
    calls, _ = nominatim
    for _ in range(2):
        body = client.get("/api/location", params={"lat": 37.5, "lon": 36.0}).json()
        assert body["status"] == "ok" and body["display_name"] is None
    assert len(calls) == 1


def test_server_errors_leave_name_empty_and_back_off(nominatim):
    calls, behaviour = nominatim
    behaviour["status"] = 503
    body = client.get("/api/location", params={"lat": 36.95, "lon": 38.95}).json()
    assert body["status"] == "ok" and body["display_name"] is None
    assert len(calls) == config.HTTP_MAX_ATTEMPTS  # retried, each attempt throttled
    client.get("/api/location", params={"lat": 36.95, "lon": 38.95})
    assert len(calls) == config.HTTP_MAX_ATTEMPTS  # short negative cache: no new calls


def test_no_contact_email_means_no_nominatim_call(nominatim, monkeypatch):
    calls, _ = nominatim
    monkeypatch.setattr(config, "CONTACT_EMAIL", "")
    body = client.get("/api/location", params={"lat": 36.95, "lon": 38.95}).json()
    assert body["status"] == "ok" and body["display_name"] is None and calls == []


@pytest.mark.parametrize("lat, lon", [(95, 30), (39, 200), (-91, 0)])
def test_location_rejects_out_of_range(lat, lon):
    response = client.get("/api/location", params={"lat": lat, "lon": lon})
    assert response.status_code == 400
    assert response.json()["error_code"] == "coordinate_out_of_range"


def test_location_requires_numbers():
    response = client.get("/api/location", params={"lat": "abc", "lon": 30})
    assert response.status_code == 422
    assert response.json()["error_code"] == "invalid_request"


def test_rate_limiter_spaces_calls():
    now, sleeps = [0.0], []

    def sleep(seconds):
        sleeps.append(round(seconds, 3))
        now[0] += seconds

    limiter = geocode.RateLimiter(1.1, clock=lambda: now[0], sleep=sleep)
    limiter.wait()
    limiter.wait()
    now[0] += 0.5
    limiter.wait()
    now[0] += 5
    limiter.wait()
    assert sleeps == [1.1, 0.6]


@pytest.mark.network
def test_real_reverse_geocoding_for_harran(tmp_path):
    cache.configure(root=tmp_path)
    try:
        body = client.get("/api/location", params={"lat": 36.95, "lon": 38.95}).json()
    finally:
        cache.configure()
    assert body["status"] == "ok"
    assert body["display_name"] == "Harran, Şanlıurfa"


# Regression tests from the M1b review --------------------------------------

import threading  # noqa: E402
import time  # noqa: E402


@pytest.fixture
def custom_nominatim(tmp_path, monkeypatch):
    """Offline Nominatim with a caller-supplied handler; returns the list of requests and the cache clock."""
    now = [1_000_000.0]
    cache.configure(root=tmp_path, clock=lambda: now[0])
    monkeypatch.setattr(config, "CONTACT_EMAIL", "test@example.org")
    monkeypatch.setattr(geocode, "nominatim_limiter", geocode.RateLimiter(0.0))
    calls = []

    def install(handler):
        def wrapped(request):
            calls.append(request)
            return handler(request)

        http_client.set_client(httpx.Client(transport=httpx.MockTransport(wrapped)), sleep=lambda _s: None)
        return calls, now

    yield install
    http_client.set_client(None)
    cache.configure()


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(302, headers={"Location": str(r.url)}, request=r),  # redirect loop
        lambda r: httpx.Response(200, json=[], request=r),  # JSON that is not an object
        lambda r: httpx.Response(200, content=b"null", headers={"content-type": "application/json"}, request=r),
        lambda r: httpx.Response(200, text="<html>maintenance</html>", request=r),  # HTML with HTTP 200
    ],
)
def test_odd_answers_never_break_location_and_are_cached_briefly(custom_nominatim, handler):
    calls, now = custom_nominatim(handler)
    response = client.get("/api/location", params={"lat": 36.95, "lon": 38.95})
    assert response.status_code == 200
    assert response.json()["status"] == "ok" and response.json()["display_name"] is None
    count = len(calls)
    client.get("/api/location", params={"lat": 36.95, "lon": 38.95})
    assert len(calls) == count  # short negative cache holds
    now[0] += config.TRANSIENT_FAILURE_CACHE_SECONDS + 1
    client.get("/api/location", params={"lat": 36.95, "lon": 38.95})
    assert len(calls) > count  # ...but expires after minutes, not 30 days


def test_cache_write_failure_does_not_break_location(custom_nominatim, monkeypatch):
    custom_nominatim(lambda r: httpx.Response(200, json=load("reverse_harran.json"), request=r))
    monkeypatch.setattr(cache, "_root", Path("/dev/null/not-a-dir"))
    body = client.get("/api/location", params={"lat": 36.95, "lon": 38.95}).json()
    assert body["display_name"] == "Harran, Şanlıurfa"


def test_concurrent_lookups_of_one_cell_send_one_query(custom_nominatim):
    def slow(request):
        time.sleep(0.2)
        return httpx.Response(200, json=load("reverse_harran.json"), request=request)

    calls, _ = custom_nominatim(slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(geocode.reverse_geocode(36.95, 38.95))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert {r["display_name"] for r in results} == {"Harran, Şanlıurfa"}
