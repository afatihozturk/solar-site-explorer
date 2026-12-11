"""V2-2 PV production: synthetic weather and horizon (offline), the API, real-data relations (network)."""

import math
from datetime import date

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from backend import cache, config, horizon, pv, solar, terrain
from backend.errors import ApiError
from backend.main import app

client = TestClient(app)
TODAY = date(2026, 11, 7)  # period 1 Nov 2025 .. 31 Oct 2026
LAT, LON = 36.95, 38.95  # Harran (inside Turkey for the API checks)
ALT = 378.0
DERIVED = f"{config.SOLAR_SATELLITE_MODEL}_derived"


def labels():
    period = solar.last_full_months(TODAY)
    return pd.to_datetime([t + "+03:00" for t in period.hours()])


def clear_sky_weather(temp=20.0, wind=2.0):
    """Clear-sky (Ineichen) irradiance at the middle of each hour, labelled with the hour's END, like
    solar.hourly_dataframe(). Dawn and dusk hours (0 < GHI < 80) carry DHI = GHI, DNI = 0 and the
    _derived source, as v1 stores them (Decision 13)."""
    import pvlib

    idx = labels()
    mid = idx - pd.Timedelta(minutes=30)
    cs = pvlib.location.Location(LAT, LON, tz="Etc/GMT-3", altitude=ALT).get_clearsky(mid, model="ineichen")
    ghi, dni, dhi = cs["ghi"].to_numpy(), cs["dni"].to_numpy(), cs["dhi"].to_numpy()
    source = np.full(len(idx), config.SOLAR_SATELLITE_MODEL, dtype=object)
    dusk = (ghi > 0) & (ghi < 80)
    source[dusk] = DERIVED
    dni = np.where(dusk, 0.0, dni)
    dhi = np.where(dusk, ghi, dhi)
    df = pd.DataFrame(
        {"ghi_wm2": ghi, "dni_wm2": dni, "dhi_wm2": dhi, "temp_c": temp, "wind_ms": wind, "source": source},
        index=idx,
    )
    df.index.name = "time"
    return df


def core_with(profile_deg):
    values = np.asarray(profile_deg, dtype=float)
    i = int(np.argmax(values))
    return {
        "profile": {"step_deg": 1.0, "elevation_deg": values.tolist(), "lower_bound": [False] * 360},
        "max": {"elevation_deg": float(values[i]), "azimuth_deg": float(i), "label": horizon.direction_label(i)},
        "params": {"radius_km": 40.0},
    }


def south_wall(height):
    values = np.zeros(360)
    values[120:241] = height
    return values


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Offline inputs; change world.weather, world.area, world.profile before calling pv.compute."""

    class World:
        weather = clear_sky_weather()
        area = {"slope_deg": 0.5, "aspect_deg": None}
        profile = np.zeros(360)
        calls = {"compute": 0}
        solar_warnings = []

    monkeypatch.setattr(solar, "hourly_dataframe", lambda lat, lon: World.weather.copy())
    monkeypatch.setattr(solar, "solar", lambda lat, lon: {"source": {"description": "test"}, "warnings": World.solar_warnings, "grid": {"era5": None}})
    monkeypatch.setattr(terrain, "terrain", lambda lat, lon: {"elevation_m": ALT, "source": "test", "area_mean": World.area})
    monkeypatch.setattr(horizon, "core", lambda lat, lon: core_with(World.profile))
    cache.configure(root=tmp_path)
    solar.set_today(lambda: TODAY)
    yield World
    solar.set_today(None)
    cache.configure()


def hourly_frame(result):
    h = result["hourly"]
    return pd.DataFrame({k: v for k, v in h.items()}, index=pd.to_datetime(h["time"]))


# Model behaviour --------------------------------------------------------------------------------


def test_night_is_zero_and_nothing_is_negative(world):
    h = hourly_frame(pv.compute(LAT, LON))
    for col in ("fixed_south_wh", "terrain_parallel_wh", "fixed_south_wh_no_horizon"):
        values = h[col].astype(float)
        assert (values >= 0).all()
        assert (values[h["ghi_wm2"].astype(float) == 0] == 0).all()


def test_monthly_totals_add_up_to_the_year(world):
    result = pv.compute(LAT, LON)
    for mount in result["mounts"].values():
        assert sum(m["kwh_per_kwp"] for m in mount["monthly"]) == pytest.approx(mount["annual_kwh_per_kwp"], abs=0.2)
        assert [m["month"] for m in mount["monthly"]] == solar.last_full_months(TODAY).months()


def test_hourly_energy_matches_the_annual_figure(world):
    result = pv.compute(LAT, LON)
    h = hourly_frame(result)
    assert h["fixed_south_wh"].astype(float).sum() / 1000.0 == pytest.approx(result["mounts"]["fixed_south"]["annual_kwh_per_kwp"], abs=0.2)


def test_horizon_never_increases_production(world):
    world.profile = south_wall(20.0)
    result = pv.compute(LAT, LON)
    h = hourly_frame(result)
    for name in ("fixed_south", "terrain_parallel"):
        shaded = h[f"{name}_wh"].astype(float)
        open_ = h[f"{name}_wh_no_horizon"].astype(float)
        assert (shaded <= open_ + 1e-6).all()
        assert result["mounts"][name]["horizon_loss_pct"] > 1.0
    assert (h["horizon_visible_ratio"].astype(float).between(0.0, 1.0)).all()


def test_open_horizon_has_no_loss(world):
    result = pv.compute(LAT, LON)
    for mount in result["mounts"].values():
        assert mount["horizon_loss_pct"] == 0.0
        assert mount["annual_kwh_per_kwp"] == mount["annual_kwh_per_kwp_no_horizon"]


def test_solar_position_is_taken_mid_hour(world):
    import pvlib

    df = pv.prepare_weather(world.weather, LAT, LON, ALT)
    sample = df.index[[4000, 4005, 4010]]
    expected = pvlib.solarposition.get_solarposition(sample - pd.Timedelta(minutes=30), LAT, LON, altitude=ALT)
    assert np.allclose(df.loc[sample, "apparent_zenith"], expected["apparent_zenith"])
    at_label = pvlib.solarposition.get_solarposition(sample, LAT, LON, altitude=ALT)
    assert not np.allclose(df.loc[sample, "apparent_zenith"], at_label["apparent_zenith"])


def test_output_keeps_the_v1_labels(world):
    result = pv.compute(LAT, LON)
    assert result["hourly"]["time"][0] == world.weather.index[0].isoformat()
    assert len(result["hourly"]["time"]) == len(world.weather)


def test_peak_hour_contains_solar_noon(world):
    """With mid-hour positions and end-of-hour labels, the best June hour is the one whose interval
    holds solar noon (a shift of half an hour either way would move it)."""
    import pvlib

    h = hourly_frame(pv.compute(LAT, LON))
    day = h.loc["2026-06-21", "fixed_south_wh"].astype(float)
    peak_label = day.idxmax()
    minutes = pd.date_range("2026-06-21 10:00", "2026-06-21 15:00", freq="1min", tz="Etc/GMT-3")
    el = pvlib.solarposition.get_solarposition(minutes, LAT, LON, altitude=ALT)["apparent_elevation"]
    noon = el.idxmax()
    assert peak_label - pd.Timedelta(hours=1) <= noon < peak_label


def test_heat_lowers_and_wind_raises_output(world, monkeypatch):
    """The PVWatts alternative (config name "pvwatts"): its gamma sets the temperature loss."""
    monkeypatch.setattr(config, "PV_DC_MODEL", "pvwatts")
    base = pv.compute(LAT, LON)["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
    world.weather = clear_sky_weather(temp=40.0)
    hot = pv.compute(LAT, LON)["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
    world.weather = clear_sky_weather(temp=20.0, wind=8.0)
    windy = pv.compute(LAT, LON)["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
    assert hot < base < windy
    # gamma = -0.37 %/degC: 20 degC hotter air costs about 7 % at the same irradiance (cell rise unchanged)
    assert 1 - hot / base == pytest.approx(20 * 0.0037, abs=0.02)


def test_heat_lowers_and_wind_raises_output_huld(world, monkeypatch):
    """The default Huld model: near 1,000 W/m2 its temperature coefficient is k'3 = -0.47 %/degC, so
    20 degC hotter air costs about 9 % on clear days (measured 9.6 %; the k4-k6 terms and the lower
    base add a little). Regression (review): the tolerance must tell Huld apart from the PVWatts
    alternative (gamma = -0.37 %/degC, 7.9 % here) and from Huld's "2025" set (k3 = -0.30 %/degC,
    6.3 % here); a band of +-2 points let the PVWatts figure pass."""
    assert config.PV_DC_MODEL == "huld"

    def heat_loss():
        world.weather = clear_sky_weather()
        base = pv.compute(LAT, LON)["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
        world.weather = clear_sky_weather(temp=40.0)
        hot = pv.compute(LAT, LON)["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
        return base, hot

    base, hot = heat_loss()
    world.weather = clear_sky_weather(temp=20.0, wind=8.0)
    windy = pv.compute(LAT, LON)["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
    assert hot < base < windy
    huld_loss = 1 - hot / base
    assert huld_loss == pytest.approx(20 * 0.004702, abs=0.005)
    monkeypatch.setattr(config, "PV_DC_MODEL", "pvwatts")
    pvwatts_base, pvwatts_hot = heat_loss()
    pvwatts_loss = 1 - pvwatts_hot / pvwatts_base
    assert pvwatts_loss != pytest.approx(20 * 0.004702, abs=0.005)
    assert huld_loss - pvwatts_loss > 0.01
    monkeypatch.setattr(config, "PV_DC_MODEL", "huld")
    monkeypatch.setattr(config, "PV_HULD_K_VERSION", "pvgis6")
    newer_base, newer_hot = heat_loss()
    assert 1 - newer_hot / newer_base != pytest.approx(20 * 0.004702, abs=0.005)


def test_missing_hours_are_left_out_and_reported(world):
    w = clear_sky_weather()
    noon_rows = np.flatnonzero(w.index.hour == 13)[:10]
    w.iloc[noon_rows, w.columns.get_loc("ghi_wm2")] = np.nan
    w.iloc[noon_rows, w.columns.get_loc("dni_wm2")] = np.nan
    w.iloc[noon_rows, w.columns.get_loc("dhi_wm2")] = np.nan
    w.iloc[noon_rows, w.columns.get_loc("source")] = "missing"
    # Temperature is taken at mid-hour from the two ends of the interval; with both 14:00 and 15:00
    # missing, the hour labelled 15:00 has no temperature (the one labelled 14:00 still has 13:00).
    t14 = np.flatnonzero(w.index.hour == 14)[:5]
    w.iloc[t14, w.columns.get_loc("temp_c")] = np.nan
    w.iloc[t14 + 1, w.columns.get_loc("temp_c")] = np.nan
    temp_rows = t14 + 1
    world.weather = w
    result = pv.compute(LAT, LON)
    q = result["data_quality"]
    assert q["missing_irradiance_hours"] == 10 and q["missing_weather_hours"] == 5
    assert q["hours_by_basis"]["missing"] == 10
    assert any("10 saat" in x for x in result["warnings"]) and any("5 saat" in x for x in result["warnings"])
    h = hourly_frame(result)
    assert h.iloc[noon_rows]["fixed_south_wh"].isna().all() and h.iloc[temp_rows]["fixed_south_wh"].isna().all()
    november = next(m for m in result["mounts"]["fixed_south"]["monthly"] if m["month"] == "2025-11")
    assert november["missing_hours"] == 15 and november["missing"] is False


# DC model: Huld (default) and the PVWatts alternative ---------------------------------------------


def test_huld_coefficients_are_pvgis_crystsi_current():
    """pvlib's "pvgis5" c-Si set is the "CSi Current" column of PVGIS's documentation (section 5.2.3).
    That PVGIS 5.3 uses it for pvtechchoice=crystSi is inferred from the names (the pages do not say)."""
    assert config.PV_DC_MODEL == "huld" and config.PV_HULD_CELL_TYPE == "csi" and config.PV_HULD_K_VERSION == "pvgis5"
    assert pv.huld_k() == (-0.017237, -0.040465, -0.004702, 0.000149, 0.000170, 0.000005)


def _single_hour(e_wm2, temp=30.0, wind=2.0):
    """One usable midday hour with all plane irradiance diffuse, so the effective irradiance is E
    exactly (the IAM applies to the direct part only)."""
    idx = pd.DatetimeIndex(["2026-06-21 13:00"]).tz_localize("Etc/GMT-3")
    df = pd.DataFrame({"usable": [True], "temp_air": [temp], "wind_speed": [wind]}, index=idx)
    poa = pd.DataFrame({"poa_global": [e_wm2], "poa_direct": [0.0], "poa_diffuse": [e_wm2]}, index=idx)
    return df, poa


@pytest.mark.parametrize("e", [80.0, 300.0, 950.0])
def test_huld_runs_on_the_sapm_module_temperature(e):
    """Huld takes the module (back-surface) temperature; SAPM's cell temperature is 3 degC x E/1000
    higher. The DC after the PVWatts system losses is pvlib's huld on T_m, not on T_c."""
    from pvlib import pvarray, temperature

    df, poa = _single_hour(e)
    _ac, cell, dc = pv.convert(df, poa, LAT, LON, ALT, 30.0, 180.0, dc_model="huld")
    p = temperature.TEMPERATURE_MODEL_PARAMETERS["sapm"]["open_rack_glass_polymer"]
    t_mod = temperature.sapm_module(e, 30.0, 2.0, p["a"], p["b"])
    assert cell.iloc[0] == pytest.approx(t_mod + 3.0 * e / 1000.0)
    keep = 1 - 0.1142
    expected = pvarray.huld(np.array([e]), np.array([t_mod]), 1000.0, cell_type="csi", k_version="pvgis5")[0] * keep
    on_cell = pvarray.huld(np.array([e]), np.array([cell.iloc[0]]), 1000.0, cell_type="csi", k_version="pvgis5")[0] * keep
    assert dc.iloc[0] == pytest.approx(expected, rel=1e-4)
    assert abs(expected - on_cell) > 1e-3 * e / 1000.0  # the two temperatures give different results


def test_pvwatts_alternative_runs_on_the_cell_temperature():
    from pvlib import pvsystem

    df, poa = _single_hour(600.0)
    _ac, cell, dc = pv.convert(df, poa, LAT, LON, ALT, 30.0, 180.0, dc_model="pvwatts")
    expected = pvsystem.pvwatts_dc(600.0, cell.iloc[0], 1000.0, config.PV_GAMMA_PDC) * (1 - 0.1142)
    assert dc.iloc[0] == pytest.approx(expected, rel=1e-4)


def test_huld_loses_efficiency_in_low_light_and_is_never_negative():
    """At 25 degC the relative efficiency is 1 at 1,000 W/m2, about 0.83 at 100 W/m2; below about
    6 W/m2 the polynomial turns negative and the DC is 0."""
    from pvlib import pvarray

    t = np.full(4, 25.0)
    g = np.array([1000.0, 100.0, 3.0, 0.0])
    p = pv.huld_dc_power(g, t, 1000.0)
    assert p[0] == pytest.approx(1000.0) and p[1] / 100.0 == pytest.approx(0.825, abs=0.005)
    assert pvarray.huld(g[2:3], t[2:3], 1000.0, cell_type="csi", k_version="pvgis5")[0] < 0  # pvlib's raw value
    assert p[2] == 0.0 and p[3] == 0.0


def test_dc_model_is_chosen_by_name_in_config(world, monkeypatch):
    huld = pv.compute(LAT, LON)
    assert huld["model"]["dc_model"] == "huld" and huld["model"]["huld"]["k_version"] == "pvgis5"
    assert "gamma_pdc_per_c" not in huld["model"]
    monkeypatch.setattr(config, "PV_DC_MODEL", "pvwatts")
    pvwatts = pv.compute(LAT, LON)
    assert pvwatts["model"]["dc_model"] == "pvwatts" and pvwatts["model"]["gamma_pdc_per_c"] == config.PV_GAMMA_PDC
    assert pvwatts["mounts"]["fixed_south"]["annual_kwh_per_kwp"] != huld["mounts"]["fixed_south"]["annual_kwh_per_kwp"]
    monkeypatch.setattr(config, "PV_DC_MODEL", "sapm")
    with pytest.raises(ValueError):
        pv.dc_model_name()


def test_no_temperature_at_all_is_a_clear_503(world):
    world.weather = clear_sky_weather(temp=np.nan)
    with pytest.raises(ApiError) as err:
        pv.compute(LAT, LON)
    assert err.value.error_code == "pv_weather_unavailable" and err.value.status_code == 503


def test_same_input_same_result(world):
    a, b = pv.compute(LAT, LON), pv.compute(LAT, LON)
    a.pop("compute_s"), b.pop("compute_s")
    assert a == b


def test_inverter_ac_rating_follows_the_dc_ac_ratio(world):
    """Regression (review): the AC rating is P_dc0 / (DC/AC) = 833 W per kWp, not 0.96 times that."""
    world.weather = clear_sky_weather(temp=-20.0, wind=10.0)  # cold, clear: the inverter clips
    h = hourly_frame(pv.compute(LAT, LON))
    peak = h["fixed_south_wh"].astype(float).max()
    assert peak == pytest.approx(1000.0 / config.PV_DC_AC_RATIO, abs=0.01)
    assert pv.inverter_dc_limit_w() * config.PV_INVERTER_EFF_NOM == pytest.approx(1000.0 / config.PV_DC_AC_RATIO)


def test_dusk_sky_is_isotropic_not_zero():
    """Regression (review): with the sun below the horizon at mid-hour, Perez returns nothing; a
    horizontal plane must still receive the measured diffuse light."""
    idx = pd.DatetimeIndex(["2025-11-01 18:00"]).tz_localize("Etc/GMT-3")
    df = pd.DataFrame({"ghi": [20.0], "dni": [0.0], "dhi": [20.0], "apparent_zenith": [91.4], "azimuth": [250.0]}, index=idx)
    flat = pv.plane_irradiance(df, 0.0, 180.0)
    tilted = pv.plane_irradiance(df, 30.0, 180.0)
    assert flat["poa_global"].iloc[0] == pytest.approx(20.0)
    expected = 20.0 * (1 + math.cos(math.radians(30))) / 2 + 20.0 * config.PV_ALBEDO * (1 - math.cos(math.radians(30))) / 2
    assert tilted["poa_global"].iloc[0] == pytest.approx(expected)


def test_model_chain_runs_mid_hour(world, monkeypatch):
    """Regression (review): the data handed to ModelChain carries the mid-hour times (AOI and cell
    temperature are computed there), not the labels."""
    from pvlib import modelchain

    seen = []
    real = modelchain.ModelChain.run_model_from_poa

    def spy(self, data, *a, **k):
        seen.append(data.index)
        return real(self, data, *a, **k)

    monkeypatch.setattr(modelchain.ModelChain, "run_model_from_poa", spy)
    pv.compute(LAT, LON)
    labels_ = world.weather.index
    assert seen and all((idx == labels_ - pd.Timedelta(minutes=30)).all() for idx in seen)


def test_erbs_resplits_only_the_derived_hours(world):
    df = pv.prepare_weather(world.weather, LAT, LON, ALT)
    derived = df["basis"] == pv.BASIS_ERBS
    assert derived.sum() > 0 and (df.loc[~derived, "dni"] == df.loc[~derived, "dni_wm2"]).all()
    split = df.loc[derived]
    assert (split["dni"] > 0).any()  # v1 stored DNI = 0 there
    cos_z = np.cos(np.radians(split["zenith"]))
    closes = split["dhi"] + split["dni"] * cos_z
    assert np.allclose(closes, split["ghi"], atol=0.5)  # GHI = DHI + DNI cos z


def test_quality_reports_the_basis_shares(world):
    q = pv.compute(LAT, LON)["data_quality"]
    assert q["hours_by_basis"]["erbs"] > 0 and q["hours_by_basis"]["satellite"] > 0
    assert sum(q["ghi_share_pct_by_basis"].values()) == pytest.approx(100.0, abs=0.01)
    assert q["used_daylight_pct"] == pytest.approx(100.0)


def test_missing_months_are_missing_not_zero_and_lower_coverage(world):
    """Regression (review): hours without irradiance lower the coverage, and a month with no usable
    daylight hour is reported as missing (None), never as 0 kWh/kWp."""
    w = clear_sky_weather()
    summer = (w.index - pd.Timedelta(minutes=30)).month.isin([5, 6, 7])
    w.loc[summer, ["ghi_wm2", "dni_wm2", "dhi_wm2"]] = np.nan
    w.loc[summer, "source"] = "missing"
    world.weather = w
    result = pv.compute(LAT, LON)
    q = result["data_quality"]
    assert 60.0 < q["used_daylight_pct"] < 80.0
    assert any("Gündüz saatlerinin yalnızca" in x for x in result["warnings"])
    months = {m["month"]: m for m in result["mounts"]["fixed_south"]["monthly"]}
    for month in ("2026-05", "2026-06", "2026-07"):
        assert months[month]["kwh_per_kwp"] is None and months[month]["missing"] is True
    assert months["2026-04"]["kwh_per_kwp"] > 0


def test_temperature_is_taken_mid_hour(world):
    w = clear_sky_weather()
    w["temp_c"] = np.arange(len(w), dtype=float) % 2 * 10.0  # 0, 10, 0, 10 ...
    df = pv.prepare_weather(w, LAT, LON, ALT)
    assert (df["temp_air"].iloc[1:] == 5.0).all()  # the mean of the two ends of every hour
    assert df["temp_air"].iloc[0] == 0.0  # the first hour has one end only


# Mounts -----------------------------------------------------------------------------------------


def test_flat_ground_gives_a_horizontal_parallel_mount():
    m = pv.mounts({"slope_deg": 1.2, "aspect_deg": None})
    assert m[pv.PARALLEL] == {"tilt_deg": 0.0, "azimuth_deg": 180.0, "flat": True}
    assert m[pv.FIXED]["tilt_deg"] == config.PV_FIXED_TILT_DEG and m[pv.FIXED]["azimuth_deg"] == 180.0


def test_parallel_mount_follows_the_slope(world):
    world.area = {"slope_deg": 15.0, "aspect_deg": 0.0}  # north-facing
    north = pv.compute(LAT, LON)["mounts"]
    world.area = {"slope_deg": 15.0, "aspect_deg": 180.0}  # south-facing
    south = pv.compute(LAT, LON)["mounts"]
    assert north["terrain_parallel"]["tilt_deg"] == 15.0 and north["terrain_parallel"]["azimuth_deg"] == 0.0
    assert north["terrain_parallel"]["annual_kwh_per_kwp"] < south["terrain_parallel"]["annual_kwh_per_kwp"]


# Sky view factor --------------------------------------------------------------------------------


def test_svf_of_an_open_sky_is_one():
    assert pv.svf_ratio(horizon.Profile(np.zeros(360), 1.0), 0.0, 180.0) == pytest.approx(1.0)
    assert pv.svf_ratio(horizon.Profile(np.zeros(360), 1.0), 30.0, 180.0) == pytest.approx(1.0)


@pytest.mark.parametrize("h", [10.0, 20.0, 45.0])
def test_svf_of_a_uniform_horizon_is_cos_squared(h):
    """Horizontal plane under a uniform horizon h: Dozier & Frew's sky view factor, cos^2 h."""
    ratio = pv.svf_ratio(horizon.Profile(np.full(360, h), 1.0), 0.0, 180.0)
    assert ratio == pytest.approx(math.cos(math.radians(h)) ** 2, abs=0.005)


def test_svf_ignores_sky_the_panel_cannot_see():
    """A south-facing 30 deg panel cannot see the northern sky below its own plane, whose elevation in
    direction p is atan(tan 30 deg * cos p). Terrain that stays just under that line takes nothing
    from the panel, while it does from a horizontal plane."""
    az = np.arange(360.0)
    own = np.degrees(np.arctan(math.tan(math.radians(30.0)) * np.cos(np.radians(az))))
    prof = horizon.Profile(np.clip(own - 0.5, 0.0, None), 1.0)
    assert prof.elevation_deg[0] == pytest.approx(29.5, abs=0.01)
    assert pv.svf_ratio(prof, 30.0, 180.0) == pytest.approx(1.0, abs=0.001)
    assert pv.svf_ratio(prof, 0.0, 180.0) < 0.95


def test_svf_is_a_second_figure_never_the_main_one(world):
    """The main figure never includes the sky view factor (Decision 30); the SVF result comes along as
    a second figure, flagged for the card where the horizon loss is above the threshold (Part 3)."""
    open_sky = pv.compute(LAT, LON)["mounts"]["fixed_south"]
    world.profile = south_wall(25.0)
    walled = pv.compute(LAT, LON)["mounts"]["fixed_south"]
    for mount in (open_sky, walled):
        assert mount["svf"]["applied"] is False
        assert mount["svf"]["annual_kwh_per_kwp"] <= mount["annual_kwh_per_kwp"]
    assert open_sky["svf"]["show_in_card"] is False and open_sky["svf"]["extra_loss_pct"] == 0.0
    assert walled["horizon_loss_pct"] > config.PV_SVF_SHOW_MIN_HORIZON_LOSS_PCT
    assert walled["svf"]["show_in_card"] is True and walled["svf"]["extra_loss_pct"] > 0
    assert walled["annual_kwh_per_kwp"] > walled["svf"]["annual_kwh_per_kwp"]


def test_svf_never_changes_the_main_figure(world, monkeypatch):
    """Regression (review): whatever the sky view factor, the main figure stays the same."""
    world.profile = south_wall(25.0)
    monkeypatch.setattr(pv, "svf_ratio", lambda *a, **k: 0.5)
    low = pv.compute(LAT, LON)["mounts"]["fixed_south"]
    monkeypatch.setattr(pv, "svf_ratio", lambda *a, **k: 0.95)
    high = pv.compute(LAT, LON)["mounts"]["fixed_south"]
    assert low["annual_kwh_per_kwp"] == high["annual_kwh_per_kwp"]
    assert low["svf"]["annual_kwh_per_kwp"] < high["svf"]["annual_kwh_per_kwp"]


def test_era5_far_grid_warning_reaches_the_production_card(world):
    world.solar_warnings = [{"code": "era5_far_grid", "message": "Sıcaklık ve rüzgâr 25,1 km uzaktaki ERA5 ızgarasından alındı."}]
    result = pv.compute(LAT, LON)
    assert "Sıcaklık ve rüzgâr 25,1 km uzaktaki ERA5 ızgarasından alındı." in result["warnings"]


# API --------------------------------------------------------------------------------------------


def test_api_pv_shape(world):
    response = client.get("/api/pv", params={"lat": LAT, "lon": LON})
    assert response.status_code == 200
    body = response.json()
    assert "hourly" not in body
    assert set(body["mounts"]) == {"fixed_south", "terrain_parallel"}
    fixed = body["mounts"]["fixed_south"]
    assert len(fixed["monthly"]) == 12 and fixed["tilt_deg"] == 30.0
    assert body["period"] == {"start": "2025-11-01", "end": "2026-10-31"}
    assert body["model"]["dc_ac_ratio"] == config.PV_DC_AC_RATIO and body["model"]["losses_total_pct"] == pytest.approx(11.42, abs=0.01)
    assert body["model"]["dc_model"] == "huld" and body["model"]["dc_model_label"].startswith("Huld")
    assert body["warnings"][0] == pv.MSG_PERIOD


def test_api_pv_is_cached(world, monkeypatch):
    client.get("/api/pv", params={"lat": LAT, "lon": LON})
    monkeypatch.setattr(pv, "compute", lambda *a, **k: (_ for _ in ()).throw(AssertionError("not cached")))
    assert client.get("/api/pv", params={"lat": LAT, "lon": LON}).status_code == 200


def test_api_pv_cache_is_keyed_by_the_dc_model(world, monkeypatch):
    """Switching the configured DC model never serves the other model's cached result."""
    first = client.get("/api/pv", params={"lat": LAT, "lon": LON}).json()
    monkeypatch.setattr(config, "PV_DC_MODEL", "pvwatts")
    second = client.get("/api/pv", params={"lat": LAT, "lon": LON}).json()
    assert first["model"]["dc_model"] == "huld" and second["model"]["dc_model"] == "pvwatts"
    assert first["mounts"]["fixed_south"]["annual_kwh_per_kwp"] != second["mounts"]["fixed_south"]["annual_kwh_per_kwp"]


@pytest.mark.parametrize("fmt, sep, decimal", [("standard", ",", "."), ("excel", ";", ",")])
def test_api_pv_csv(world, fmt, sep, decimal):
    response = client.get("/api/pv.csv", params={"lat": LAT, "lon": LON, "format": fmt})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    text = response.content.decode("utf-8-sig")
    lines = text.strip().splitlines()
    assert lines[0].split(sep) == pv.CSV_COLUMNS
    assert len(lines) == 1 + len(world.weather)
    noon = next(line for line in lines[1:] if "T13:00:00" in line)
    value = noon.split(sep)[pv.CSV_COLUMNS.index("fixed_south_wh")]
    assert decimal in value


def test_api_pv_rejects_points_outside_turkey(world):
    response = client.get("/api/pv", params={"lat": 37.98, "lon": 23.73})
    assert response.status_code == 400 and response.json()["error_code"] == "not_in_turkey"


def test_api_pv_passes_on_solar_failures(world, monkeypatch):
    def broken(lat, lon):
        raise ApiError("solar_unavailable", solar.MSG_UNAVAILABLE, 503)

    monkeypatch.setattr(solar, "hourly_dataframe", broken)
    response = client.get("/api/pv", params={"lat": LAT, "lon": LON})
    assert response.status_code == 503 and response.json()["error_code"] == "solar_unavailable"


def test_api_pv_unexpected_errors_are_a_503(world, monkeypatch):
    monkeypatch.setattr(pv, "prepare_weather", lambda *a: (_ for _ in ()).throw(ValueError("boom")))
    response = client.get("/api/pv", params={"lat": LAT, "lon": LON})
    assert response.status_code == 503 and response.json() == {"error_code": "pv_unavailable", "message": pv.MSG_UNAVAILABLE}


# Real data (network) ----------------------------------------------------------------------------


@pytest.fixture
def real(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    cache.configure(root=tmp_path)
    yield
    cache.configure()


@pytest.mark.network
def test_harran_yield_is_plausible_and_beats_the_erciyes_north_slope(real):
    harran = pv.pv(36.95, 38.95)["mounts"]
    erciyes = pv.pv(38.56, 35.447)["mounts"]
    assert 1500 < harran["fixed_south"]["annual_kwh_per_kwp"] < 2100
    assert harran["fixed_south"]["horizon_loss_pct"] < 1.0
    assert erciyes["fixed_south"]["horizon_loss_pct"] > 3.0
    assert erciyes["terrain_parallel"]["annual_kwh_per_kwp"] < erciyes["fixed_south"]["annual_kwh_per_kwp"]
