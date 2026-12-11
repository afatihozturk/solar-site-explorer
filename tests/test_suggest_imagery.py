import httpx
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, http_client, imagery, suggest
from backend.main import app

client = TestClient(app)


def feature(name, lon, lat, osm_key="place", city=None, state="Ankara", countrycode="TR", **extra):
    props = {"name": name, "osm_key": osm_key, "state": state, "countrycode": countrycode, **extra}
    if city:
        props["city"] = city
    return {"type": "Feature", "properties": props, "geometry": {"type": "Point", "coordinates": [lon, lat]}}


# Shape of Photon's real answer for "polatl" (7 Nov 2026).
POLATL = {
    "type": "FeatureCollection",
    "features": [
        feature("Polatlı", 32.1436995, 39.5852226),  # the town (boundary relation), no city
        feature("Polatlı", 32.1417303, 39.58567, osm_key="railway", city="Polatlı", street="Turan Caddesi"),
        feature("Polatlı", 32.1421925, 39.5849888, osm_key="leisure", city="Polatlı"),
        feature("Polatlı", 40.4257759, 40.3218729, city="Bayburt", state="Bayburt"),
        feature("Polatlı", 34.1211968, 39.6062005, city="Akçakent", state="Kırşehir"),
        feature("Polat", 23.7, 37.9, countrycode="GR", state="Attica"),  # outside Turkey: dropped
    ],
}


@pytest.fixture
def photon(tmp_path):
    cache.configure(root=tmp_path)
    now = [1000.0]
    suggest.set_clock(lambda: now[0])
    original_limiter = suggest.photon_limiter
    suggest.photon_limiter = suggest.geocode.RateLimiter(0.0)
    behaviour = {"status": 200, "body": POLATL}
    calls = []

    def handler(request):
        calls.append(request)
        if behaviour["status"] != 200:
            return httpx.Response(behaviour["status"], request=request)
        return httpx.Response(200, json=behaviour["body"], request=request)

    # The app's own client factory, so the real User-Agent header is sent.
    http_client.set_client(http_client._new_client(httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield calls, behaviour, now
    http_client.set_client(None)
    suggest.photon_limiter = original_limiter
    suggest.set_clock(None)
    cache.configure()


def test_suggestions_are_merged_named_and_limited_to_turkey(photon):
    calls, _, _ = photon
    body = client.get("/api/suggest", params={"q": "polatl"}).json()
    assert body == {
        "suggestions": [
            {"name": "Polatlı, Ankara", "lat": 39.5852226, "lon": 32.1436995, "kind": "address"},
            {"name": "Polatlı, Bayburt", "lat": 40.3218729, "lon": 40.4257759, "kind": "address"},
            {"name": "Polatlı, Akçakent, Kırşehir", "lat": 39.6062005, "lon": 34.1211968, "kind": "address"},
        ]
    }
    params = calls[0].url.params
    assert calls[0].url.path == "/api/"
    assert (params["q"], params["limit"], params["bbox"]) == ("polatl", "10", "25.6,35.8,44.9,42.2")
    assert calls[0].headers["User-Agent"] == config.DEFAULT_USER_AGENT  # no e-mail address to Photon


@pytest.mark.parametrize("q", ["", "po", "39.92", "39,92 32,85", "x" * 201])
def test_short_coordinate_or_long_input_makes_no_call(photon, q):
    calls, _, _ = photon
    assert client.get("/api/suggest", params={"q": q}).json() == {"suggestions": []}
    assert calls == []


def test_suggestions_are_cached_with_turkish_case_rules(photon):
    calls, _, _ = photon
    for q in ["Polatl", "POLATL", "  polatl "]:
        assert len(client.get("/api/suggest", params={"q": q}).json()["suggestions"]) == 3
    assert len(calls) == 1


def test_failure_gives_message_and_pauses_photon(photon):
    calls, behaviour, now = photon
    behaviour["status"] = 503
    response = client.get("/api/suggest", params={"q": "harran"})
    assert response.status_code == 503
    assert response.json() == {"error_code": "suggest_unavailable", "message": "Öneriler şu an alınamıyor. Enter ile arayabilirsiniz."}
    attempts = len(calls)
    behaviour["status"] = 200
    assert client.get("/api/suggest", params={"q": "harra"}).status_code == 503  # paused: no call
    assert len(calls) == attempts
    now[0] += config.PHOTON_PAUSE_AFTER_FAILURE_SECONDS + 1
    assert client.get("/api/suggest", params={"q": "harra"}).status_code == 200


@pytest.mark.parametrize("body", [["not", "a", "dict"], {"features": "nope"}, {"features": [{"geometry": None}]}])
def test_odd_bodies_never_give_500(photon, body):
    _, behaviour, _ = photon
    behaviour["body"] = body
    response = client.get("/api/suggest", params={"q": "polatl"})
    assert response.status_code in (200, 503)


def test_switched_off_without_base_url(photon, monkeypatch):
    calls, _, _ = photon
    monkeypatch.setattr(config, "PHOTON_ENABLED", False)
    assert client.get("/api/suggest", params={"q": "polatl"}).json() == {"suggestions": []}
    assert calls == []


def test_suggestion_name_uses_street_when_nameless():
    props = {"street": "Atatürk Bulvarı", "housenumber": "12", "city": "Çankaya", "state": "Ankara"}
    assert suggest.suggestion_name(props) == "Atatürk Bulvarı 12, Çankaya, Ankara"
    assert suggest.suggestion_name({"name": "Ankara", "city": "Ankara", "state": "Ankara"}) == "Ankara"


# Imagery date ---------------------------------------------------------------------------------

WAYBACK = {
    "1": {"itemTitle": "World Imagery (Wayback 2026-09-24)", "metadataLayerUrl": "https://example.test/Meta_2026_r09/MapServer"},
    "2": {"itemTitle": "World Imagery (Wayback 2026-10-29)", "metadataLayerUrl": "https://example.test/Meta_2026_r10/MapServer"},
    "3": {"itemTitle": "World Imagery (Wayback 2014-02-20)", "metadataLayerUrl": "https://example.test/Meta_2014_r01/MapServer"},
}


def identify_result(layer, date, res, level, desc="Vantor", sensor="LG03"):
    return {"layerId": layer, "attributes": {"SRC_DATE": date, "SRC_RES": res, "MaxMapLevel": level, "NICE_DESC": desc, "SRC_DESC": sensor}}


# Shape of the real identify answer for Harran (7 Nov 2026), trimmed.
IDENTIFY = {
    "results": [
        identify_result(5, "20250716", "0.34", "18"),
        identify_result(12, "Null", "15", "11", desc="Earthstar Geographics", sensor="TerraColor NextGen"),
    ]
}


@pytest.fixture
def esri(tmp_path, monkeypatch):
    cache.configure(root=tmp_path)
    monkeypatch.setattr(config, "ESRI_API_KEY", "fake-key-for-tests")
    answers = {"wayback": WAYBACK, "identify": IDENTIFY}
    calls = []

    def handler(request):
        calls.append(request)
        kind = "wayback" if "waybackconfig" in request.url.path else "identify"
        answer = answers[kind]
        if isinstance(answer, int):
            return httpx.Response(answer, request=request)
        return httpx.Response(200, json=answer, request=request)

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield answers, calls
    http_client.set_client(None)
    cache.configure()


def test_imagery_date_from_newest_release(esri):
    _, calls = esri
    body = client.get("/api/imagery", params={"lat": 36.95, "lon": 38.95}).json()
    assert body == {
        "provider": "esri", "release": "2026-10-29", "date": "2025-07-16",
        "source": "Vantor", "sensor": "LG03", "resolution_m": 0.34,
    }
    identify = calls[1]
    assert identify.url.host == "example.test" and identify.url.path == "/Meta_2026_r10/MapServer/identify"
    assert identify.url.params["geometry"] == "38.95,36.95" and identify.url.params["sr"] == "4326"
    assert "token" not in identify.url.params  # the metadata service needs no key


def test_imagery_date_is_cached_and_release_read_once_a_day(esri):
    _, calls = esri
    client.get("/api/imagery", params={"lat": 36.95, "lon": 38.95})
    client.get("/api/imagery", params={"lat": 36.95, "lon": 38.95})
    client.get("/api/imagery", params={"lat": 39.58, "lon": 32.14})
    assert [("wayback" if "waybackconfig" in c.url.path else "identify") for c in calls] == ["wayback", "identify", "identify"]


def test_most_detailed_dated_source_wins():
    results = [
        identify_result(12, "Null", "15", "11"),
        identify_result(8, "20200101", "1.2", "15", desc="Older"),
        identify_result(4, "20230505", "0.3", "19", desc="Detailed"),
    ]
    assert imagery.pick_source(results)["source"] == "Detailed"
    assert imagery.pick_source([identify_result(12, "Null", "15", "11")]) is None


def test_point_without_dated_imagery(esri):
    answers, _ = esri
    answers["identify"] = {"results": [identify_result(12, "Null", "15", "11")]}
    body = client.get("/api/imagery", params={"lat": 36.95, "lon": 38.95}).json()
    assert body == {"provider": "esri", "release": "2026-10-29", "date": None}


@pytest.mark.parametrize("kind, answer", [("wayback", 500), ("identify", 500), ("identify", {"error": {"code": 400}})])
def test_imagery_failures_give_a_message(esri, kind, answer):
    answers, _ = esri
    answers[kind] = answer
    response = client.get("/api/imagery", params={"lat": 36.95, "lon": 38.95})
    assert response.status_code == 503
    assert response.json() == {"error_code": "imagery_unavailable", "message": "Görüntü tarihi şu an alınamıyor."}


def test_eox_basemap_reports_the_layer_year(esri, monkeypatch):
    _, calls = esri
    monkeypatch.setattr(config, "ESRI_API_KEY", "")
    body = client.get("/api/imagery", params={"lat": 36.95, "lon": 38.95}).json()
    assert body == {"provider": "eox", "year": 2025, "source": "Sentinel-2", "resolution_m": 10.0}
    assert calls == []


def test_imagery_outside_turkey_rejected(esri):
    _, calls = esri
    response = client.get("/api/imagery", params={"lat": 37.98, "lon": 23.73})
    assert response.status_code == 400 and response.json()["error_code"] == "not_in_turkey"
    assert calls == []
