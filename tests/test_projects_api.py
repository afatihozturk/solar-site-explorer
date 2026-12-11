"""Projects, sites and geometry validation over HTTP (V2-4a). Every error keeps V1's shape."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from backend import store
from backend.main import app
from tests.polygons import ANKARA, HARRAN, MARMARA, rect, swapped

client = TestClient(app)


@pytest.fixture
def db(tmp_path):
    previous = store.database_path()
    path = tmp_path / "api.sqlite3"
    store.configure(path=path)
    yield path
    store.configure(path=previous)


def error_of(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error_code", "message"}, body
    assert body["error_code"] == code
    assert body["message"]
    return body["message"]


def new_project(name="Harran ovası", description=""):
    response = client.post("/api/projects", json={"name": name, "description": description})
    assert response.status_code == 201, response.text
    return response.json()


def new_site(project_id, name="Saha 1", geometry=None):
    response = client.post(f"/api/projects/{project_id}/sites", json={"name": name, "geometry": geometry or rect(*HARRAN, 400, 300)})
    assert response.status_code == 201, response.text
    return response.json()


# --- Full flow ------------------------------------------------------------------------------------------


def test_project_and_site_lifecycle(db):
    project = new_project("  Harran ovası  ", "Ön değerlendirme\nikinci satır")
    assert project["name"] == "Harran ovası" and project["site_count"] == 0
    assert project["description"] == "Ön değerlendirme\nikinci satır"
    assert client.get("/api/projects").json() == {"projects": [project]}

    renamed = client.patch(f"/api/projects/{project['id']}", json={"name": "Harran"}).json()
    assert renamed["name"] == "Harran" and renamed["description"] == project["description"]

    site = new_site(project["id"])
    assert site["project_id"] == project["id"] and site["name"] == "Saha 1"
    assert site["area_m2"] == pytest.approx(120_000, rel=1e-4)
    assert site["area_donum"] == pytest.approx(120.0, rel=1e-4)
    assert site["centroid"]["lat"] == pytest.approx(HARRAN[0], abs=1e-6)
    assert site["location"]["kind"] == "centroid"
    assert site["geometry"]["type"] == "Polygon" and site["vertex_count"] == 4 and site["hole_count"] == 0
    assert site["warnings"] == [] and site["boundary"]["inside_turkey_pct"] == 100.0

    detail = client.get(f"/api/projects/{project['id']}").json()
    assert detail["site_count"] == 1 and detail["sites"] == [site]
    assert client.get(f"/api/projects/{project['id']}/sites").json() == {"sites": [site]}
    assert client.get(f"/api/sites/{site['id']}").json() == site

    reshaped = client.patch(f"/api/sites/{site['id']}", json={"geometry": rect(*HARRAN, 500, 300)}).json()
    assert reshaped["area_m2"] == pytest.approx(150_000, rel=1e-4) and reshaped["name"] == "Saha 1"
    renamed_site = client.patch(f"/api/sites/{site['id']}", json={"name": "Kuzey parsel"}).json()
    assert renamed_site["name"] == "Kuzey parsel" and renamed_site["geometry"] == reshaped["geometry"]

    assert client.delete(f"/api/sites/{site['id']}").status_code == 204
    error_of(client.get(f"/api/sites/{site['id']}"), 404, "site_not_found")
    assert client.get(f"/api/projects/{project['id']}").json()["sites"] == []

    new_site(project["id"], "Saha 2")
    assert client.delete(f"/api/projects/{project['id']}").status_code == 204
    error_of(client.get(f"/api/projects/{project['id']}"), 404, "project_not_found")
    assert client.get("/api/projects").json() == {"projects": []}


def test_site_answer_matches_the_geometry_check(db):
    geometry = rect(*HARRAN, 400, 300)
    checked = client.post("/api/geometry/validate", json={"geometry": geometry}).json()
    site = new_site(new_project()["id"], geometry=geometry)
    assert checked.pop("valid") is True
    for key, value in checked.items():
        assert site[key] == value, key


def test_projects_are_listed_newest_change_first(db):
    clock = {"t": datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc)}
    store.configure(path=db, clock=lambda: clock["t"])
    first, second = new_project("Bir"), new_project("İki")
    listed = [p["id"] for p in client.get("/api/projects").json()["projects"]]
    assert listed == [second["id"], first["id"]]  # same second: the newer id first
    clock["t"] += timedelta(seconds=30)
    new_site(first["id"])  # a site change moves its project up
    listed = [p["id"] for p in client.get("/api/projects").json()["projects"]]
    assert listed == [first["id"], second["id"]]


def test_empty_patch_changes_nothing(db):
    project = new_project()
    assert client.patch(f"/api/projects/{project['id']}", json={}).json() == project
    site = new_site(project["id"])
    assert client.patch(f"/api/sites/{site['id']}", json={}).json() == site


# --- Errors ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body, code",
    [
        ({"name": ""}, "invalid_name"),
        ({"name": "   "}, "invalid_name"),
        ({"name": "x" * 121}, "invalid_name"),
        ({"name": "satır\nsonu"}, "invalid_name"),
        ({"name": "Ova", "description": "x" * 2001}, "invalid_description"),
        ({"name": "Ova", "description": "zil\x07"}, "invalid_description"),
    ],
)
def test_invalid_project_fields(db, body, code):
    error_of(client.post("/api/projects", json=body), 400, code)


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"json": {}},  # name missing
        {"json": {"name": 5}},  # not text
        {"json": {"name": "Ova", "colour": "red"}},  # unknown field
        {"content": b"{not json", "headers": {"content-type": "application/json"}},
        {"content": b"name=Ova", "headers": {"content-type": "application/x-www-form-urlencoded"}},
    ],
)
def test_malformed_bodies_use_v1_invalid_request(db, request_kwargs):
    error_of(client.post("/api/projects", **request_kwargs), 422, "invalid_request")


@pytest.mark.parametrize("path", ["/api/projects/abc", "/api/projects/0", "/api/projects/-3", f"/api/projects/{2**70}", "/api/sites/1.5"])
def test_bad_ids_are_invalid_requests(db, path):
    error_of(client.get(path), 422, "invalid_request")


def test_missing_records_are_404(db):
    error_of(client.get("/api/projects/12345"), 404, "project_not_found")
    error_of(client.patch("/api/projects/12345", json={"name": "x"}), 404, "project_not_found")
    error_of(client.delete("/api/projects/12345"), 404, "project_not_found")
    error_of(client.get("/api/projects/12345/sites"), 404, "project_not_found")
    error_of(client.get("/api/sites/12345"), 404, "site_not_found")
    error_of(client.patch("/api/sites/12345", json={"name": "x"}), 404, "site_not_found")
    error_of(client.patch("/api/sites/12345", json={"name": ""}), 404, "site_not_found")  # 404 before field checks
    error_of(client.patch("/api/projects/12345", json={"name": ""}), 404, "project_not_found")
    error_of(client.delete("/api/sites/12345"), 404, "site_not_found")


@pytest.mark.parametrize("name", ["", "x" * 121, "satır\nsonu"])
def test_site_for_a_missing_project_is_404_before_the_name_check(db, name):
    """Review finding: create_site checked the name first and answered 400 invalid_name for a missing project."""
    response = client.post("/api/projects/12345/sites", json={"name": name, "geometry": rect(*HARRAN, 400, 300)})
    error_of(response, 404, "project_not_found")


@pytest.mark.parametrize("character", ["\u0085", "\u009f", "\u2028", "\u2029"])
def test_names_refuse_c1_controls_and_unicode_line_breaks(db, character):
    """Review finding: NEL (U+0085, a C1 control) and the line and paragraph separators split a name into
    lines but passed the ASCII-only check."""
    error_of(client.post("/api/projects", json={"name": f"Harran{character}ova"}), 400, "invalid_name")
    project = new_project()
    error_of(client.post(f"/api/projects/{project['id']}/sites",
                         json={"name": f"Saha{character}1", "geometry": rect(*HARRAN, 400, 300)}), 400, "invalid_name")
    error_of(client.post("/api/projects", json={"name": "Ova", "description": f"bir{character}iki"}),
             400, "invalid_description")
    assert client.post("/api/projects", json={"name": "Ova", "description": "bir\niki"}).status_code == 201


JSON = {"content-type": "application/json"}


@pytest.mark.parametrize(
    "method, path, body, code",
    [
        ("post", "/api/projects", b'{"name": "a\\ud800b"}', "invalid_name"),
        ("post", "/api/projects", b'{"name": "Ova", "description": "a\\udfffb"}', "invalid_description"),
        ("patch", "/api/projects/{id}", b'{"name": "p\\udc80"}', "invalid_name"),
        ("post", "/api/projects/{id}/sites", b'{"name": "s\\ud800", "geometry": {"type": "Point"}}', "invalid_name"),
        ("post", "/api/geometry/validate", b'{"geometry": {"type": "\\ud800"}}', "invalid_geojson"),
    ],
)
def test_lone_surrogates_are_client_errors_and_write_nothing(db, method, path, body, code):
    """Review finding: JSON's "\\ud800" reached sqlite3 or the answer's encoder and came back 500 "try again
    later"; it is the client's input, so 400 like any other bad field."""
    project = new_project()
    response = getattr(client, method)(path.format(id=project["id"]), content=body, headers=JSON)
    error_of(response, 400, code)
    projects_now = client.get("/api/projects").json()["projects"]
    assert [p["name"] for p in projects_now] == [project["name"]] and projects_now[0]["site_count"] == 0


@pytest.mark.parametrize("body", [b'{"name": "\xff\xfe"}', '{"name": "Şanlıurfa"}'.encode("cp1254")])
def test_body_that_is_not_utf8_is_an_invalid_request(db, body):
    """Review finding: FastAPI's 400 "error parsing the body" became http_error "try again later"; it is
    malformed input like broken JSON, so V1's 422 invalid_request."""
    error_of(client.post("/api/projects", content=body, headers=JSON), 422, "invalid_request")
    assert client.get("/api/projects").json() == {"projects": []}


def test_site_for_a_missing_project_is_404_before_any_geometry_work(db):
    response = client.post("/api/projects/12345/sites", json={"name": "Saha", "geometry": {"type": "Point"}})
    error_of(response, 404, "project_not_found")


def test_rejected_geometry_leaves_nothing_behind(db):
    project = new_project()
    message = error_of(
        client.post(f"/api/projects/{project['id']}/sites", json={"name": "Saha", "geometry": rect(*HARRAN, 30, 30)}),
        400, "polygon_too_small",
    )
    assert "1.000 m²" in message
    error_of(client.post(f"/api/projects/{project['id']}/sites", json={"name": "Saha", "geometry": rect(*MARMARA, 500, 500)}),
             400, "not_in_turkey")
    error_of(client.post(f"/api/projects/{project['id']}/sites", json={"name": "Saha", "geometry": swapped(rect(*ANKARA, 500, 500))}),
             400, "coordinates_swapped")
    error_of(client.post(f"/api/projects/{project['id']}/sites", json={"name": "Saha"}), 422, "invalid_request")
    assert client.get(f"/api/projects/{project['id']}").json()["sites"] == []


def test_bad_geometry_in_a_patch_keeps_the_old_one(db):
    site = new_site(new_project()["id"])
    bowtie = {"type": "Polygon", "coordinates": [[[38.94, 36.94], [38.96, 36.96], [38.96, 36.94], [38.94, 36.96], [38.94, 36.94]]]}
    error_of(client.patch(f"/api/sites/{site['id']}", json={"geometry": bowtie}), 400, "polygon_self_intersection")
    error_of(client.patch(f"/api/sites/{site['id']}", json={"geometry": None}), 400, "invalid_geojson")
    error_of(client.patch(f"/api/sites/{site['id']}", json={"name": ""}), 400, "invalid_name")
    assert client.get(f"/api/sites/{site['id']}").json() == site


def test_unsupported_method_keeps_the_shared_format(db):
    error_of(client.put("/api/projects", json={"name": "x"}), 405, "http_error")


# --- Geometry check -------------------------------------------------------------------------------------


def test_geometry_check_answers_the_canonical_figures_without_touching_the_database(tmp_path):
    previous = store.database_path()
    path = tmp_path / "never.sqlite3"
    store.configure(path=path)
    store._ready.discard((path, store._migrations_dir))
    try:
        body = client.post("/api/geometry/validate", json={"geometry": rect(*HARRAN, 400, 300)}).json()
        error_of(client.post("/api/geometry/validate", json={"geometry": rect(*HARRAN, 20, 20)}), 400, "polygon_too_small")
        assert not path.exists()
    finally:
        store.configure(path=previous)
    assert body["valid"] is True
    assert set(body) >= {"geometry", "area_m2", "area_donum", "perimeter_m", "centroid", "location", "bbox",
                         "vertex_count", "hole_count", "boundary", "warnings", "geometry_method"}


def test_geometry_check_requires_a_geometry_field():
    error_of(client.post("/api/geometry/validate", json={"type": "Polygon"}), 422, "invalid_request")


# --- Start-up and a broken database ---------------------------------------------------------------------


def test_startup_creates_the_database_at_the_latest_version(db):
    with TestClient(app):
        pass
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == len(store.steps())
    conn.close()


def test_unusable_database_does_not_stop_v1(db):
    store.migrate(db)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO schema_version VALUES (99, 'newer', '2027-01-01T00:00:00Z')")
    conn.commit()
    conn.close()
    store._ready.clear()
    with TestClient(app) as started:  # start-up logs the problem and goes on
        assert started.get("/api/location", params={"lat": 37.98, "lon": 23.73}).json()["status"] == "outside_turkey"
        error_of(started.get("/api/projects"), 503, "store_unavailable")
        assert started.post("/api/geometry/validate", json={"geometry": rect(*HARRAN, 400, 300)}).status_code == 200


def test_v1_routes_are_unchanged():
    routes = {(route.path, tuple(sorted(route.methods))) for route in app.routes if hasattr(route, "methods")}
    for path in ("/api/geocode", "/api/suggest", "/api/imagery", "/api/location", "/api/terrain", "/api/horizon",
                 "/api/solar", "/api/solar.csv", "/api/pv", "/api/pv.csv", "/api/basemap", "/api/tiles/esri/{z}/{y}/{x}"):
        assert (path, ("GET",)) in routes
