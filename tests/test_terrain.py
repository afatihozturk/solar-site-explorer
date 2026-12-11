import math

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend import config, terrain
from backend.main import app

client = TestClient(app)
RES = 1 / 3600


def plane_window(lat, lon, slope_deg, aspect_deg, size=61):
    """A synthetic DEM plane that falls towards aspect_deg (clockwise from north) at slope_deg."""
    dx, dy = terrain.pixel_size_m(RES, lat)
    rows, cols = np.mgrid[0:size, 0:size]
    east_m = cols * dx
    north_m = -rows * dy  # row 0 is north
    down_e, down_n = math.sin(math.radians(aspect_deg)), math.cos(math.radians(aspect_deg))
    z = 1000.0 - math.tan(math.radians(slope_deg)) * (east_m * down_e + north_m * down_n)
    half = size * RES / 2
    return terrain.DemWindow(z.astype(np.float32), lon - half, lat + half, RES, "glo30")


@pytest.mark.parametrize(
    "lat, aspect",
    [
        (37.0, 180.0),  # the spec's south-facing 10 deg plane
        (40.0, 90.0),  # east-facing: catches a missing cos(latitude)
        (40.0, 135.0),  # south-east facing: catches east/west sign errors
        (40.0, 315.0),
    ],
)
def test_synthetic_planes(lat, aspect):
    window = plane_window(lat, 35.0, 10.0, aspect)
    result = terrain.analyse(window, lat, 35.0)
    for part in (result, result["area_mean"]):
        assert part["slope_deg"] == pytest.approx(10.0, abs=0.05)
        assert part["aspect_deg"] == pytest.approx(aspect, abs=0.1)


def test_missing_cos_latitude_would_be_caught():
    window = plane_window(40.0, 35.0, 10.0, 90.0)
    dx, dy = terrain.pixel_size_m(RES, 40.0)
    slope_wrong, _ = terrain.horn(window.z.astype(float), dy, dy)  # dx without cos(lat)
    assert slope_wrong[30, 30] < 9.0  # so the east-facing test above really guards cos(lat)


def test_flat_ground_is_labelled_flat_without_angle():
    window = plane_window(37.0, 38.0, 1.0, 200.0)
    result = terrain.analyse(window, 37.0, 38.0)
    assert result["aspect_label"] == "Düz" and result["aspect_deg"] is None
    assert result["area_mean"]["aspect_label"] == "Düz" and result["area_mean"]["aspect_deg"] is None


@pytest.mark.parametrize(
    "aspect, label",
    [
        (0, "Kuzey"), (22.4, "Kuzey"), (22.5, "Kuzeydoğu"), (67.5, "Doğu"), (135, "Güneydoğu"),
        (180, "Güney"), (202.5, "Güneybatı"), (270, "Batı"), (315, "Kuzeybatı"), (337.4, "Kuzeybatı"),
        (337.5, "Kuzey"), (359.9, "Kuzey"),
    ],
)
def test_aspect_labels(aspect, label):
    assert terrain.aspect_label(aspect, 10.0) == label


def test_aspect_label_flat_below_two_degrees():
    assert terrain.aspect_label(180.0, 1.99) == "Düz"
    assert terrain.aspect_label(None, 30.0) == "Düz"


def test_vector_mean():
    assert terrain.vector_mean_deg(np.array([350.0, 10.0])) == pytest.approx(0.0, abs=1e-9)
    assert terrain.vector_mean_deg(np.array([170.0, 190.0])) == pytest.approx(180.0)
    assert terrain.vector_mean_deg(np.array([90.0, 270.0])) is None


def test_tile_names_and_urls():
    assert terrain.tile_name(39, 32) == "N39_00_E032_00"
    assert terrain.tile_url("glo30", "N36_00_E038_00").endswith(
        "/Copernicus_DSM_COG_10_N36_00_E038_00_DEM/Copernicus_DSM_COG_10_N36_00_E038_00_DEM.tif"
    )
    assert "copernicus-dem-90m" in terrain.tile_url("glo90", "N39_00_E044_00")
    assert "_COG_30_" in terrain.tile_url("glo90", "N39_00_E044_00")


def test_window_just_north_of_a_whole_degree_spans_two_tiles():
    # 37.00005 N sits a few metres north of the N36/N37 tile boundary.
    assert terrain._tiles_for_bounds(38.947, 36.997, 38.963, 37.013) == ["N36_00_E038_00", "N37_00_E038_00"]


def test_snapping_follows_half_pixel_offset():
    snapped = terrain._snap(38.947, RES, "low")
    assert (snapped * 3600 + 0.5) == pytest.approx(round(snapped * 3600 + 0.5))
    assert snapped <= 38.947


@pytest.fixture
def fake_source(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    reads = []

    def fake_read(source_id, west, south, east, north):
        reads.append((source_id, west, south, east, north))
        res = terrain.SOURCES[source_id]["res_arcsec"] / 3600
        rows, cols = round((north - south) / res), round((east - west) / res)
        return np.full((rows, cols), 500.0, dtype=np.float32)

    monkeypatch.setattr(terrain, "_read_from_source", fake_read)
    return reads


def test_windows_are_cached_and_shared_by_nearby_points(fake_source):
    first = terrain.read_dem_window(36.951, 38.951)
    second = terrain.read_dem_window(36.958, 38.957)  # same 0.01 deg cell
    assert len(fake_source) == 1
    assert np.array_equal(first.z, second.z)
    west, south, east, north = fake_source[0][1:]
    assert west < 38.951 - 0.0025 and east > 38.951 + 0.0025 and south < 36.951 - 0.0025 and north > 36.951 + 0.0025


def test_glo90_is_used_where_glo30_has_no_tile(fake_source):
    assert terrain.read_dem_window(39.92, 44.04).source_id == "glo90"  # Iğdır
    assert terrain.read_dem_window(36.95, 38.95).source_id == "glo30"  # Harran
    assert [r[0] for r in fake_source] == ["glo90", "glo30"]


def test_api_terrain_shape(fake_source):
    body = client.get("/api/terrain", params={"lat": 36.95, "lon": 38.95}).json()
    assert set(body) >= {"elevation_m", "slope_deg", "aspect_deg", "aspect_label", "area_mean", "source", "source_id"}
    assert set(body["area_mean"]) >= {"elevation_m", "slope_deg", "aspect_deg", "aspect_label", "radius_m", "pixel_count"}
    assert body["elevation_m"] == 500.0 and body["aspect_label"] == "Düz"
    assert body["source"] == "Copernicus GLO-30, 30 m"


@pytest.mark.parametrize(
    "lat, lon, code",
    [(40.75, 28.25, "not_in_turkey"), (37.98, 23.73, "not_in_turkey"), (95, 30, "coordinate_out_of_range")],
)
def test_api_terrain_rejects_points_outside_turkey(fake_source, lat, lon, code):
    response = client.get("/api/terrain", params={"lat": lat, "lon": lon})
    assert response.status_code == 400 and response.json()["error_code"] == code
    assert fake_source == []


def test_api_terrain_read_failure_is_a_clear_503(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(terrain, "_read_from_source", lambda *a: (_ for _ in ()).throw(OSError("HTTP 500")))
    response = client.get("/api/terrain", params={"lat": 36.95, "lon": 38.95})
    assert response.status_code == 503
    assert response.json() == {"error_code": "terrain_unavailable", "message": terrain.MSG_UNAVAILABLE}


# Acceptance rows against the real Copernicus DEM ------------------------------------------------


@pytest.mark.network
def test_harran_is_flat(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    body = terrain.terrain(36.95, 38.95)
    assert body["area_mean"]["slope_deg"] < 3


@pytest.mark.network
def test_erciyes_north_slope(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    body = terrain.terrain(38.56, 35.447)
    assert body["slope_deg"] > 10
    assert body["area_mean"]["aspect_label"] in {"Kuzey", "Kuzeydoğu", "Kuzeybatı"}


@pytest.mark.network
def test_erciyes_south_slope(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    body = terrain.terrain(38.50, 35.447)
    assert body["area_mean"]["slope_deg"] > 10  # decision 8: the area mean, the point is borderline
    assert body["area_mean"]["aspect_label"] in {"Güney", "Güneydoğu", "Güneybatı"}


@pytest.mark.network
def test_harran_elevation_matches_open_meteo(tmp_path, monkeypatch):
    from backend import http_client

    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    dem = terrain.terrain(36.95, 38.95)["elevation_m"]
    response = http_client.get(config.OPEN_METEO_ELEVATION_URL, source="open-meteo-elevation", params={"latitude": 36.95, "longitude": 38.95})
    assert abs(response.json()["elevation"][0] - dem) <= 30


@pytest.mark.parametrize("damage", [b"", b"PK\x03\x04garbage", "truncate"])
def test_corrupt_cache_file_is_read_again_and_replaced(fake_source, damage):
    terrain.read_dem_window(36.951, 38.951)
    path = next((config.CACHE_DIR / "dem").glob("*.npz"))
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2] if damage == "truncate" else damage)
    window = terrain.read_dem_window(36.951, 38.951)
    assert window.z.shape[0] > 3
    assert len(fake_source) == 2  # read again from the source...
    terrain.read_dem_window(36.951, 38.951)
    assert len(fake_source) == 2  # ...and the repaired file is used afterwards


def test_aspect_never_reported_as_360():
    assert terrain._describe(100.0, 10.0, 359.97)["aspect_deg"] == 0.0


def test_source_labels_match_decision_3():
    assert terrain.SOURCES["glo90"]["label"] == "Copernicus GLO-90, 90 m"
    assert terrain.SOURCES["glo30"]["label"] == "Copernicus GLO-30, 30 m"
