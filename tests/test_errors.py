"""Every endpoint answers failures of its sources in the shared format, with a Turkish message, never a bare 500.

Failure modes: timeout, no network, and 429 / 5xx that last through all retries.
"""

from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, geocode, http_client, solar, suggest, terrain
from backend.main import app

client = TestClient(app)

HARRAN = {"lat": 36.95, "lon": 38.95}

# (request, expected status, error code, message). Location is the exception: a name it cannot fetch
# is left empty and the check itself still answers (M1b), so it is tested separately below.
CASES = {
    "search": (
        ("/api/geocode", {"q": "Kızılay, Ankara"}), 503, "search_unavailable",
        "Adres araması şu an yapılamıyor. Birkaç dakika sonra tekrar deneyin.",
    ),
    "solar": (
        ("/api/solar", HARRAN), 503, "solar_unavailable",
        "Güneş verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin.",
    ),
    "solar_csv": (
        ("/api/solar.csv", HARRAN), 503, "solar_unavailable",
        "Güneş verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin.",
    ),
    "suggest": (
        ("/api/suggest", {"q": "harran"}), 503, "suggest_unavailable",
        "Öneriler şu an alınamıyor. Enter ile arayabilirsiniz.",
    ),
    "imagery": (
        ("/api/imagery", HARRAN), 503, "imagery_unavailable", "Görüntü tarihi şu an alınamıyor.",
    ),
    "esri_tile": (
        ("/api/tiles/esri/12/1594/2491", {}), 502, "basemap_unavailable",
        "Esri uydu görüntüsü şu an alınamıyor. Sokak haritasına geçebilir ya da biraz sonra tekrar deneyebilirsiniz.",
    ),
}


@pytest.fixture
def broken_network(tmp_path, monkeypatch):
    """Every external call fails in the chosen way; counts the attempts."""
    cache.configure(root=tmp_path)
    monkeypatch.setattr(config, "CONTACT_EMAIL", "test@example.org")
    monkeypatch.setattr(config, "ESRI_API_KEY", "fake-key-for-tests")
    monkeypatch.setattr(geocode, "nominatim_limiter", geocode.RateLimiter(0.0))
    monkeypatch.setattr(suggest, "photon_limiter", geocode.RateLimiter(0.0))
    suggest.set_clock(None)
    solar.set_today(lambda: date(2026, 11, 7))
    mode = {"kind": "timeout"}
    attempts = []

    def handler(request):
        attempts.append(request.url.host)
        if mode["kind"] == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if mode["kind"] == "offline":
            raise httpx.ConnectError("no network", request=request)
        return httpx.Response(mode["kind"], request=request)  # an HTTP status

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield mode, attempts
    http_client.set_client(None)
    solar.set_today(None)
    suggest.set_clock(None)
    cache.configure()


@pytest.mark.parametrize("kind", ["timeout", "offline", 429, 500, 503])
@pytest.mark.parametrize("case", sorted(CASES))
def test_source_failures_give_the_shared_error(broken_network, case, kind):
    mode, attempts = broken_network
    mode["kind"] = kind
    (path, params), status, code, message = CASES[case]
    response = client.get(path, params=params)
    assert response.status_code == status
    assert response.json() == {"error_code": code, "message": message}
    # Every source that was asked got exactly three attempts (timeouts, network errors, 429 and 5xx are retried).
    assert attempts, "the source was asked"
    assert {attempts.count(host) for host in set(attempts)} == {config.HTTP_MAX_ATTEMPTS}


@pytest.mark.parametrize("kind", [429, 500, 502, 503, 504])
def test_retries_three_times_on_429_and_5xx(broken_network, kind):
    mode, attempts = broken_network
    mode["kind"] = kind
    client.get("/api/suggest", params={"q": "harran"})
    assert attempts.count("photon.komoot.io") == config.HTTP_MAX_ATTEMPTS


@pytest.mark.parametrize("kind", ["timeout", "offline", 503])
def test_location_still_answers_without_a_place_name(broken_network, kind):
    mode, _ = broken_network
    mode["kind"] = kind
    response = client.get("/api/location", params=HARRAN)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["display_name"] is None


@pytest.mark.parametrize("kind", ["timeout", "offline", 503])
def test_era5_failure_alone_keeps_the_solar_card(broken_network, monkeypatch, kind):
    """Only ERA5 down: irradiance stays, temperature is empty (Decision 15)."""
    mode, _ = broken_network
    mode["kind"] = kind
    real_handler_client = http_client.get_client()
    period = solar.last_full_months(date(2026, 11, 7))
    hours = period.hours()
    body = {
        "latitude": 36.95, "longitude": 38.95, "utc_offset_seconds": 10800,
        "hourly": {
            "time": hours,
            "shortwave_radiation": [0.0] * len(hours),
            "diffuse_radiation": [0.0] * len(hours),
            "direct_normal_irradiance": [0.0] * len(hours),
        },
    }

    def handler(request):
        if request.url.host == "satellite-api.open-meteo.com":
            return httpx.Response(200, json=body, request=request)
        return real_handler_client._transport.handle_request(request)

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    response = client.get("/api/solar", params=HARRAN)
    assert response.status_code == 200
    assert "era5_unavailable" in [w["code"] for w in response.json()["warnings"]]


def test_dem_read_failure_gives_terrain_message(broken_network, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("HTTP response code: 503")  # what GDAL raises when the bucket fails

    monkeypatch.setattr(terrain, "_read_from_source", fail)
    response = client.get("/api/terrain", params={"lat": 38.123, "lon": 35.456})  # a window not in any cache
    assert response.status_code == 503
    assert response.json() == {
        "error_code": "terrain_unavailable",
        "message": "Arazi verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin.",
    }


def test_unexpected_error_still_uses_the_shared_format(monkeypatch, caplog):
    secret = "SUPERSECRET123"
    monkeypatch.setattr(config, "SECRET_VALUES", [secret])

    def boom(_lat, _lon):
        raise RuntimeError(f"something nobody planned for, url ...?token={secret}&x=1 key {secret}")

    monkeypatch.setattr(terrain, "terrain", boom)
    # The default client re-raises anything that escapes the app: the error must end inside it.
    response = client.get("/api/terrain", params=HARRAN)
    assert response.status_code == 500
    assert response.json() == {"error_code": "internal_error", "message": "İstek işlenemedi. Birkaç dakika sonra tekrar deneyin."}
    assert "nobody planned" not in response.text
    logged = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    assert "nobody planned" in logged and secret not in logged  # logged once, redacted


def test_handled_errors_are_not_turned_into_internal_errors():
    assert client.get("/api/nope").json()["error_code"] == "not_found"
    assert client.get("/api/terrain", params={"lat": 37.98, "lon": 23.73}).json()["error_code"] == "not_in_turkey"


@pytest.mark.parametrize(
    "path, params",
    [
        ("/api/terrain", {"lat": "abc", "lon": 38.95}),
        ("/api/solar", {"lat": 36.95}),
        ("/api/imagery", {"lat": "nan", "lon": "nan"}),
        ("/api/terrain", {"lat": 95, "lon": 38.95}),
    ],
)
def test_invalid_input_is_a_clear_400_or_422(path, params):
    response = client.get(path, params=params)
    assert response.status_code in (400, 422)
    assert set(response.json()) == {"error_code", "message"}


def test_front_end_files_revalidate_on_every_load():
    response = client.get("/style.css")
    assert response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]
    assert client.get("/style.css", headers={"If-None-Match": etag}).status_code == 304
    assert client.get("/", headers={}).headers["cache-control"] == "no-cache"
