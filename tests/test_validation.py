"""V2-3 PVGIS validation: recorded answers (offline, deterministic) and one live check (network)."""

import gzip
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backend import cache, config, horizon, pv, pvgis, validation

FIXTURES = Path(__file__).parent / "fixtures" / "pvgis"
KEMALIYE = (39.2617, 38.4967)
KEMALIYE_ALT = 1000.0  # any altitude: the regression below uses the recorded TMY and this value


@pytest.fixture(scope="module")
def tmy_body():
    with gzip.open(FIXTURES / "tmy_kemaliye.json.gz", "rt", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def pvcalc_body():
    return json.loads((FIXTURES / "pvcalc_kemaliye_noh.json").read_text(encoding="utf-8"))


# Parsing ----------------------------------------------------------------------------------------


def test_tmy_is_placed_at_the_observation_time(tmy_body):
    df, offset, months = pvgis.parse_tmy(tmy_body)
    assert len(df) == 8760 and len(months) == 12
    assert 0.1 < offset < 0.25  # about HH:10 UTC; it differs a little by location (0.1669 here, 0.1637 at Harran)
    first = tmy_body["outputs"]["tmy_hourly"][0]["time(UTC)"]
    expected = pd.Timestamp(first[:8] + first[9:], tz="UTC") + pd.Timedelta(hours=offset)
    assert df.index[0] == expected
    assert set(df.columns) >= {"ghi", "dni", "dhi", "temp_air", "wind_speed", "month"}


def test_pvcalc_parsing(pvcalc_body):
    p = pvgis.parse_pvcalc(pvcalc_body)
    assert p["E_y"] == pytest.approx(1480.92) and len(p["E_m"]) == 12
    assert sum(p["E_m"]) == pytest.approx(p["E_y"], abs=1.0)
    assert p["radiation_db"] == "PVGIS-SARAH3" and p["years"] == [2005, 2023]


def test_series_parsing():
    body = {"outputs": {"hourly": [{"time": "20140101:1010", "P": 636.29, "Gb(i)": 593.84, "Gd(i)": 165.73, "Gr(i)": 5.68, "H_sun": 25.21, "T2m": -1.89, "WS10m": 0.21, "Int": 0.0}]}}
    s = pvgis.parse_series(body)
    assert s.index[0] == pd.Timestamp("2014-01-01 10:10", tz="UTC") and s["P"].iloc[0] == pytest.approx(636.29)


# Conversions and metrics -------------------------------------------------------------------------


@pytest.mark.parametrize("az, aspect", [(180.0, 0.0), (90.0, -90.0), (270.0, 90.0), (0.0, -180.0), (57.0, -123.0)])
def test_pvgis_aspect(az, aspect):
    assert validation.pvgis_aspect(az) == pytest.approx(aspect)


def test_equivalent_loss_combines_system_losses_and_inverter():
    # 1 - (1 - 0.1142) * 0.95541 = 0.1537
    assert validation.equivalent_loss_pct(0.95541) == pytest.approx(15.37, abs=0.01)
    assert validation.equivalent_loss_pct(1.0) == pytest.approx(11.42, abs=0.01)


@pytest.mark.parametrize("d, verdict", [(0.0, "pass"), (4.99, "pass"), (5.0, "explain"), (10.0, "explain"), (10.01, "stop")])
def test_quality_gate(d, verdict):
    assert validation.gate(d) == verdict


def test_monthly_metrics():
    m = validation.monthly_metrics([110, 90, 100], [100, 100, 100])
    assert m["mbe"] == 0.0 and m["mae"] == pytest.approx(6.67, abs=0.01) and m["rmse"] == pytest.approx(8.16, abs=0.01)
    assert m["nrmse_pct"] == pytest.approx(8.16, abs=0.01)


def test_user_horizon_is_sent_every_5_degrees_from_north():
    values = np.arange(360, dtype=float) / 10.0  # 0.0 .. 35.9
    text = pvgis.horizon_param(values)
    parts = text.split(",")
    assert len(parts) == 72 and parts[0] == "0.0" and parts[18] == "9.0"  # 90 deg east
    assert pvgis.horizon_param(np.full(48, -1.0)).split(",")[0] == "0.0"  # never negative


# Model side ---------------------------------------------------------------------------------------


def test_model_runs_at_the_observation_time(tmy_body):
    import pvlib

    tmy_df, _, _ = pvgis.parse_tmy(tmy_body)
    df = validation.model_frame(tmy_df, *KEMALIYE, KEMALIYE_ALT)
    assert (df.index - pd.Timedelta(minutes=30) == tmy_df.index).all()  # pv.convert runs at label - 30 min
    sample = tmy_df.index[[4000, 4006]]
    expected = pvlib.solarposition.get_solarposition(sample, *KEMALIYE, altitude=KEMALIYE_ALT)
    assert np.allclose(df["apparent_zenith"].iloc[[4000, 4006]], expected["apparent_zenith"])


def test_recorded_kemaliye_tmy_regression(tmy_body, pvcalc_body):
    """GridLens on PVGIS's recorded Kemaliye TMY (30 deg south, no horizon) and the recorded PVcalc for
    the same equivalent loss: the documented Test A row with the PVWatts alternative (docs/V2_VALIDATION.md)."""
    tmy_df, _, _ = pvgis.parse_tmy(tmy_body)
    df = validation.model_frame(tmy_df, *KEMALIYE, 1161.0)
    r = validation.run_on_tmy(df, *KEMALIYE, 1161.0, 30.0, 180.0, dc_model="pvwatts")
    # the recorded PVcalc used 15.37 % (inverter efficiency of the run with the horizon, script altitude)
    assert validation.equivalent_loss_pct(r["inverter_efficiency"]) == pytest.approx(15.37, abs=0.15)
    e_y = pvgis.parse_pvcalc(pvcalc_body)["E_y"]
    d = validation.diff_pct(r["annual_kwh_per_kwp"], e_y)
    assert 5.0 <= d <= 8.0  # "explain" band; the reasons are in the validation document
    assert sum(r["monthly_kwh_per_kwp"]) == pytest.approx(r["annual_kwh_per_kwp"], abs=0.5)


def test_recorded_kemaliye_tmy_regression_huld(tmy_body, pvcalc_body):
    """The same with the default Huld model: lower than PVWatts on the same TMY (low-light and
    temperature terms), and closer to PVGIS's PVcalc, which uses Huld too (not an independent check)."""
    tmy_df, _, _ = pvgis.parse_tmy(tmy_body)
    df = validation.model_frame(tmy_df, *KEMALIYE, 1161.0)
    huld = validation.run_on_tmy(df, *KEMALIYE, 1161.0, 30.0, 180.0)
    pvwatts = validation.run_on_tmy(df, *KEMALIYE, 1161.0, 30.0, 180.0, dc_model="pvwatts")
    e_y = pvgis.parse_pvcalc(pvcalc_body)["E_y"]
    assert huld["annual_kwh_per_kwp"] < pvwatts["annual_kwh_per_kwp"]
    assert abs(validation.diff_pct(huld["annual_kwh_per_kwp"], e_y)) < abs(validation.diff_pct(pvwatts["annual_kwh_per_kwp"], e_y))
    assert validation.equivalent_loss_pct(huld["inverter_efficiency"]) == pytest.approx(15.37, abs=0.3)


def test_horizon_and_svf_only_lower_the_tmy_result(tmy_body):
    tmy_df, _, _ = pvgis.parse_tmy(tmy_body)
    df = validation.model_frame(tmy_df, *KEMALIYE, 1161.0)
    wall = np.zeros(360)
    wall[100:260] = 20.0
    prof = horizon.Profile(wall, 1.0)
    open_ = validation.run_on_tmy(df, *KEMALIYE, 1161.0, 30.0, 180.0)
    shaded = validation.run_on_tmy(df, *KEMALIYE, 1161.0, 30.0, 180.0, profile=prof)
    svf = validation.run_on_tmy(df, *KEMALIYE, 1161.0, 30.0, 180.0, profile=prof, svf=True)
    assert svf["annual_kwh_per_kwp"] < shaded["annual_kwh_per_kwp"] < open_["annual_kwh_per_kwp"]


def test_compare_model_structure(tmy_body, pvcalc_body):
    parsed = pvgis.parse_pvcalc(pvcalc_body)
    calls = []

    def fake_pvcalc(lat, lon, angle, aspect, loss, horizon_deg):
        calls.append((angle, aspect, loss, horizon_deg is None))
        return parsed if horizon_deg is None else {**parsed, "E_y": parsed["E_y"] * 0.95, "H_i_y": parsed["H_i_y"] * 0.95}

    prof = horizon.Profile(np.zeros(360), 1.0)
    mounts = {pv.FIXED: {"tilt_deg": 30.0, "azimuth_deg": 180.0}}
    out = validation.compare_model(*KEMALIYE, 1161.0, prof, mounts, tmy_body, fake_pvcalc)
    m = out["mounts"][pv.FIXED]
    assert calls[0][:2] == (30.0, 0.0)
    assert m["horizon_loss_pct"]["pvgis"] == pytest.approx(5.0, abs=0.01)
    assert m["horizon_loss_pct"]["gridlens"] == 0.0  # flat profile
    assert "monthly" in m
    # TMY against PVcalc is information: no gate of any kind (user decision after Part 3)
    assert not any("gate" in key for key in m) and "gate" not in out
    # each PVGIS run gets the loss of the GridLens run it is compared with (review finding)
    assert calls[0][2] == m["equivalent_loss_no_horizon_pct"] and calls[1][2] == m["equivalent_loss_pct"]


def test_same_hours_matching(tmy_body):
    """The series (HH:10) and the TMY (HH:00 + offset) meet hour by hour; every TMY month is taken from
    its own selected year."""
    tmy_df, _, months = pvgis.parse_tmy(tmy_body)
    asked = []

    def fake_series(lat, lon, year, angle, aspect, loss):
        asked.append(year)
        rows = tmy_df[tmy_df.index.year == year]
        idx = rows.index.floor("h") + pd.Timedelta(minutes=10)
        return pd.DataFrame(
            {"P": np.where(rows["ghi"] > 0, 500.0, 0.0), "Gb_i": rows["dni"].to_numpy(), "Gd_i": rows["dhi"].to_numpy(), "Gr_i": 0.0, "H_sun": 0.0, "T2m": 0.0, "WS10m": 0.0},
            index=idx,
        )

    out = validation.compare_same_hours(*KEMALIYE, 1161.0, 30.0, 180.0, 15.37, tmy_body, fake_series)
    assert out["hours_matched"] == 8760
    assert sorted(set(asked)) == sorted({int(m["year"]) for m in months})
    assert out["pvgis_kwh_per_kwp"] == pytest.approx(0.5 * int((tmy_df["ghi"] > 0).sum()), abs=0.1)


def test_same_hours_runs_the_chosen_dc_model(tmy_body):
    """The gate comparison runs the model it is asked for (the script runs both for the tables)."""
    tmy_df, _, months = pvgis.parse_tmy(tmy_body)

    def fake_series(lat, lon, year, angle, aspect, loss):
        rows = tmy_df[tmy_df.index.year == year]
        idx = rows.index.floor("h") + pd.Timedelta(minutes=10)
        return pd.DataFrame({"P": 100.0, "Gb_i": rows["dni"].to_numpy(), "Gd_i": rows["dhi"].to_numpy(), "Gr_i": 0.0, "H_sun": 0.0, "T2m": 0.0, "WS10m": 0.0}, index=idx)

    huld = validation.compare_same_hours(*KEMALIYE, 1161.0, 30.0, 180.0, 15.37, tmy_body, fake_series)
    pvwatts = validation.compare_same_hours(*KEMALIYE, 1161.0, 30.0, 180.0, 15.37, tmy_body, fake_series, dc_model="pvwatts")
    assert huld["dc_model"] == "huld" and pvwatts["dc_model"] == "pvwatts"
    assert huld["gridlens_kwh_per_kwp"] < pvwatts["gridlens_kwh_per_kwp"]
    assert huld["pvgis_kwh_per_kwp"] == pvwatts["pvgis_kwh_per_kwp"]
    assert huld["gate"] == validation.gate(abs(huld["diff_pct"]))


@pytest.mark.parametrize("ratio, shown, verdict", [(1.10004, 10.0, "stop"), (1.04996, 5.0, "pass")])
def test_same_hours_gate_uses_the_unrounded_difference(tmy_body, ratio, shown, verdict):
    """Regression (review): the gate thresholds (< 5 % pass, > 10 % stop) apply to the real difference,
    not to the 2-decimal figure shown. 10.004 % is shown as 10.00 but stops; 4.996 % is shown as 5.00
    but passes."""
    tmy_df, _, _ = pvgis.parse_tmy(tmy_body)
    df = validation.model_frame(tmy_df, *KEMALIYE, 1161.0)
    ac = pv.run_mount(df, *KEMALIYE, 1161.0, 30.0, 180.0, with_dc=True)[0]
    ours_kwh = float(np.nansum(ac.to_numpy())) / 1000.0
    per_hour_w = ours_kwh * 1000.0 / (8760 * ratio)  # PVGIS's total = ours / ratio over the 8760 hours

    def fake_series(lat, lon, year, angle, aspect, loss):
        rows = tmy_df[tmy_df.index.year == year]
        idx = rows.index.floor("h") + pd.Timedelta(minutes=10)
        return pd.DataFrame({"P": per_hour_w, "Gb_i": rows["dni"].to_numpy(), "Gd_i": rows["dhi"].to_numpy(), "Gr_i": 0.0, "H_sun": 0.0, "T2m": 0.0, "WS10m": 0.0}, index=idx)

    out = validation.compare_same_hours(*KEMALIYE, 1161.0, 30.0, 180.0, 15.37, tmy_body, fake_series)
    assert out["hours_matched"] == 8760
    assert out["diff_pct"] == shown
    assert out["gate"] == verdict


def _point(same_gate, pvcalc_diff=None):
    a = {"same_hours": None if same_gate is None else {"gate": same_gate}, "mounts": {pv.FIXED: {"diff_pct": {"horizon": pvcalc_diff}}}}
    return {"test_a": a}


def test_gate_is_the_same_hours_result_only():
    """User decision after Part 3: the quality gate is read from the same-hours comparison. A large
    TMY-against-PVcalc difference (İkizdere, 16 %) is information and never turns the gate to stop."""
    assert validation.point_gate(_point("pass", pvcalc_diff=16.0)["test_a"]) == "pass"
    assert validation.overall_gate({"a": _point("pass", 16.0), "b": _point("explain", 2.0)}) == "explain"
    assert validation.overall_gate({"a": _point("pass"), "b": _point("stop")}) == "stop"
    assert validation.overall_gate({"a": _point("pass"), "b": _point(None)}) == "incomplete"
    assert validation.overall_gate({}) == "incomplete"


def _flat(h_y, h_m):
    return {"H_i_y": h_y, "H_i_m": h_m}


def test_tmy_horizon_check(tmy_body):
    """TMY against the long-term average with and without the horizon, and month by month."""
    import copy

    tmy_df, _, months = pvgis.parse_tmy(tmy_body)
    t0 = round(float(tmy_df["ghi"].sum()) / 1000.0, 1)
    monthly = [float(tmy_df["ghi"][tmy_df["month"] == m].sum()) / 1000.0 for m in range(1, 13)]
    shaded = copy.deepcopy(tmy_body)
    shaded["inputs"]["meteo_data"]["use_horizon"] = True
    for row in shaded["outputs"]["tmy_hourly"][:2000]:  # January to March: the horizon removes 10 % of every value
        row["G(h)"] = row["G(h)"] * 0.9
    long_term = [v * 0.95 for v in monthly]  # the TMY is 5.3 % above this "long term" every month
    out = validation.tmy_horizon_check(tmy_body, shaded, _flat(round(sum(long_term), 2), long_term), _flat(round(sum(long_term) * 0.99, 2), [v * 0.99 for v in long_term]))
    assert out["tmy_ghi_kwh_m2"]["h0"] == t0 and out["tmy_ghi_kwh_m2"]["h1"] < t0
    assert out["tmy_inputs"]["h0"]["use_horizon"] is False and out["tmy_inputs"]["h1"]["use_horizon"] is True
    assert out["tmy_vs_long_term_pct"]["h0"] == pytest.approx(100 * (1 / 0.95 - 1), abs=0.02)
    assert out["horizon_effect_pct"]["long_term"] == pytest.approx(-1.0, abs=0.01)
    assert out["horizon_effect_pct"]["tmy"] < 0 and out["hours_changed"] > 0
    assert out["months_same"] is True
    assert [m["month"] for m in out["monthly"]] == list(range(1, 13))
    assert out["monthly"][0]["tmy_year"] == int(next(m["year"] for m in months if int(m["month"]) == 1))
    assert sum(m["diff_kwh_m2"] for m in out["monthly"]) == pytest.approx(out["annual_diff_kwh_m2"], abs=0.2)


def test_hour_key_pairs_hh10_with_the_tmy_offset():
    tmy_obs = pd.DatetimeIndex([pd.Timestamp("2014-06-01 06:00", tz="UTC") + pd.Timedelta(hours=0.1669)])
    series = pd.DatetimeIndex(["2014-06-01 05:10", "2014-06-01 06:10", "2014-06-01 07:10"], tz="UTC")
    assert list(validation.hour_key(series) == validation.hour_key(tmy_obs)[0]) == [False, True, False]


def test_same_hours_takes_only_the_selected_month_of_each_year(tmy_body):
    """Regression (review): the series for a year holds every month; only the TMY's month counts, and
    both sides sum the same hours."""
    tmy_df, _, months = pvgis.parse_tmy(tmy_body)
    chosen = {(int(m["year"]), int(m["month"])) for m in months}

    def full_year(lat, lon, year, angle, aspect, loss):
        idx = pd.date_range(f"{year}-01-01 00:10", f"{year}-12-31 23:10", freq="h", tz="UTC")
        selected = np.array([(year, t.month) in chosen for t in idx])
        return pd.DataFrame({"P": np.where(selected, 1.0, 99999.0), "Gb_i": 1.0, "Gd_i": 0.0, "Gr_i": 0.0, "H_sun": 0.0, "T2m": 0.0, "WS10m": 0.0}, index=idx)

    out = validation.compare_same_hours(*KEMALIYE, 1161.0, 30.0, 180.0, 15.37, tmy_body, full_year)
    assert out["hours_matched"] == 8760
    assert out["pvgis_kwh_per_kwp"] == pytest.approx(8.76, abs=0.05)  # 8760 hours of 1 W, nothing else (1 decimal)


def test_same_hours_gives_up_when_pvgis_fails(tmy_body):
    assert validation.compare_same_hours(*KEMALIYE, 1161.0, 30.0, 180.0, 15.37, tmy_body, lambda *a: None) is None


def test_period_comparison_reads_weather_and_model_apart():
    twelve = {"period": {"start": "2025-11-01", "end": "2026-10-31"}, "mounts": {pv.FIXED: {"annual_kwh_per_kwp": 1100.0, "annual_poa_kwh_m2": 1400.0}}}
    solar_12m = {"annual": {"ghi": 1300.0}}
    a = {"tmy_ghi_kwh_m2": 1250.0, "tmy_representativeness": {"pvgis_long_term_ghi_kwh_m2": 1200.0}, "mounts": {pv.FIXED: {"pvgis": {"horizon": {"E_y": 1000.0, "SD_y": 40.0, "H_i_y": 1300.0}}}}}
    b = validation.compare_period(twelve, solar_12m, a)
    assert b["yield_diff_pct"] == 10.0 and b["ghi_diff_pct"] == pytest.approx(8.33, abs=0.01)
    assert b["z_score"] == 2.5 and b["poa_diff_pct"] == pytest.approx(7.69, abs=0.01)


# PVGIS failures ------------------------------------------------------------------------------------


def test_pvcalc_failure_is_not_reused_by_the_validation(tmp_path, monkeypatch):
    cache.configure(root=tmp_path)
    try:
        answers = iter([{"available": False, "message": "x"}, {"available": True, "body": json.loads((FIXTURES / "pvcalc_kemaliye_noh.json").read_text(encoding="utf-8"))}])
        monkeypatch.setattr(pvgis, "pvcalc", lambda *a, **k: next(answers))
        monkeypatch.setattr(config, "PVGIS_PAUSE_SECONDS", 0.0)
        p = validation.pvcalc_parsed(*KEMALIYE, 30.0, 0.0, 15.37, None, pause_s=0.0)
        assert p["E_y"] == pytest.approx(1480.92)
    finally:
        cache.configure()


# Live (network) ------------------------------------------------------------------------------------


@pytest.mark.network
def test_live_pvgis_test_a_harran(tmp_path, monkeypatch):
    """Live: GridLens on PVGIS's current Harran TMY against PVcalc with the same equivalent loss stays
    within the 10 % gate."""
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    cache.configure(root=tmp_path)
    try:
        lat, lon = 36.95, 38.95
        t = pvgis.tmy(lat, lon)
        assert t["available"]
        tmy_df, _, _ = pvgis.parse_tmy(t["body"])
        df = validation.model_frame(tmy_df, lat, lon, 378.0)
        r = validation.run_on_tmy(df, lat, lon, 378.0, 30.0, 180.0)
        p = validation.pvcalc_parsed(lat, lon, 30.0, 0.0, validation.equivalent_loss_pct(r["inverter_efficiency"]), None)
        assert p is not None
        assert abs(validation.diff_pct(r["annual_kwh_per_kwp"], p["E_y"])) < 10.0
        assert math.isfinite(p["E_y"])
    finally:
        cache.configure()
