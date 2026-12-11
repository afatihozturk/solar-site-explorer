"""V2-3: GridLens (pvlib) against PVGIS. Two separate comparisons, never mixed (docs/V2_VALIDATION.md).

Test A, physical model, in two forms:
- compare_same_hours, THE QUALITY GATE (user decision after Part 3, 11 Nov 2026): GridLens on PVGIS's
  TMY against PVGIS's own hourly PV output for exactly those hours (seriescalc, month by month from the
  TMY's selected years). Identical weather, so the difference is the model's; it is also split into
  plane irradiance and conversion. point_gate and overall_gate read the gate from here only.
- compare_model (information, never a gate): the TMY run against PVGIS's annual PVcalc. PVcalc E_y is
  the 2005-2023 average, not the TMY, so this difference also holds how well the TMY represents that
  average (up to 8 % here; tmy_horizon_check looks at that part). It carries the horizon and sky view
  factor comparisons, which use ratios and so cancel it.

Test B, period: GridLens's last-12-month result (MSG irradiance, ERA5) against PVGIS's long-term average
(SARAH3, 2005-2023). The difference is the weather of the period and the data set, not a model error.

PVGIS is never a dependency of a GridLens result; this module is used by scripts/validate_pvgis.py and
the tests (recorded answers).
"""

from __future__ import annotations

import numpy as np

from backend import config, horizon, pv, pvgis

FIXED_TILT, FIXED_AZIMUTH = config.PV_FIXED_TILT_DEG, config.PV_FIXED_AZIMUTH_DEG


def pvgis_aspect(azimuth_from_north: float) -> float:
    """GridLens azimuth (clockwise from north) to PVGIS aspect (0 = south, 90 = west, -90 = east)."""
    return ((azimuth_from_north - 180.0 + 180.0) % 360.0) - 180.0


def model_frame(tmy_df, lat: float, lon: float, altitude_m: float):
    """The frame pv.plane_irradiance and pv.run_mount expect, from a PVGIS TMY.

    PVGIS radiation is the satellite value at the observation time (timestamp + irradiance_time_offset),
    not an hourly mean, so the model must run AT that time. pv.run_mount runs at label - 30 min; the
    labels are therefore observation time + 30 min. Temperature and wind are ERA5 values at the hour.
    """
    import pandas as pd
    import pvlib

    obs = tmy_df.index
    pos = pvlib.solarposition.get_solarposition(obs, lat, lon, altitude=altitude_m)
    df = pd.DataFrame(
        {
            "ghi": tmy_df["ghi"].to_numpy(),
            "dni": tmy_df["dni"].to_numpy(),
            "dhi": tmy_df["dhi"].to_numpy(),
            "apparent_zenith": pos["apparent_zenith"].to_numpy(),
            "zenith": pos["zenith"].to_numpy(),
            "azimuth": pos["azimuth"].to_numpy(),
            "temp_air": tmy_df["temp_air"].to_numpy(),
            "wind_speed": tmy_df["wind_speed"].to_numpy(),
            "month": tmy_df["month"].to_numpy(),
        },
        index=obs + pd.Timedelta(minutes=30),
    )
    df["usable"] = True
    return df


def run_on_tmy(df, lat: float, lon: float, altitude_m: float, tilt: float, azimuth: float, profile=None, svf: bool = False, dc_model: str | None = None) -> dict:
    """Annual and monthly kWh/kWp, plane irradiation and the inverter's effective efficiency.

    With a profile the direct beam is cut where the sun (at the observation time) is below the terrain
    horizon; with svf also the isotropic and horizon-band diffuse by the sky view factor (pv.svf_ratio).
    dc_model: "huld" or "pvwatts" (config.PV_DC_MODEL when None).
    """
    import pandas as pd

    beam_ratio = sky_ratio = None
    if profile is not None:
        hidden = profile.sun_hidden(df["azimuth"].to_numpy(), 90.0 - df["apparent_zenith"].to_numpy())
        beam_ratio = pd.Series(np.where(hidden, 0.0, 1.0), index=df.index)
        if svf:
            sky_ratio = pv.svf_ratio(profile, tilt, azimuth)
    ac, _cell, poa, dc = pv.run_mount(df, lat, lon, altitude_m, tilt, azimuth, beam_ratio=beam_ratio, sky_ratio=sky_ratio, with_dc=True, dc_model=dc_model)
    ac_kwh = float(np.nansum(ac)) / 1000.0
    dc_kwh = float(np.nansum(dc)) / 1000.0
    monthly = [round(float(np.nansum(ac[df["month"].to_numpy() == m])) / 1000.0, 2) for m in range(1, 13)]
    poa_monthly = [round(float(np.nansum(poa["poa_global"][df["month"].to_numpy() == m])) / 1000.0, 2) for m in range(1, 13)]
    return {
        "annual_kwh_per_kwp": round(ac_kwh, 1),
        "monthly_kwh_per_kwp": monthly,
        "poa_kwh_m2": round(float(np.nansum(poa["poa_global"])) / 1000.0, 1),
        "poa_monthly_kwh_m2": poa_monthly,
        "inverter_efficiency": round(ac_kwh / dc_kwh, 5) if dc_kwh > 0 else None,
        "svf_ratio": round(sky_ratio, 4) if sky_ratio is not None else None,
    }


def equivalent_loss_pct(inverter_efficiency: float) -> float:
    """PVGIS takes one total system loss; GridLens has PVWatts system losses and then the inverter
    (efficiency curve and clipping). L = 100 (1 - (1 - L_sys / 100) * eta_inv)."""
    from pvlib import pvsystem

    l_sys = float(pvsystem.pvwatts_losses(**config.PV_LOSSES))
    return round(100.0 * (1.0 - (1.0 - l_sys / 100.0) * inverter_efficiency), 2)


def diff_pct(ours: float, theirs: float) -> float:
    return round(100.0 * (ours - theirs) / theirs, 2)


def monthly_metrics(ours, theirs) -> dict:
    """MBE, MAE and RMSE (kWh/kWp per month) and their relative values (to the mean monthly PVGIS)."""
    a, b = np.asarray(ours, dtype=float), np.asarray(theirs, dtype=float)
    e = a - b
    mean = float(b.mean())
    mbe, mae, rmse = float(e.mean()), float(np.abs(e).mean()), float(np.sqrt((e**2).mean()))
    return {
        "mbe": round(mbe, 2),
        "mae": round(mae, 2),
        "rmse": round(rmse, 2),
        "nmbe_pct": round(100 * mbe / mean, 2),
        "nmae_pct": round(100 * mae / mean, 2),
        "nrmse_pct": round(100 * rmse / mean, 2),
    }


def gate(abs_diff_pct: float) -> str:
    """User's quality gate thresholds (annual difference): < 5 % pass, 5-10 % explain, > 10 % stop.
    Applied to the same-hours comparison only (compare_same_hours), on the unrounded difference: the
    2-decimal diff_pct would turn 10.004 % into 10.00 (explain instead of stop) and 4.996 % into 5.00
    (explain instead of pass) (review finding)."""
    if abs_diff_pct < 5.0:
        return "pass"
    if abs_diff_pct <= 10.0:
        return "explain"
    return "stop"


GATE_ORDER = ("pass", "explain", "stop")


def point_gate(test_a: dict) -> str | None:
    """The gate of one point: the same-hours comparison's (user decision after Part 3). The TMY against
    PVcalc comparison is information and never decides it. None when the same-hours run is missing."""
    same = test_a.get("same_hours")
    return same.get("gate") if same else None


def overall_gate(points: dict) -> str:
    """Worst point gate over {name: {"test_a": ...}}; "incomplete" when a point has no same-hours result."""
    gates = [point_gate(p["test_a"]) for p in points.values()]
    if not gates or any(g is None for g in gates):
        return "incomplete"
    return max(gates, key=GATE_ORDER.index)


def compare_model(lat: float, lon: float, altitude_m: float, profile, mounts: dict, tmy_body: dict, pvcalc_fn, dc_model: str | None = None) -> dict:
    """Test A against PVcalc for the given mounts ({name: {tilt_deg, azimuth_deg}}), information only (no
    gate: PVcalc is the 2005-2023 average, not the TMY). pvcalc_fn(lat, lon, angle, aspect, loss, horizon)
    returns a parsed PVcalc result (pvgis.parse_pvcalc) or None when PVGIS failed."""
    tmy_df, offset_h, months = pvgis.parse_tmy(tmy_body)
    df = model_frame(tmy_df, lat, lon, altitude_m)
    out = {"irradiance_time_offset_h": offset_h, "months_selected": months, "tmy_ghi_kwh_m2": round(float(tmy_df["ghi"].sum()) / 1000.0, 1), "mounts": {}}
    for name, m in mounts.items():
        tilt, az = m["tilt_deg"], m["azimuth_deg"]
        open_ = run_on_tmy(df, lat, lon, altitude_m, tilt, az, dc_model=dc_model)
        shaded = run_on_tmy(df, lat, lon, altitude_m, tilt, az, profile=profile, dc_model=dc_model)
        with_svf = run_on_tmy(df, lat, lon, altitude_m, tilt, az, profile=profile, svf=True, dc_model=dc_model)
        # Each PVGIS run gets the loss of the GridLens run it is compared with: with the horizon the
        # inverter works at lower load and its efficiency is a little lower (review finding).
        loss_open = equivalent_loss_pct(open_["inverter_efficiency"])
        loss = equivalent_loss_pct(shaded["inverter_efficiency"])
        aspect = pvgis_aspect(az)
        p_open = pvcalc_fn(lat, lon, tilt, aspect, loss_open, None)
        p_hor = pvcalc_fn(lat, lon, tilt, aspect, loss, profile.elevation_deg)
        entry = {
            "tilt_deg": tilt,
            "azimuth_deg": az,
            "pvgis_aspect": aspect,
            "equivalent_loss_pct": loss,
            "equivalent_loss_no_horizon_pct": loss_open,
            "gridlens": {"no_horizon": open_, "horizon": shaded, "horizon_svf": with_svf},
            "pvgis": {"no_horizon": p_open, "horizon": p_hor},
        }
        if p_open and p_hor:
            d_open = diff_pct(open_["annual_kwh_per_kwp"], p_open["E_y"])
            d_hor = diff_pct(shaded["annual_kwh_per_kwp"], p_hor["E_y"])
            d_svf = diff_pct(with_svf["annual_kwh_per_kwp"], p_hor["E_y"])
            entry["diff_pct"] = {"no_horizon": d_open, "horizon": d_hor, "horizon_svf": d_svf}
            entry["poa_diff_pct"] = {
                "no_horizon": diff_pct(open_["poa_kwh_m2"], p_open["H_i_y"]),
                "horizon": diff_pct(shaded["poa_kwh_m2"], p_hor["H_i_y"]),
                "horizon_svf": diff_pct(with_svf["poa_kwh_m2"], p_hor["H_i_y"]),
            }
            entry["horizon_loss_pct"] = {
                "gridlens": round(100 * (1 - shaded["annual_kwh_per_kwp"] / open_["annual_kwh_per_kwp"]), 2),
                "gridlens_svf": round(100 * (1 - with_svf["annual_kwh_per_kwp"] / open_["annual_kwh_per_kwp"]), 2),
                "pvgis": round(100 * (1 - p_hor["E_y"] / p_open["E_y"]), 2),
            }
            entry["monthly"] = {
                "horizon": monthly_metrics(shaded["monthly_kwh_per_kwp"], p_hor["E_m"]),
                "horizon_svf": monthly_metrics(with_svf["monthly_kwh_per_kwp"], p_hor["E_m"]),
            }
            entry["svf_closer_annual"] = abs(d_svf) < abs(d_hor)
            entry["svf_closer_horizon_loss"] = abs(entry["horizon_loss_pct"]["gridlens_svf"] - entry["horizon_loss_pct"]["pvgis"]) < abs(entry["horizon_loss_pct"]["gridlens"] - entry["horizon_loss_pct"]["pvgis"])
            # No gate here: the difference includes the TMY against the 2005-2023 average (information).
        out["mounts"][name] = entry
    return out


def compare_period(gridlens_12m: dict, solar_12m: dict, test_a_result: dict, mount: str = pv.FIXED) -> dict:  # noqa: C901
    """Test B (period): last 12 months (GridLens) against PVGIS's long-term average for the same mount, horizon
    and losses (the Test A PVcalc with the GridLens horizon). Irradiation is compared alongside, so the
    difference can be read as weather and data set, not model."""
    a = test_a_result["mounts"][mount]
    p_hor = a["pvgis"]["horizon"]
    ours = gridlens_12m["mounts"][mount]["annual_kwh_per_kwp"]
    ghi_12m = solar_12m["annual"]["ghi"]
    # PVGIS's long-term horizontal irradiation (PVcalc at 0 deg) when measured; the TMY sum otherwise.
    rep = test_a_result.get("tmy_representativeness") or {}
    ghi_lt = rep.get("pvgis_long_term_ghi_kwh_m2") or test_a_result["tmy_ghi_kwh_m2"]
    return {
        "period": gridlens_12m["period"],
        "gridlens_12m_kwh_per_kwp": ours,
        "pvgis_long_term_kwh_per_kwp": p_hor["E_y"] if p_hor else None,
        "pvgis_sd_y": p_hor.get("SD_y") if p_hor else None,
        "yield_diff_pct": diff_pct(ours, p_hor["E_y"]) if p_hor else None,
        "ghi_12m_kwh_m2": ghi_12m,
        "ghi_long_term_kwh_m2": ghi_lt,
        "ghi_diff_pct": diff_pct(ghi_12m, ghi_lt) if ghi_12m and ghi_lt else None,
        "z_score": round((ours - p_hor["E_y"]) / p_hor["SD_y"], 2) if p_hor and p_hor.get("SD_y") else None,
        # Hours GridLens could not use (e.g. ERA5's last days) are missing from its yield but not from
        # the irradiation: the coverage tells whether the difference can be read as weather (review).
        "gridlens_used_daylight_pct": (gridlens_12m.get("data_quality") or {}).get("used_daylight_pct"),
        "poa_12m_kwh_m2": gridlens_12m["mounts"][mount].get("annual_poa_kwh_m2"),
        "pvgis_poa_long_term_kwh_m2": p_hor["H_i_y"] if p_hor else None,
        "poa_diff_pct": diff_pct(gridlens_12m["mounts"][mount]["annual_poa_kwh_m2"], p_hor["H_i_y"]) if p_hor and gridlens_12m["mounts"][mount].get("annual_poa_kwh_m2") else None,
    }


def tmy_horizon_check(tmy_h0: dict, tmy_h1: dict | None, flat_h0: dict, flat_h1: dict | None) -> dict:
    """Does PVGIS's horizon handling explain the TMY against the long-term average (user question after
    Part 3)? tmy_h0, tmy_h1: TMY bodies requested with usehorizon=0 and 1 (PVGIS's own DEM horizon);
    flat_h0, flat_h1: parsed PVcalc at 0 deg tilt (long-term horizontal irradiation, 2005-2023) with
    usehorizon=0 and 1. Returns the annual sums, the TMY against the long term for each horizon setting,
    the horizon's own effect on each, and month by month (no horizon) which months carry the difference."""

    def tmy_sums(body):
        df, _offset, months = pvgis.parse_tmy(body)
        monthly = [float(df["ghi"][df["month"] == m].sum()) / 1000.0 for m in range(1, 13)]
        meteo = body["inputs"]["meteo_data"]
        return round(sum(monthly), 1), monthly, months, {"use_horizon": meteo.get("use_horizon"), "horizon_db": meteo.get("horizon_db")}

    t0, t0_monthly, months, t0_in = tmy_sums(tmy_h0)
    out = {
        "tmy_ghi_kwh_m2": {"h0": t0, "h1": None},
        "tmy_inputs": {"h0": t0_in, "h1": None},
        "long_term_ghi_kwh_m2": {"h0": flat_h0["H_i_y"], "h1": flat_h1["H_i_y"] if flat_h1 else None},
        "tmy_vs_long_term_pct": {"h0": diff_pct(t0, flat_h0["H_i_y"]), "h1": None},
        "horizon_effect_pct": {"tmy": None, "long_term": diff_pct(flat_h1["H_i_y"], flat_h0["H_i_y"]) if flat_h1 else None},
    }
    if tmy_h1 is not None:
        t1, _m, _months, t1_in = tmy_sums(tmy_h1)
        out["tmy_ghi_kwh_m2"]["h1"] = t1
        out["tmy_inputs"]["h1"] = t1_in
        out["horizon_effect_pct"]["tmy"] = diff_pct(t1, t0)
        # Hour by hour: which hours the horizon changed, and whether it did so by removing the beam.
        a0, b0 = pvgis.parse_tmy(tmy_h0)[0], pvgis.parse_tmy(tmy_h1)[0]
        if len(a0) == len(b0) and (a0.index == b0.index).all():
            changed = (a0["ghi"] - b0["ghi"]).abs().to_numpy() > 0.01
            out["hours_changed"] = int(changed.sum())
            out["hours_changed_beam_zero"] = int((changed & (b0["dni"].to_numpy() == 0)).sum())
            out["months_same"] = [m for m in tmy_h0["outputs"].get("months_selected", [])] == [m for m in tmy_h1["outputs"].get("months_selected", [])]
        if flat_h1:
            out["tmy_vs_long_term_pct"]["h1"] = diff_pct(t1, flat_h1["H_i_y"])
    year_of = {int(m["month"]): int(m["year"]) for m in months}
    total_diff = t0 - flat_h0["H_i_y"]
    out["monthly"] = [
        {
            "month": m,
            "tmy_year": year_of.get(m),
            "tmy_kwh_m2": round(t0_monthly[m - 1], 1),
            "long_term_kwh_m2": round(flat_h0["H_i_m"][m - 1], 1),
            "diff_kwh_m2": round(t0_monthly[m - 1] - flat_h0["H_i_m"][m - 1], 1),
            "diff_pct": diff_pct(t0_monthly[m - 1], flat_h0["H_i_m"][m - 1]) if flat_h0["H_i_m"][m - 1] else None,
        }
        for m in range(1, 13)
    ]
    out["annual_diff_kwh_m2"] = round(total_diff, 1)
    return out


def pvcalc_parsed(lat, lon, angle, aspect, loss, horizon_deg, attempts: int = 4, pause_s: float = 3.0, pvgis_horizon: bool = False):
    """pvgis.pvcalc parsed, or None when PVGIS still fails after a few spaced attempts (it drops
    connections now and then; 11 Nov 2026). pvgis_horizon: PVGIS's own horizon (horizon_deg None)."""
    import time

    for attempt in range(attempts):
        result = pvgis.pvcalc(lat, lon, angle, aspect, loss, horizon_deg, reuse_failures=False, pvgis_horizon=pvgis_horizon)
        if result.get("available"):
            time.sleep(config.PVGIS_PAUSE_SECONDS)
            return pvgis.parse_pvcalc(result["body"])
        time.sleep(pause_s * (attempt + 1))
    return None


def tmy_body(lat, lon, use_horizon: bool = False, attempts: int = 4, pause_s: float = 3.0):
    """PVGIS TMY body (pvgis.tmy), retried a few times; None when PVGIS keeps failing."""
    import time

    for attempt in range(attempts):
        result = pvgis.tmy(lat, lon, reuse_failures=False, use_horizon=use_horizon)
        if result.get("available"):
            time.sleep(config.PVGIS_PAUSE_SECONDS)
            return result["body"]
        time.sleep(pause_s * (attempt + 1))
    return None


def gridlens_mounts(area: dict) -> dict:
    return pv.mounts(area)


def profile_for(lat: float, lon: float):
    return horizon.profile_of(horizon.core(lat, lon))


def series_parsed(lat, lon, year, angle, aspect, loss, attempts: int = 4, pause_s: float = 3.0):
    """pvgis.seriescalc parsed, retried a few times; None when PVGIS keeps failing."""
    import time

    for attempt in range(attempts):
        result = pvgis.seriescalc(lat, lon, year, angle, aspect, loss, reuse_failures=False)
        if result.get("available"):
            time.sleep(config.PVGIS_PAUSE_SECONDS)
            return pvgis.parse_series(result["body"])
        time.sleep(pause_s * (attempt + 1))
    return None


def compare_same_hours(lat: float, lon: float, altitude_m: float, tilt: float, azimuth: float, loss: float, tmy_body: dict, series_fn, dc_model: str | None = None) -> dict | None:
    """Test A on identical meteorology: PVGIS's own hourly PV output over exactly the TMY's hours (each
    TMY month is that month of the selected year in PVGIS's hourly series) against GridLens on the TMY,
    horizon off. Also splits the difference:
      - plane irradiance: GridLens transposition of the TMY vs PVGIS Gb(i) + Gd(i) + Gr(i);
      - conversion: GridLens's PV chain fed PVGIS's own plane irradiance (no transposition difference).
    series_fn(lat, lon, year, angle, aspect, loss) returns pvgis.parse_series() or None."""
    import pandas as pd

    tmy_df, _offset, months = pvgis.parse_tmy(tmy_body)
    aspect = pvgis_aspect(azimuth)
    parts = []
    for m in months:
        s = series_fn(lat, lon, int(m["year"]), tilt, aspect, loss)
        if s is None:
            return None
        parts.append(s[(s.index.month == int(m["month"])) & ~((s.index.month == 2) & (s.index.day == 29))])
    series = pd.concat(parts)
    # Match the TMY rows (HH:00 + offset) and the series rows (HH:10) by year, month, day and hour.
    key_t = hour_key(tmy_df.index)
    key_s = hour_key(series.index)
    series = series.set_axis(key_s)
    series = series[~series.index.duplicated()]
    common = key_t.isin(series.index)
    df = model_frame(tmy_df, lat, lon, altitude_m)
    ours = run_on_tmy(df, lat, lon, altitude_m, tilt, azimuth, dc_model=dc_model)
    ac, _cell, poa, _dc = pv.run_mount(df, lat, lon, altitude_m, tilt, azimuth, with_dc=True, dc_model=dc_model)
    pvgis_rows = series.reindex(key_t)
    p_kwh = float(np.nansum(pvgis_rows["P"].to_numpy()[common])) / 1000.0
    pvgis_poa = (pvgis_rows["Gb_i"] + pvgis_rows["Gd_i"] + pvgis_rows["Gr_i"]).to_numpy()
    # Conversion only: our chain on PVGIS's plane irradiance and the same temperature and wind.
    feed = pd.DataFrame(
        {"poa_global": pvgis_poa, "poa_direct": pvgis_rows["Gb_i"].to_numpy(), "poa_diffuse": (pvgis_rows["Gd_i"] + pvgis_rows["Gr_i"]).to_numpy()},
        index=df.index,
    ).fillna(0.0)
    # Both sides over the matched hours only (review finding: an unmatched month would bias the sums).
    conv_ac = _convert_hourly(df, feed, lat, lon, altitude_m, tilt, azimuth, dc_model)
    conv = float(np.nansum(conv_ac[common])) / 1000.0
    ours_kwh = float(np.nansum(ac.to_numpy()[common])) / 1000.0
    our_poa = float(np.nansum(poa["poa_global"].to_numpy()[common]))
    their_poa = float(np.nansum(pvgis_poa[common]))
    hourly_err = (ac.to_numpy() - pvgis_rows["P"].to_numpy())[common]
    return {
        "hours_matched": int(common.sum()),
        "gridlens_kwh_per_kwp": round(ours_kwh, 1),
        "pvgis_kwh_per_kwp": round(p_kwh, 1),
        "diff_pct": diff_pct(ours_kwh, p_kwh),
        "gate": gate(abs(100.0 * (ours_kwh - p_kwh) / p_kwh)),
        "poa_gridlens_kwh_m2": round(our_poa / 1000.0, 1),
        "poa_pvgis_kwh_m2": round(their_poa / 1000.0, 1),
        "poa_diff_pct": diff_pct(our_poa, their_poa),
        "conversion_only_kwh_per_kwp": round(conv, 1),
        "conversion_diff_pct": diff_pct(conv, p_kwh),
        "hourly_mbe_w": round(float(np.nanmean(hourly_err)), 2),
        "hourly_rmse_w": round(float(np.sqrt(np.nanmean(hourly_err**2))), 2),
        "annual_check": ours["annual_kwh_per_kwp"],
        "equivalent_loss_pct": loss,
        "dc_model": pv.dc_model_name(dc_model),
    }


def _convert_hourly(df, feed, lat, lon, altitude_m, tilt, azimuth, dc_model=None):
    """GridLens's PV chain (pv.convert) on given plane irradiance; hourly AC (W per kWp)."""
    ac, _cell, _dc = pv.convert(df, feed, lat, lon, altitude_m, tilt, azimuth, dc_model=dc_model)
    return ac.to_numpy()


def hour_key(index):
    """Matching key of an observation time: PVGIS TMY rows sit at HH:00 + offset (about HH:10) and the
    hourly series at HH:10, so both floor to HH:00 of the same hour."""
    return index.floor("h")
