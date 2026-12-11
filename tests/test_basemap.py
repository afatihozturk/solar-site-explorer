import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import basemap, config, http_client
from backend.main import app

FAKE_KEY = "FAKE-test-key-1234567890"
client = TestClient(app)


@pytest.fixture
def with_key(monkeypatch):
    monkeypatch.setattr(config, "ESRI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(config, "SECRET_VALUES", [FAKE_KEY])


@pytest.fixture
def without_key(monkeypatch):
    monkeypatch.setattr(config, "ESRI_API_KEY", "")
    monkeypatch.setattr(config, "SECRET_VALUES", [])


@pytest.fixture
def fake_esri():
    """Mock the upstream tile service and record the requests it receives."""
    seen = []

    def install(response_factory):
        def handler(request):
            seen.append(request)
            return response_factory(request)

        http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
        return seen

    yield install
    http_client.set_client(None)


def jpeg(request):
    return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg", "cache-control": "max-age=86400"})


def test_basemap_is_esri_with_key_and_never_exposes_it(with_key):
    response = client.get("/api/basemap")
    body = response.json()
    assert body["provider"] == "esri"
    assert body["tiles"] == ["/api/tiles/esri/{z}/{y}/{x}"]
    assert "Powered by" in body["attribution"] and config.ESRI_IMAGERY_COPYRIGHT in body["attribution"]
    assert FAKE_KEY not in response.text


def test_basemap_falls_back_to_eox_without_key(without_key):
    body = client.get("/api/basemap").json()
    assert body["provider"] == "eox"
    assert "s2cloudless-2025_3857" in body["tiles"][0]
    assert "EOxCloudless" in body["attribution"]


def test_tile_proxy_sends_key_as_token_and_passes_image_through(with_key, fake_esri):
    seen = fake_esri(jpeg)
    response = client.get("/api/tiles/esri/12/1594/2491")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "max-age=86400"
    assert response.content == b"\xff\xd8jpeg"
    request = seen[0]
    assert request.url.path.endswith("/World_Imagery/MapServer/tile/12/1594/2491")  # z/y/x order
    assert request.url.params["token"] == FAKE_KEY


def test_key_never_appears_in_logs(with_key, fake_esri, caplog):
    fake_esri(jpeg)
    with caplog.at_level(logging.DEBUG):
        client.get("/api/tiles/esri/12/1594/2491")
    assert caplog.records, "the proxied request should be logged"
    assert FAKE_KEY not in caplog.text
    assert "token=***" in caplog.text


def test_arcgis_error_with_http_200_becomes_502_without_leaking_key(with_key, fake_esri, caplog):
    fake_esri(lambda r: httpx.Response(200, json={"error": {"code": 498, "message": f"Invalid token {FAKE_KEY}"}}))
    with caplog.at_level(logging.DEBUG):
        response = client.get("/api/tiles/esri/12/1594/2491")
    assert response.status_code == 502
    assert response.json() == {"error_code": "basemap_unavailable", "message": basemap.MSG_TILE_UNAVAILABLE}
    assert FAKE_KEY not in response.text and FAKE_KEY not in caplog.text


@pytest.mark.parametrize("path", ["/api/tiles/esri/20/0/0", "/api/tiles/esri/3/8/0", "/api/tiles/esri/3/0/-1"])
def test_invalid_tile_addresses_are_rejected(with_key, path):
    response = client.get(path)
    assert response.status_code == 400
    assert response.json()["error_code"] == "invalid_tile"


def test_tile_proxy_is_off_without_key(without_key):
    response = client.get("/api/tiles/esri/12/1594/2491")
    assert response.status_code == 404
    assert response.json()["error_code"] == "basemap_not_configured"


def test_redact_masks_token_query_and_secrets(with_key):
    text = f"https://x.test/tile?token=abc123&f=json and {FAKE_KEY}"
    assert http_client.redact(text) == "https://x.test/tile?token=***&f=json and ***"
