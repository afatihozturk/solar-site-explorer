import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, geocode, http_client
from backend.main import app

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "nominatim" / "search_kizilay_ankara.json").read_text("utf-8"))
client = TestClient(app)


@pytest.fixture
def nominatim(tmp_path, monkeypatch):
    """Offline Nominatim search: replays the recorded Kızılay answer, records requests."""
    now = [1_000_000.0]
    cache.configure(root=tmp_path, clock=lambda: now[0])
    monkeypatch.setattr(config, "CONTACT_EMAIL", "test@example.org")
    monkeypatch.setattr(config, "NOMINATIM_ENABLED", True)
    monkeypatch.setattr(geocode, "nominatim_limiter", geocode.RateLimiter(0.0))
    calls = []
    behaviour = {"handler": None}

    def default(request):
        q = request.url.params["q"].casefold()
        body = FIXTURE if "kızılay" in q or "kizilay" in q else []
        return httpx.Response(200, json=body, request=request)

    def handler(request):
        calls.append(request)
        return (behaviour["handler"] or default)(request)

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield calls, behaviour, now
    http_client.set_client(None)
    cache.configure()


def test_candidates_from_recorded_answer(nominatim):
    calls, _, _ = nominatim
    response = client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    assert response.status_code == 200
    # The two recorded answers are 300 m apart, so they merge into one row (Decision 19).
    assert response.json() == {
        "candidates": [
            {"name": "Kızılay Mahallesi, Çankaya, Ankara", "lat": 39.9215522, "lon": 32.8517202, "kind": "address"},
        ]
    }
    params = calls[0].url.params
    assert calls[0].url.path == "/search"
    assert (params["q"], params["countrycodes"], params["limit"], params["addressdetails"], params["format"]) == (
        "Kızılay, Ankara", "tr", "10", "1", "jsonv2",
    )
    assert params["accept-language"] == "tr"


def test_candidates_are_in_central_ankara(nominatim):
    # Acceptance row: "Kızılay, Ankara" gives a candidate in central Ankara.
    candidates = client.get("/api/geocode", params={"q": "Kızılay, Ankara"}).json()["candidates"]
    assert any(abs(c["lat"] - 39.92) < 0.02 and abs(c["lon"] - 32.85) < 0.02 for c in candidates)


def test_case_and_spacing_variants_share_one_cached_query(nominatim):
    calls, _, _ = nominatim
    for q in ["Kızılay, Ankara", "  KIZILAY,   ankara ", "kızılay, ANKARA"]:
        assert client.get("/api/geocode", params={"q": q}).status_code == 200
    assert len(calls) == 1
    assert calls[0].url.params["q"] == "Kızılay, Ankara"  # the user's own text goes to Nominatim


def test_no_result_message_and_cached_empty_answer(nominatim):
    calls, _, _ = nominatim
    for _ in range(2):
        response = client.get("/api/geocode", params={"q": "Olmayan Yer 12345 Köyü"})
        assert response.status_code == 404
        assert response.json() == {"error_code": "address_not_found", "message": geocode.MSG_NOT_FOUND}
    assert len(calls) == 1  # empty answers are cached too, so the same query is not repeated


@pytest.mark.parametrize(
    "bad",
    [
        lambda r: httpx.Response(503, request=r),
        lambda r: httpx.Response(200, text="<html>maintenance</html>", request=r),
        lambda r: httpx.Response(302, headers={"Location": str(r.url)}, request=r),
    ],
)
def test_failures_give_a_clear_message_and_back_off_briefly(nominatim, bad):
    calls, behaviour, now = nominatim
    behaviour["handler"] = bad
    response = client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    assert response.status_code == 503
    assert response.json() == {"error_code": "search_unavailable", "message": geocode.MSG_SEARCH_FAILED}
    count = len(calls)
    client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    assert len(calls) == count  # failure remembered for a few minutes
    behaviour["handler"] = None
    now[0] += config.TRANSIENT_FAILURE_CACHE_SECONDS + 1
    assert client.get("/api/geocode", params={"q": "Kızılay, Ankara"}).status_code == 200


def test_service_can_be_switched_off_without_code_change(nominatim, monkeypatch):
    calls, _, _ = nominatim
    monkeypatch.setattr(config, "NOMINATIM_ENABLED", False)
    response = client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    assert response.status_code == 503
    assert response.json()["error_code"] == "search_disabled"
    assert geocode.reverse_geocode(36.95, 38.95)["display_name"] is None
    assert calls == []
    # Coordinates still work while Nominatim is off.
    assert client.get("/api/geocode", params={"q": "36.95, 38.95"}).status_code == 200


def test_too_long_query_is_rejected_before_any_call(nominatim):
    calls, _, _ = nominatim
    response = client.get("/api/geocode", params={"q": "a" * 201})
    assert response.status_code == 400 and response.json()["error_code"] == "query_too_long"
    assert calls == []


def test_concurrent_identical_searches_send_one_query(nominatim):
    calls, behaviour, _ = nominatim

    def slow(request):
        time.sleep(0.2)
        return httpx.Response(200, json=FIXTURE, request=request)

    behaviour["handler"] = slow
    results = []
    threads = [threading.Thread(target=lambda: results.append(geocode.search("Kızılay, Ankara"))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(results) == 4


@pytest.mark.parametrize(
    "item, expected",
    [
        ({"name": "Harran", "address": {"town": "Harran", "province": "Şanlıurfa"}}, "Harran, Şanlıurfa"),
        ({"name": "Ankara", "address": {"city": "Ankara", "province": "Ankara"}}, "Ankara"),
        ({"name": "", "display_name": "Zara, Sivas, Türkiye", "address": {"county": "Zara", "province": "Sivas"}}, "Zara, Sivas"),
    ],
)
def test_candidate_name_drops_repeats(item, expected):
    assert geocode.candidate_name(item) == expected


def test_items_without_coordinates_are_skipped():
    items = [{"name": "A", "address": {}}, {"name": "B", "lat": "x", "lon": "1"}, {"name": "C", "lat": "39", "lon": "32", "address": {}}]
    assert [c["name"] for c in geocode._parse_candidates(items)] == ["C"]


@pytest.mark.network
def test_real_search_kizilay(tmp_path):
    cache.configure(root=tmp_path)
    try:
        response = client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    finally:
        cache.configure()
    assert response.status_code == 200
    assert any(abs(c["lat"] - 39.92) < 0.02 and abs(c["lon"] - 32.85) < 0.02 for c in response.json()["candidates"])


def test_house_number_results_keep_the_street():
    item = {
        "name": "",
        "display_name": "12, Atatürk Bulvarı, Kızılay Mahallesi, Çankaya, Ankara, İç Anadolu Bölgesi, 06420, Türkiye",
        "address": {"house_number": "12", "road": "Atatürk Bulvarı", "suburb": "Kızılay Mahallesi", "town": "Çankaya", "province": "Ankara"},
    }
    assert geocode.candidate_name(item) == "Atatürk Bulvarı 12, Çankaya, Ankara"


def test_unnamed_result_without_road_uses_locality_and_never_a_bare_number():
    item = {"name": "", "display_name": "7, Türkiye", "address": {"village": "Akçakale", "province": "Şanlıurfa"}}
    assert geocode.candidate_name(item) == "Akçakale, Şanlıurfa"
    assert geocode.candidate_name({"name": "", "display_name": "7, Türkiye", "address": {}}) == ""


def test_odd_items_are_skipped_and_never_raise():
    items = [
        "not a dict",
        {"name": 5, "lat": "38", "lon": "31", "address": "x"},  # odd types and no readable name: skipped
        {"name": 5, "lat": "39", "lon": "32", "address": "x", "display_name": "Kızılay, Ankara"},  # odd types, readable
        {"name": "Nan", "lat": "nan", "lon": "32"},
        {"name": "Far", "lat": "95", "lon": "32"},
    ]
    candidates = geocode._parse_candidates(items)
    assert [(c["lat"], c["lon"]) for c in candidates] == [(39.0, 32.0)]


def test_unparseable_answer_becomes_search_unavailable(nominatim, monkeypatch):
    calls, behaviour, _ = nominatim
    behaviour["handler"] = lambda r: httpx.Response(200, json=[{"lat": "39", "lon": "32"}], request=r)
    monkeypatch.setattr(geocode, "_parse_candidates", lambda body: (_ for _ in ()).throw(RuntimeError("boom")))
    response = client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    assert response.status_code == 503 and response.json()["error_code"] == "search_unavailable"
    client.get("/api/geocode", params={"q": "Kızılay, Ankara"})
    assert len(calls) == 1  # the failure is cached briefly, the query is not repeated


def test_five_digit_postal_code_goes_to_address_search(nominatim):
    calls, behaviour, _ = nominatim
    behaviour["handler"] = lambda r: httpx.Response(200, json=FIXTURE, request=r)
    response = client.get("/api/geocode", params={"q": " 06420 "})
    assert response.status_code == 200
    assert calls[0].url.params["q"] == "06420"


@pytest.mark.parametrize("q", ["0642", "064201", "06420,1", "06.420"])
def test_other_numeric_input_keeps_the_format_message(nominatim, q):
    calls, _, _ = nominatim
    response = client.get("/api/geocode", params={"q": q})
    assert response.status_code == 400
    assert response.json()["error_code"] == "invalid_coordinate_format"
    assert calls == []


# Merging candidates that point at the same place (Decision 19) ------------------------------------


def _item(name, lat, lon, category, district="Polatlı", province="Ankara"):
    return {
        "name": name, "lat": str(lat), "lon": str(lon), "category": category,
        "address": {"town": district, "province": province},
    }


def test_station_park_and_district_merge_into_the_district():
    # The shape of Nominatim's real answer for "polatlı" (7 Nov 2026): station, boundary, park, two villages.
    body = [
        _item("Polatlı", 39.58567, 32.1417303, "railway"),
        _item("Polatlı", 39.5852226, 32.1436995, "boundary"),
        _item("Polatlı", 39.5849888, 32.1421925, "leisure"),
        {"name": "Polatlı", "lat": "40.3218729", "lon": "40.4257759", "category": "place",
         "address": {"town": "Bayburt Merkez", "province": "Bayburt"}},
        {"name": "Polatlı", "lat": "39.6062005", "lon": "34.1211968", "category": "place",
         "address": {"town": "Akçakent", "province": "Kırşehir"}},
    ]
    result = geocode._parse_candidates(body)
    assert [c["name"] for c in result] == ["Polatlı, Ankara", "Polatlı, Bayburt Merkez, Bayburt", "Polatlı, Akçakent, Kırşehir"]
    assert (result[0]["lat"], result[0]["lon"]) == (39.5852226, 32.1436995)  # the boundary's point wins
    assert all(set(c) == {"name", "lat", "lon", "kind"} for c in result)


def test_same_name_merges_up_to_five_km_any_name_up_to_one_km():
    def c(name, lat, lon, priority=1):
        return {"name": name, "lat": lat, "lon": lon, "kind": "address", "priority": priority}

    # 0.02 deg of latitude is about 2.2 km: merged only when the names match.
    assert len(geocode.dedupe_candidates([c("A, X", 39.90, 32.0), c("A, X", 39.92, 32.0)], 5)) == 1
    assert len(geocode.dedupe_candidates([c("A, X", 39.90, 32.0), c("B, X", 39.92, 32.0)], 5)) == 2
    # 0.005 deg is about 0.56 km: merged whatever the names.
    assert len(geocode.dedupe_candidates([c("A, X", 39.90, 32.0), c("B, X", 39.905, 32.0)], 5)) == 1
    # 0.06 deg is about 6.7 km: kept apart even with the same name.
    assert len(geocode.dedupe_candidates([c("A, X", 39.90, 32.0), c("A, X", 39.96, 32.0)], 5)) == 2


def test_merge_keeps_position_and_limit_applies_after_merging():
    items = [
        {"name": f"P{i}", "lat": 36.0 + i, "lon": 30.0, "kind": "address", "priority": 1} for i in range(4)
    ] + [{"name": "P0", "lat": 36.001, "lon": 30.0, "kind": "address", "priority": 0}] + [
        {"name": f"Q{i}", "lat": 41.0, "lon": 26.0 + i, "kind": "address", "priority": 1} for i in range(4)
    ]
    result = geocode.dedupe_candidates(items, 5)
    assert [r["name"] for r in result] == ["P0", "P1", "P2", "P3", "Q0"]
    assert result[0]["lat"] == 36.001  # the place-like duplicate replaced the first one in place


def test_old_cache_entries_are_not_reused(nominatim, tmp_path):
    calls, _, _ = nominatim
    cache.set("nominatim_search", cache.normalize_text_key("Kızılay, Ankara"), [{"name": "old", "lat": 1, "lon": 1, "kind": "address"}])
    candidates = client.get("/api/geocode", params={"q": "Kızılay, Ankara"}).json()["candidates"]
    assert candidates[0]["name"] != "old" and len(calls) == 1


def test_nearby_place_with_another_name_does_not_replace_a_better_ranked_result():
    # Photon for "bilk" (7 Nov 2026): the university first, a dormitory quarter 0.8 km away later.
    items = [
        {"name": "Bilkent Üniversitesi, Ankara", "lat": 39.870469, "lon": 32.7539193, "kind": "address", "priority": 1},
        {"name": "Bilkent Yurtlar, Çankaya, Ankara", "lat": 39.8643519, "lon": 32.7482965, "kind": "address", "priority": 0},
    ]
    result = geocode.dedupe_candidates(items, 5)
    assert [r["name"] for r in result] == ["Bilkent Üniversitesi, Ankara"]
    assert result[0]["lat"] == 39.870469
