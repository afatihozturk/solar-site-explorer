"""V2-5 terrain statistics and suitability score. Offline: synthetic DEM planes (horizon.load_grid and
terrain._read_from_source replaced), PV replaced by a stub of pv.load. Network checks at the end."""

import math
import random

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, geometry, horizon, pv, store, suitability, terrain
from backend.errors import ApiError
from backend.main import app
from tests.polygons import rect

client = TestClient(app)
M = terrain.METERS_PER_DEGREE
ANKARA = (39.92, 32.85)  # GLO-30 tile N39 E032
IGDIR_EDGE = (39.5, 44.0)  # straddles N39 E043 (GLO-30) and N39 E044 (missing from GLO-30)
PERIOD = {"start": "2025-11-01", "end": "2026-10-31"}


def plane(slope_deg: float, aspect_deg: float, lat0: float, lon0: float, base: float = 1000.0):
    """z(lat, lon) of a plane falling towards aspect_deg at slope_deg (metres east use cos(lat))."""
    t = math.tan(math.radians(slope_deg))
    se, ce = math.sin(math.radians(aspect_deg)), math.cos(math.radians(aspect_deg))

    def z(lat, lon):
        x = (lon - lon0) * M * np.cos(np.radians(lat))
        y = (lat - lat0) * M
        return base - t * (x * se + y * ce)

    return z


class World:
    """Replaceable inputs: zfunc(lat, lon) -> z (NaN allowed), energy (kWh/kWp or an ApiError), quality.
    Setting zfunc moves every cache (file cache, DEM windows) to a fresh folder: a new terrain is a new world."""

    root = None
    generation = 0

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "zfunc" and self.root is not None:
            World.generation += 1
            folder = self.root / f"world{World.generation}"
            config.CACHE_DIR = folder  # restored by monkeypatch at teardown
            cache.configure(root=folder)

    def __init__(self):
        self.zfunc = plane(0.0, 180.0, *ANKARA)
        self.energy = 1500.0
        self.energy_by_point = None
        self.quality = {"used_daylight_pct": 99.5, "ghi_share_pct_by_basis": {"satellite": 99.0, "erbs": 0.5, "era5": 0.5}}
        self.missing_months = 0
        self.grid_calls = []
        self.pv_calls = []
        self.window_reads = []


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    cache.configure(root=tmp_path)
    w = World()
    w.root = tmp_path

    def fake_grid(source_id, west, south, east, north, tiles):
        w.grid_calls.append((source_id, west, south, east, north))
        res = terrain.SOURCES[source_id]["res_arcsec"] / 3600.0
        top, bottom = math.ceil(north / res) + 1, math.floor(south / res) - 1
        left, right = math.floor(west / res) - 1, math.ceil(east / res) + 1
        lat = (top - np.arange(top - bottom + 1)) * res
        lon = (left + np.arange(right - left + 1)) * res
        lat2, lon2 = np.meshgrid(lat, lon, indexing="ij")
        z = np.asarray(w.zfunc(lat2, lon2), dtype=np.float64).astype(np.float32)
        return horizon.Grid(z, top, left, res, source_id), {"cells": 1, "cells_read": 1, "read_s": 0.0}

    def fake_window(source_id, west, south, east, north):
        w.window_reads.append(source_id)
        res = terrain.SOURCES[source_id]["res_arcsec"] / 3600
        rows, cols = round((north - south) / res), round((east - west) / res)
        lat = north - (np.arange(rows) + 0.5) * res
        lon = west + (np.arange(cols) + 0.5) * res
        lat2, lon2 = np.meshgrid(lat, lon, indexing="ij")
        return np.asarray(w.zfunc(lat2, lon2), dtype=np.float64).astype(np.float32)

    def fake_pv(lat, lon):
        w.pv_calls.append((lat, lon))
        energy = w.energy_by_point(lat, lon) if w.energy_by_point else w.energy
        if isinstance(energy, ApiError):
            raise energy
        months = [{"month": f"m{i}", "kwh_per_kwp": 100.0, "missing": i < w.missing_months} for i in range(12)]
        return {
            "period": PERIOD,
            "mounts": {"fixed_south": {"tilt_deg": 30.0, "azimuth_deg": 180.0, "annual_kwh_per_kwp": energy,
                                       "horizon_loss_pct": 1.0, "monthly": months}},
            "data_quality": dict(w.quality),
            "model": {"dc_model": "huld", "dc_model_label": "Huld"},
            "warnings": [pv.MSG_PERIOD],
        }

    monkeypatch.setattr(horizon, "load_grid", fake_grid)
    monkeypatch.setattr(terrain, "_read_from_source", fake_window)
    monkeypatch.setattr(pv, "load", fake_pv)
    yield w
    cache.configure()


@pytest.fixture
def db(tmp_path):
    previous = store.database_path()
    store.configure(path=tmp_path / "suit.sqlite3")
    yield
    store.configure(path=previous)


def error_of(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error_code", "message"}, body
    assert body["error_code"] == code
    assert body["message"]
    return body["message"]


def no_timings(result):
    return {k: v for k, v in result.items() if k != "timings"}


# --- Normalisation functions --------------------------------------------------------------------------


def test_slope_normalisation_is_piecewise_linear():
    a, b = config.SUITABILITY_SLOPE_FULL_DEG, config.SUITABILITY_SLOPE_ZERO_DEG
    values = suitability.slope_score(np.array([0.0, a, (a + b) / 2, b, b + 20, 89.0]))
    assert values.tolist() == pytest.approx([100.0, 100.0, 50.0, 0.0, 0.0, 0.0])


def test_aspect_normalisation_scales_with_slope():
    free, full = config.SUITABILITY_ASPECT_FREE_DEG, config.SUITABILITY_ASPECT_SLOPE_FULL_DEG
    flat = terrain.FLAT_SLOPE_DEG
    # flat ground: full score whatever the aspect, even north and even with an undefined aspect
    assert suitability.aspect_score(np.array([0.0, np.nan]), np.array([flat - 0.01, 0.0])).tolist() == [100.0, 100.0]
    # south, and anything within the free band, is never penalised
    assert suitability.aspect_score(np.array([180.0, 180 + free, 180 - free]), np.array([30.0] * 3)).tolist() == [100.0] * 3
    # steep north: no points
    assert suitability.aspect_score(np.array([0.0, 360.0]), np.array([full, 40.0])).tolist() == [0.0, 0.0]
    # half the slope scale on a north slope: half the penalty
    mid = flat + (full - flat) / 2
    assert suitability.aspect_score(np.array([0.0]), np.array([mid])).tolist() == pytest.approx([50.0])
    # east at full slope: deviation 90 -> penalty (90 - free) / (180 - free)
    expected = 100.0 * (1 - (90 - free) / (180 - free))
    assert suitability.aspect_score(np.array([90.0, 270.0]), np.array([full, full])).tolist() == pytest.approx([expected, expected])


def test_aspect_penalty_grows_monotonically_towards_north_and_with_slope():
    aspects = np.arange(180.0, 361.0, 5.0)
    s = suitability.aspect_score(aspects, np.full(aspects.shape, 8.0))
    assert np.all(np.diff(s) <= 1e-12)
    slopes = np.arange(0.0, 30.0, 0.5)
    s = suitability.aspect_score(np.zeros(slopes.shape), slopes)
    assert np.all(np.diff(s) <= 1e-12)


def test_energy_normalisation_is_piecewise_linear():
    lo, hi = config.SUITABILITY_ENERGY_ZERO_KWH_KWP, config.SUITABILITY_ENERGY_FULL_KWH_KWP
    assert suitability.energy_score(lo - 300) == 0.0
    assert suitability.energy_score(lo) == 0.0
    assert suitability.energy_score((lo + hi) / 2) == pytest.approx(50.0)
    assert suitability.energy_score(hi) == 100.0
    assert suitability.energy_score(hi + 500) == 100.0


def test_thresholds_come_from_config_and_are_in_the_answer(world, monkeypatch):
    monkeypatch.setattr(config, "SUITABILITY_SLOPE_FULL_DEG", 1.0)
    result = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1])
    assert result["thresholds"]["slope"]["full_deg"] == 1.0
    for key in ("slope", "aspect", "energy"):
        assert result["thresholds"][key]["source"]
        assert result["components"][key]["normalisation"]


# --- Weights ------------------------------------------------------------------------------------------


def test_default_weights():
    assert suitability.check_weights(None) == config.SUITABILITY_DEFAULT_WEIGHTS
    assert sum(config.SUITABILITY_DEFAULT_WEIGHTS.values()) == pytest.approx(1.0)
    assert config.SUITABILITY_DEFAULT_WEIGHTS == {"slope": 0.35, "aspect": 0.15, "energy": 0.50}


@pytest.mark.parametrize(
    "weights, code",
    [
        ({"slope": 0.5, "aspect": 0.5, "energy": 0.5}, "weights_sum"),
        ({"slope": 0.3, "aspect": 0.1, "energy": 0.5}, "weights_sum"),
        ({"slope": 0.0, "aspect": 0.0, "energy": 0.0}, "weights_sum"),
        ({"slope": -0.2, "aspect": 0.7, "energy": 0.5}, "invalid_weights"),
        ({"slope": 1.2, "aspect": -0.2, "energy": 0.0}, "invalid_weights"),
        ({"slope": 0.5, "energy": 0.5}, "invalid_weights"),
        ({"slope": 0.35, "aspect": 0.15, "energy": 0.5, "ghi": 0.0}, "invalid_weights"),
        ({"slope": "0.35", "aspect": 0.15, "energy": 0.5}, "invalid_weights"),
        ({"slope": None, "aspect": 0.5, "energy": 0.5}, "invalid_weights"),
        ({"slope": True, "aspect": 0.0, "energy": 0.0}, "invalid_weights"),
        ({"slope": float("nan"), "aspect": 0.5, "energy": 0.5}, "invalid_weights"),
        ([0.35, 0.15, 0.5], "invalid_weights"),
    ],
)
def test_bad_weights_are_a_clear_422(weights, code):
    with pytest.raises(ApiError) as err:
        suitability.check_weights(weights)
    assert err.value.status_code == 422 and err.value.error_code == code and err.value.message


def test_weight_sum_tolerance():
    ok = suitability.check_weights({"slope": 0.35, "aspect": 0.15, "energy": 0.5 + 5e-7})
    assert ok["energy"] == 0.5 + 5e-7
    with pytest.raises(ApiError):
        suitability.check_weights({"slope": 0.35, "aspect": 0.15, "energy": 0.5 + 2e-6})


def test_weight_sum_message_shows_the_sum():
    with pytest.raises(ApiError) as err:
        suitability.check_weights({"slope": 0.5, "aspect": 0.5, "energy": 0.5})
    assert "1,5" in err.value.message and "1" in err.value.message


def test_api_weights_sum_error_body(world):
    r = client.post("/api/suitability", json={"lat": ANKARA[0], "lon": ANKARA[1], "weights": {"slope": 0.5, "aspect": 0.5, "energy": 0.5}})
    error_of(r, 422, "weights_sum")
    assert world.pv_calls == []  # checked before any work


def test_custom_weights_change_the_score_and_are_echoed(world):
    world.zfunc = plane(9.0, 0.0, *ANKARA)  # north slope: low slope and aspect scores
    a = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1])
    b = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1], weights={"slope": 0.0, "aspect": 0.0, "energy": 1.0})
    assert b["weights"] == {"slope": 0.0, "aspect": 0.0, "energy": 1.0} and b["weights_source"] == "request"
    assert a["weights_source"] == "default" and a["weights_default"] == config.SUITABILITY_DEFAULT_WEIGHTS
    assert b["score"] == pytest.approx(b["components"]["energy"]["score"], abs=0.051)  # score has 1 decimal
    assert b["score"] > a["score"]


# --- Sampling on synthetic planes ---------------------------------------------------------------------


@pytest.mark.parametrize("slope, aspect", [(10.0, 180.0), (6.0, 90.0), (12.0, 315.0), (4.0, 135.0)])
def test_polygon_statistics_on_a_known_plane(world, slope, aspect):
    world.zfunc = plane(slope, aspect, *ANKARA)
    site = geometry.analyse(rect(*ANKARA, 600, 400))
    stats = suitability.site_terrain(site)
    assert stats["mode"] == "polygon"
    s = stats["slope_deg"]
    assert s["mean"] == pytest.approx(slope, abs=0.05)
    assert s["median"] == pytest.approx(slope, abs=0.05)
    assert s["p90"] == pytest.approx(slope, abs=0.05)
    assert stats["aspect"]["mean_deg"] == pytest.approx(aspect, abs=0.2)
    assert stats["aspect"]["label"] == terrain.aspect_label(aspect, slope)
    # 600 m x 400 m at 39.9 N: pixel ~ 23.7 m x 30.9 m -> about 327 pixel centres inside
    px = (1 / 3600 * M * math.cos(math.radians(ANKARA[0]))) * (1 / 3600 * M)
    assert stats["samples"]["pixel_count"] == pytest.approx(240_000 / px, rel=0.08)
    assert stats["samples"]["missing_pixels"] == 0
    assert stats["dem"]["source_id"] == "glo30"


def test_polygon_elevation_range_matches_the_plane(world):
    world.zfunc = plane(10.0, 180.0, *ANKARA, base=1000.0)  # z rises 0.176 m per metre north
    site = geometry.analyse(rect(*ANKARA, 400, 1000))
    e = suitability.site_terrain(site)["elevation_m"]
    rise = math.tan(math.radians(10.0)) * 1000.0
    assert e["max"] - e["min"] == pytest.approx(rise, abs=2 * math.tan(math.radians(10)) * 31)  # within a pixel row each side
    assert e["mean"] == pytest.approx(1000.0, abs=3.0)


def test_only_pixel_centres_inside_the_polygon_count(world):
    """Left half of the box steep, right half flat; a polygon on the flat half sees only flat pixels."""
    lat0, lon0 = ANKARA
    steep = plane(20.0, 180.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where(lon < lon0, steep(lat, lon), 1000.0)
    east_half = rect(lat0, lon0 + 0.004, 300, 300)  # 340 m east of the step, beyond Horn's neighbourhood
    stats = suitability.site_terrain(geometry.analyse(east_half))
    assert stats["slope_deg"]["max"] == pytest.approx(0.0, abs=1e-6)


def test_heterogeneous_site_statistics(world):
    lat0, lon0 = ANKARA
    steep = plane(16.0, 180.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where(lon < lon0 - 0.001, steep(lat, lon), 1000.0)  # ~ west quarter steep
    stats = suitability.site_terrain(geometry.analyse(rect(lat0, lon0, 700, 400)))
    s = stats["slope_deg"]
    assert s["median"] == pytest.approx(0.0, abs=0.1)
    assert s["p90"] == pytest.approx(16.0, abs=0.1)
    assert 0 < s["mean"] < 16
    shares = stats["slope_classes"]
    assert sum(c["share_pct"] for c in shares) == pytest.approx(100.0, abs=0.05)
    assert shares[0]["from_deg"] == 0.0 and shares[-1]["to_deg"] is None


def test_point_mode_uses_the_v1_100_m_disc(world):
    world.zfunc = plane(8.0, 200.0, *ANKARA)
    stats = suitability.point_terrain(*ANKARA)
    v1 = terrain.terrain(*ANKARA)["area_mean"]
    assert stats["mode"] == "point" and stats["radius_m"] == terrain.AREA_RADIUS_M
    assert stats["samples"]["pixel_count"] == v1["pixel_count"]
    assert stats["slope_deg"]["mean"] == pytest.approx(v1["slope_deg"], abs=0.01)
    assert stats["aspect"]["mean_deg"] == pytest.approx(v1["aspect_deg"], abs=0.1)
    assert stats["note"]  # the "100 m çevre" note for the card


def test_aspect_mean_is_vectorial_across_north(world):
    """Two halves facing 350 and 10 deg: the mean faces north (0), not south (180)."""
    lat0, lon0 = ANKARA
    a, b = plane(10.0, 350.0, lat0, lon0), plane(10.0, 10.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where(lon < lon0, a(lat, lon), b(lat, lon))
    stats = suitability.site_terrain(geometry.analyse(rect(lat0, lon0, 800, 400)))
    mean = stats["aspect"]["mean_deg"]
    assert min(mean, 360 - mean) < 3.0
    assert stats["aspect"]["label"] == "Kuzey"


def test_flat_pixels_are_left_out_of_the_aspect_mean(world):
    lat0, lon0 = ANKARA
    south = plane(10.0, 180.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where(lon < lon0, south(lat, lon), 1000.0)
    stats = suitability.site_terrain(geometry.analyse(rect(lat0, lon0, 800, 400)))
    assert stats["aspect"]["mean_deg"] == pytest.approx(180.0, abs=0.5)
    assert 0 < stats["aspect"]["flat_share_pct"] < 100


def test_flat_site_has_no_aspect(world):
    stats = suitability.site_terrain(geometry.analyse(rect(*ANKARA, 400, 400)))
    assert stats["aspect"]["mean_deg"] is None and stats["aspect"]["label"] == terrain.FLAT_LABEL
    assert stats["aspect"]["flat_share_pct"] == 100.0


# --- DEM source rule and missing pixels ---------------------------------------------------------------


def test_polygon_touching_a_tile_missing_from_glo30_is_read_from_glo90(world):
    world.zfunc = plane(5.0, 180.0, *IGDIR_EDGE)
    site = geometry.analyse(rect(*IGDIR_EDGE, 600, 400))  # crosses lon 44.0
    stats = suitability.site_terrain(site)
    assert stats["dem"]["source_id"] == "glo90"
    assert {c[0] for c in world.grid_calls} == {"glo90"}
    # entirely inside N39 E043 (GLO-30 available): GLO-30
    world.grid_calls.clear()
    inside = suitability.site_terrain(geometry.analyse(rect(IGDIR_EDGE[0], 43.98, 400, 400)))
    assert inside["dem"]["source_id"] == "glo30" and {c[0] for c in world.grid_calls} == {"glo30"}


def test_polygon_dem_shares_the_horizon_cells(world):
    site = geometry.analyse(rect(*ANKARA, 400, 400))
    suitability.site_terrain(site)
    source_id, west, south, east, north = world.grid_calls[0]
    w0, s0, e0, n0 = site.polygon.bounds
    assert west < w0 and south < s0 and east > e0 and north > n0  # margin for Horn's 3x3 neighbourhood


def test_nan_pixels_are_counted_and_left_out(world):
    lat0, lon0 = ANKARA
    base = plane(6.0, 180.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where((lon > lon0 + 0.001) & (lat > lat0), np.nan, base(lat, lon))
    stats = suitability.site_terrain(geometry.analyse(rect(lat0, lon0, 600, 400)))
    smp = stats["samples"]
    assert smp["missing_pixels"] > 0
    assert smp["pixel_count"] + smp["missing_pixels"] == smp["inside_pixels"]
    assert 0 < smp["missing_pct"] < 50
    assert stats["slope_deg"]["mean"] == pytest.approx(6.0, abs=0.05)  # NaN never leaks into the statistics


def test_missing_dem_everywhere_gives_no_terrain_score(world):
    world.zfunc = lambda lat, lon: np.full(np.shape(lat), np.nan)
    result = suitability.evaluate(geometry=rect(*ANKARA, 400, 400))
    assert result["terrain"]["samples"]["pixel_count"] == 0
    assert result["terrain"]["samples"]["missing_pct"] == 100.0
    assert result["components"]["slope"]["score"] is None
    assert result["components"]["aspect"]["score"] is None
    assert result["score"] is None and result["score_missing_reason"]
    assert result["confidence"]["level"] == "düşük"


def test_dem_read_failure_is_a_503(world, monkeypatch):
    def broken(*a, **k):
        raise OSError("HTTP 500")

    monkeypatch.setattr(horizon, "load_grid", broken)
    r = client.post("/api/suitability", json={"geometry": rect(*ANKARA, 400, 400)})
    error_of(r, 503, "terrain_unavailable")


# --- Score: flat, steep, north slope, missing irradiance, range -------------------------------------


def test_flat_ground_gets_full_slope_and_aspect(world):
    world.energy = config.SUITABILITY_ENERGY_FULL_KWH_KWP
    result = suitability.evaluate(geometry=rect(*ANKARA, 400, 400))
    c = result["components"]
    assert c["slope"]["score"] == 100.0 and c["aspect"]["score"] == 100.0 and c["energy"]["score"] == 100.0
    assert result["score"] == 100.0


def test_steep_ground_scores_low_on_slope(world):
    world.zfunc = plane(config.SUITABILITY_SLOPE_ZERO_DEG + 5, 180.0, *ANKARA)
    result = suitability.evaluate(geometry=rect(*ANKARA, 400, 400))
    c = result["components"]
    assert c["slope"]["score"] == 0.0
    assert c["aspect"]["score"] == 100.0  # facing south
    assert c["slope"]["raw"]["mean_deg"] == pytest.approx(20.0, abs=0.05)


def test_north_facing_steep_slope_gets_the_largest_penalty(world):
    scores = {}
    for aspect in (180.0, 90.0, 0.0):
        world.zfunc = plane(12.0, aspect, *ANKARA)
        scores[aspect] = suitability.evaluate(geometry=rect(*ANKARA, 400, 400))
    north = scores[0.0]
    assert north["components"]["aspect"]["score"] == 0.0
    assert scores[180.0]["components"]["aspect"]["score"] == 100.0
    assert scores[0.0]["score"] < scores[90.0]["score"] < scores[180.0]["score"]


def test_score_is_the_weighted_sum_of_components(world):
    world.zfunc = plane(7.0, 120.0, *ANKARA)
    world.energy = 1400.0
    result = suitability.evaluate(geometry=rect(*ANKARA, 500, 400))
    c, w = result["components"], result["weights"]
    expected = sum(w[k] * c[k]["score"] for k in ("slope", "aspect", "energy"))
    assert result["score"] == pytest.approx(expected, abs=0.051)
    for k in ("slope", "aspect", "energy"):
        assert c[k]["weight"] == w[k]
        assert c[k]["weighted"] == pytest.approx(w[k] * c[k]["score"], abs=0.051)
    assert c["energy"]["raw"]["kwh_per_kwp"] == 1400.0
    assert c["energy"]["score"] == pytest.approx(suitability.energy_score(1400.0), abs=0.01)


def test_missing_irradiance_gives_no_score_but_keeps_slope_and_aspect(world):
    world.zfunc = plane(5.0, 180.0, *ANKARA)
    world.energy = ApiError("pv_unavailable", pv.MSG_UNAVAILABLE, 503)
    result = suitability.evaluate(geometry=rect(*ANKARA, 400, 400))
    assert result["score"] is None
    assert result["score_missing_reason"]
    assert result["components"]["energy"]["score"] is None
    assert result["components"]["energy"]["error_code"] == "pv_unavailable"
    assert result["components"]["slope"]["score"] is not None and result["components"]["aspect"]["score"] is not None
    assert result["weights"] == config.SUITABILITY_DEFAULT_WEIGHTS  # never redistributed
    assert result["confidence"]["level"] == "düşük"


def test_missing_weather_api_error_is_not_a_failed_request(world):
    world.energy = ApiError("pv_weather_unavailable", pv.MSG_NO_WEATHER, 503)
    r = client.post("/api/suitability", json={"lat": ANKARA[0], "lon": ANKARA[1]})
    assert r.status_code == 200, r.text
    assert r.json()["score"] is None


def test_score_always_within_0_100_for_random_inputs(world):
    rng = random.Random(5)
    for _ in range(60):
        world.zfunc = plane(rng.uniform(0, 45), rng.uniform(0, 360), *ANKARA)
        world.energy = rng.uniform(0, 3000)
        raw = [rng.random() for _ in range(3)]
        total = sum(raw)
        weights = dict(zip(("slope", "aspect", "energy"), (v / total for v in raw)))
        weights["energy"] = 1.0 - weights["slope"] - weights["aspect"]
        result = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1], weights=weights)
        assert 0.0 <= result["score"] <= 100.0
        for k in ("slope", "aspect", "energy"):
            assert 0.0 <= result["components"][k]["score"] <= 100.0


def test_extreme_weights_give_component_scores_exactly(world):
    world.zfunc = plane(9.0, 0.0, *ANKARA)
    for key in ("slope", "aspect", "energy"):
        weights = {k: (1.0 if k == key else 0.0) for k in ("slope", "aspect", "energy")}
        result = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1], weights=weights)
        assert result["score"] == pytest.approx(result["components"][key]["score"], abs=0.051)


# --- Confidence ---------------------------------------------------------------------------------------


def codes(result):
    return {r["code"] for r in result["confidence"]["reasons"]}


def test_confidence_high_for_a_clean_large_site(world):
    result = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert result["confidence"]["level"] == "yüksek" and result["confidence"]["level_code"] == "high"
    assert result["confidence"]["reasons"] == []
    assert result["confidence"]["criteria"]  # the thresholds behind it


def test_confidence_low_for_few_pixels(world):
    result = suitability.evaluate(geometry=rect(*ANKARA, 40, 40))  # 1,600 m², a couple of pixels
    assert result["confidence"]["level"] == "düşük" and "few_samples" in codes(result)


def test_confidence_medium_for_borderline_sample_count(world):
    px = (1 / 3600 * M * math.cos(math.radians(ANKARA[0]))) * (1 / 3600 * M)
    side = math.sqrt(px * (config.SUITABILITY_CONF_PIXELS_LOW + config.SUITABILITY_CONF_PIXELS_MEDIUM) / 2)
    result = suitability.evaluate(geometry=rect(*ANKARA, side, side))
    n = result["terrain"]["samples"]["pixel_count"]
    assert config.SUITABILITY_CONF_PIXELS_LOW <= n < config.SUITABILITY_CONF_PIXELS_MEDIUM
    assert result["confidence"]["level"] == "orta" and "borderline_samples" in codes(result)


def test_confidence_low_for_glo90(world):
    result = suitability.evaluate(geometry=rect(*IGDIR_EDGE, 1500, 1500))
    assert "glo90_fallback" in codes(result) and result["confidence"]["level"] == "düşük"


def test_confidence_for_missing_dem(world):
    lat0, lon0 = ANKARA
    world.zfunc = lambda lat, lon: np.where((lon > lon0 + 0.0027) & (lat > lat0 + 0.0012), np.nan, 1000.0)
    small = suitability.evaluate(geometry=rect(lat0, lon0, 600, 400))
    share = small["terrain"]["samples"]["missing_pct"]
    assert 0 < share
    expected = "düşük" if share > config.SUITABILITY_CONF_MISSING_DEM_LOW_PCT else "orta"
    assert small["confidence"]["level"] == expected and "missing_dem" in codes(small)
    world.zfunc = lambda lat, lon: np.where(lon > lon0, np.nan, 1000.0)
    half = suitability.evaluate(geometry=rect(lat0, lon0, 600, 400))
    assert half["confidence"]["level"] == "düşük"


def test_confidence_low_for_short_weather_data(world):
    world.quality = {"used_daylight_pct": 90.0, "ghi_share_pct_by_basis": {"era5": 0.0}}
    result = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert result["confidence"]["level"] == "düşük" and "low_weather_coverage" in codes(result)
    assert result["score"] is not None  # the value stays, the confidence says how much to trust it


def test_confidence_low_for_a_missing_month(world):
    world.missing_months = 1
    result = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert result["confidence"]["level"] == "düşük" and "missing_months" in codes(result)


def test_confidence_medium_for_era5_filled_irradiance(world):
    world.quality = {"used_daylight_pct": 99.0, "ghi_share_pct_by_basis": {"era5": config.SUITABILITY_CONF_ERA5_SHARE_MEDIUM_PCT + 1}}
    result = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert result["confidence"]["level"] == "orta" and "era5_share" in codes(result)


def test_confidence_medium_for_heterogeneous_terrain(world):
    lat0, lon0 = ANKARA
    steep = plane(14.0, 180.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where(lon < lon0 - 0.001, steep(lat, lon), 1000.0)
    result = suitability.evaluate(geometry=rect(lat0, lon0, 700, 400))
    assert "heterogeneous_terrain" in codes(result) and result["confidence"]["level"] == "orta"


def test_every_reason_has_a_level_and_a_turkish_message(world):
    world.quality = {"used_daylight_pct": 90.0, "ghi_share_pct_by_basis": {"era5": 30.0}}
    result = suitability.evaluate(geometry=rect(*IGDIR_EDGE, 40, 40))
    for reason in result["confidence"]["reasons"]:
        assert reason["level"] in ("orta", "düşük") and reason["message"] and reason["code"]
        assert "—" not in reason["message"] and "--" not in reason["message"]
    assert result["confidence"]["level"] == "düşük"


# --- Polygon and point modes, determinism, cache -----------------------------------------------------


def test_point_mode_answer(world):
    result = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1])
    assert result["mode"] == "point"
    assert result["terrain"]["mode"] == "point" and result["terrain"]["radius_m"] == 100.0
    assert result["energy"]["points"] == [{"lat": ANKARA[0], "lon": ANKARA[1], "kwh_per_kwp": 1500.0}]


def test_polygon_mode_uses_the_location_point_for_energy(world):
    site = geometry.analyse(rect(*ANKARA, 600, 400))
    result = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert result["mode"] == "polygon"
    assert world.pv_calls == [site.location]
    assert result["energy"]["representative_points"] == config.SUITABILITY_ENERGY_POINTS == 1
    assert result["site"]["area_m2"] == pytest.approx(site.area_m2, abs=0.05)


def test_several_energy_points_average_inside_the_polygon(world):
    world.energy_by_point = lambda lat, lon: 1200.0 + (lat - ANKARA[0]) * 1e5
    site = geometry.analyse(rect(*ANKARA, 2000, 1500))
    points = suitability.energy_points(site, 5)
    assert len(points) == 5 and points[0] == site.location
    from shapely.geometry import Point

    assert all(site.polygon.contains(Point(lon, lat)) for lat, lon in points)
    assert len(set(points)) == 5
    result = suitability.evaluate(geometry=rect(*ANKARA, 2000, 1500), energy_points=5)
    values = [p["kwh_per_kwp"] for p in result["energy"]["points"]]
    assert result["energy"]["kwh_per_kwp"] == pytest.approx(sum(values) / 5, abs=0.06)
    assert result["energy"]["spread_kwh_per_kwp"] == pytest.approx(max(values) - min(values), abs=0.06)


def test_same_input_same_result(world):
    world.zfunc = plane(7.0, 140.0, *ANKARA)
    a = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    cache.configure(root=config.CACHE_DIR / "other")  # recompute from scratch
    b = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert no_timings(a) == no_timings(b)


def test_terrain_statistics_are_cached_by_geometry(world):
    world.zfunc = plane(7.0, 140.0, *ANKARA)
    first = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    calls = len(world.grid_calls)
    second = suitability.evaluate(geometry=rect(*ANKARA, 600, 400))
    assert len(world.grid_calls) == calls  # no second DEM read
    assert no_timings(first) == no_timings(second)
    assert second["timings"]["terrain_cached"] is True and first["timings"]["terrain_cached"] is False
    suitability.evaluate(geometry=rect(*ANKARA, 601, 400))  # another polygon: read again
    assert len(world.grid_calls) > calls


def test_disclaimer_and_method_are_in_the_answer(world):
    result = suitability.evaluate(lat=ANKARA[0], lon=ANKARA[1])
    assert result["disclaimer"] == "Bu skor hukuki uygunluk, imar izni ya da yatırım garantisi değildir."
    assert result["method_version"] == config.SUITABILITY_METHOD_VERSION
    assert result["period"] == PERIOD


# --- API ----------------------------------------------------------------------------------------------


def test_api_suitability_polygon_and_point(world):
    r = client.post("/api/suitability", json={"geometry": rect(*ANKARA, 600, 400)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "polygon" and 0 <= body["score"] <= 100
    assert set(body["components"]) == {"slope", "aspect", "energy"}
    r = client.post("/api/suitability", json={"lat": ANKARA[0], "lon": ANKARA[1], "weights": {"slope": 0.2, "aspect": 0.3, "energy": 0.5}})
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "point" and r.json()["weights"]["aspect"] == 0.3


def test_api_accepts_a_feature(world):
    feature = {"type": "Feature", "properties": {}, "geometry": rect(*ANKARA, 600, 400)}
    assert client.post("/api/suitability", json={"geometry": feature}).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"lat": ANKARA[0]},
        {"geometry": rect(*ANKARA, 600, 400), "lat": ANKARA[0], "lon": ANKARA[1]},
        {"lat": ANKARA[0], "lon": ANKARA[1], "colour": "red"},
        {"lat": "kırk", "lon": 32.0},
    ],
)
def test_api_bad_bodies_are_422(world, body):
    error_of(client.post("/api/suitability", json=body), 422, "invalid_request")


def test_api_point_outside_turkey(world):
    error_of(client.post("/api/suitability", json={"lat": 37.98, "lon": 23.73}), 400, "not_in_turkey")
    error_of(client.post("/api/suitability", json={"lat": 95.0, "lon": 23.73}), 400, "coordinate_out_of_range")


def test_api_bad_geometry_keeps_the_geometry_error(world):
    error_of(client.post("/api/suitability", json={"geometry": {"type": "Point", "coordinates": [32.8, 39.9]}}), 400, "unsupported_geometry")


def test_api_weights_errors(world):
    for weights, code in (({"slope": 0.5, "energy": 0.5}, "invalid_weights"), ({"slope": -1, "aspect": 1, "energy": 1}, "invalid_weights")):
        error_of(client.post("/api/suitability", json={"lat": ANKARA[0], "lon": ANKARA[1], "weights": weights}), 422, code)


def test_api_site_terrain_and_suitability(world, db):
    project = client.post("/api/projects", json={"name": "P"}).json()
    site = client.post(f"/api/projects/{project['id']}/sites", json={"name": "S", "geometry": rect(*ANKARA, 600, 400)}).json()
    world.zfunc = plane(6.0, 160.0, *ANKARA)

    t = client.get(f"/api/sites/{site['id']}/terrain")
    assert t.status_code == 200, t.text
    terrain_body = t.json()
    assert terrain_body["mode"] == "polygon" and terrain_body["site_id"] == site["id"]
    assert terrain_body["slope_deg"]["mean"] == pytest.approx(6.0, abs=0.05)
    assert world.pv_calls == []  # terrain only

    r = client.post(f"/api/sites/{site['id']}/suitability", json={"weights": {"slope": 0.4, "aspect": 0.1, "energy": 0.5}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["site_id"] == site["id"] and body["weights"]["slope"] == 0.4
    record = body["result_record"]
    rows = store.list_results(site["id"], "suitability")
    assert len(rows) == 1 and rows[0]["id"] == record["id"]
    assert rows[0]["method_version"] == config.SUITABILITY_METHOD_VERSION
    assert rows[0]["summary"]["score"] == body["score"]
    assert rows[0]["summary"]["confidence"] == body["confidence"]["level"]
    assert rows[0]["summary"]["weights"] == body["weights"]
    assert rows[0]["period"] == {"start": PERIOD["start"], "end": PERIOD["end"]}
    assert rows[0]["geometry_current"] is True

    # empty body: default weights
    r = client.post(f"/api/sites/{site['id']}/suitability", json={})
    assert r.status_code == 200 and r.json()["weights_source"] == "default"
    assert client.post(f"/api/sites/{site['id']}/suitability").status_code == 200  # no body at all


def test_api_site_endpoints_404_and_bad_weights(world, db):
    error_of(client.get("/api/sites/999/terrain"), 404, "site_not_found")
    error_of(client.post("/api/sites/999/suitability", json={}), 404, "site_not_found")
    project = client.post("/api/projects", json={"name": "P"}).json()
    site = client.post(f"/api/projects/{project['id']}/sites", json={"name": "S", "geometry": rect(*ANKARA, 600, 400)}).json()
    error_of(client.post(f"/api/sites/{site['id']}/suitability", json={"weights": {"slope": 1, "aspect": 1, "energy": 1}}), 422, "weights_sum")
    assert store.list_results(site["id"], "suitability") == []


def test_api_site_suitability_without_energy_still_records(world, db):
    world.energy = ApiError("pv_unavailable", pv.MSG_UNAVAILABLE, 503)
    project = client.post("/api/projects", json={"name": "P"}).json()
    site = client.post(f"/api/projects/{project['id']}/sites", json={"name": "S", "geometry": rect(*ANKARA, 600, 400)}).json()
    body = client.post(f"/api/sites/{site['id']}/suitability", json={}).json()
    assert body["score"] is None
    row = store.list_results(site["id"], "suitability")[0]
    assert row["summary"]["score"] is None and row["period"] is None


def test_v1_terrain_endpoint_unchanged(world):
    world.zfunc = plane(8.0, 200.0, *ANKARA)
    body = client.get("/api/terrain", params={"lat": ANKARA[0], "lon": ANKARA[1]}).json()
    assert set(body) == {"elevation_m", "slope_deg", "aspect_deg", "aspect_label", "area_mean", "source", "source_id", "surface_model"}


# --- Review regressions (Parça 5, independent review) -----------------------------------------------------


def _samples(slope, aspect):
    slope, aspect = np.asarray(slope, dtype=float), np.asarray(aspect, dtype=float)
    return suitability.Samples(np.full(slope.size, 1000.0), slope, aspect, slope.size, "glo30", 900.0)


def test_mostly_flat_site_is_labelled_flat_like_v1():
    """97 pixels at 0.5 deg and 3 at 2.1 deg facing north: mean slope below 2 deg, so "Düz" (V1 rule), not
    "Kuzey"; the vector mean over the sloped pixels stays available as an angle."""
    rng = np.random.default_rng(0)
    slope = [0.5] * 97 + [2.1] * 3
    aspect = list(rng.uniform(0, 360, 97)) + [0.0] * 3
    stats = suitability.statistics(_samples(slope, aspect))
    assert stats["slope_deg"]["mean"] < terrain.FLAT_SLOPE_DEG
    assert stats["aspect"]["label"] == terrain.FLAT_LABEL
    assert stats["aspect"]["flat_share_pct"] == 97.0
    # a sloped site keeps its direction label
    steep = suitability.statistics(_samples([10.0] * 50, [180.0] * 50))
    assert steep["aspect"]["label"] == "Güney"


def test_point_mode_aspect_label_agrees_with_v1_on_mostly_flat_ground(world):
    """A gentle 1 deg plane with a narrow 3 deg north-facing strip inside the 100 m disc: V1 says "Düz"."""
    lat0, lon0 = ANKARA
    gentle, strip = plane(1.0, 90.0, lat0, lon0), plane(3.0, 0.0, lat0, lon0)
    world.zfunc = lambda lat, lon: np.where(np.abs(lon - lon0 - 0.0006) < 0.00015, strip(lat, lon), gentle(lat, lon))
    v1 = terrain.terrain(lat0, lon0)["area_mean"]
    stats = suitability.point_terrain(lat0, lon0)
    assert v1["aspect_label"] == terrain.FLAT_LABEL
    assert stats["slope_deg"]["max"] >= terrain.FLAT_SLOPE_DEG  # some sloped pixels exist
    assert stats["aspect"]["label"] == v1["aspect_label"]


def test_aspect_free_limit_is_stated_as_an_assumption_in_the_answer():
    text = suitability.thresholds()["aspect"]["source"]
    assert f"{suitability._tr(config.SUITABILITY_ASPECT_FREE_DEG)}°" in text
    assert "varsayım" in text


def test_slope_full_limit_source_is_marked_secondary():
    assert "ikincil kaynak" in suitability.thresholds()["slope"]["source"]


def _box(west, south, east, north):
    return {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, north], [west, south]]]}


@pytest.mark.parametrize("shift", [0.0, 1e-7])
def test_pixel_centres_on_the_polygon_edge_follow_a_half_open_rule(world, shift):
    """A 9 x 9 arcsec box whose edges lie exactly on GLO-30 pixel centres: west and south edges count, east and
    north do not, so the count equals the area (81 pixels), the same as for a box shifted off the centres."""
    box_ = _box(35.0 + shift, 39.0 + shift, 35.0025 + shift, 39.0025 + shift)
    stats = suitability.site_terrain(geometry.analyse(box_))
    assert stats["samples"]["inside_pixels"] == 81


def test_edge_aligned_large_box_matches_its_area(world):
    stats = suitability.site_terrain(geometry.analyse(_box(35.0, 39.0, 35.01, 39.01)))
    assert stats["samples"]["inside_pixels"] == 36 * 36


def test_negative_zero_weight_is_echoed_as_zero():
    checked = suitability.check_weights({"slope": -0.0, "aspect": 0.5, "energy": 0.5})
    assert math.copysign(1.0, checked["slope"]) == 1.0


def test_huge_integer_weight_is_a_422_not_a_500(world):
    with pytest.raises(ApiError) as info:
        suitability.check_weights({"slope": 10**400, "aspect": 0, "energy": 0})
    assert info.value.error_code == "invalid_weights" and info.value.status_code == 422
    r = client.post("/api/suitability", json={"lat": ANKARA[0], "lon": ANKARA[1], "weights": {"slope": 10**400, "aspect": 0, "energy": 0}})
    error_of(r, 422, "invalid_weights")


def test_unknown_site_is_a_404_even_with_bad_weights(world, db):
    error_of(client.post("/api/sites/999/suitability", json={"weights": {"slope": 1}}), 404, "site_not_found")


@pytest.mark.parametrize("body", [{"lat": True, "lon": 32.85}, {"lat": 39.92, "lon": False}])
def test_boolean_coordinates_are_a_422(world, body):
    error_of(client.post("/api/suitability", json=body), 422, "invalid_request")


def test_result_saved_during_a_geometry_patch_is_not_current(world, db, monkeypatch):
    """The score is computed for the geometry read at the start; a PATCH that lands while it runs must not make
    the stored row look current for the new geometry."""
    project = client.post("/api/projects", json={"name": "P"}).json()
    site = client.post(f"/api/projects/{project['id']}/sites", json={"name": "S", "geometry": rect(*ANKARA, 600, 400)}).json()
    old_hash = store.get_site(site["id"])["geometry_hash"]
    inner = pv.load

    def patching_load(lat, lon):
        r = client.patch(f"/api/sites/{site['id']}", json={"geometry": rect(*ANKARA, 900, 700)})
        assert r.status_code == 200
        return inner(lat, lon)

    monkeypatch.setattr(pv, "load", patching_load)
    body = client.post(f"/api/sites/{site['id']}/suitability", json={}).json()
    assert body["site"]["geometry_hash"] == old_hash
    row = store.list_results(site["id"], "suitability")[0]
    assert row["geometry_hash"] == old_hash
    assert row["geometry_current"] is False


def test_suitability_result_goes_stale_after_a_geometry_patch(world, db):
    project = client.post("/api/projects", json={"name": "P"}).json()
    site = client.post(f"/api/projects/{project['id']}/sites", json={"name": "S", "geometry": rect(*ANKARA, 600, 400)}).json()
    client.post(f"/api/sites/{site['id']}/suitability", json={})
    assert store.list_results(site["id"], "suitability")[0]["geometry_current"] is True
    client.patch(f"/api/sites/{site['id']}", json={"geometry": rect(*ANKARA, 900, 700)})
    assert store.list_results(site["id"], "suitability")[0]["geometry_current"] is False


def test_identical_cold_terrain_requests_compute_once(world, monkeypatch):
    import threading
    import time as _time

    inner = horizon.load_grid

    def slow_grid(*args, **kwargs):
        _time.sleep(0.2)
        return inner(*args, **kwargs)

    monkeypatch.setattr(horizon, "load_grid", slow_grid)
    site = geometry.analyse(rect(*ANKARA, 600, 400))
    barrier = threading.Barrier(4)
    results = []

    def run():
        barrier.wait()
        results.append(suitability.site_terrain(site))

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 4 and all(r == results[0] for r in results)
    assert len(world.grid_calls) == 1


# --- Network --------------------------------------------------------------------------------------------


@pytest.mark.network
def test_network_harran_point_scores_high_on_terrain(tmp_path, monkeypatch):
    result = suitability.evaluate(lat=36.95, lon=38.95)
    assert result["components"]["slope"]["score"] >= 90
    assert result["components"]["aspect"]["score"] >= 90
    assert result["energy"]["kwh_per_kwp"] > 1500
    assert 0 <= result["score"] <= 100


@pytest.mark.network
def test_network_erciyes_north_scores_below_south():
    north = suitability.evaluate(lat=38.56, lon=35.447)
    south = suitability.evaluate(lat=38.50, lon=35.447)
    assert north["components"]["aspect"]["score"] < south["components"]["aspect"]["score"]
    assert north["score"] < south["score"]


@pytest.mark.network
def test_network_harran_polygon():
    result = suitability.evaluate(geometry=rect(36.95, 38.95, 600, 400))
    assert result["terrain"]["dem"]["source_id"] == "glo30"
    assert result["terrain"]["samples"]["pixel_count"] > 200
    assert result["confidence"]["level"] in ("yüksek", "orta")
    assert result["score"] is not None
