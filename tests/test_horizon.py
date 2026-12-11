"""V2-1 terrain horizon: synthetic DEMs (offline), the API, and real-data relations (network)."""

import dataclasses
import json
import math
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from shapely.geometry import box

from backend import boundaries, cache, config, horizon, http_client, pvgis, solar, terrain
from backend.main import app

client = TestClient(app)
TODAY = date(2026, 11, 7)  # period 1 Nov 2025 .. 31 Oct 2026
LAT0, LON0 = 39.5, 35.5  # middle of tile N39 E035
FLAT = 1000.0
TILE = "N39_00_E035_00"
EAST_TILE = "N39_00_E036_00"


def small(**overrides) -> horizon.Params:
    """Default parameters with a small radius so the synthetic tests stay fast."""
    base = dataclasses.replace(horizon.Params.default(), radius_m=3000.0, near_radius_m=1000.0)
    return dataclasses.replace(base, **overrides)


def pixel_tile_mask(lat, lon, res, tiles):
    """The measured tile convention: a tile holds latitude centres L+res .. L+1 and longitude centres M .. M+1-res."""
    tile_lat = np.ceil(lat - res / 4) - 1
    tile_lon = np.floor(lon + res / 4)
    allowed = np.zeros(lat.shape, dtype=bool)
    for name in tiles:
        allowed |= (tile_lat == int(name[1:3])) & (tile_lon == int(name[8:11]))
    return allowed


@pytest.fixture
def dem(monkeypatch, tmp_path):
    """Synthetic DEM. Set dem.funcs[source] = f(lat, lon) -> z (NaN allowed) and dem.land to a polygon."""

    class State:
        funcs = {"glo30": lambda la, lo: np.full(la.shape, FLAT), "glo90": lambda la, lo: np.full(la.shape, FLAT)}
        land = box(20, 30, 50, 46)
        calls = []

    def fake_read(source_id, west, south, east, north, tiles):
        res = terrain.SOURCES[source_id]["res_arcsec"] / 3600.0
        rows, cols = round((north - south) / res), round((east - west) / res)
        lat = north - res / 2 - np.arange(rows) * res
        lon = west + res / 2 + np.arange(cols) * res
        la, lo = np.meshgrid(lat, lon, indexing="ij")
        z = np.asarray(State.funcs[source_id](la, lo), dtype=np.float32)
        z = np.where(pixel_tile_mask(la, lo, res, tiles), z, np.nan).astype(np.float32)
        State.calls.append(source_id)
        return z

    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(terrain, "read_region", fake_read)
    monkeypatch.setattr(boundaries, "land_polygon", lambda: State.land)
    cache.configure(root=tmp_path)
    solar.set_today(lambda: TODAY)
    yield State
    solar.set_today(None)
    cache.configure()


def tiles(glo30=(TILE, EAST_TILE), glo90=(TILE, EAST_TILE)):
    return {"glo30": frozenset(glo30), "glo90": frozenset(glo90), "margin_km": 60.0}


def polar(lat, lon):
    return horizon.distance_bearing(LAT0, LON0, lat, lon, config.EARTH_RADIUS_M)


def observer_z(params) -> float:
    return FLAT + params.observer_height_m


def expected_angle(height_above_flat, d, params):
    return math.degrees(math.atan2(FLAT + height_above_flat - horizon.curvature_drop(d, params.refraction_k, params.earth_radius_m) - observer_z(params), d))


# Geometry helpers -------------------------------------------------------------------------------


def test_bearings_follow_the_compass():
    d, az = horizon.distance_bearing(39.5, 35.5, np.array([39.6, 39.5, 39.4, 39.5]), np.array([35.5, 35.6, 35.5, 35.4]), config.EARTH_RADIUS_M)
    assert np.allclose(az, [0.0, 90.0, 180.0, 270.0], atol=0.1)
    assert d[0] == pytest.approx(0.1 * math.pi / 180 * config.EARTH_RADIUS_M, rel=1e-6)


def test_curvature_drop_with_refraction():
    # d^2 (1 - k) / 2R at 20 km: 4e8 * 0.87 / 12,742,000 = 27.31 m
    assert horizon.curvature_drop(20_000.0, 0.13, 6_371_000.0) == pytest.approx(27.31, abs=0.01)
    assert horizon.curvature_drop(20_000.0, 1.0, 6_371_000.0) == 0.0


def test_profile_interpolates_across_north():
    values = np.zeros(360)
    values[359], values[0] = 10.0, 20.0
    prof = horizon.Profile(values, 1.0)
    assert prof.at(359.5) == pytest.approx(15.0)
    assert prof.at(-0.5) == pytest.approx(15.0)
    assert prof.at(720.0) == pytest.approx(20.0)


def test_sun_hidden_below_terrain_and_below_zero():
    prof = horizon.Profile(np.full(360, 5.0), 1.0)
    assert prof.sun_hidden(np.array([180.0, 180.0, 180.0]), np.array([4.9, 5.1, -1.0])).tolist() == [True, False, True]


def test_sectors_join_across_north():
    flags = np.zeros(360, dtype=bool)
    flags[355:] = True
    flags[:4] = True
    flags[90:93] = True
    assert horizon.sectors(flags, 1.0) == [[90.0, 92.0], [355.0, 3.0]]
    assert horizon.sectors(np.ones(360, dtype=bool), 1.0) == [[0.0, 359.0]]
    assert horizon.sectors(np.zeros(360, dtype=bool), 1.0) == []


def test_direction_labels():
    assert [horizon.direction_label(a) for a in (0, 44, 46, 180, 359)] == ["Kuzey", "Kuzeydoğu", "Kuzeydoğu", "Güney", "Kuzey"]


# Synthetic terrain ------------------------------------------------------------------------------


def test_flat_ground_has_no_horizon(dem):
    result = horizon.compute(LAT0, LON0, small(), tiles())
    assert result.profile.elevation_deg.max() == 0.0
    assert not result.lower_bound.any()
    assert result.ground_elevation_m == pytest.approx(FLAT)


def test_single_mountain_far_away(dem):
    """A 300 m wide block 15 km to the south-east, 900 m above the plain (far zone, GLO-90)."""
    params = small(radius_m=20_000.0, near_radius_m=5_000.0)
    centre_d, centre_az, half = 15_000.0, 135.0, 150.0

    def block(la, lo):
        d, az = polar(la, lo)
        along = d * np.cos(np.radians(az - centre_az)) - centre_d
        across = d * np.sin(np.radians(az - centre_az))
        return np.where((np.abs(along) <= half) & (np.abs(across) <= half), FLAT + 900.0, FLAT)

    dem.funcs["glo90"] = block
    dem.funcs["glo30"] = block
    result = horizon.compute(LAT0, LON0, params, tiles())
    prof = result.profile.elevation_deg
    nearest = expected_angle(900.0, centre_d - half, params)
    farthest = expected_angle(900.0, centre_d + half, params)
    assert farthest - 0.05 <= prof[135] <= nearest + 0.05
    assert prof[131] == 0.0 and prof[139] == 0.0  # the block spans about +-0.6 deg
    assert prof[[90, 180, 270, 0]].max() == 0.0


@pytest.mark.parametrize("distance_m, zone", [(2_000.0, "near"), (15_000.0, "far")])
def test_near_and_far_distance_accuracy(dem, distance_m, zone):
    """A ring wall at a known distance: the angle matches atan((h - drop - z0) / d) in every direction."""
    params = small(radius_m=20_000.0, near_radius_m=5_000.0)
    height = 400.0

    def ring(la, lo):
        d, _ = polar(la, lo)
        return np.where(np.abs(d - distance_m) <= 60.0, FLAT + height, FLAT)

    dem.funcs["glo30"] = ring
    dem.funcs["glo90"] = ring
    prof = horizon.compute(LAT0, LON0, params, tiles()).profile.elevation_deg
    lo, hi = expected_angle(height, distance_m + 60.0, params), expected_angle(height, distance_m - 60.0, params)
    assert prof.min() >= lo - 0.05 and prof.max() <= hi + 0.05, zone


def test_curvature_lowers_a_distant_wall(dem):
    params = small(radius_m=20_000.0, near_radius_m=5_000.0)

    def ring(la, lo):
        d, _ = polar(la, lo)
        return np.where(np.abs(d - 18_000.0) <= 100.0, FLAT + 200.0, FLAT)

    dem.funcs["glo90"] = ring
    with_curvature = horizon.compute(LAT0, LON0, params, tiles()).profile.elevation_deg.mean()
    flat_earth = horizon.compute(LAT0, LON0, dataclasses.replace(params, refraction_k=1.0), tiles()).profile.elevation_deg.mean()
    drop = horizon.curvature_drop(18_000.0, 0.13, config.EARTH_RADIUS_M)
    assert flat_earth - with_curvature == pytest.approx(math.degrees(drop / 18_000.0), abs=0.02)


def _ridge(la, lo):
    """A one-pixel-wide ridge 50 m high on an arc 300 m away, from azimuth 150 to 210."""
    d, az = polar(la, lo)
    return np.where((np.abs(d - 300.0) <= 15.0) & (az >= 150.0) & (az <= 210.0), FLAT + 50.0, FLAT)


def test_narrow_ridge_has_no_gaps_with_the_extent_method(dem):
    dem.funcs["glo30"] = _ridge
    params = small()
    prof = horizon.compute(LAT0, LON0, params, tiles()).profile.elevation_deg
    low, high = expected_angle(50.0, 315.0, params), expected_angle(50.0, 285.0, params)
    ridge = prof[152:209]
    assert ridge.min() >= low - 0.05 and ridge.max() <= high + 0.05  # no gap, no extra height
    assert prof[:144].max() == 0.0 and prof[217:].max() == 0.0  # nothing outside the ridge's angular width


def test_narrow_ridge_shows_gaps_with_the_centre_method(dem):
    dem.funcs["glo30"] = _ridge
    prof = horizon.compute(LAT0, LON0, small(angular="center"), tiles()).profile.elevation_deg
    assert (prof[152:209] == 0.0).sum() >= 10  # why the extent method is the default


def test_near_pixel_covers_several_degrees(dem):
    """One 20 m high pixel about 120 m north: about 30 m wide, it covers about +-7 deg seen from there."""
    target_lat = LAT0 + 120.0 / terrain.METERS_PER_DEGREE
    res = 1 / 3600

    def spike(la, lo):
        hit = (np.abs(la - target_lat) <= res / 2) & (np.abs(lo - LON0) <= res / 2)
        return np.where(hit, FLAT + 20.0, FLAT)

    dem.funcs["glo30"] = spike
    params = small()
    prof = horizon.compute(LAT0, LON0, params, tiles()).profile.elevation_deg
    d, _ = polar(np.array([round(target_lat / res) * res]), np.array([round(LON0 / res) * res]))
    angle = expected_angle(20.0, float(d[0]), params)
    covered = np.flatnonzero(prof > 0)
    assert prof.max() == pytest.approx(angle, abs=0.05)
    assert {0, 3, 357}.issubset(set(covered)) and not {15, 345}.intersection(set(covered))
    centre_only = horizon.compute(LAT0, LON0, small(angular="center"), tiles()).profile.elevation_deg
    assert np.count_nonzero(centre_only) == 1


def test_near_pixel_extent_follows_its_corners(dem):
    """Regression (review): a pixel ~124 m away covers the bins between its corner bearings, not the
    narrower range its centre width at the centre distance would give (+-5.5 deg instead of +-6.3)."""
    res = 1 / 3600
    m = round((LAT0 + 124.0 / terrain.METERS_PER_DEGREE) / res)
    k = round(LON0 / res)
    dem.funcs["glo30"] = lambda la, lo: np.where((np.rint(la / res) == m) & (np.rint(lo / res) == k), FLAT + 40.0, FLAT)
    prof = horizon.compute(LAT0, LON0, small(), tiles()).profile.elevation_deg
    corner_lat = np.array([m - 0.5, m - 0.5, m + 0.5, m + 0.5]) * res
    corner_lon = np.array([k - 0.5, k + 0.5, k - 0.5, k + 0.5]) * res
    _, az = polar(corner_lat, corner_lon)
    offsets = (az + 180.0) % 360.0 - 180.0
    expected = {b % 360 for b in range(math.ceil(offsets.min()), math.floor(offsets.max()) + 1)}
    assert set(np.flatnonzero(prof > 0)) == expected
    assert 6 in expected and 354 in expected


def test_cells_read_with_another_tile_list_are_not_reused(dem):
    """Regression (review): cells stored while a tile was missing (NaN) must not serve a fuller list."""
    res = 1 / 3600
    grid, _ = horizon.load_grid("glo30", LON0 - 0.01, LAT0 - 0.01, LON0 + 0.01, LAT0 + 0.01, frozenset())
    assert np.isnan(grid.z).all()
    grid, stats = horizon.load_grid("glo30", LON0 - 0.01, LAT0 - 0.01, LON0 + 0.01, LAT0 + 0.01, frozenset({TILE}))
    assert stats["cells_read"] == stats["cells"] and np.isfinite(grid.z).all()
    assert grid.nearest(np.array([LAT0]), np.array([LON0]))[0] == pytest.approx(FLAT)
    assert res  # pixel size used by the grid


def test_exclusion_drops_the_closest_pixels(dem):
    # A 30 m tree line 40-90 m around the point (the DSM has trees in it).
    dem.funcs["glo30"] = lambda la, lo: np.where((polar(la, lo)[0] > 40.0) & (polar(la, lo)[0] < 90.0), FLAT + 30.0, FLAT)
    assert horizon.compute(LAT0, LON0, small(exclusion_m=100.0), tiles()).profile.elevation_deg.max() == 0.0
    assert horizon.compute(LAT0, LON0, small(exclusion_m=0.0), tiles()).profile.elevation_deg.max() > 10.0


# Sources and missing data -----------------------------------------------------------------------


def test_glo90_replaces_missing_glo30_tiles_in_the_near_zone(dem):
    dem.funcs["glo90"] = lambda la, lo: np.where((polar(la, lo)[1] < 180.0) & (polar(la, lo)[0] > 150.0), FLAT + 300.0, FLAT)
    result = horizon.compute(LAT0, LON0, small(), tiles(glo30=()))
    assert result.pixels["near"]["fallback"] > 0 and result.pixels["near"]["primary"] == 0
    assert result.observer_source == "glo90"
    assert result.profile.elevation_deg[90] > 5.0  # the GLO-90 heights were used


def test_glo30_voids_are_filled_pixel_by_pixel(dem):
    void_lat = LAT0 + 500.0 / terrain.METERS_PER_DEGREE
    dem.funcs["glo30"] = lambda la, lo: np.where(np.abs(la - void_lat) < 0.0005, np.nan, FLAT)
    dem.funcs["glo90"] = lambda la, lo: np.where(np.abs(la - void_lat) < 0.002, FLAT + 100.0, FLAT)
    result = horizon.compute(LAT0, LON0, small(), tiles())
    near = result.pixels["near"]
    assert near["fallback"] > 0 and near["primary"] > 10 * near["fallback"]  # only the void, not the tile
    assert result.profile.elevation_deg[0] > 5.0  # the void row north got GLO-90's 100 m


def test_glo30_replaces_missing_glo90_tiles_in_the_far_zone(dem):
    dem.funcs["glo30"] = lambda la, lo: np.where(lo > 36.0, FLAT + 500.0, FLAT)
    result = horizon.compute(39.5, 35.97, small(radius_m=6_000.0, near_radius_m=1_000.0), tiles(glo90=(TILE,)))
    assert result.pixels["far"]["fallback"] > 0
    assert result.profile.elevation_deg[90] > 5.0


def test_missing_land_is_reported_and_marks_lower_bounds(dem):
    params = small(radius_m=6_000.0, near_radius_m=1_000.0)
    result = horizon.compute(39.5, 35.97, params, tiles(glo30=(TILE,), glo90=(TILE,)))
    assert result.pixels["far"]["missing_land"] > 0
    assert result.lower_bound[90] and not result.lower_bound[270]
    assert result.profile.elevation_deg[90] == 0.0  # what is known; the flag says it may be higher


def test_sea_without_dem_counts_as_zero_metres(dem):
    dem.land = box(20, 30, 35.96, 46)  # the coast 3.4 km west of the missing tile, beyond the band
    result = horizon.compute(39.5, 35.97, small(radius_m=6_000.0, near_radius_m=1_000.0), tiles(glo30=(TILE,), glo90=(TILE,)))
    far = result.pixels["far"]
    assert far["sea"] > 0 and far["missing_land"] == 0 and far["missing_coast"] == 0
    assert not result.lower_bound.any()


def test_coastal_band_is_missing_data(dem):
    dem.land = box(20, 30, 36.002, 46)  # coast 170 m inside the missing tile: inside the 500 m band
    result = horizon.compute(39.5, 35.97, small(radius_m=6_000.0, near_radius_m=1_000.0), tiles(glo30=(TILE,), glo90=(TILE,)))
    far = result.pixels["far"]
    assert far["missing_coast"] > 0 and far["sea"] > 0
    assert result.lower_bound[90]


def test_mixed_tile_is_classified_pixel_by_pixel(dem):
    """Half of the missing tile is land, half sea: both kinds appear, not one decision for the tile."""
    dem.land = box(20, 30, 50, 39.5)  # land south of 39.5, sea north of it
    result = horizon.compute(39.5, 35.97, small(radius_m=6_000.0, near_radius_m=1_000.0, coast_band_m=0.0), tiles(glo30=(TILE,), glo90=(TILE,)))
    far = result.pixels["far"]
    assert far["missing_land"] > 0 and far["sea"] > 0


def test_classify_land_band():
    land = box(35.0, 39.0, 36.0, 40.0)
    lat = np.array([39.5, 39.5, 39.5, 39.5])
    lon = np.array([35.5, 36.003, 36.02, 35.999])  # inside, 250 m out, 1.7 km out, 85 m in
    codes = horizon.classify_land(39.5, 35.5, lat, lon, 500.0, land)
    assert codes.tolist() == [horizon.LAND_CODE, horizon.UNCERTAIN_CODE, horizon.SEA_CODE, horizon.UNCERTAIN_CODE]


def test_dem_cells_are_cached(dem):
    horizon.compute(LAT0, LON0, small(), tiles())
    reads = len(dem.calls)
    horizon.compute(LAT0, LON0, small(), tiles())
    assert len(dem.calls) == reads


def test_cells_sit_on_pixel_edges(dem, monkeypatch):
    seen = []
    real = terrain.read_region

    def check(source_id, west, south, east, north, tiles_):
        res = terrain.SOURCES[source_id]["res_arcsec"] / 3600.0
        for edge in (west, south, east, north):
            assert abs((edge / res + 0.5) - round(edge / res + 0.5)) < 1e-6
        seen.append(source_id)
        return real(source_id, west, south, east, north, tiles_)

    monkeypatch.setattr(terrain, "read_region", check)
    horizon.compute(LAT0, LON0, small(), tiles())
    assert seen


def test_region_tiles_follow_the_measured_convention():
    res = 1 / 3600
    # A cell whose lowest row is latitude 39.0 needs the N38 tile (its top row is the whole degree).
    assert terrain.region_tiles("glo30", 36.0 - res / 2, 39.0 - res / 2, 36.05 - res / 2, 39.05 - res / 2) == ["N38_00_E036_00", "N39_00_E036_00"]
    assert terrain.region_tiles("glo30", 35.95 - res / 2, 38.95 - res / 2, 36.0 - res / 2, 39.0 - res / 2) == ["N38_00_E035_00"]


# Sun --------------------------------------------------------------------------------------------


def test_daylight_blocking_extremes():
    period = solar.last_full_months(TODAY)
    none = horizon.daylight_blocking(horizon.Profile(np.zeros(360), 1.0), LAT0, LON0, 1000.0, period, 30)
    allb = horizon.daylight_blocking(horizon.Profile(np.full(360, 90.0), 1.0), LAT0, LON0, 1000.0, period, 30)
    assert none["blocked_pct"] == 0.0 and allb["blocked_pct"] == 100.0
    assert 4300 < none["daylight_h"] < 4500  # about half the year
    assert len(none["monthly"]) == 12
    monthly = {m["month"]: m["daylight_h"] for m in none["monthly"]}
    assert sum(monthly.values()) == pytest.approx(none["daylight_h"], abs=0.5)
    assert monthly["2025-12"] < monthly["2026-06"] and list(monthly)[0] == "2025-11"


def test_solstice_day_times_and_terrain():
    prof = horizon.Profile(np.zeros(360), 1.0)
    winter = horizon.solstice_day(prof, LAT0, LON0, 1000.0, date(2025, 12, 21), 1)
    assert winter["sunrise"] == winter["first_visible"] and winter["sunset"] == winter["last_visible"]
    assert "07:00" < winter["sunrise"] < "08:30" and "16:00" < winter["sunset"] < "17:30"
    south_wall = np.zeros(360)
    south_wall[90:271] = 30.0  # winter sun stays below 30 deg here
    hidden = horizon.solstice_day(horizon.Profile(south_wall, 1.0), LAT0, LON0, 1000.0, date(2025, 12, 21), 1)
    assert hidden["first_visible"] is None and hidden["visible_min"] == 0


def test_visible_fraction_for_v2_2():
    ends = pd.date_range("2026-06-21 01:00", periods=24, freq="h", tz=solar.ISTANBUL)
    open_sky = horizon.visible_fraction(horizon.Profile(np.zeros(360), 1.0), LAT0, LON0, 1000.0, ends)
    walled = horizon.visible_fraction(horizon.Profile(np.full(360, 80.0), 1.0), LAT0, LON0, 1000.0, ends)
    assert (open_sky["visible_fraction"] == open_sky["daylight_fraction"]).all()
    assert open_sky.loc[ends[11], "daylight_fraction"] == 1.0  # 11:00-12:00
    assert open_sky.loc[ends[0], "daylight_fraction"] == 0.0  # 00:00-01:00
    assert (walled["visible_fraction"] == 0.0).all()
    sunrise_hour = open_sky["daylight_fraction"].between(0.01, 0.99)
    assert sunrise_hour.sum() == 2  # the hours with sunrise and sunset are partly lit
    # Regression (review): the label is the END of the interval. Sunrise at about 05:10 local time
    # falls in the hour labelled 06:00 (05:00-06:00), so that hour is partly lit and 05:00 is dark.
    minutes = pd.date_range("2026-06-21 04:00", "2026-06-21 07:00", freq="1min", tz=solar.ISTANBUL)
    up = horizon.sun_positions(minutes, LAT0, LON0, 1000.0)["apparent_elevation"] > 0
    sunrise = minutes[np.argmax(up.to_numpy())]
    label = sunrise.ceil("h")
    assert 0.0 < open_sky.loc[label, "daylight_fraction"] < 1.0
    assert open_sky.loc[label - pd.Timedelta(hours=1), "daylight_fraction"] == 0.0
    with pytest.raises(ValueError):
        horizon.visible_fraction(horizon.Profile(np.zeros(360), 1.0), LAT0, LON0, 1000.0, pd.date_range("2026-06-21", periods=2, freq="h"))


# Data files -------------------------------------------------------------------------------------


def test_land_polygon_covers_every_horizon_search():
    turkey, land = boundaries._geometries()
    minx, miny, maxx, maxy = turkey.bounds
    reach_km = max(config.HORIZON_RADIUS_KM, horizon.horizon_tiles()["margin_km"])
    dlat = reach_km / 111.32
    dlon = reach_km / (111.32 * math.cos(math.radians(maxy + dlat)))
    region = box(minx - dlon, miny - dlat, maxx + dlon, maxy + dlat)
    assert boundaries.REGION_BOX.contains(region.buffer(1.0))  # a degree to spare on every side
    assert land.bounds == pytest.approx((18.0, 30.0, 52.0, 48.0))


def test_horizon_tile_list_holds_v1_tiles_and_neighbours():
    data = json.loads((config.BOUNDARIES_DIR / "dem_tiles_tr.json").read_text(encoding="utf-8"))
    ht = data["horizon_tiles"]
    assert ht["margin_km"] >= config.HORIZON_RADIUS_KM
    assert set(data["glo30_available"]) <= set(ht["glo30"])
    assert set(data["glo30_missing_use_glo90"]) <= set(ht["glo90"]) - set(ht["glo30"])
    assert "N40_00_E045_00" in ht["glo90"] and "N40_00_E045_00" not in ht["glo30"]  # Armenia: GLO-90 only
    assert "N36_00_E036_00" in ht["glo30"]  # Syria next to Hatay


# PVGIS ------------------------------------------------------------------------------------------

FIXTURE = Path(__file__).parent / "fixtures" / "pvgis" / "printhorizon_erciyes_north.json"


@pytest.mark.parametrize("a, az", [(0.0, 180.0), (-90.0, 90.0), (90.0, 270.0), (-180.0, 0.0), (180.0, 0.0), (7.5, 187.5)])
def test_pvgis_azimuth_to_north(a, az):
    assert pvgis.to_north_azimuth(a) == pytest.approx(az)


def test_pvgis_parse_recorded_answer():
    parsed = pvgis.parse_horizon(json.loads(FIXTURE.read_text(encoding="utf-8")))
    assert len(parsed["azimuth_deg"]) == 48 and parsed["azimuth_deg"][0] == 0.0 and parsed["azimuth_deg"][-1] == 352.5
    assert parsed["elevation_deg"][parsed["azimuth_deg"].index(180.0)] == 18.0  # A = 0 is south
    assert parsed["ground_elevation_m"] == 2807.0


@pytest.mark.parametrize("body", [{}, {"outputs": {}}, {"outputs": {"horizon_profile": "x"}}, {"outputs": {"horizon_profile": [{"A": 0}]}}])
def test_pvgis_parse_rejects_bad_bodies(body):
    with pytest.raises(ValueError):
        pvgis.parse_horizon(body)


@pytest.fixture
def pvgis_http(tmp_path):
    cache.configure(root=tmp_path)
    answer = {"value": json.loads(FIXTURE.read_text(encoding="utf-8"))}
    calls = []

    def handler(request):
        calls.append(request)
        value = answer["value"]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, int):
            return httpx.Response(value, json={"message": "x", "status": value}, request=request)
        if isinstance(value, bytes):
            return httpx.Response(200, content=value, request=request)
        return httpx.Response(200, json=value, request=request)

    http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    yield answer, calls
    http_client.set_client(None)
    cache.configure()


def test_pvgis_success_is_cached(pvgis_http):
    answer, calls = pvgis_http
    first = pvgis.horizon_profile(38.56, 35.447)
    second = pvgis.horizon_profile(38.56, 35.447)
    assert first["available"] and first == second and len(calls) == 1
    assert calls[0].url.path == "/api/v5_3/printhorizon" and calls[0].url.params["outputformat"] == "json"


@pytest.mark.parametrize(
    "value, attempts",
    [(httpx.ConnectTimeout("timeout"), 3), (429, 3), (503, 3), (b"not json", 1), ({"outputs": {}}, 1), (400, 1)],
)
def test_pvgis_failures_answer_unavailable(pvgis_http, value, attempts):
    answer, calls = pvgis_http
    answer["value"] = value
    result = pvgis.horizon_profile(38.56, 35.447)
    assert result["available"] is False and result["message"]
    assert len(calls) == attempts


# API --------------------------------------------------------------------------------------------

HARRAN = (36.95, 38.95)


@pytest.fixture
def api(dem, monkeypatch):
    """The API over a synthetic DEM; PVGIS answers from the recorded body unless replaced."""
    pv = {"value": pvgis.parse_horizon(json.loads(FIXTURE.read_text(encoding="utf-8")))}
    monkeypatch.setattr(pvgis, "horizon_profile", lambda lat, lon: pv["value"] if not isinstance(pv["value"], Exception) else (_ for _ in ()).throw(pv["value"]))
    return dem, pv


def test_api_horizon_shape(api):
    response = client.get("/api/horizon", params={"lat": HARRAN[0], "lon": HARRAN[1]})
    assert response.status_code == 200
    body = response.json()
    assert len(body["profile"]["elevation_deg"]) == 360 and len(body["profile"]["lower_bound"]) == 360
    assert body["max"]["elevation_deg"] == 0.0
    assert body["params"]["observer_height_m"] == 1.5 and body["params"]["refraction_k"] == 0.13
    assert [s["zone"] for s in body["sources"]] == ["near", "far"]
    assert body["sources"][0]["order"][0] == "Copernicus GLO-30, 30 m"
    assert body["missing_data"]["lower_bound_sectors"] == []
    assert body["sun"]["blocked_pct"] == 0.0 and len(body["sun"]["monthly"]) == 12
    assert body["sun"]["paths"]["winter"]["date"] == "2025-12-21" and body["sun"]["paths"]["summer"]["date"] == "2026-06-21"
    assert body["pvgis"]["available"] is True and body["pvgis"]["comparison"]["directions"] == 48


def test_api_horizon_survives_pvgis_failure(api):
    _dem, pv = api
    pv["value"] = RuntimeError("PVGIS down")
    body = client.get("/api/horizon", params={"lat": HARRAN[0], "lon": HARRAN[1]}).json()
    assert len(body["profile"]["elevation_deg"]) == 360
    assert body["pvgis"]["available"] is False and body["pvgis"]["comparison"] is None


def test_api_horizon_is_cached(api, monkeypatch):
    client.get("/api/horizon", params={"lat": HARRAN[0], "lon": HARRAN[1]})
    monkeypatch.setattr(horizon, "compute", lambda *a, **k: (_ for _ in ()).throw(AssertionError("not cached")))
    assert client.get("/api/horizon", params={"lat": HARRAN[0], "lon": HARRAN[1]}).status_code == 200


def test_api_horizon_read_failure_is_a_clear_503(api, monkeypatch):
    monkeypatch.setattr(terrain, "read_region", lambda *a: (_ for _ in ()).throw(OSError("HTTP 500")))
    response = client.get("/api/horizon", params={"lat": HARRAN[0], "lon": HARRAN[1]})
    assert response.status_code == 503
    assert response.json() == {"error_code": "horizon_unavailable", "message": horizon.MSG_UNAVAILABLE}


@pytest.mark.parametrize(
    "lat, lon, code",
    [(37.98, 23.73, "not_in_turkey"), (40.75, 28.25, "not_in_turkey"), (95.0, 30.0, "coordinate_out_of_range")],
)
def test_api_horizon_rejects_points_outside_turkey(api, lat, lon, code):
    response = client.get("/api/horizon", params={"lat": lat, "lon": lon})
    assert response.status_code == 400 and response.json()["error_code"] == code


def test_api_horizon_sea_message_matches_terrain(api):
    body = client.get("/api/horizon", params={"lat": 40.75, "lon": 28.25}).json()
    assert body["message"] == terrain.MSG_NOT_IN_TURKEY[boundaries.STATUS_SEA]


# Real data (network) ----------------------------------------------------------------------------


@pytest.fixture
def real(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    cache.configure(root=tmp_path)
    yield
    cache.configure()


@pytest.mark.network
def test_erciyes_north_sees_the_summit_to_the_south(real):
    result = horizon.compute(38.56, 35.447)
    assert result.profile.at(180.0) > 10.0
    pv = pvgis.horizon_profile(38.56, 35.447)
    assert pv["available"] and pv["elevation_deg"][pv["azimuth_deg"].index(180.0)] > 10.0


@pytest.mark.network
def test_harran_plain_is_open(real):
    """The plain is open. A narrow 23 m object 400 m to the WSW (a building or trees in the DSM, see
    docs/V2_HORIZON_BENCHMARK.md) gives 3.3 deg in a few directions, so the median and the far zone
    are what describe the terrain here."""
    result = horizon.compute(36.95, 38.95)
    assert np.median(result.profile.elevation_deg) < 1.0
    far_only = horizon.compute(36.95, 38.95, dataclasses.replace(horizon.Params.default(), exclusion_m=5_000.0))
    assert far_only.profile.elevation_deg.max() < 2.0


@pytest.mark.network
def test_dogubayazit_agrees_with_pvgis(real):
    result = horizon.compute(39.547, 44.084)
    comparison = horizon.compare_with_pvgis(result.profile, pvgis.horizon_profile(39.547, 44.084))
    assert comparison["mean_abs_diff_deg"] < 1.5
