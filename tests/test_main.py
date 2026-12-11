from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)


def test_index_is_served():
    response = client.get("/")
    assert response.status_code == 200
    assert "GridLens" in response.text
    assert 'lang="tr"' in response.text


def test_module_script_has_javascript_mime_type():
    response = client.get("/app.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")


def test_unknown_api_path_uses_common_error_shape():
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert set(body) == {"error_code", "message"}
    assert body["error_code"] == "not_found"
